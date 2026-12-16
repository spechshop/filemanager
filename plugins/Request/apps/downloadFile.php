<?php
namespace plugins\Request;

use Swoole\Http\Request;
use Swoole\Http\Response;

class downloadFile
{
    private const BLOCK_BYTES = 262144;

    public static function api(Request $request, Response $response)
    {
        if (!security::authorize($request, $response, __CLASS__)) return true;

        $method = $request->server['request_method'] ?? 'GET';
        if (!in_array($method, ['GET', 'HEAD'], true)) {
            $response->status(405);
            $response->header('Allow', 'GET, HEAD');
            return $response->end();
        }
        $owner = securityPolicy::requestToken($request);
        $filePath = securityPolicy::path($request->get['path'] ?? '', $owner);
        if (!is_file($filePath)) {
            $response->status(404);
            return $response->end();
        }

        $operation = safeFiles::download($filePath, $owner, (string) ($request->header['range'] ?? ''),
            (string) ($request->header['if-range'] ?? ''), $method === 'HEAD');
        $closed = false;
        $started = false;
        try {
            $plan = $operation['result'];
            $size = $operation['size'];
            $remaining = $plan['length'];
            $response->status($plan['status']);
            $response->header('Accept-Ranges', 'bytes');
            $response->header('ETag', $plan['etag']);
            $response->header('Last-Modified', gmdate('D, d M Y H:i:s', $plan['mtime']) . ' GMT');
            $response->header('Content-Type', 'application/octet-stream');
            $response->header('Content-Disposition', "attachment; filename*=UTF-8''" . rawurlencode(basename($filePath)));
            $response->header('Cache-Control', 'private, no-store');
            $response->header('Pragma', 'no-cache');
            if ($plan['status'] === 416) {
                $response->header('Content-Range', "bytes */$size");
            } elseif ($plan['status'] === 206) {
                $start = $plan['start'];
                $end = $start + $remaining - 1;
                $response->header('Content-Range', "bytes $start-$end/$size");
            }
            // Swoole uses HTTP/1.1 chunked encoding for write(), and ignores a
            // Content-Length in that mode. HTTP/2 and HEAD can carry the length.
            if ($method === 'HEAD' || $remaining === 0 || str_starts_with($request->server['server_protocol'] ?? '', 'HTTP/2')) {
                $response->header('Content-Length', (string) $remaining);
            }
            if ($method !== 'HEAD' && $plan['status'] !== 416) {
                while ($remaining > 0) {
                    if (!$response->isWritable()) throw new \RuntimeException('download disconnected');
                    $target = min(self::BLOCK_BYTES, $remaining);
                    $data = '';
                    // Pipe reads may return only a single small kernel buffer.
                    // Coalesce before validating/sending, with fixed memory.
                    while (strlen($data) < $target) {
                        $part = fread($operation['stream'], $target - strlen($data));
                        if ($part === false || $part === '') throw new \RuntimeException('download interrupted');
                        $data .= $part;
                    }
                    if (!securityPolicy::validToken($owner) || !$response->isWritable()) throw new \RuntimeException('download revoked or disconnected');
                    $started = true;
                    if (!$response->write($data)) throw new \RuntimeException('download send failed');
                    $remaining -= strlen($data);
                }
            }
            // Do not emit a clean end marker until the broker has verified
            // the descriptor, exact byte count and current authorization.
            $closed = true;
            safeFiles::close($operation);
            return $response->end();
        } catch (\Throwable $error) {
            // Never send JSON or a successful terminating chunk after bytes
            // were sent; a partial archive must be visible as a failed transfer.
            if ($started) {
                $response->close();
                return false;
            }
            if ($response->isWritable()) {
                $response->status(503);
                $response->header('Content-Length', '0');
                return $response->end();
            }
            return false;
        } finally {
            if (!$closed) safeFiles::close($operation, true);
        }
    }
}
