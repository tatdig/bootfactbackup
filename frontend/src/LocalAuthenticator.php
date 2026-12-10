<?php

declare(strict_types=1);

namespace Vmbackup;

/**
 * Credentials checked against the local `users` table.
 *
 * Always tried first, and the reason local accounts exist at all: if the
 * directory is unreachable, an administrator must still be able to sign in and
 * fix things.
 */
final class LocalAuthenticator implements AuthProvider
{
    /**
     * A valid bcrypt hash of a value nobody can supply, used to spend the same
     * CPU time when the username does not exist. Without it, a missing account
     * returns noticeably faster than a wrong password and the login form becomes
     * a username oracle.
     */
    private const DUMMY_HASH = '$2y$10$usesomesillystringfore7hnbRJHxXVLeakoG8K30oukPsA.ztMG';

    public function __construct(private UserStore $users)
    {
    }

    public function name(): string
    {
        return 'local';
    }

    public function authenticate(string $username, string $password): ?AuthResult
    {
        $username = trim($username);
        if ($username === '' || $password === '') {
            // Still spend the hashing time so an empty password is not a fast path.
            password_verify($password, self::DUMMY_HASH);

            return null;
        }

        $row = $this->users->findByUsername($username);
        if ($row === null || ($row['auth_source'] ?? '') !== 'local') {
            password_verify($password, self::DUMMY_HASH);

            return null;
        }

        $hash = $row['password_hash'] ?? null;
        if (!is_string($hash) || $hash === '' || !password_verify($password, $hash)) {
            return null;
        }

        // Re-hash transparently if the cost or algorithm has moved on.
        if (password_needs_rehash($hash, PASSWORD_BCRYPT)) {
            try {
                $this->users->setPassword((int) $row['id'], password_hash($password, PASSWORD_BCRYPT));
            } catch (\Throwable $error) {
                error_log('vmbackup-web: could not rehash a password: ' . $error->getMessage());
            }
        }

        return new AuthResult(
            (string) $row['username'],
            'local',
            is_string($row['role'] ?? null) ? $row['role'] : null,
            is_string($row['display_name'] ?? null) ? $row['display_name'] : null,
            is_string($row['email'] ?? null) ? $row['email'] : null
        );
    }
}
