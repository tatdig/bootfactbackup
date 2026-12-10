<?php

declare(strict_types=1);

namespace Vmbackup;

/**
 * Session bootstrap and hardening.
 *
 * Every request funnels through Session::start(), which configures the cookie
 * flags (HttpOnly, SameSite=Lax, Secure on HTTPS) before the session exists.
 */
final class Session
{
    private const FLASH_KEY = '_flash';

    public static function start(Config $config, DbSessionHandler $handler): void
    {
        if (session_status() === PHP_SESSION_ACTIVE) {
            return;
        }

        // Defence in depth: set the ini flags too, in case the cookie params
        // are ignored by an unusual SAPI.
        @ini_set('session.use_strict_mode', '1');
        @ini_set('session.use_only_cookies', '1');
        @ini_set('session.cookie_httponly', '1');
        @ini_set('session.use_trans_sid', '0');

        // Sessions live in MariaDB, so garbage collection is a DELETE rather
        // than a directory scan. Keep rows comfortably longer than the idle
        // timeout so an expired-but-open session is still visible to an
        // administrator before it is reaped.
        @ini_set('session.gc_maxlifetime', (string) max(1440, $config->authIdleTimeout + 300));

        // Strict mode plus the handler's validateId() is what stops a
        // client-supplied session id that was never issued from being accepted.
        session_set_save_handler($handler, true);

        session_name($config->authSessionName);

        $path = $config->appBasePath === '' ? '/' : $config->appBasePath . '/';

        session_set_cookie_params([
            'lifetime' => 0,
            'path' => $path,
            'domain' => '',
            'secure' => self::isHttps(),
            'httponly' => true,
            'samesite' => 'Lax',
        ]);

        $started = @session_start();
        if ($started !== true) {
            throw new \RuntimeException('The PHP session could not be started.');
        }
    }

    public static function isHttps(): bool
    {
        $https = $_SERVER['HTTPS'] ?? null;
        if (is_string($https) && $https !== '' && strtolower($https) !== 'off') {
            return true;
        }
        $forwarded = $_SERVER['HTTP_X_FORWARDED_PROTO'] ?? null;
        if (is_string($forwarded) && strtolower(trim($forwarded)) === 'https') {
            return true;
        }
        $port = $_SERVER['SERVER_PORT'] ?? null;
        if (is_string($port) && $port === '443') {
            return true;
        }
        return false;
    }

    public static function get(string $key, mixed $default = null): mixed
    {
        if (!isset($_SESSION) || !is_array($_SESSION)) {
            return $default;
        }
        $value = $_SESSION[$key] ?? null;
        return $value === null ? $default : $value;
    }

    public static function has(string $key): bool
    {
        return isset($_SESSION) && is_array($_SESSION) && array_key_exists($key, $_SESSION);
    }

    public static function set(string $key, mixed $value): void
    {
        if (!isset($_SESSION) || !is_array($_SESSION)) {
            return;
        }
        $_SESSION[$key] = $value;
    }

    public static function remove(string $key): void
    {
        if (!isset($_SESSION) || !is_array($_SESSION)) {
            return;
        }
        unset($_SESSION[$key]);
    }

    public static function regenerate(): void
    {
        if (session_status() === PHP_SESSION_ACTIVE) {
            session_regenerate_id(true);
        }
    }

    public static function destroy(): void
    {
        $_SESSION = [];

        if (session_status() !== PHP_SESSION_ACTIVE) {
            return;
        }

        if (ini_get('session.use_cookies')) {
            $params = session_get_cookie_params();
            setcookie(session_name(), '', [
                'expires' => time() - 42000,
                'path' => is_string($params['path'] ?? null) ? $params['path'] : '/',
                'domain' => is_string($params['domain'] ?? null) ? $params['domain'] : '',
                'secure' => (bool) ($params['secure'] ?? false),
                'httponly' => true,
                'samesite' => 'Lax',
            ]);
        }

        @session_destroy();
    }

    /** Queue a one-shot message for the next rendered page. */
    public static function flash(string $type, string $message): void
    {
        if (!isset($_SESSION) || !is_array($_SESSION)) {
            return;
        }
        $existing = $_SESSION[self::FLASH_KEY] ?? null;
        if (!is_array($existing)) {
            $existing = [];
        }
        $existing[] = ['type' => $type, 'message' => $message];
        $_SESSION[self::FLASH_KEY] = $existing;
    }

    /** @return array<int, array{type: string, message: string}> */
    public static function takeFlashes(): array
    {
        if (!isset($_SESSION) || !is_array($_SESSION)) {
            return [];
        }
        $existing = $_SESSION[self::FLASH_KEY] ?? null;
        unset($_SESSION[self::FLASH_KEY]);
        if (!is_array($existing)) {
            return [];
        }
        $out = [];
        foreach ($existing as $item) {
            if (!is_array($item)) {
                continue;
            }
            $message = $item['message'] ?? null;
            if (!is_string($message) || $message === '') {
                continue;
            }
            $type = $item['type'] ?? 'info';
            $out[] = [
                'type' => self::normaliseFlashType(is_string($type) ? $type : 'info'),
                'message' => $message,
            ];
        }
        return $out;
    }

    private static function normaliseFlashType(string $type): string
    {
        $key = strtolower(trim($type));
        return in_array($key, ['success', 'error', 'warning', 'info'], true) ? $key : 'info';
    }
}
