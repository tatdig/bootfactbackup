<?php

declare(strict_types=1);

namespace Vmbackup;

/**
 * Accounts, local and directory-backed.
 *
 * A local account carries its own bcrypt hash. An LDAP account has none: the
 * directory is the only authority for its credentials, and this class merely
 * records that the account exists so that the audit log has a stable
 * `user_id`, an administrator has somewhere to deactivate it, and a role can be
 * pinned locally when the directory's group mapping is not what is wanted.
 */
final class UserStore
{
    public const ROLES = ['admin', 'operator', 'viewer'];
    public const SOURCES = ['local', 'ldap'];

    private const COLUMNS = 'id, username, auth_source, password_hash, role, '
        . 'role_source, display_name, email, is_active, created_utc, '
        . 'updated_utc, last_login_utc';

    public function __construct(private Database $database)
    {
    }

    public static function isRole(string $role): bool
    {
        return in_array($role, self::ROLES, true);
    }

    public function findByUsername(string $username): ?array
    {
        return $this->fetchOne(
            'SELECT ' . self::COLUMNS . ' FROM users WHERE username = ? LIMIT 1',
            [trim($username)]
        );
    }

    public function findById(int $id): ?array
    {
        return $this->fetchOne(
            'SELECT ' . self::COLUMNS . ' FROM users WHERE id = ? LIMIT 1',
            [$id]
        );
    }

    /** @return array<int, array<string, mixed>> */
    public function all(): array
    {
        $statement = $this->database->pdo()->query(
            'SELECT ' . self::COLUMNS . ' FROM users ORDER BY username'
        );

        return $statement === false ? [] : $statement->fetchAll();
    }

    public function createLocal(
        string $username,
        string $passwordHash,
        string $role,
        ?string $displayName = null,
        ?string $email = null
    ): int {
        $username = trim($username);
        if (!self::isRole($role)) {
            throw new \InvalidArgumentException('Unknown role: ' . $role);
        }

        $now = self::now();
        $pdo = $this->database->pdo();
        $statement = $pdo->prepare(
            'INSERT INTO users
                (username, auth_source, password_hash, role, role_source,
                 display_name, email, is_active, created_utc, updated_utc)
             VALUES (?, "local", ?, ?, "local", ?, ?, 1, ?, ?)'
        );
        $statement->execute([
            $username,
            $passwordHash,
            $role,
            self::nullIfEmpty($displayName),
            self::nullIfEmpty($email),
            $now,
            $now,
        ]);

        return (int) $pdo->lastInsertId();
    }

    /**
     * Create or refresh the row backing a directory account.
     *
     * A role an administrator pinned locally (`role_source = 'local'`) and a
     * deliberate deactivation are both preserved: the directory must not be able
     * to silently re-promote someone an administrator has demoted.
     *
     * A local account of the same name is never the directory's: null, and the
     * sign-in is refused. users.username compares without case or accents, so
     * a directory account "Admin" would otherwise sign in as the local break-
     * glass "admin", with its role, on the directory's password.
     *
     * @param array<int, string> $groups
     * @return array<string, mixed>|null the resulting row; null when the name is a local account's
     */
    public function provisionLdap(
        string $username,
        string $role,
        string $roleSource,
        ?string $displayName = null,
        ?string $email = null
    ): ?array {
        $username = trim($username);
        if (!self::isRole($role)) {
            $role = 'viewer';
        }

        $existing = $this->findByUsername($username);
        if ($existing !== null && ($existing['auth_source'] ?? '') !== 'ldap') {
            return null;
        }
        $now = self::now();
        $pdo = $this->database->pdo();

        if ($existing === null) {
            $statement = $pdo->prepare(
                'INSERT INTO users
                    (username, auth_source, password_hash, role, role_source,
                     display_name, email, is_active, created_utc, updated_utc, last_login_utc)
                 VALUES (?, "ldap", NULL, ?, ?, ?, ?, 1, ?, ?, ?)'
            );
            $statement->execute([
                $username,
                $role,
                $roleSource,
                self::nullIfEmpty($displayName),
                self::nullIfEmpty($email),
                $now,
                $now,
                $now,
            ]);

            return $this->findByUsername($username) ?? [];
        }

        // A locally pinned role wins over whatever the directory says.
        $effectiveRole = $existing['role_source'] === 'local' ? $existing['role'] : $role;
        $effectiveSource = $existing['role_source'] === 'local' ? 'local' : $roleSource;

        $statement = $pdo->prepare(
            'UPDATE users
                SET role = ?, role_source = ?,
                    display_name = COALESCE(?, display_name),
                    email = COALESCE(?, email),
                    last_login_utc = ?, updated_utc = ?
              WHERE id = ?'
        );
        $statement->execute([
            $effectiveRole,
            $effectiveSource,
            self::nullIfEmpty($displayName),
            self::nullIfEmpty($email),
            $now,
            $now,
            (int) $existing['id'],
        ]);

        return $this->findById((int) $existing['id']) ?? [];
    }

    public function recordLogin(int $userId): void
    {
        $now = self::now();
        $statement = $this->database->pdo()->prepare(
            'UPDATE users SET last_login_utc = ?, updated_utc = ? WHERE id = ?'
        );
        $statement->execute([$now, $now, $userId]);
    }

    /** Pin a role locally so directory group changes cannot override it. */
    public function setRole(int $userId, string $role): void
    {
        if (!self::isRole($role)) {
            throw new \InvalidArgumentException('Unknown role: ' . $role);
        }

        $statement = $this->database->pdo()->prepare(
            'UPDATE users SET role = ?, role_source = "local", updated_utc = ? WHERE id = ?'
        );
        $statement->execute([$role, self::now(), $userId]);
    }

    public function setActive(int $userId, bool $active): void
    {
        $statement = $this->database->pdo()->prepare(
            'UPDATE users SET is_active = ?, updated_utc = ? WHERE id = ?'
        );
        $statement->execute([$active ? 1 : 0, self::now(), $userId]);
    }

    public function setPassword(int $userId, string $passwordHash): void
    {
        $statement = $this->database->pdo()->prepare(
            'UPDATE users SET password_hash = ?, updated_utc = ? WHERE id = ?'
        );
        $statement->execute([$passwordHash, self::now(), $userId]);
    }

    /**
     * A directory account made local, signing in with its password hash and keeping
     * its role (create-admin.php --reset-password, the way back in).
     */
    public function setLocal(int $userId): void
    {
        $statement = $this->database->pdo()->prepare(
            'UPDATE users SET auth_source = "local", role_source = "local", updated_utc = ? WHERE id = ?'
        );
        $statement->execute([self::now(), $userId]);
    }

    /** An IANA zone name PHP knows, e.g. "America/New_York" or "UTC". */
    public static function isTimezone(string $zone): bool
    {
        return $zone !== '' && in_array($zone, \DateTimeZone::listIdentifiers(), true);
    }

    /**
     * The zone this person reads times in, or null when none is set yet.
     *
     * Kept out of COLUMNS on purpose and read on its own: a database not yet
     * given the column (setup-database.sh applies it) must not break sign-in,
     * so a failure here means "not set" and pages fall back to UTC.
     */
    public function timezoneFor(int $userId): ?string
    {
        try {
            $statement = $this->database->pdo()->prepare('SELECT timezone FROM users WHERE id = ? LIMIT 1');
            $statement->execute([$userId]);
            $zone = $statement->fetchColumn();
        } catch (\Throwable $error) {
            return null;
        }

        return is_string($zone) && self::isTimezone($zone) ? $zone : null;
    }

    /** Store a display zone; throws on a name PHP does not know. */
    public function setTimezone(int $userId, string $zone): void
    {
        if (!self::isTimezone($zone)) {
            throw new \InvalidArgumentException('Unknown time zone: ' . $zone);
        }

        $statement = $this->database->pdo()->prepare(
            'UPDATE users SET timezone = ?, updated_utc = ? WHERE id = ?'
        );
        $statement->execute([$zone, self::now(), $userId]);
    }

    /** Force a user to sign in again everywhere. */
    public function destroySessions(int $userId): void
    {
        $statement = $this->database->pdo()->prepare('DELETE FROM sessions WHERE user_id = ?');
        $statement->execute([$userId]);
    }

    /** Sign a user out everywhere but the session $keepId (a password change keeps its own). */
    public function destroyOtherSessions(int $userId, string $keepId): void
    {
        $statement = $this->database->pdo()->prepare('DELETE FROM sessions WHERE user_id = ? AND id <> ?');
        $statement->execute([$userId, $keepId]);
    }

    public function count(): int
    {
        try {
            return (int) $this->database->pdo()->query('SELECT COUNT(*) FROM users')->fetchColumn();
        } catch (\Throwable $error) {
            return 0;
        }
    }

    /** @param array<int, mixed> $params */
    private function fetchOne(string $sql, array $params): ?array
    {
        $statement = $this->database->pdo()->prepare($sql);
        $statement->execute($params);
        $row = $statement->fetch();

        return is_array($row) ? $row : null;
    }

    private static function nullIfEmpty(?string $value): ?string
    {
        if ($value === null) {
            return null;
        }
        $trimmed = trim($value);

        return $trimmed === '' ? null : $trimmed;
    }

    /** All timestamps are UTC, stored as DATETIME, matching the backend. */
    private static function now(): string
    {
        return gmdate('Y-m-d H:i:s');
    }
}
