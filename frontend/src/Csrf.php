<?php

declare(strict_types=1);

namespace Vmbackup;

/**
 * Per-session CSRF token.
 *
 * The token lives in the session only. Views embed it in every POST form as a
 * hidden input named "_csrf"; controllers call Csrf::verify() on every POST.
 */
final class Csrf
{
    public const FIELD = '_csrf';

    private const SESSION_KEY = '_csrf_token';
    private const TOKEN_BYTES = 32;

    public static function token(): string
    {
        $token = Session::get(self::SESSION_KEY);
        if (!is_string($token) || strlen($token) < 32) {
            $token = self::fresh();
            Session::set(self::SESSION_KEY, $token);
        }
        return $token;
    }

    /** Replace the token; called after a successful sign-in. */
    public static function rotate(): void
    {
        Session::set(self::SESSION_KEY, self::fresh());
    }

    public static function verify(mixed $candidate): bool
    {
        $expected = Session::get(self::SESSION_KEY);
        if (!is_string($expected) || $expected === '') {
            return false;
        }
        if (!is_string($candidate) || $candidate === '') {
            return false;
        }
        return hash_equals($expected, $candidate);
    }

    /** The submitted token from the current POST body, if it is a string. */
    public static function fromRequest(): ?string
    {
        $value = $_POST[self::FIELD] ?? null;
        return is_string($value) ? $value : null;
    }

    /**
     * HTML for the hidden input. The token is hex so it needs no escaping, but
     * it is escaped anyway to keep the rule "escape everything" unconditional.
     */
    public static function field(): string
    {
        return '<input type="hidden" name="' . self::FIELD . '" value="'
            . htmlspecialchars(self::token(), ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8') . '">';
    }

    private static function fresh(): string
    {
        return bin2hex(random_bytes(self::TOKEN_BYTES));
    }
}
