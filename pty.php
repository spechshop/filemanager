<?php
// =====================================================================
// pty.php - Fallback em Swoole (PHP) para o pty.js (node-pty).
//
// Objetivo: quando o ambiente não tem root/npm ou o node-pty não pode
// ser compilado, este servidor substitui o pty.js reproduzindo o mais
// fielmente possível o seu comportamento:
//   - Servidor WebSocket em 127.0.0.1:6060 (configurável via FILEMANAGER_PTY_PORT, somente local).
//   - Cada conexão usa o "path" da URL como token da sessão.
//   - Terminal PTY REAL (bash interativo) por token, criado via
//     proc_open com descritores 'pty' (equivalente ao node-pty).
//   - Sessões persistentes: sobrevivem à desconexão do cliente e são
//     retomadas com replay do cache de saída.
//   - Protocolo idêntico ao pty.js:
//       startXtermHandlerCommand   -> reenvia cache de saída
//       closeXtermHandlerCommand   -> encerra a sessão
//       resizeXtermHandlerCommand  -> próximas 2 mensagens = cols, rows
//       qualquer outra mensagem    -> é escrita no terminal
//   - Persistência dos ids em terminals.json (igual ao pty.js).
//
// Requisitos: extensão Swoole (já garantida pelo ./pcg do projeto),
// proc_open com suporte a PTY (Linux) e o utilitário "stty" para resize.
// =====================================================================

require_once __DIR__ . '/plugins/Request/components/appController.php';
require_once __DIR__ . '/plugins/Request/components/securityPolicy.php';
require_once __DIR__ . '/plugins/Request/components/fileManagerProcessName.php';
\plugins\Request\fileManagerProcessName::applyPhp(__FILE__);
use plugins\Request\securityPolicy;
use Swoole\WebSocket\Server;
use Swoole\Http\Request;
use Swoole\WebSocket\Frame;

const PTY_HOST         = '127.0.0.1';
define('PTY_PORT', (int) (getenv('FILEMANAGER_PTY_PORT') ?: 6060));
const OUTPUT_CACHE_SIZE = 50000; // bytes mantidos por terminal para replay
define('TERMINALS_FILE', securityPolicy::dataPath('terminals.json', './terminals.json'));
const DEFAULT_COLS     = 220;
const DEFAULT_ROWS     = 30;

$shell = (stripos(PHP_OS, 'WIN') === 0) ? 'powershell.exe' : 'bash';

// Diretório onde os terminais iniciam (equivalente ao filesDir do pty.js).
$filesDir = getenv('FILEMANAGER_INITIAL_DIRECTORY') ?: getcwd() . '/files';
if (!is_dir($filesDir)) {
    @mkdir($filesDir, 0750, true);
    echo "Directory \"files\" created.\n";
}

// ---------------------------------------------------------------------
// Estado global (processo único: worker_num = 1)
// ---------------------------------------------------------------------
/**
 * $sessions[$token] = [
 *   'proc'   => resource proc_open,
 *   'master' => stream (master do PTY, leitura e escrita),
 *   'pid'    => int,
 *   'pts'    => string (/dev/pts/N) para resize via stty,
 *   'cache'  => string (replay),
 *   'termcw' => int (máquina de estados de resize: 0|1|2),
 *   'cols'   => int,
 *   'rows'   => int,
 *   'fd'     => int|null (fd do cliente WS atualmente conectado),
 * ]
 */
$GLOBALS['sessions']    = [];
$GLOBALS['pendingTerminals'] = [];
$GLOBALS['fdToToken']   = [];
$GLOBALS['terminalIds'] = loadTerminalsFromFile();

function loadTerminalsFromFile(): array
{
    if (is_file(TERMINALS_FILE)) {
        try {
            $data = json_decode((string) file_get_contents(TERMINALS_FILE), true);
            return is_array($data) ? $data : [];
        } catch (\Throwable $e) {
            fwrite(STDERR, 'Error loading terminals file: ' . $e->getMessage() . "\n");
        }
    }
    return [];
}

function saveTerminalsToFile(array $ids): void
{
    try {
        file_put_contents(TERMINALS_FILE, json_encode(array_values($ids), JSON_PRETTY_PRINT));
        chmod(TERMINALS_FILE, 0600);
    } catch (\Throwable $e) {
        fwrite(STDERR, 'Error saving terminals file: ' . $e->getMessage() . "\n");
    }
}

/**
 * Mantém o shell do fallback alinhado ao runtime instalado pelo diagnóstico.
 * O diretório pode ainda não existir quando o PTY inicia; deixá-lo no PATH
 * permite que novos comandos o encontrem assim que o reparo for concluído.
 */
function terminalEnvironment(): array
{
    $env = getenv();
    if (!is_array($env)) {
        $env = [];
    }

    unset($env['FILEMANAGER_BRIDGE_SECRET'], $env['CODEX_ACCESS_TOKEN']);
    $preferredBins = [
        dirname(getenv('FILEMANAGER_NODE_BINARY') ?: __DIR__ . '/.runtime/node/bin/node'),
        __DIR__ . '/.runtime/node/bin',
        __DIR__ . '/.runtime/codex/bin',
        '/usr/local/bin', '/usr/bin', '/bin', '/usr/local/sbin', '/usr/sbin', '/sbin',
        (getenv('HOME') ?: __DIR__) . '/.local/bin',
    ];
    $inheritedPath = isset($env['PATH']) ? (string) $env['PATH'] : '';
    $pathEntries = array_merge($preferredBins, explode(PATH_SEPARATOR, $inheritedPath));
    $pathEntries = array_values(array_unique(array_filter(
        $pathEntries,
        static fn(string $entry): bool => $entry !== ''
    )));
    $env['PATH'] = implode(PATH_SEPARATOR, $pathEntries);

    return $env;
}

// ---------------------------------------------------------------------
// Criação / retomada de terminais
// ---------------------------------------------------------------------
function createNewTerminal(Server $server, string $token, int $fd): bool
{
    global $shell, $filesDir;

    $owner = securityPolicy::socketOwner($token);
    if (!securityPolicy::terminalAllowed($owner)) return false;
    $count = count(array_filter($GLOBALS['sessions'], static fn($session) => ($session['owner'] ?? '') === $owner));
    $pending = $GLOBALS['pendingTerminals'][$owner] ?? 0;
    if ($count + $pending >= securityPolicy::limit('TERMINALS_PER_USER', 16)
        || count($GLOBALS['sessions']) + array_sum($GLOBALS['pendingTerminals']) >= securityPolicy::limit('TERMINALS_TOTAL', 128)) return false;
    $GLOBALS['pendingTerminals'][$owner] = $pending + 1;
    try {
    $descriptorspec = [['pty'], ['pty'], ['pty']];

    // Herdar o ambiente atual e ajustar o runtime/TERM/COLUMNS/LINES.
    $env = terminalEnvironment();
    $env['TERM']    = 'xterm-color';
    $env['COLUMNS'] = (string) DEFAULT_COLS;
    $env['LINES']   = (string) DEFAULT_ROWS;

    $pipes = [];
    // util-linux setsid takes fd 0 as the controlling terminal before exec.
    $setsid = is_executable('/usr/bin/setsid') ? '/usr/bin/setsid' : '/bin/setsid';
    if (!is_executable($setsid)) throw new RuntimeException('PTY requer setsid (util-linux) para controle de jobs.');
    $proc  = proc_open([$setsid, '--ctty', $shell, '--rcfile', __DIR__ . '/scripts/terminal-profile.sh', '-i'], $descriptorspec, $pipes, $filesDir, $env);
    if (!is_resource($proc)) {
        return false;
    }

    if (!securityPolicy::terminalAllowed($owner) || !$server->isEstablished($fd) || ($GLOBALS['fdToToken'][$fd] ?? null) !== $token) {
        proc_terminate($proc, 9); foreach ($pipes as $pipe) if (is_resource($pipe)) fclose($pipe); proc_close($proc); return false;
    }
    $master = $pipes[0]; // Com PTY, o master é compartilhado (leitura e escrita).
    stream_set_blocking($master, false);

    $status = proc_get_status($proc);
    $pid    = $status['pid'] ?? 0;

    // Descobrir o /dev/pts/N do shell para permitir resize via stty.
    $pts = '';
    if ($pid > 0) {
        $link = @readlink("/proc/{$pid}/fd/0");
        if (is_string($link) && strncmp($link, '/dev/pts/', 9) === 0) {
            $pts = $link;
        }
    }

    $GLOBALS['sessions'][$token] = [
        'owner' => $owner,
        'proc'   => $proc,
        'master' => $master,
        'pipes' => $pipes,
        'pid'    => $pid,
        'pts'    => $pts,
        'cache'  => '',
        'termcw' => 0,
        'cols'   => DEFAULT_COLS,
        'rows'   => DEFAULT_ROWS,
        'fd'     => null,
        'title'  => \plugins\Request\fileManagerProcessName::configured(),
        'titled' => false,
    ];

    // Tamanho inicial da janela (equivalente ao cols/rows do node-pty).
    applyResize($token, DEFAULT_COLS, DEFAULT_ROWS);

    // Ler a saída do master de forma assíncrona pelo reactor do Swoole.
    Swoole\Event::add($master, function ($master) use ($server, $token) {
        onMasterReadable($server, $token, $master);
    });

    if (!in_array($token, $GLOBALS['terminalIds'], true)) {
        $GLOBALS['terminalIds'][] = $token;
        saveTerminalsToFile($GLOBALS['terminalIds']);
    }

    return true;
    } finally {
        $GLOBALS['pendingTerminals'][$owner]--;
        if ($GLOBALS['pendingTerminals'][$owner] === 0) unset($GLOBALS['pendingTerminals'][$owner]);
    }
}

// Callback do reactor: há dados prontos no master do PTY.
function onMasterReadable(Server $server, string $token, $master): void
{
    if (!isset($GLOBALS['sessions'][$token])) {
        @Swoole\Event::del($master);
        return;
    }

    if (!securityPolicy::terminalAllowed(securityPolicy::socketOwner($token))) { closeTerminal($token); return; }
    // First output proves Bash has read argv; rewriting then cannot race startup.
    if (!empty($GLOBALS['sessions'][$token]['title']) && empty($GLOBALS['sessions'][$token]['titled'])) {
        $GLOBALS['sessions'][$token]['titled'] = true;
        \plugins\Request\fileManagerProcessName::title((int) $GLOBALS['sessions'][$token]['pid'], (string) $GLOBALS['sessions'][$token]['title']);
    }
    $data = @fread($master, 65536);
    if (!securityPolicy::terminalAllowed(securityPolicy::socketOwner($token))) { closeTerminal($token); return; }

    // EOF / processo encerrado: limpar a sessão.
    if ($data === '' || $data === false) {
        if (feof($master) || !isProcAlive($token)) {
            destroyTerminal($token);
            return;
        }
        return;
    }

    // Envia ao cliente conectado (se houver).
    $fd = $GLOBALS['sessions'][$token]['fd'] ?? null;
    if ($fd !== null && $server->isEstablished($fd)) {
        $server->push($fd, $data);
    }

    // Acrescenta ao cache rolante e apara quando exceder o limite.
    $GLOBALS['sessions'][$token]['cache'] .= $data;
    if (strlen($GLOBALS['sessions'][$token]['cache']) > OUTPUT_CACHE_SIZE) {
        $GLOBALS['sessions'][$token]['cache'] =
            substr($GLOBALS['sessions'][$token]['cache'], -OUTPUT_CACHE_SIZE);
    }
}

function isProcAlive(string $token): bool
{
    if (!isset($GLOBALS['sessions'][$token]['proc'])) {
        return false;
    }
    $st = @proc_get_status($GLOBALS['sessions'][$token]['proc']);
    return is_array($st) && !empty($st['running']);
}

// Escreve dados no terminal (entrada do usuário / comandos).
function writeToTerminal(string $token, string $data): void
{
    if (!isset($GLOBALS['sessions'][$token]['master'])) {
        return;
    }
    $master = $GLOBALS['sessions'][$token]['master'];
    $len    = strlen($data);
    $off    = 0;
    while ($off < $len) {
        $n = @fwrite($master, substr($data, $off));
        if ($n === false || $n === 0) {
            break;
        }
        $off += $n;
    }
}

// Ajusta o tamanho da janela do PTY (equivalente ao ptyProcess.resize()).
function applyResize(string $token, int $cols, int $rows): void
{
    if ($cols <= 0 || $rows <= 0 || !isset($GLOBALS['sessions'][$token])) {
        return;
    }
    $GLOBALS['sessions'][$token]['cols'] = $cols;
    $GLOBALS['sessions'][$token]['rows'] = $rows;

    $pts = $GLOBALS['sessions'][$token]['pts'] ?? '';
    if ($pts !== '' && is_writable($pts)) {
        // stty ajusta a winsize do PTY e dispara SIGWINCH ao processo.
        @shell_exec('stty rows ' . (int) $rows . ' cols ' . (int) $cols
            . ' < ' . escapeshellarg($pts) . ' 2>/dev/null');
    }
}

// Encerra explicitamente (closeXtermHandlerCommand).
function closeTerminal(string $token): void
{
    global $server;
    $fd = $GLOBALS['sessions'][$token]['fd'] ?? null;
    if (is_int($fd) && $server->isEstablished($fd)) $server->disconnect($fd, 1008, 'Terminal closed');
    destroyTerminal($token);
    $GLOBALS['terminalIds'] = array_values(array_filter(
        $GLOBALS['terminalIds'],
        static fn($id) => $id !== $token
    ));
    saveTerminalsToFile($GLOBALS['terminalIds']);
}

// Libera recursos de um terminal (sem mexer no terminals.json).
function destroyTerminal(string $token): void
{
    if (!isset($GLOBALS['sessions'][$token])) {
        return;
    }
    $s = $GLOBALS['sessions'][$token];

    if (isset($s['master']) && is_resource($s['master'])) {
        @Swoole\Event::del($s['master']);
    }
    if (isset($s['pid']) && $s['pid'] > 0) {
        // Jobs have their own process groups; kill every member of this SID.
        // The leader still exists here, so the SID cannot have been reused.
        $sid = $s['pid'];
        if (posix_getsid($sid) === $sid) {
            foreach (glob('/proc/[0-9]*/stat') ?: [] as $stat) {
                $metadata = @file_get_contents($stat);
                if (!is_string($metadata)) continue;
                $fields = explode(' ', trim(substr($metadata, strrpos($metadata, ')') + 1)));
                if ((int) ($fields[3] ?? 0) === $sid) @posix_kill((int) basename(dirname($stat)), SIGKILL);
            }
        }
        @posix_kill($sid, SIGKILL);
    }
    if (isset($s['master']) && is_resource($s['master'])) {
        @fclose($s['master']);
    }
    foreach (($s['pipes'] ?? []) as $pipe) if (is_resource($pipe)) @fclose($pipe);
    if (isset($s['proc']) && is_resource($s['proc'])) {
        @proc_close($s['proc']);
    }
    unset($GLOBALS['sessions'][$token]);
}

// ---------------------------------------------------------------------
// Servidor WebSocket
// ---------------------------------------------------------------------
$server = new Server(PTY_HOST, PTY_PORT);
$server->set([
    'package_max_length' => securityPolicy::limit('WS_MESSAGE_BYTES', 131072),
    'worker_num'       => 1,   // processo único: todo o estado vive junto
    'log_level'        => 4,
    'daemonize'        => false,
]);

$server->on('start', function () {
    echo 'PTY server listening on ' . PTY_HOST . ':' . PTY_PORT . " (local only)\n";
});

$server->on('open', function (Server $server, Request $request) {
    $uri   = $request->server['request_uri'] ?? '/';
    $token = ltrim($uri, '/');

    if (!securityPolicy::bridgeAllowed($request, $token)) { securityPolicy::log('connection_denied', 'pty'); $server->disconnect($request->fd, 1008, 'Unauthorized'); return; }
    $GLOBALS['fdToToken'][$request->fd] = $token;

    if (isset($GLOBALS['sessions'][$token]) && isProcAlive($token)) {
        $GLOBALS['sessions'][$token]['fd'] = $request->fd;
        $GLOBALS['sessions'][$token]['detachedAt'] = null;
        // Replay do cache para o cliente reconectado ver o contexto.
        if (!empty($GLOBALS['sessions'][$token]['cache'])) {
            $server->push($request->fd, $GLOBALS['sessions'][$token]['cache']);
        }
        return;
    }

    if (isset($GLOBALS['sessions'][$token])) {
        destroyTerminal($token);
    }

    if (createNewTerminal($server, $token, $request->fd)) {
        $GLOBALS['sessions'][$token]['fd'] = $request->fd;
        $GLOBALS['sessions'][$token]['detachedAt'] = null;
    } else $server->disconnect($request->fd, 1013, 'Terminal unavailable or quota exceeded');
});

$server->on('message', function (Server $server, Frame $frame) {
    $token = $GLOBALS['fdToToken'][$frame->fd] ?? null;
    if ($token === null || !isset($GLOBALS['sessions'][$token])) {
        return;
    }

    if (!securityPolicy::terminalAllowed(securityPolicy::socketOwner($token))) { closeTerminal($token); return; }
    if (($GLOBALS['fdToToken'][$frame->fd] ?? null) !== $token || !$server->isEstablished($frame->fd)) return;
    $cmdStr = $frame->data;
    $trim   = trim($cmdStr);

    // Mantém o fd atual associado (reconexões).
    $GLOBALS['sessions'][$token]['fd'] = $frame->fd;

    if ($trim === 'startXtermHandlerCommand') {
        $server->push($frame->fd, $GLOBALS['sessions'][$token]['cache'] ?? '');
        return;
    }

    if ($trim === 'closeXtermHandlerCommand') {
        closeTerminal($token);
        return;
    }

    if ($trim === 'resizeXtermHandlerCommand') {
        $GLOBALS['sessions'][$token]['termcw'] = 2;
        return;
    }

    $termcw = $GLOBALS['sessions'][$token]['termcw'] ?? 0;
    if ($termcw > 0) {
        if ($termcw === 2) {
            $newCols = (int) $trim;
            if ($newCols > 0) {
                applyResize($token, $newCols, $GLOBALS['sessions'][$token]['rows']);
                $GLOBALS['sessions'][$token]['termcw'] = 1;
            }
        } elseif ($termcw === 1) {
            $newRows = (int) $trim;
            if ($newRows > 0) {
                applyResize($token, $GLOBALS['sessions'][$token]['cols'], $newRows);
                $GLOBALS['sessions'][$token]['termcw'] = 0;
            }
        }
        return;
    }

    // Entrada normal: escreve diretamente no terminal.
    writeToTerminal($token, $cmdStr);
});

$server->on('close', function (Server $server, int $fd) {
    $token = $GLOBALS['fdToToken'][$fd] ?? null;
    unset($GLOBALS['fdToToken'][$fd]);
    if ($token !== null && isset($GLOBALS['sessions'][$token])) {
        // NÃO encerra o terminal na desconexão: a sessão sobrevive a
        // reconexões (idêntico ao pty.js).
        if (($GLOBALS['sessions'][$token]['fd'] ?? null) === $fd) {
            $GLOBALS['sessions'][$token]['fd'] = null;
            $GLOBALS['sessions'][$token]['detachedAt'] = time();
        }
    }
});

$server->on('WorkerStart', static function () {
    $GLOBALS['terminalValidationTimer'] = \Swoole\Timer::tick(500, static function () {
        foreach (array_keys($GLOBALS['sessions']) as $token) if (!securityPolicy::terminalAllowed(securityPolicy::socketOwner($token)) || (!empty($GLOBALS['sessions'][$token]['detachedAt']) && time() - $GLOBALS['sessions'][$token]['detachedAt'] > securityPolicy::limit('TERMINAL_DETACH_MS', 1800000) / 1000)) closeTerminal($token);
    });
});
$server->on('WorkerExit', static function () {
    // A repeating timer and PTY read events otherwise keep the worker reactor
    // alive until Swoole's forced-exit timeout. Sessions persist on disconnect,
    // but their processes must be reaped when this worker actually shuts down.
    if (isset($GLOBALS['terminalValidationTimer'])) {
        \Swoole\Timer::clear($GLOBALS['terminalValidationTimer']);
        unset($GLOBALS['terminalValidationTimer']);
    }
    foreach (array_keys($GLOBALS['sessions']) as $token) closeTerminal($token);
});
$server->start();
