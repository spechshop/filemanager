<?php

namespace plugins\Request;

final class fileManagerProcessName
{
    public static function valid(mixed $name): bool
    {
        return is_string($name) && ($name === '' || preg_match('~^[A-Za-z0-9][A-Za-z0-9._/+\-]{0,63}$~D', $name) === 1);
    }

    public static function configured(): string
    {
        $file = getenv('FILEMANAGER_CONFIG_FILE') ?: dirname(__DIR__, 2) . '/configInterface.json';
        $config = json_decode((string) @file_get_contents($file), true);
        $name = $config['fileManager']['processName'] ?? '';
        return self::valid($name) ? $name : '';
    }

    public static function applyPhp(string $script): void
    {
        static $entry = null;
        $name = self::configured();
        if ($name !== '') {
            // Swoole workers inherit this fd. An exec (including a terminal shell)
            // closes it, so a shared display name never implies shared ownership.
            $entry ??= fopen($script, 're');
            cli_set_process_title($name);
            file_put_contents('/proc/self/comm', basename($script));
        } elseif (is_resource($entry)) {
            cli_set_process_title(PHP_BINARY . ' ' . $script);
            fclose($entry);
            $entry = null;
        }
    }

    /** Rewrite a child shell's argv in place so ps shows only the configured label. */
    public static function title(int $pid, string $name): bool
    {
        if ($pid <= 0 || $name === '' || !self::valid($name)) return false;
        $stat = @file_get_contents("/proc/$pid/stat");
        if (!is_string($stat)) return false;
        $end = strrpos($stat, ')');
        if ($end === false) return false;
        $fields = preg_split('/\s+/', trim(substr($stat, $end + 1)));
        $start = (int) ($fields[45] ?? 0);
        $limit = (int) ($fields[46] ?? 0);
        if ($start <= 0 || $limit <= $start) return false;
        $length = $limit - $start;
        $memory = @fopen("/proc/$pid/mem", 'r+b');
        if (!is_resource($memory)) return false;
        try {
            if (@fseek($memory, $start) !== 0) return false;
            $title = substr($name, 0, $length);
            return @fwrite($memory, str_pad($title, $length, "\0")) === $length;
        } finally {
            fclose($memory);
        }
    }

    public static function serviceCommand(array $command): array
    {
        $name = self::configured();
        if ($name !== '' && str_ends_with($command[1], '.js')) {
            array_splice($command, 1, 0, ['--title=' . $name, '--require', dirname(__DIR__, 3) . '/scripts/process-entry.cjs']);
        }
        return $command;
    }

    /** Resolve a named process by role and installation, independently of its configured label. */
    public static function arguments(string $cmdline, int $pid): array
    {
        $args = explode("\0", rtrim($cmdline, "\0"));
        if (count($args) === 1) {
            $role = rtrim((string) @file_get_contents("/proc/$pid/comm"), "\n");
            if (in_array($role, ['server.php', 'middleware.php', 'pty.php', 'pty.js', 'lsp.js', 'gpt.js', 'codex-agent.js'], true)) {
                $script = dirname(__DIR__, 3) . '/' . $role;
                foreach (glob("/proc/$pid/fd/*") ?: [] as $fd) {
                    $target = @readlink($fd);
                    if ($target === $script || $target === $script . ' (deleted)') {
                        return [$args[0], $script];
                    }
                }
            }
            // Processes started before the exact-title update.
            $title = explode(' ', $args[0], 2);
            if (isset($title[1]) && str_starts_with($title[1], '/')) {
                return $title;
            }
        }
        return $args;
    }
}
