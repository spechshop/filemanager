<?php

namespace plugins\Request;

use Swoole\Http\Request;
use Swoole\Http\Response;

class fileManagerServices
{
    private const PROJECT_ROOT = __DIR__ . '/../../../';

    private const SERVICES = [
        'pty' => [
            'name' => 'Terminal PTY',
            'description' => 'Sessões de terminal usadas pelo editor.',
            'port' => 6060,
            'log' => 'pty.log',
        ],
        'lsp' => [
            'name' => 'PHP Language Server',
            'description' => 'Autocomplete, diagnósticos e navegação pelo Intelephense.',
            'port' => 3057,
            'log' => 'lsp.log',
        ],
        'gpt' => [
            'name' => 'GPT Bridge',
            'description' => 'Serviço legado de integração do ChatGPT.',
            'port' => 3090,
            'log' => 'gpt.log',
        ],
        'codex' => [
            'name' => 'Codex Agent',
            'description' => 'Agente de tarefas autenticado por uma sessão ChatGPT local ou token Enterprise.',
            'port' => 3091,
            'log' => 'codex-agent.log',
        ],
    ];

    public static function api(Request $request, Response $response): bool
    {
        if (!security::authorize($request, $response, __CLASS__)) return true;
        if (!security::verifyToken($request)) {
            return (bool) security::invalidToken($response);
        }

        $response->header('Content-Type', 'application/json; charset=utf-8');
        $method = strtoupper($request->server['request_method'] ?? 'GET');

        if ($method === 'GET') {
            return self::respond($response, 200, [
                'success' => true,
                'services' => self::allStatuses(),
            ]);
        }

        if ($method !== 'POST') {
            return self::respond($response, 405, [
                'success' => false,
                'message' => 'Método não permitido.',
            ]);
        }

        $service = strtolower(trim((string) ($request->post['service'] ?? '')));
        $action = strtolower(trim((string) ($request->post['action'] ?? '')));
        if (!isset(self::SERVICES[$service]) || !in_array($action, ['start', 'stop', 'restart'], true)) {
            return self::respond($response, 422, [
                'success' => false,
                'message' => 'Serviço ou ação inválida.',
            ]);
        }

        try {
            $message = self::executeAction($service, $action, securityPolicy::requestToken($request));
            return self::respond($response, 200, [
                'success' => true,
                'message' => $message,
                'services' => self::allStatuses(),
            ]);
        } catch (\Throwable $exception) {
            return self::respond($response, 409, [
                'success' => false,
                'message' => $exception->getMessage(),
                'services' => self::allStatuses(),
            ]);
        }
    }

    private static function executeAction(string $service, string $action, string $owner): string
    {
        $name = self::SERVICES[$service]['name'];

        if ($action === 'stop') {
            fileManagerConfig::setServiceEnabled($service, false, $owner);
            self::stop($service, $owner);
            return "$name interrompido.";
        }

        if ($action === 'restart') {
            if ($service === 'pty'
                && self::portAlive(self::servicePort('pty'))
                && self::serviceProcessIds('pty') === []) {
                fileManagerConfig::resolvePtyPort();
            }
            fileManagerConfig::setServiceEnabled($service, false, $owner);
            self::stop($service, $owner);
        }

        self::start($service, $owner);
        fileManagerConfig::setServiceEnabled($service, true, $owner);

        return $action === 'restart' ? "$name reiniciado." : "$name iniciado.";
    }

    private static function allStatuses(): array
    {
        try {
            $config = fileManagerConfig::read();
        } catch (\Throwable) {
            $config = [];
        }

        $statuses = [];
        foreach (self::SERVICES as $id => $definition) {
            [$available, $reason] = self::availability($id);
            $port = self::servicePort($id, $config);
            $activePort = $id === 'pty' ? fileManagerConfig::activePtyPort() : 0;
            $running = $activePort > 0 ? self::portAlive($activePort) : self::portAlive($port);
            if ($id === 'pty' && $running && $activePort > 0) $port = $activePort;
            $status = [
                'id' => $id,
                'name' => $definition['name'],
                'description' => $definition['description'],
                'port' => $port,
                'running' => $running,
                'enabled' => fileManagerConfig::serviceEnabled($config, $id),
                'available' => $available,
                'unavailableReason' => $reason,
            ];
            if ($id === 'pty') {
                $backend = fileManagerConfig::ptyBackend($config);
                $status['backend'] = $backend;
                $status['backendLabel'] = self::ptyBackendLabel($backend);
                $status['activeBackend'] = self::activePtyBackend();
            }
            $statuses[] = $status;
        }

        return $statuses;
    }

    private static function availability(string $service): array
    {
        $root = self::root();
        $node = self::nodeBinary();

        if ($service === 'pty') {
            $backend = self::configuredPtyBackend();
            $nodePty = self::ptyNodeBinary() !== null;
            $phpFallback = file_exists($root . '/pty.php') && extension_loaded('swoole');
            if ($backend === 'node') {
                return $nodePty
                    ? [true, null]
                    : [false, 'Node.js foi selecionado, mas nenhum runtime consegue carregar node-pty.'];
            }
            if ($backend === 'php') {
                return $phpFallback
                    ? [true, null]
                    : [false, 'PHP foi selecionado, mas pty.php ou a extensão Swoole não está disponível.'];
            }
            return ($nodePty || $phpFallback)
                ? [true, null]
                : [false, 'node-pty e o fallback PHP/Swoole não estão disponíveis.'];
        }

        if ($service === 'lsp') {
            $available = $node !== null
                && file_exists($root . '/lsp.js')
                && is_dir($root . '/node_modules/intelephense');
            return $available
                ? [true, null]
                : [false, 'Node.js ou Intelephense não está disponível.'];
        }

        if ($service === 'codex') {
            if ($node === null || !file_exists($root . '/codex-agent.js')) {
                return [false, 'Node.js ou codex-agent.js não está disponível.'];
            }
            if (!self::nodeSupportsEnvFile($node)) {
                return [false, 'O File Manager e o Codex Agent requerem Node.js 22 ou mais recente.'];
            }
            if (!self::nodeCanRequire($node, ['ws'])) {
                return [false, 'A dependência Node.js ws não está instalada.'];
            }
            $codex = self::codexBinary();
            if ($codex === null) {
                return [false, 'O Codex CLI não está instalado ou não está no PATH.'];
            }
            $tokenConfigured = self::envHasValue($root . '/.env', 'CODEX_ACCESS_TOKEN');
            if ($tokenConfigured && !self::codexSupportsAccessTokens($codex)) {
                return [false, 'O token do workspace requer Codex CLI 0.138.0-alpha.6 ou mais recente.'];
            }
            return [true, null];
        }

        $modules = ['puppeteer-extra', 'puppeteer-extra-plugin-stealth', 'ws', 'express'];
        $available = $node !== null
            && file_exists($root . '/gpt.js')
            && self::nodeCanRequire($node, $modules);
        return $available
            ? [true, null]
            : [false, 'As dependências do serviço GPT não estão instaladas.'];
    }

    private static function servicePort(string $service, ?array $config = null): int
    {
        if ($service === 'pty') {
            return fileManagerConfig::ptyPort($config);
        }
        return (int) (self::SERVICES[$service]['port'] ?? 0);
    }

    private static function start(string $service, string $owner): void
    {
        $definition = self::SERVICES[$service];
        $port = self::servicePort($service);
        if ($service === 'pty' && self::portAlive($port) && self::serviceProcessIds($service) === []) {
            $port = fileManagerConfig::resolvePtyPort();
        }
        if (self::portAlive($port)) {
            if (self::serviceProcessIds($service) !== []) {
                return;
            }
            throw new \RuntimeException(
                'A porta está ocupada por um processo que não pertence a esta instalação.'
            );
        }

        [$available, $reason] = self::availability($service);
        if (!$available) {
            throw new \RuntimeException((string) $reason);
        }

        $command = fileManagerProcessName::serviceCommand(self::startCommand($service));
        $root = self::root();
        $log = securityPolicy::dataPath($definition['log'], $root . '/' . $definition['log']);
        $escapedCommand = implode(' ', array_map('escapeshellarg', $command));
        $environment = $service === 'pty' ? 'export FILEMANAGER_PTY_PORT=' . $port . ' && ' : '';
        // Redirect the whole background subshell: otherwise `cd && nohup &`
        // keeps exec()'s output pipe open for the lifetime of the bridge.
        $shellCommand = '(cd ' . escapeshellarg($root)
            . ' && ' . $environment . 'exec nohup ' . $escapedCommand
            . ') >> ' . escapeshellarg($log) . ' 2>&1 < /dev/null &';
        securityPolicy::requireAdmin($owner);
        exec($shellCommand);

        if (!self::waitForPort($port, true, 6.0)) {
            throw new \RuntimeException(
                $definition['name'] . ' não iniciou. Consulte ' . basename($log) . '.'
            );
        }
        if ($service === 'pty') fileManagerConfig::publishPtyPort($port);
    }

    private static function stop(string $service, string $owner): void
    {
        $definition = self::SERVICES[$service];
        $port = $service === 'pty'
            ? (fileManagerConfig::activePtyPort() ?: self::servicePort($service))
            : self::servicePort($service);
        $pids = self::serviceProcessIds($service);

        if ($pids === []) {
            if (!self::portAlive($port)) {
                if ($service === 'pty') fileManagerConfig::clearActivePtyPort();
                return;
            }
            if ($service === 'pty') {
                fileManagerConfig::clearActivePtyPort();
                return;
            }
            throw new \RuntimeException(
                'A porta está ocupada por um processo que não pertence a esta instalação.'
            );
        }

        $targets = self::processTree($pids);
        foreach ($pids as $pid) {
            securityPolicy::requireAdmin($owner);
            self::signal($pid, 15);
        }

        self::waitForPort($port, false, 3.0);
        foreach ($targets as $pid) {
            if (self::processExists($pid)) {
                securityPolicy::requireAdmin($owner);
                self::signal($pid, 9);
            }
        }

        if (!self::waitForPort($port, false, 2.0)) {
            throw new \RuntimeException('Não foi possível interromper ' . $definition['name'] . '.');
        }
        if ($service === 'pty') fileManagerConfig::clearActivePtyPort();
    }

    private static function startCommand(string $service): array
    {
        $root = self::root();
        $node = self::nodeBinary();

        if ($service === 'pty') {
            $backend = self::configuredPtyBackend();
            if ($backend !== 'php') {
                $ptyNode = self::ptyNodeBinary();
                if ($ptyNode !== null) {
                    return [$ptyNode, $root . '/pty.js'];
                }
            }
            if ($backend !== 'node' && file_exists($root . '/pty.php') && extension_loaded('swoole')) {
                return [PHP_BINARY, $root . '/pty.php'];
            }
            throw new \RuntimeException(
                $backend === 'node'
                    ? 'O backend Node.js foi selecionado, mas node-pty não pode ser carregado.'
                    : 'O backend PHP/Swoole foi selecionado, mas não está disponível.'
            );
        }

        if ($node === null) {
            throw new \RuntimeException('Node.js não está disponível.');
        }

        if ($service === 'codex') {
            return [
                $node,
                $root . '/codex-agent.js',
            ];
        }

        return [$node, $root . '/' . ($service === 'lsp' ? 'lsp.js' : 'gpt.js')];
    }

    private static function serviceProcessIds(string $service): array
    {
        $root = self::root();
        $scripts = match ($service) {
            'pty' => ['pty.js', 'pty.php'],
            'codex' => ['codex-agent.js'],
            default => [$service . '.js'],
        };
        $expected = array_map(static fn(string $script): string => $root . '/' . $script, $scripts);
        $pids = [];

        foreach (glob('/proc/[0-9]*/cmdline') ?: [] as $cmdlineFile) {
            $pid = (int) basename(dirname($cmdlineFile));
            if ($pid <= 1 || $pid === getmypid()) {
                continue;
            }
            $raw = @file_get_contents($cmdlineFile);
            if (!is_string($raw) || $raw === '') {
                continue;
            }
            $args = fileManagerProcessName::arguments($raw, $pid);
            $executable = basename((string) @readlink("/proc/$pid/exe"));
            if ($executable === '') {
                $executable = basename($args[0] ?? '');
            }
            if (!str_starts_with($executable, 'node') && !str_starts_with($executable, 'php') && $executable !== 'pcg') {
                continue;
            }
            $cwd = (string) @readlink("/proc/$pid/cwd");

            foreach (array_slice($args, 1) as $argument) {
                // Instalações antigas iniciavam `node pty` dentro de uma
                // sessão screen. Em /proc com hidepid talvez o cwd não seja
                // legível; o nome exclusivo da sessão identifica esse caso.
                if ($service === 'pty'
                    && in_array($argument, ['pty', 'pty.js'], true)
                    && self::parentCommandContains($pid, 'nodePTY')) {
                    $pids[] = $pid;
                    continue 2;
                }
                $candidates = str_starts_with($argument, '/')
                    ? [$argument]
                    : [$cwd . '/' . $argument, $cwd . '/' . $argument . '.js'];
                foreach ($candidates as $candidate) {
                    $resolved = realpath($candidate);
                    if ($resolved !== false && in_array($resolved, $expected, true)) {
                        $pids[] = $pid;
                        continue 3;
                    }
                }
            }
        }

        if ($service === 'pty') {
            $pids = array_merge($pids, self::ptyListenerProcessIds());
        }

        return array_values(array_unique($pids));
    }

    private static function ptyListenerProcessIds(): array
    {
        $scanPort = fileManagerConfig::activePtyPort() ?: self::servicePort('pty');
        $port = strtoupper(str_pad(dechex($scanPort), 4, '0', STR_PAD_LEFT));
        $socketInodes = [];
        foreach (['/proc/net/tcp', '/proc/net/tcp6'] as $table) {
            foreach (@file($table, FILE_IGNORE_NEW_LINES | FILE_SKIP_EMPTY_LINES) ?: [] as $line) {
                $fields = preg_split('/\s+/', trim($line));
                if (!is_array($fields)
                    || count($fields) < 10
                    || ($fields[3] ?? '') !== '0A'
                    || !str_ends_with((string) ($fields[1] ?? ''), ':' . $port)
                    || !ctype_digit((string) ($fields[9] ?? ''))) {
                    continue;
                }
                $socketInodes[(string) $fields[9]] = true;
            }
        }
        if ($socketInodes === []) {
            return [];
        }

        $currentUser = function_exists('posix_geteuid') ? posix_geteuid() : getmyuid();
        $pids = [];
        foreach (glob('/proc/[0-9]*', GLOB_ONLYDIR) ?: [] as $processDirectory) {
            $pid = (int) basename($processDirectory);
            $status = @file_get_contents($processDirectory . '/status');
            if ($pid <= 1
                || !is_string($status)
                || preg_match('/^Uid:\s+(\d+)/m', $status, $uidMatch) !== 1
                || (int) $uidMatch[1] !== $currentUser) {
                continue;
            }

            $ownsSocket = false;
            foreach (glob($processDirectory . '/fd/*') ?: [] as $descriptor) {
                $target = @readlink($descriptor);
                if (is_string($target)
                    && preg_match('/^socket:\[(\d+)]$/', $target, $socketMatch) === 1
                    && isset($socketInodes[$socketMatch[1]])) {
                    $ownsSocket = true;
                    break;
                }
            }
            if (!$ownsSocket) {
                continue;
            }

            $raw = (string) @file_get_contents($processDirectory . '/cmdline');
            // Single-title bridges were already checked against this installation.
            if (!str_contains(rtrim($raw, "\0"), "\0")) {
                continue;
            }
            $command = str_replace("\0", ' ', $raw);
            if (str_contains($command, 'pty.js')
                || str_contains($command, 'pty.php')
                || self::parentCommandContains($pid, 'nodePTY')
                || self::parentCommandContains($pid, 'phpPTY')) {
                $pids[] = $pid;
            }
        }

        return $pids;
    }

    private static function parentCommandContains(int $pid, string $needle): bool
    {
        $status = @file_get_contents("/proc/$pid/status");
        if (!is_string($status) || !preg_match('/^PPid:\s+(\d+)/m', $status, $match)) {
            return false;
        }
        $cmdline = @file_get_contents('/proc/' . (int) $match[1] . '/cmdline');
        return is_string($cmdline) && str_contains(str_replace("\0", ' ', $cmdline), $needle);
    }

    private static function processTree(array $roots): array
    {
        $all = array_fill_keys($roots, true);
        $changed = true;
        while ($changed) {
            $changed = false;
            foreach (glob('/proc/[0-9]*/status') ?: [] as $statusFile) {
                $pid = (int) basename(dirname($statusFile));
                $status = @file_get_contents($statusFile);
                if (!is_string($status) || !preg_match('/^PPid:\s+(\d+)/m', $status, $match)) {
                    continue;
                }
                if (isset($all[(int) $match[1]]) && !isset($all[$pid])) {
                    $all[$pid] = true;
                    $changed = true;
                }
            }
        }
        return array_map('intval', array_keys($all));
    }

    private static function signal(int $pid, int $signal): void
    {
        if (function_exists('posix_kill')) {
            @posix_kill($pid, $signal);
            return;
        }
        exec('kill -' . $signal . ' ' . escapeshellarg((string) $pid));
    }

    private static function processExists(int $pid): bool
    {
        return $pid > 1 && is_dir("/proc/$pid");
    }

    private static function portAlive(int $port): bool
    {
        $socket = @fsockopen('127.0.0.1', $port, $errorCode, $errorMessage, 0.2);
        if (!is_resource($socket)) {
            return false;
        }
        fclose($socket);
        return true;
    }

    private static function waitForPort(int $port, bool $expected, float $timeout): bool
    {
        $deadline = microtime(true) + $timeout;
        do {
            if (self::portAlive($port) === $expected) {
                return true;
            }
            usleep(200000);
        } while (microtime(true) < $deadline);

        return self::portAlive($port) === $expected;
    }

    private static function configuredPtyBackend(): string
    {
        try {
            return fileManagerConfig::ptyBackend(fileManagerConfig::read());
        } catch (\Throwable) {
            return 'auto';
        }
    }

    private static function ptyBackendLabel(string $backend): string
    {
        return match ($backend) {
            'node' => 'Node.js (node-pty)',
            'php' => 'PHP/Swoole',
            default => 'Automático',
        };
    }

    private static function ptyNodeBinary(): ?string
    {
        $root = self::root();
        if (!is_dir($root . '/node_modules/node-pty') || !file_exists($root . '/pty.js')) {
            return null;
        }

        $managed = $root . '/.runtime/node/bin/node';
        $system = trim((string) shell_exec('command -v node 2>/dev/null'));
        $candidates = array_values(array_unique(array_filter([
            is_file($managed) && is_executable($managed) ? $managed : null,
            $system !== '' ? $system : null,
        ])));
        foreach ($candidates as $candidate) {
            if (self::nodeCanRequire($candidate, ['node-pty'])) {
                return $candidate;
            }
        }
        return null;
    }

    private static function activePtyBackend(): ?string
    {
        foreach (self::serviceProcessIds('pty') as $pid) {
            $cmdline = @file_get_contents("/proc/$pid/cmdline");
            if (!is_string($cmdline)) {
                continue;
            }
            $command = implode(' ', array_slice(fileManagerProcessName::arguments($cmdline, $pid), 1));
            if (str_contains($command, 'pty.js')) {
                return 'node';
            }
            if (str_contains($command, 'pty.php')) {
                return 'php';
            }
        }
        return null;
    }

    private static function nodeCanRequire(string $node, array $modules): bool
    {
        static $resultCache = [];
        $cacheKey = $node . ':' . implode(',', $modules);
        if (array_key_exists($cacheKey, $resultCache)) {
            return $resultCache[$cacheKey];
        }

        $requires = implode(';', array_map(
            static fn(string $module): string => 'require(' . json_encode($module) . ')',
            $modules
        ));
        $command = 'cd ' . escapeshellarg(self::root()) . ' && '
            . escapeshellarg($node) . ' -e ' . escapeshellarg($requires) . ' >/dev/null 2>&1';
        exec($command, $output, $exitCode);
        return $resultCache[$cacheKey] = $exitCode === 0;
    }

    private static function nodeSupportsEnvFile(string $node): bool
    {
        $version = trim((string) shell_exec(escapeshellarg($node) . ' --version 2>/dev/null'));
        return preg_match('/^v(\d+)\./', $version, $matches) === 1
            && (int) $matches[1] >= 22;
    }

    private static function codexBinary(): ?string
    {
        $configured = self::envValue(self::root() . '/.env', 'CODEX_BIN');
        if ($configured !== null && is_file($configured) && is_executable($configured)) {
            return $configured;
        }
        $binary = trim((string) shell_exec('command -v codex 2>/dev/null'));
        if ($binary !== '') {
            return $binary;
        }
        $userHome = getenv('HOME');
        $candidates = array_filter([
            self::root() . '/.runtime/codex/bin/codex',
            self::root() . '/.runtime/node/bin/codex',
            is_string($userHome) && $userHome !== '' ? $userHome . '/.local/bin/codex' : null,
            '/usr/local/bin/codex',
            '/usr/bin/codex',
        ]);
        foreach ($candidates as $candidate) {
            if (is_file($candidate) && is_executable($candidate)) {
                return $candidate;
            }
        }
        return null;
    }

    private static function codexSupportsAccessTokens(string $binary): bool
    {
        $managedNode = self::root() . '/.runtime/node/bin';
        $path = $managedNode . PATH_SEPARATOR . (string) getenv('PATH');
        $output = trim((string) shell_exec(
            'PATH=' . escapeshellarg($path) . ' ' . escapeshellarg($binary) . ' --version 2>/dev/null'
        ));
        if (!preg_match('/\b(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)\b/', $output, $matches)) {
            return false;
        }
        return version_compare($matches[1], '0.138.0-alpha.6', '>=');
    }

    private static function envHasValue(string $file, string $name): bool
    {
        return self::envValue($file, $name) !== null;
    }

    private static function envValue(string $file, string $name): ?string
    {
        if (!is_file($file) || !is_readable($file)) {
            return null;
        }
        $handle = @fopen($file, 'rb');
        if (!is_resource($handle)) {
            return null;
        }
        try {
            while (($line = fgets($handle)) !== false) {
                if (!preg_match('/^\s*(?:export\s+)?' . preg_quote($name, '/') . '\s*=\s*(.*)$/', $line, $match)) {
                    continue;
                }
                $value = trim($match[1]);
                if (strlen($value) >= 2) {
                    $quote = $value[0];
                    if (($quote === '"' || $quote === "'") && $value[-1] === $quote) {
                        $value = substr($value, 1, -1);
                    }
                }
                return $value !== '' ? $value : null;
            }
        } finally {
            fclose($handle);
        }
        return null;
    }

    private static function nodeBinary(): ?string
    {
        $managed = self::root() . '/.runtime/node/bin/node';
        if (is_file($managed) && is_executable($managed)) {
            $version = trim((string) shell_exec(escapeshellarg($managed) . ' --version 2>/dev/null'));
            if (preg_match('/^v(\d+)\./', $version, $matches) === 1 && (int) $matches[1] >= 22) {
                return $managed;
            }
        }
        $node = trim((string) shell_exec('command -v node 2>/dev/null'));
        return $node !== '' ? $node : null;
    }

    private static function root(): string
    {
        return rtrim((string) realpath(self::PROJECT_ROOT), '/');
    }

    private static function respond(Response $response, int $status, array $payload): bool
    {
        $response->status($status);
        return $response->end(json_encode($payload, JSON_UNESCAPED_UNICODE));
    }
}
