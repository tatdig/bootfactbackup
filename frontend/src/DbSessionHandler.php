<?php

declare(strict_types=1);

namespace Vmbackup;

/**
 * PHP sessions stored in MariaDB.
 *
 * Sessions live in the database rather than on disk so that restarting php-fpm
 * does not sign everybody out, and so an administrator can revoke a single
 * user's sessions with one statement (`UserStore::destroySessions`).
 *
 * `validateId` is implemented deliberately: without it PHP accepts a
 * client-supplied session id that was never issued, which is how session
 * fixation works.
 */
final class DbSessionHandler implements \SessionHandlerInterface, \SessionUpdateTimestampHandlerInterface
{
    /** The signed-in account, written with the session's row (see bindUser). */
    private ?int $userId = null;

    /** @var array<string, true> ids this request read from a row that existed */
    private array $known = [];

    public function __construct(private Database $database)
    {
    }

    public function open(string $path, string $name): bool
    {
        return true;
    }

    public function close(): bool
    {
        return true;
    }

    public function read(string $id): string|false
    {
        try {
            $statement = $this->database->pdo()->prepare(
                'SELECT data FROM sessions WHERE id = ? LIMIT 1'
            );
            $statement->execute([$id]);
            $data = $statement->fetchColumn();
            if (is_string($data)) {
                $this->known[$id] = true;
            }

            return is_string($data) ? $data : '';
        } catch (\Throwable $error) {
            error_log('vmbackup-web: session read failed: ' . $error->getMessage());

            // Returning false tells PHP the session could not be read. Failing
            // closed here means a database outage logs people out rather than
            // silently handing them an empty, still-valid session.
            return false;
        }
    }

    /**
     * A session read from its row is only ever updated: if the row is gone by
     * now - revoked, or signed out everywhere after a password change, while
     * this request ran - it stays gone. Only an id PHP has just issued (use_strict_mode
     * refuses one nobody issued) is inserted.
     */
    public function write(string $id, string $data): bool
    {
        try {
            $now = gmdate('Y-m-d H:i:s');
            if (isset($this->known[$id])) {
                $this->database->pdo()->prepare(
                    'UPDATE sessions
                        SET user_id = COALESCE(?, user_id), data = ?, last_seen_utc = ?, ip = ?, user_agent = ?
                      WHERE id = ?'
                )->execute([$this->userId, $data, $now, self::clientIp(), self::userAgent(), $id]);

                return true;
            }
            $statement = $this->database->pdo()->prepare(
                'INSERT INTO sessions (id, user_id, data, created_utc, last_seen_utc, ip, user_agent)
                 VALUES (?, ?, ?, ?, ?, ?, ?)
                 ON DUPLICATE KEY UPDATE
                     user_id = COALESCE(VALUES(user_id), user_id),
                     data = VALUES(data),
                     last_seen_utc = VALUES(last_seen_utc),
                     ip = VALUES(ip),
                     user_agent = VALUES(user_agent)'
            );
            $statement->execute([
                $id,
                $this->userId,
                $data,
                $now,
                $now,
                self::clientIp(),
                self::userAgent(),
            ]);

            return true;
        } catch (\Throwable $error) {
            error_log('vmbackup-web: session write failed: ' . $error->getMessage());

            return false;
        }
    }

    public function destroy(string $id): bool
    {
        try {
            $statement = $this->database->pdo()->prepare('DELETE FROM sessions WHERE id = ?');
            $statement->execute([$id]);
            unset($this->known[$id]);

            return true;
        } catch (\Throwable $error) {
            error_log('vmbackup-web: session destroy failed: ' . $error->getMessage());

            return false;
        }
    }

    public function gc(int $max_lifetime): int|false
    {
        try {
            $cutoff = gmdate('Y-m-d H:i:s', time() - max(1, $max_lifetime));
            $statement = $this->database->pdo()->prepare(
                'DELETE FROM sessions WHERE last_seen_utc < ?'
            );
            $statement->execute([$cutoff]);

            return $statement->rowCount();
        } catch (\Throwable $error) {
            error_log('vmbackup-web: session gc failed: ' . $error->getMessage());

            return false;
        }
    }

    /** Reject a session id that was never issued to anybody. */
    public function validateId(string $id): bool
    {
        try {
            $statement = $this->database->pdo()->prepare(
                'SELECT 1 FROM sessions WHERE id = ? LIMIT 1'
            );
            $statement->execute([$id]);

            return $statement->fetchColumn() !== false;
        } catch (\Throwable $error) {
            return false;
        }
    }

    public function updateTimestamp(string $id, string $data): bool
    {
        try {
            $statement = $this->database->pdo()->prepare(
                'UPDATE sessions SET last_seen_utc = ?, user_id = COALESCE(?, user_id) WHERE id = ?'
            );
            $statement->execute([gmdate('Y-m-d H:i:s'), $this->userId, $id]);

            return true;
        } catch (\Throwable $error) {
            return false;
        }
    }

    /**
     * Write the signed-in account with this request's session row.
     *
     * The row of a session id just issued (sign-in regenerates it) does not
     * exist until PHP writes the session at the end of the request, so an
     * UPDATE alone binds nothing; until 2026-11-12 every session was left with
     * user_id NULL and "revoke this user's sessions" signed nobody out. Set on
     * every signed-in request (Auth::check), so a session made before the fix
     * is bound on its next click.
     */
    public function bindUser(int $userId): void
    {
        $this->userId = $userId > 0 ? $userId : null;
    }

    /**
     * Associate the signed-in account with the current session.
     *
     * Denormalised on purpose: it is what makes "revoke this user's sessions"
     * and per-user session listings a single indexed statement rather than a
     * scan of every session blob.
     */
    public function attachUser(int $userId): void
    {
        $this->bindUser($userId);
        $id = session_id();
        if ($id === '') {
            return;
        }

        try {
            $statement = $this->database->pdo()->prepare(
                'UPDATE sessions SET user_id = ? WHERE id = ?'
            );
            $statement->execute([$userId, $id]);
        } catch (\Throwable $error) {
            error_log('vmbackup-web: could not bind the session to a user: ' . $error->getMessage());
        }
    }

    private static function clientIp(): ?string
    {
        $ip = $_SERVER['REMOTE_ADDR'] ?? null;

        return is_string($ip) && $ip !== '' ? substr($ip, 0, 45) : null;
    }

    private static function userAgent(): ?string
    {
        $agent = $_SERVER['HTTP_USER_AGENT'] ?? null;

        return is_string($agent) && $agent !== '' ? substr($agent, 0, 255) : null;
    }
}
