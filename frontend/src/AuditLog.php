<?php

declare(strict_types=1);

namespace Vmbackup;

/**
 * Append-only audit trail.
 *
 * Two rules shape this class:
 *
 * 1. **Writing must never break the action being audited.** A failure to record
 *    is logged and swallowed. Losing an audit row is bad; refusing a backup
 *    because of it is worse.
 * 2. **The trail must outlive the account.** `username` is stored alongside
 *    `user_id`, so deleting or renaming an account cannot rewrite history.
 *
 * There is deliberately no update or delete method.
 */
final class AuditLog
{
    public const ACTION_LOGIN = 'auth.login';
    public const ACTION_LOGOUT = 'auth.logout';
    public const ACTION_LOCKED = 'auth.locked';
    public const ACTION_BACKUP_START = 'backup.start';
    public const ACTION_BACKUP_CANCEL = 'backup.cancel';
    //: A person's own display time zone (Profile page, or detected from the
    //: browser at their first sign-in). Display only; no stored time changes.
    public const ACTION_USER_TIMEZONE = 'user.timezone';
    //: A local password set: reset by an administrator (Users page), or
    //: changed by the account itself with its current password (Profile page).
    public const ACTION_USER_PASSWORD = 'user.password';
    //: Starting a boot verification. Recorded separately from a restore
    //: because it writes to a scratch datastore and is thrown away afterwards,
    //: which is a materially different act from restoring over a machine.
    public const ACTION_BOOTCHECK_START = 'bootcheck.start';
    public const ACTION_SETTINGS_VIEW = 'settings.view';
    //: A per-VM retention policy was changed. Audited because retention deletes
    //: backups: shortening it destroys history, so who did it has to be recorded.
    public const ACTION_RETENTION_SET = 'retention.set';
    //: Where backups are stored was changed, or the appliance mounted it again.
    //: Audited because it redirects every later backup, and because mounting is a
    //: root operation on the host.
    public const ACTION_STORAGE_SET = 'storage.set';
    //: A remote site was told where its own repository should live. Audited
    //: because the declaration redirects every later backup that site takes, and
    //: because it outlives the job that carries it: a move that failed still has
    //: to be attributable to whoever asked for it.
    public const ACTION_SITE_STORAGE_SET = 'site.storage.set';
    public const ACTION_STORAGE_CLEAR = 'storage.clear';
    //: A datastore folder suspected of being an orphaned VM was moved into
    //: quarantine. Audited because it moves data the appliance did not put
    //: there, even though the move is reversible.
    public const ACTION_ORPHAN_QUARANTINE = 'orphan.quarantine';
    //: A quarantined folder was deleted for good. Irreversible, so who asked for
    //: it has to outlive the folder.
    public const ACTION_ORPHAN_PURGE = 'orphan.purge';
    //: The appliance's own backup settings were changed, or the page's choices
    //: were forgotten in favour of config.yaml. Audited because this is what
    //: decides whether the appliance can rebuild itself after it is lost.
    public const ACTION_APPLIANCE_SETTINGS = 'appliance.settings';
    //: An appliance backup was run by hand. Audited because the bundle contains
    //: the appliance's own database, configuration and secrets: writing it to the
    //: repository is a deliberate act, and a refusal to write it matters just as
    //: much as a success.
    public const ACTION_APPLIANCE_BACKUP = 'appliance.backup';
    //: The agents' log forwarding was changed, or the page's choices were
    //: forgotten in favour of config.yaml. Audited because it decides whether an
    //: agent's record of its root commands leaves the machine, and
    //: turning it off is exactly what someone covering their tracks would do.
    public const ACTION_LOG_FORWARDING = 'logging.settings';
    //: The alert e-mail addresses, or whether each is private (full details) or
    //: public (a short message), were changed, or the page's list was forgotten.
    //: Audited because making an address private hands it machine names and
    //: errors.
    public const ACTION_ALERT_RECIPIENTS = 'notify.recipients';
    //: A request was recorded in, or removed from, the erasure register (TODO 4b).
    //: Audited because the register is what a data-protection audit asks for.
    public const ACTION_ERASURE = 'erasure.register';
    //: A support bundle was prepared, reviewed, packaged, downloaded or deleted
    //: (the Support page). Audited because it carries the configuration and
    //: every site's logs, redacted, out of the manager.
    public const ACTION_SUPPORT_BUNDLE = 'support.bundle';

    // The job channel: work sent to a remote agent. Recorded here rather than
    // only in the dispatch table because the audit log answers "who asked for
    // this", and a job that left this machine is exactly the kind of act that
    // needs a name attached to it.
    public const ACTION_DISPATCH_SEND = 'dispatch.send';
    public const ACTION_DISPATCH_COLLECT = 'dispatch.collect';
    public const ACTION_DISPATCH_RETRY = 'dispatch.retry';
    //: A restore sent to an agent from the restore page: a plan check or a
    //: restore into a new VM (Controllers\AgentRestoreController).
    public const ACTION_AGENT_RESTORE = 'restore.agent';
    //: A file an operator desktop's scan flagged was allowed, or an allowance taken back.
    //: Audited because it stops the scan from flagging that file anywhere.
    public const ACTION_SCAN_ALLOW = 'scan.allow';
    public const ACTION_SCAN_UNALLOW = 'scan.unallow';
    //: A site's time zone and production hours were set or cleared. Audited because
    //: they decide when that site's scheduled backups may start.
    public const ACTION_SITE_WINDOW = 'site.window.set';
    //: An operator's tunnel key for a restore desk was issued, rotated or revoked.
    //: Audited because it decides who can reach that desk's desktop.
    public const ACTION_DESK_KEY_CREATE = 'desk.key.create';
    public const ACTION_DESK_KEY_ROTATE = 'desk.key.rotate';
    public const ACTION_DESK_KEY_REVOKE = 'desk.key.revoke';
    //: A site was frozen (setup kept; checks, schedules and alarms stopped) or
    //: unfrozen. Audited because it silences everything the manager says about it.
    public const ACTION_SITE_FREEZE = 'site.freeze';
    public const ACTION_SITE_UNFREEZE = 'site.unfreeze';
    //: A frozen site's setup was deleted (its history and its backups stay).
    public const ACTION_SITE_DELETE = 'site.delete';
    //: A VM renamed on a site's hypervisor was followed (TODO P28): its backups,
    //: schedule and retention move to the new name. Audited because it moves them.
    public const ACTION_SITE_RENAME = 'site.rename.follow';

    public function __construct(private Database $database)
    {
    }

    /**
     * Record an event.
     *
     * @param array<string, mixed>|null $user row from UserStore, or null when
     *                                       nobody is signed in (e.g. a failed
     *                                       login)
     */
    public function record(
        ?array $user,
        string $action,
        ?string $target = null,
        ?string $detail = null,
        string $outcome = 'success',
        ?string $authSource = null
    ): void {
        try {
            $userId = isset($user['id']) ? (int) $user['id'] : null;
            $username = isset($user['username']) && is_string($user['username'])
                ? $user['username']
                : null;

            if ($authSource === null) {
                $authSource = isset($user['auth_source']) && is_string($user['auth_source'])
                    ? $user['auth_source']
                    : 'system';
            }
            if (!in_array($authSource, ['local', 'ldap', 'system'], true)) {
                $authSource = 'system';
            }

            $outcome = $outcome === 'failure' ? 'failure' : 'success';

            $statement = $this->database->pdo()->prepare(
                'INSERT INTO audit_log
                    (ts_utc, user_id, username, auth_source, action, target, detail, ip, outcome)
                 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)'
            );
            $statement->execute([
                self::nowMillis(),
                $userId,
                $username,
                $authSource,
                self::fit($action, 64),
                self::fit($target, 255),
                self::fit($detail, 16000),   // TEXT holds 65,535 bytes: 4 each at most
                self::clientIp(),
                $outcome,
            ]);
        } catch (\Throwable $error) {
            error_log('vmbackup-web: could not write audit record (' . $action . '): ' . $error->getMessage());
        }
    }

    /**
     * Newest first.
     *
     * @return array<int, array<string, mixed>>
     */
    public function recent(
        int $limit = 100,
        ?string $action = null,
        ?string $username = null,
        ?string $outcome = null
    ): array {
        if ($limit < 1) {
            $limit = 1;
        }
        if ($limit > 500) {
            $limit = 500;
        }

        $clauses = [];
        $params = [];

        if ($action !== null && trim($action) !== '') {
            $clauses[] = 'action = ?';
            $params[] = trim($action);
        }
        if ($username !== null && trim($username) !== '') {
            $clauses[] = 'username = ?';
            $params[] = trim($username);
        }
        if ($outcome !== null && in_array($outcome, ['success', 'failure'], true)) {
            $clauses[] = 'outcome = ?';
            $params[] = $outcome;
        }

        $where = $clauses === [] ? '' : ' WHERE ' . implode(' AND ', $clauses);
        $params[] = $limit;

        try {
            $statement = $this->database->pdo()->prepare(
                'SELECT id, ts_utc, user_id, username, auth_source, action, target, detail, ip, outcome'
                . ' FROM audit_log' . $where . ' ORDER BY id DESC LIMIT ?'
            );
            // LIMIT is bound as a string by PDO; the driver needs an integer.
            foreach ($params as $index => $value) {
                $type = is_int($value) ? \PDO::PARAM_INT : \PDO::PARAM_STR;
                $statement->bindValue($index + 1, $value, $type);
            }
            $statement->execute();

            return $statement->fetchAll();
        } catch (\Throwable $error) {
            error_log('vmbackup-web: could not read the audit log: ' . $error->getMessage());

            return [];
        }
    }

    public function count(): int
    {
        try {
            return (int) $this->database->pdo()->query('SELECT COUNT(*) FROM audit_log')->fetchColumn();
        } catch (\Throwable $error) {
            return 0;
        }
    }

    public function countForAction(string $action): int
    {
        try {
            $statement = $this->database->pdo()->prepare(
                'SELECT COUNT(*) FROM audit_log WHERE action = ?'
            );
            $statement->execute([$action]);

            return (int) $statement->fetchColumn();
        } catch (\Throwable $error) {
            return 0;
        }
    }

    private static function nowMillis(): string
    {
        // DATETIME(3) — millisecond precision, so two events in the same second
        // keep their order.
        $now = microtime(true);
        $seconds = (int) $now;
        $millis = (int) round(($now - $seconds) * 1000);
        if ($millis > 999) {
            $millis = 999;
        }

        return gmdate('Y-m-d H:i:s', $seconds) . sprintf('.%03d', $millis);
    }

    private static function clientIp(): ?string
    {
        $ip = $_SERVER['REMOTE_ADDR'] ?? null;

        return is_string($ip) && $ip !== '' ? substr($ip, 0, 45) : null;
    }

    /**
     * A value as its column takes it: valid UTF-8, at most $length characters
     * (VARCHAR counts characters), null when empty. Strict MariaDB refuses a
     * string with a broken character - a typed name cut inside "é", or bytes
     * that are not UTF-8 at all - and a refused row is a sign-in with no trace.
     */
    public static function fit(?string $value, int $length): ?string
    {
        if ($value === null) {
            return null;
        }
        $value = trim(mb_scrub($value, 'UTF-8'));
        if ($value === '') {
            return null;
        }

        return mb_strlen($value, 'UTF-8') > $length ? mb_substr($value, 0, $length, 'UTF-8') : $value;
    }
}
