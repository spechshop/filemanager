<?php

namespace plugins\Request;

use Swoole\Http\Request;
use Swoole\Http\Response;

class fileManagerSettings
{
    public static function api(Request $request, Response $response): bool
    {
        if (!security::authorize($request, $response, __CLASS__)) return true;
        if (!security::verifyToken($request)) {
            return (bool) security::invalidToken($response);
        }

        $response->header('Content-Type', 'application/json; charset=utf-8');
        $method = strtoupper($request->server['request_method'] ?? 'GET');
        $token = securityPolicy::requestToken($request);

        $response->header('Cache-Control', 'no-store');
        if (($request->get['settingGroup'] ?? $request->post['settingGroup'] ?? '') === 'tunnels') {
            try {
                if ($method === 'GET') return self::respond($response, 200, tunnelManager::listing($token));
                if ($method !== 'POST') return self::respond($response, 405, ['success' => false, 'message' => 'Método não permitido.']);
                $origin = getenv('FILEMANAGER_ORIGIN') ?: ($request->post['panelUrl'] ?? '');
                $host = $request->header['host'] ?? '';
                if (!getenv('FILEMANAGER_ORIGIN') && !in_array($origin, ['https://' . $host, 'http://' . $host], true)) {
                    throw new \InvalidArgumentException('Endereço do painel inválido.');
                }
                return self::respond($response, 200, tunnelManager::mutate($token, $request->post ?? [], $origin));
            } catch (\InvalidArgumentException $error) {
                return self::respond($response, 422, ['success' => false, 'message' => $error->getMessage()]);
            } catch (\UnexpectedValueException $error) {
                return self::respond($response, 409, ['success' => false, 'message' => $error->getMessage()]);
            } catch (\DomainException $error) {
                return self::respond($response, 403, ['success' => false, 'message' => 'Permissão administrativa removida.']);
            } catch (\Throwable $error) {
                return self::respond($response, 500, ['success' => false, 'message' => 'Não foi possível gerenciar os túneis.']);
            }
        }
        if (($request->get['settingGroup'] ?? $request->post['settingGroup'] ?? '') === 'tokens') {
            try {
                if ($method === 'GET') return self::respond($response, 200, tokenManager::listing($token));
                if ($method !== 'POST') return self::respond($response, 405, ['success' => false, 'message' => 'Método não permitido.']);
                return self::respond($response, 200, tokenManager::mutate($token, $request->post ?? []));
            } catch (\InvalidArgumentException $error) {
                return self::respond($response, 422, ['success' => false, 'message' => $error->getMessage()]);
            } catch (\UnexpectedValueException $error) {
                return self::respond($response, 409, ['success' => false, 'message' => $error->getMessage()]);
            } catch (\DomainException $error) {
                return self::respond($response, 403, ['success' => false, 'message' => 'Permissão administrativa removida.']);
            } catch (\Throwable $error) {
                return self::respond($response, 500, ['success' => false, 'message' => 'Não foi possível acessar o cadastro de tokens.']);
            }
        }

        if ($method === 'GET') {
            try {
                return self::respond($response, 200, [
                    'success' => true,
                    'settings' => self::publicSettings(fileManagerConfig::read(), $token),
                ]);
            } catch (\DomainException $exception) {
                return self::respond($response, securityPolicy::validToken($token) ? 403 : 401, [
                    'success' => false,
                    'message' => 'Autorização alterada durante a operação.',
                ]);
            } catch (\Throwable $exception) {
                return self::respond($response, 500, [
                    'success' => false,
                    'message' => $exception->getMessage(),
                ]);
            }
        }

        if ($method !== 'POST') {
            return self::respond($response, 405, [
                'success' => false,
                'message' => 'Método não permitido.',
            ]);
        }

        $group = strtolower(trim((string) ($request->post['settingGroup'] ?? 'system')));
        if ($group === 'codex') {
            return self::saveCodexSettings($request, $response, $token);
        }
        if ($group !== 'system') {
            return self::respond($response, 422, [
                'success' => false,
                'message' => 'Grupo de configurações inválido.',
            ]);
        }

        $autoRestart = self::parseBoolean($request->post['autoRestart'] ?? null);
        if ($autoRestart === null) {
            return self::respond($response, 422, [
                'success' => false,
                'message' => 'O valor de autoRestart deve ser verdadeiro ou falso.',
            ]);
        }

        $processName = $request->post['processName'] ?? null;
        if ($processName !== null && !fileManagerProcessName::valid($processName)) {
            return self::respond($response, 422, [
                'success' => false,
                'message' => 'Use até 64 caracteres. Comece com uma letra ou número e use apenas letras, números, ponto, hífen, sublinhado, barra ou +.',
            ]);
        }

        $ptyBackend = strtolower(trim((string) ($request->post['ptyBackend'] ?? 'auto')));
        if (!in_array($ptyBackend, ['auto', 'node', 'php'], true)) {
            return self::respond($response, 422, [
                'success' => false,
                'message' => 'O backend PTY deve ser automático, Node.js ou PHP.',
            ]);
        }

        $rawPtyPort = $request->post['ptyPort'] ?? null;
        $ptyPort = null;
        if ($rawPtyPort !== null) {
            $text = is_int($rawPtyPort)
                ? (string) $rawPtyPort
                : (is_string($rawPtyPort) ? trim($rawPtyPort) : 'invalid');
            if ($text === '') {
                $ptyPort = 0;
            } elseif (preg_match('/^\d{1,5}$/', $text) === 1 && (int) $text >= 1 && (int) $text <= 65535) {
                $ptyPort = (int) $text;
            } else {
                return self::respond($response, 422, [
                    'success' => false,
                    'message' => 'A porta do terminal PTY deve ser um número entre 1 e 65535 (ou vazio para usar 6060).',
                ]);
            }
        }

        try {
            $config = fileManagerConfig::update(static function (array $config) use ($autoRestart, $ptyBackend, $processName, $ptyPort): array {
                $config['fileManager'] = is_array($config['fileManager'] ?? null)
                    ? $config['fileManager']
                    : [];
                $config['fileManager']['autoRestart'] = $autoRestart;
                $config['fileManager']['ptyBackend'] = $ptyBackend;
                if ($processName !== null) $config['fileManager']['processName'] = $processName;
                if ($ptyPort !== null) {
                    if ($ptyPort === 0) {
                        unset($config['fileManager']['ptyPort']);
                    } else {
                        $config['fileManager']['ptyPort'] = $ptyPort;
                    }
                }
                return $config;
            }, static fn() => securityPolicy::requireAdmin($token));

            return self::respond($response, 200, [
                'success' => true,
                'message' => 'Configurações salvas com sucesso.',
                'settings' => self::publicSettings($config, $token),
            ]);
        } catch (\DomainException $exception) {
            return self::respond($response, securityPolicy::validToken($token) ? 403 : 401, [
                'success' => false,
                'message' => 'Autorização alterada durante a operação.',
            ]);
        } catch (\Throwable $exception) {
            return self::respond($response, 500, [
                'success' => false,
                'message' => $exception->getMessage(),
            ]);
        }
    }

    private static function saveCodexSettings(Request $request, Response $response, string $token): bool
    {
        $model = trim((string) ($request->post['codexModel'] ?? ''));
        $reasoningEffort = strtolower(trim((string) ($request->post['codexReasoningEffort'] ?? '')));
        if ($model !== '' && !preg_match('/^[a-z0-9][a-z0-9._:+-]{0,127}$/i', $model)) {
            return self::respond($response, 422, [
                'success' => false,
                'message' => 'O modelo selecionado é inválido.',
            ]);
        }
        if ($reasoningEffort !== '' && !preg_match('/^[a-z][a-z0-9_-]{0,31}$/i', $reasoningEffort)) {
            return self::respond($response, 422, [
                'success' => false,
                'message' => 'O nível de raciocínio selecionado é inválido.',
            ]);
        }
        if ($reasoningEffort !== '' && $model === '') {
            return self::respond($response, 422, [
                'success' => false,
                'message' => 'Selecione um modelo antes de definir o raciocínio.',
            ]);
        }

        try {
            $config = fileManagerConfig::setCodexPreferences(
                $token,
                $model !== '' ? $model : null,
                $reasoningEffort !== '' ? $reasoningEffort : null
            );
            return self::respond($response, 200, [
                'success' => true,
                'message' => 'Preferências do Codex salvas somente para o seu token.',
                'settings' => self::publicSettings($config, $token),
            ]);
        } catch (\DomainException $exception) {
            return self::respond($response, securityPolicy::validToken($token) ? 403 : 401, [
                'success' => false,
                'message' => 'Autorização alterada durante a operação.',
            ]);
        } catch (\Throwable $exception) {
            return self::respond($response, 500, [
                'success' => false,
                'message' => $exception->getMessage(),
            ]);
        }
    }

    private static function publicSettings(array $config, string $token): array
    {
        return [
            'autoRestart' => ($config['fileManager']['autoRestart'] ?? true) !== false,
            'processName' => $config['fileManager']['processName'] ?? '',
            'ptyBackend' => fileManagerConfig::ptyBackend($config),
            'ptyPort' => fileManagerConfig::ptyPort($config),
            'codex' => fileManagerConfig::codexPreferences($config, $token),
        ];
    }

    private static function parseBoolean(mixed $value): ?bool
    {
        if (is_bool($value)) {
            return $value;
        }

        if (is_int($value) && ($value === 0 || $value === 1)) {
            return $value === 1;
        }

        if (is_string($value)) {
            $normalized = strtolower(trim($value));
            if (in_array($normalized, ['1', 'true', 'on', 'yes'], true)) {
                return true;
            }
            if (in_array($normalized, ['0', 'false', 'off', 'no'], true)) {
                return false;
            }
        }

        return null;
    }

    private static function respond(Response $response, int $status, array $payload): bool
    {
        $response->status($status);
        return $response->end(json_encode($payload, JSON_UNESCAPED_UNICODE));
    }
}
