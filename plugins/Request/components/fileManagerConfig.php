<?php

namespace plugins\Request;

require_once __DIR__ . '/privateJson.php';

class fileManagerConfig
{
    private const CONFIG_FILE = __DIR__ . '/../../configInterface.json';
    private const CODEX_PREFERENCES_FILE = __DIR__ . '/../../../database/codex-preferences.lotus';

    private static function configFile(): string { return getenv('FILEMANAGER_CONFIG_FILE') ?: self::CONFIG_FILE; }
    private static function preferencesFile(): string { return securityPolicy::dataPath('codex-preferences.lotus', self::CODEX_PREFERENCES_FILE); }

    public static function read(): array
    {
        $contents = @file_get_contents(self::configFile());
        $config = is_string($contents) ? json_decode($contents, true) : null;

        if (!is_array($config)) {
            throw new \RuntimeException('Não foi possível ler a configuração do File Manager.');
        }

        return $config;
    }

    public static function write(array $config, ?callable $authorize = null): void
    {
        $json = json_encode(
            $config,
            JSON_PRETTY_PRINT | JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE
        );
        if ($json === false) {
            throw new \RuntimeException('Não foi possível serializar a configuração.');
        }

        $directory = dirname(self::configFile());
        $temporaryFile = tempnam($directory, '.configInterface.');
        if ($temporaryFile === false) {
            throw new \RuntimeException('Não foi possível preparar o arquivo de configuração.');
        }

        try {
            $permissions = @fileperms(self::configFile());
            if (file_put_contents($temporaryFile, $json . PHP_EOL, LOCK_EX) === false) {
                throw new \RuntimeException('Não foi possível salvar a configuração.');
            }
            if ($permissions !== false) {
                @chmod($temporaryFile, $permissions & 0777);
            }
            if ($authorize !== null) $authorize();
            if (!@rename($temporaryFile, self::configFile())) {
                throw new \RuntimeException('Não foi possível aplicar a nova configuração.');
            }
        } finally {
            if (file_exists($temporaryFile)) {
                @unlink($temporaryFile);
            }
        }
    }

    public static function update(callable $mutator, ?callable $authorize = null): array
    {
        $lockFile = self::configFile() . '.lock';
        $lock = @fopen($lockFile, 'c');
        if (!is_resource($lock) || !privateJson::lock($lock)) {
            if (is_resource($lock)) {
                fclose($lock);
            }
            throw new \RuntimeException('Não foi possível bloquear a configuração para escrita.');
        }

        try {
            $config = self::read();
            $updated = $mutator($config);
            if (!is_array($updated)) {
                throw new \RuntimeException('A atualização da configuração retornou um valor inválido.');
            }
            self::write($updated, $authorize);
            $GLOBALS['interface'] = $updated;
            return $updated;
        } finally {
            flock($lock, LOCK_UN);
            fclose($lock);
        }
    }

    public static function persistFallbackPort(string $host, int $previous, int $bound): void
    {
        try {
            self::update(static function (array $config) use ($host, $previous, $bound): array {
                if ((int) $config['port'] !== $previous || trim($config['host'], '[]') !== $host) {
                    throw new \RuntimeException('O endereço configurado mudou durante a inicialização.');
                }
                $config['port'] = $bound;
                return $config;
            });
        } catch (\RuntimeException $error) {
            error_log("[filemanager] Porta {$bound} em uso. Falha ao persistir a porta: " . $error->getMessage());
        }
    }

    public static function serviceEnabled(array $config, string $service): bool
    {
        $defaults = ['pty' => true, 'lsp' => true, 'gpt' => false, 'codex' => false];
        return ($config['fileManager']['services'][$service] ?? $defaults[$service] ?? false) !== false;
    }

    public static function ptyBackend(array $config): string
    {
        $backend = strtolower(trim((string) ($config['fileManager']['ptyBackend'] ?? 'auto')));
        return in_array($backend, ['auto', 'node', 'php'], true) ? $backend : 'auto';
    }

    public static function ptyPort(?array $config = null): int
    {
        if ($config === null) {
            try {
                $config = self::read();
            } catch (\Throwable) {
                $config = [];
            }
        }
        $configured = $config['fileManager']['ptyPort'] ?? null;
        if (is_int($configured) || (is_string($configured) && ctype_digit(trim($configured)))) {
            $port = (int) $configured;
            if ($port >= 1 && $port <= 65535) return $port;
        }
        $env = getenv('FILEMANAGER_PTY_PORT');
        if (is_string($env) && ctype_digit(trim($env))) {
            $port = (int) trim($env);
            if ($port >= 1 && $port <= 65535) return $port;
        }
        return 6060;
    }

    private static function ptyPortStateFile(): string
    {
        return securityPolicy::dataPath('pty-port', dirname(__DIR__, 3) . '/.runtime/pty-port');
    }

    public static function activePtyPort(): int
    {
        $file = self::ptyPortStateFile();
        if (!is_file($file) || is_link($file)) return 0;
        $contents = @file_get_contents($file);
        if (!is_string($contents) || preg_match('/^\s*(\d{1,5})\s*$/', $contents, $match) !== 1) return 0;
        $port = (int) $match[1];
        return $port >= 1 && $port <= 65535 ? $port : 0;
    }

    public static function clearActivePtyPort(): void
    {
        $file = self::ptyPortStateFile();
        if (is_file($file) && !is_link($file)) @unlink($file);
    }

    public static function publishPtyPort(int $port): void
    {
        if ($port < 1 || $port > 65535) return;
        $file = self::ptyPortStateFile();
        $directory = dirname($file);
        if ((!is_dir($directory) && !@mkdir($directory, 0700, true) && !is_dir($directory)) || is_link($directory)) return;
        $temporary = @tempnam($directory, '.pty-port-');
        if ($temporary === false) return;
        if (@file_put_contents($temporary, $port . "\n", LOCK_EX) === false
            || !@chmod($temporary, 0600)
            || !@rename($temporary, $file)) {
            @unlink($temporary);
        }
    }

    public static function portFree(int $port): bool
    {
        if ($port < 1 || $port > 65535) return false;
        $socket = @stream_socket_server('tcp://127.0.0.1:' . $port, $errorCode, $errorMessage, STREAM_SERVER_BIND);
        if ($socket === false) return false;
        fclose($socket);
        return true;
    }

    public static function freePtyPort(): int
    {
        $socket = @stream_socket_server('tcp://127.0.0.1:0', $errorCode, $errorMessage, STREAM_SERVER_BIND);
        if ($socket === false) return 0;
        $name = stream_socket_get_name($socket, false);
        fclose($socket);
        if (!is_string($name)) return 0;
        $separator = strrpos($name, ':');
        if ($separator === false) return 0;
        $port = (int) substr($name, $separator + 1);
        return $port >= 1 && $port <= 65535 ? $port : 0;
    }

    public static function nextFreePtyPort(int $preferred): int
    {
        $limit = min(65535, $preferred + 100);
        for ($port = $preferred + 1; $port <= $limit; $port++) {
            if (self::portFree($port)) return $port;
        }
        return self::freePtyPort();
    }

    public static function persistPtyPort(int $previous, int $port): void
    {
        if ($port < 1 || $port > 65535) return;
        try {
            self::update(static function (array $config) use ($previous, $port): array {
                $current = $config['fileManager']['ptyPort'] ?? null;
                $currentPort = (is_int($current) || (is_string($current) && ctype_digit(trim($current))))
                    ? (int) $current
                    : 0;
                if ($currentPort !== 0 && $currentPort !== $previous) {
                    throw new \RuntimeException('A porta PTY configurada mudou durante a inicialização.');
                }
                $config['fileManager'] = is_array($config['fileManager'] ?? null)
                    ? $config['fileManager']
                    : [];
                $config['fileManager']['ptyPort'] = $port;
                return $config;
            });
        } catch (\RuntimeException $error) {
            error_log("[filemanager] Porta PTY {$port} em uso. Falha ao persistir a porta: " . $error->getMessage());
        }
    }

    public static function resolvePtyPort(?array $config = null): int
    {
        $configured = self::ptyPort($config);
        if (self::portFree($configured)) return $configured;
        $selected = self::nextFreePtyPort($configured);
        if ($selected > 0 && $selected !== $configured) {
            self::persistPtyPort($configured, $selected);
            return $selected;
        }
        return $configured;
    }

    public static function setServiceEnabled(string $service, bool $enabled, string $token): array
    {
        return self::update(static function (array $config) use ($service, $enabled): array {
            $config['fileManager'] = is_array($config['fileManager'] ?? null)
                ? $config['fileManager']
                : [];
            $config['fileManager']['services'] = is_array($config['fileManager']['services'] ?? null)
                ? $config['fileManager']['services']
                : [];
            $config['fileManager']['services'][$service] = $enabled;
            return $config;
        }, static fn() => securityPolicy::requireAdmin($token));
    }

    public static function codexPreferences(array $config, string $token): array
    {
        if ($token === '') {
            return ['model' => null, 'reasoningEffort' => null];
        }
        securityPolicy::requireAdmin($token);
        self::migrateLegacyCodexPreferences($config, $token);
        $key = hash('sha256', $token);
        $stored = self::readCodexPreferences()[$key] ?? [];
        securityPolicy::requireAdmin($token);
        return [
            'model' => is_string($stored['model'] ?? null) && $stored['model'] !== ''
                ? $stored['model']
                : null,
            'reasoningEffort' => is_string($stored['reasoningEffort'] ?? null)
                && $stored['reasoningEffort'] !== ''
                ? $stored['reasoningEffort']
                : null,
        ];
    }

    public static function setCodexPreferences(string $token, ?string $model, ?string $reasoningEffort): array
    {
        if ($token === '') {
            throw new \InvalidArgumentException('Token ausente para salvar as preferências do Codex.');
        }
        $config = self::read();
        securityPolicy::requireAdmin($token);
        self::migrateLegacyCodexPreferences($config, $token);
        $key = hash('sha256', $token);
        self::updateCodexPreferences(static function (array $preferences) use ($key, $model, $reasoningEffort): array {
            if ($model === null && $reasoningEffort === null) {
                unset($preferences[$key]);
                return $preferences;
            }
            $preferences[$key] = [
                'model' => $model,
                'reasoningEffort' => $reasoningEffort,
            ];
            return $preferences;
        }, static fn() => securityPolicy::requireAdmin($token));
        return self::read();
    }

    private static function readCodexPreferences(): array
    {
        if (!is_file(self::preferencesFile())) {
            return [];
        }
        $contents = @file_get_contents(self::preferencesFile());
        $preferences = is_string($contents) ? json_decode($contents, true) : null;
        if (!is_array($preferences)) {
            throw new \RuntimeException('Não foi possível ler as preferências privadas do Codex.');
        }
        return $preferences;
    }

    private static function updateCodexPreferences(callable $mutator, callable $authorize): array
    {
        $lockFile = self::preferencesFile() . '.lock';
        $lock = @fopen($lockFile, 'c');
        if (!is_resource($lock) || !privateJson::lock($lock)) {
            if (is_resource($lock)) {
                fclose($lock);
            }
            throw new \RuntimeException('Não foi possível bloquear as preferências do Codex para escrita.');
        }

        try {
            $updated = $mutator(self::readCodexPreferences());
            if (!is_array($updated)) {
                throw new \RuntimeException('A atualização das preferências do Codex retornou um valor inválido.');
            }
            self::writeCodexPreferences($updated, $authorize);
            return $updated;
        } finally {
            flock($lock, LOCK_UN);
            fclose($lock);
        }
    }

    private static function writeCodexPreferences(array $preferences, callable $authorize): void
    {
        $json = json_encode(
            $preferences,
            JSON_PRETTY_PRINT | JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE
        );
        if ($json === false) {
            throw new \RuntimeException('Não foi possível serializar as preferências do Codex.');
        }

        $directory = dirname(self::preferencesFile());
        if (!is_dir($directory) || !is_writable($directory)) {
            throw new \RuntimeException('O diretório privado de preferências do Codex não está disponível.');
        }
        $temporaryFile = tempnam($directory, '.codex-preferences.');
        if ($temporaryFile === false) {
            throw new \RuntimeException('Não foi possível preparar as preferências privadas do Codex.');
        }

        try {
            if (file_put_contents($temporaryFile, $json . PHP_EOL, LOCK_EX) === false) {
                throw new \RuntimeException('Não foi possível salvar as preferências privadas do Codex.');
            }
            @chmod($temporaryFile, 0600);
            $authorize();
            if (!@rename($temporaryFile, self::preferencesFile())) {
                throw new \RuntimeException('Não foi possível aplicar as preferências privadas do Codex.');
            }
            @chmod(self::preferencesFile(), 0600);
        } finally {
            if (file_exists($temporaryFile)) {
                @unlink($temporaryFile);
            }
        }
    }

    private static function migrateLegacyCodexPreferences(array $config, string $token): void
    {
        $legacy = $config['fileManager']['tokenPreferences'] ?? null;
        if (!is_array($legacy)) {
            return;
        }

        self::updateCodexPreferences(static function (array $preferences) use ($legacy): array {
            foreach ($legacy as $key => $entry) {
                if (!is_string($key) || !preg_match('/^[a-f0-9]{64}$/', $key)) {
                    continue;
                }
                $stored = is_array($entry['codex'] ?? null) ? $entry['codex'] : [];
                if (!isset($preferences[$key]) && $stored !== []) {
                    $preferences[$key] = [
                        'model' => is_string($stored['model'] ?? null) ? $stored['model'] : null,
                        'reasoningEffort' => is_string($stored['reasoningEffort'] ?? null)
                            ? $stored['reasoningEffort']
                            : null,
                    ];
                }
            }
            return $preferences;
        }, static fn() => securityPolicy::requireAdmin($token));

        self::update(static function (array $current): array {
            unset($current['fileManager']['tokenPreferences']);
            return $current;
        }, static fn() => securityPolicy::requireAdmin($token));
    }
}
