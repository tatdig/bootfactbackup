<?php

declare(strict_types=1);

namespace Vmbackup;

/**
 * Sign-in policy: which provider is tried, how failures are throttled, and
 * which role the resulting session carries.
 *
 * Providers only verify credentials. Everything that decides whether an account
 * is *allowed in* happens here, so that a wrong password, a disabled account and
 * an unreachable directory are three distinguishable outcomes and get three
 * different audit entries.
 *
 * The signed-in identity is stored in the session as a user id and re-read from
 * the database on every request. That costs one indexed lookup and buys the
 * property that deactivating an account, or changing its role, takes effect on
 * the user's very next click rather than whenever their session happens to
 * expire.
 */
final class Auth
{
    private const SESSION_UID = '_auth_uid';
    private const SESSION_LAST_SEEN = '_auth_last_seen';

    /** role => permitted capabilities */
    private const CAPABILITIES = [
        'admin' => [
            'dashboard.view', 'vm.view', 'repository.view', 'settings.view',
            'audit.view', 'backup.start', 'backup.cancel', 'schedules.manage',
            'restore.start', 'backup.delete', 'users.manage', 'storage.manage',
            // Allowing a file a scan flagged disarms the scan for it: an
            // administrator's decision, never an operator's.
            'scans.allow',
            // Who can reach a restore desk's desktop: issuing, rotating and
            // revoking operators' tunnel keys is an administrator's decision.
            'desks.access',
            // Freezing a site stops its checks, schedules and alarms: an
            // administrator's decision, recorded with who and why.
            'sites.lifecycle',
            // A support bundle holds the configuration and every site's logs,
            // however well redacted: an administrator's to make and download.
            'support.bundle',
        ],
        'operator' => [
            'dashboard.view', 'vm.view', 'repository.view', 'settings.view',
            'audit.view', 'backup.start', 'backup.cancel', 'schedules.manage',
            'restore.start', 'backup.delete',
        ],
        'viewer' => [
            'dashboard.view', 'vm.view', 'repository.view', 'settings.view',
            'audit.view',
        ],
    ];

    private bool $expired = false;
    /** @var array<int, string> providers that could not check the last attempt's credentials */
    private array $unavailable = [];
    private ?array $row = null;
    private bool $loaded = false;

    /**
     * @param array<int, AuthProvider> $providers tried in order
     */
    public function __construct(
        private Config $config,
        private Database $database,
        private UserStore $users,
        private AuditLog $audit,
        private DbSessionHandler $sessions,
        private array $providers
    ) {
    }

    // ---------------------------------------------------------------- status

    /**
     * True when the request carries a live session for an active account.
     *
     * Also refreshes the idle timer and the user's role.
     */
    public function check(): bool
    {
        $row = $this->currentUser();
        if ($row === null) {
            return false;
        }

        if ((int) ($row['is_active'] ?? 0) !== 1) {
            // Deactivated since they signed in.
            $this->audit->record($row, 'auth.logout', null, 'Account deactivated during the session', 'failure');
            $this->forget();
            Session::destroy();

            return false;
        }

        $now = time();
        $lastSeen = Session::get(self::SESSION_LAST_SEEN);
        if (!is_int($lastSeen)) {
            Session::set(self::SESSION_LAST_SEEN, $now);
            $this->sessions->bindUser((int) $row['id']);

            return true;
        }

        if (($now - $lastSeen) > $this->config->authIdleTimeout) {
            $this->expired = true;
            $this->audit->record($row, 'auth.logout', null, 'Session expired through inactivity');
            $this->forget();
            Session::destroy();

            return false;
        }

        Session::set(self::SESSION_LAST_SEEN, $now);
        $this->sessions->bindUser((int) $row['id']);

        return true;
    }

    /**
     * The providers that could not check the last refused attempt - a directory
     * that was not reached - so the page does not call that a wrong password.
     *
     * @return array<int, string>
     */
    public function unavailableProviders(): array
    {
        return $this->unavailable;
    }

    /** True when check() ended the session because it had been idle too long. */
    public function wasExpired(): bool
    {
        return $this->expired;
    }

    /** @return array<string, mixed>|null the users row of the signed-in account */
    public function user(): ?array
    {
        return $this->currentUser();
    }

    public function username(): string
    {
        $row = $this->currentUser();
        $name = $row['username'] ?? null;

        return is_string($name) ? $name : '';
    }

    public function role(): string
    {
        $row = $this->currentUser();
        $role = $row['role'] ?? null;

        return is_string($role) && UserStore::isRole($role) ? $role : 'viewer';
    }

    public function can(string $capability): bool
    {
        $allowed = self::CAPABILITIES[$this->role()] ?? self::CAPABILITIES['viewer'];

        return in_array($capability, $allowed, true);
    }

    /** Render a 403 and stop. */
    public function requireCapability(string $capability): void
    {
        if ($this->can($capability)) {
            return;
        }

        error_page(
            403,
            'Not permitted',
            'Your account does not have permission to do that. An administrator can change '
            . 'your role if you need access.',
            url('dashboard'),
            'Back to dashboard'
        );
    }

    // -------------------------------------------------------------- sign-in

    public function attempt(string $username, string $password): bool
    {
        $username = trim($username);
        $key = self::throttleKey($username);

        // Counted before the (slow) check, not after: parallel attempts each see
        // the others', so max_attempts holds however many arrive at once.
        $attemptId = $username === '' || $password === '' ? null : $this->beginAttempt($key);
        if ($this->lockRemaining($key, $attemptId === null ? 0 : 1) > 0) {
            $this->dropAttempt($attemptId);
            $this->audit->record(
                null,
                AuditLog::ACTION_LOCKED,
                $username,
                'Refused while temporarily locked after repeated failures',
                'failure'
            );

            return false;
        }

        if ($username === '' || $password === '') {
            $this->recordAttempt($key, false, 'empty_input');
            $this->audit->record(null, AuditLog::ACTION_LOGIN, $username, 'Empty username or password', 'failure');

            return false;
        }

        $failures = [];
        $result = null;
        $this->unavailable = [];

        foreach ($this->providers as $provider) {
            try {
                $result = $provider->authenticate($username, $password);
            } catch (AuthProviderError $error) {
                // Not a rejection: the provider could not tell. Remember it and
                // fall through to the next provider, then report honestly.
                $failures[] = $provider->name();
                error_log('vmbackup-web: auth provider ' . $provider->name() . ' failed: ' . $error->getMessage());
                continue;
            }

            if ($result !== null) {
                break;
            }
        }

        if ($result === null) {
            $this->unavailable = $failures;
            $this->finishAttempt($attemptId, $key, false, 'bad_credentials');
            $detail = $failures === []
                ? 'No provider accepted the credentials'
                : 'Rejected; provider(s) unavailable: ' . implode(', ', $failures);
            $this->audit->record(null, AuditLog::ACTION_LOGIN, $username, $detail, 'failure');

            return false;
        }

        // ---- the credentials are good; now apply policy ----------------
        $row = $result->source === 'ldap'
            ? $this->users->provisionLdap(
                $result->username,
                $this->resolveLdapRole($result),
                'ldap',
                $result->displayName,
                $result->email
            )
            : $this->users->findByUsername($result->username);

        if ($row === null) {
            $clash = $result->source === 'ldap';
            $this->finishAttempt($attemptId, $key, false, $clash ? 'local_name' : 'unknown_account');
            $this->audit->record(
                null,
                AuditLog::ACTION_LOGIN,
                $username,
                $clash
                    ? 'The directory accepted "' . $result->username . '", but a local account has that name: '
                      . 'a directory sign-in never uses a local account'
                    : 'Account row disappeared',
                'failure'
            );

            return false;
        }

        if ((int) ($row['is_active'] ?? 0) !== 1) {
            $this->finishAttempt($attemptId, $key, false, 'inactive');
            $this->audit->record($row, AuditLog::ACTION_LOGIN, $username, 'Account is deactivated', 'failure');

            return false;
        }

        $this->finishAttempt($attemptId, $key, true, null);
        $this->users->recordLogin((int) $row['id']);

        Session::regenerate();
        Session::set(self::SESSION_UID, (int) $row['id']);
        Session::set(self::SESSION_LAST_SEEN, time());
        Csrf::rotate();
        $this->sessions->attachUser((int) $row['id']);
        $this->row = $row;
        $this->loaded = true;

        $this->audit->record(
            $row,
            AuditLog::ACTION_LOGIN,
            null,
            'Signed in as ' . $row['role'] . ($result->groups === [] ? '' : ' via ' . $result->source),
            'success',
            $result->source
        );

        return true;
    }

    // ------------------------------------------------ own password change

    public const OWN_PASSWORD_OK = 'ok';
    public const OWN_PASSWORD_WRONG = 'wrong';
    public const OWN_PASSWORD_LOCKED = 'locked';
    public const OWN_PASSWORD_NOT_LOCAL = 'not_local';

    /**
     * Check the signed-in account's current password before it changes it.
     *
     * Under the sign-in's own throttle: a wrong password here counts as a
     * failed sign-in and a locked account is refused, so a session left open
     * is not a way to guess the password without limit.
     */
    public function checkOwnPassword(string $password): string
    {
        $row = $this->currentUser();
        $hash = $row['password_hash'] ?? null;
        if ($row === null || ($row['auth_source'] ?? '') !== 'local' || !is_string($hash) || $hash === '') {
            return self::OWN_PASSWORD_NOT_LOCAL;
        }

        $key = self::throttleKey((string) ($row['username'] ?? ''));
        $attemptId = $this->beginAttempt($key);
        if ($this->lockRemaining($key, $attemptId === null ? 0 : 1) > 0) {
            $this->dropAttempt($attemptId);

            return self::OWN_PASSWORD_LOCKED;
        }
        if ($password === '' || !password_verify($password, $hash)) {
            $this->finishAttempt($attemptId, $key, false, 'wrong_current_password');

            return self::OWN_PASSWORD_WRONG;
        }
        // Not a sign-in: no success recorded, which would clear the failures.
        $this->dropAttempt($attemptId);

        return self::OWN_PASSWORD_OK;
    }

    /**
     * After the account's own password change: a new session id for this
     * browser, and every other session of the account signed out.
     */
    public function keepOnlyThisSession(): void
    {
        $row = $this->currentUser();
        if ($row === null) {
            return;
        }

        $userId = (int) $row['id'];
        Session::regenerate();
        Csrf::rotate();
        $this->users->destroyOtherSessions($userId, session_id());
        $this->sessions->attachUser($userId);
    }

    public function logout(): void
    {
        $row = $this->currentUser();
        if ($row !== null) {
            $this->audit->record($row, AuditLog::ACTION_LOGOUT);
        }
        $this->forget();
        Session::destroy();
    }

    // ---------------------------------------------------------- throttling

    /**
     * The account a name throttles: what the directory looks up, without a
     * DOMAIN\ prefix or an @realm, so "a1\alice" and "a2\alice" are not a
     * fresh allowance each for the same account (users.username and
     * login_attempts compare without case already). A local account whose
     * name has an @ shares its count with the part before it: stricter, never
     * looser.
     */
    public static function throttleKey(string $username): string
    {
        $key = trim($username);
        $slash = strrpos($key, '\\');
        if ($slash !== false) {
            $key = substr($key, $slash + 1);
        }
        $at = strpos($key, '@');
        if ($at !== false) {
            $key = substr($key, 0, $at);
        }
        $key = trim($key);

        return AuditLog::fit($key === '' ? trim($username) : $key, 190) ?? '';
    }

    /**
     * Seconds until another attempt is allowed; 0 when not locked.
     *
     * @param int $own attempts of this request already counted (see attempt())
     */
    public function lockRemaining(string $username, int $own = 0): int
    {
        $username = self::throttleKey($username);
        if ($username === '') {
            return 0;
        }

        try {
            $pdo = $this->database->pdo();
            $statement = $pdo->prepare(
                'SELECT COUNT(*) AS n, MAX(ts_utc) AS last_failure
                   FROM login_attempts
                  WHERE username = ? AND success = 0
                    AND ts_utc > COALESCE(
                        (SELECT MAX(ts_utc) FROM login_attempts WHERE username = ? AND success = 1),
                        TIMESTAMP("1970-01-01 00:00:01"))'
            );
            $statement->execute([$username, $username]);
            $row = $statement->fetch();

            if (!is_array($row) || (int) ($row['n'] ?? 0) - $own < $this->config->authMaxAttempts) {
                return 0;
            }

            $last = $row['last_failure'] ?? null;
            if (!is_string($last)) {
                return 0;
            }

            $elapsed = time() - (int) strtotime($last . ' UTC');
            $remaining = $this->config->authLockoutSeconds - $elapsed;

            return $remaining > 0 ? $remaining : 0;
        } catch (\Throwable $error) {
            // Never let a throttling lookup failure lock everybody out.
            error_log('vmbackup-web: lockout lookup failed: ' . $error->getMessage());

            return 0;
        }
    }

    /** An attempt under way, recorded as a failure until it ends; null when it could not be. */
    private function beginAttempt(string $key): ?int
    {
        if ($key === '') {
            return null;
        }
        try {
            $statement = $this->database->pdo()->prepare(
                'INSERT INTO login_attempts (ts_utc, username, ip, success, reason) VALUES (?, ?, ?, 0, ?)'
            );
            $ip = $_SERVER['REMOTE_ADDR'] ?? null;
            $statement->execute([
                gmdate('Y-m-d H:i:s'),
                $key,
                is_string($ip) && $ip !== '' ? substr($ip, 0, 45) : null,
                'checking',
            ]);

            return (int) $this->database->pdo()->lastInsertId();
        } catch (\Throwable $error) {
            error_log('vmbackup-web: could not record a login attempt: ' . $error->getMessage());

            return null;
        }
    }

    private function finishAttempt(?int $id, string $key, bool $success, ?string $reason): void
    {
        if ($id === null) {
            $this->recordAttempt($key, $success, $reason);

            return;
        }
        try {
            $this->database->pdo()->prepare('UPDATE login_attempts SET success = ?, reason = ? WHERE id = ?')
                ->execute([$success ? 1 : 0, $reason, $id]);
        } catch (\Throwable $error) {
            error_log('vmbackup-web: could not record a login attempt: ' . $error->getMessage());
        }
    }

    /** A refused attempt (locked) is not one more failure: the lock does not grow with it. */
    private function dropAttempt(?int $id): void
    {
        if ($id === null) {
            return;
        }
        try {
            $this->database->pdo()->prepare('DELETE FROM login_attempts WHERE id = ?')->execute([$id]);
        } catch (\Throwable $error) {
            error_log('vmbackup-web: could not drop a login attempt: ' . $error->getMessage());
        }
    }

    private function recordAttempt(string $username, bool $success, ?string $reason): void
    {
        try {
            $statement = $this->database->pdo()->prepare(
                'INSERT INTO login_attempts (ts_utc, username, ip, success, reason) VALUES (?, ?, ?, ?, ?)'
            );
            $ip = $_SERVER['REMOTE_ADDR'] ?? null;
            $statement->execute([
                gmdate('Y-m-d H:i:s'),
                $username === '' ? '(empty)' : AuditLog::fit($username, 190),
                is_string($ip) && $ip !== '' ? substr($ip, 0, 45) : null,
                $success ? 1 : 0,
                $reason,
            ]);
        } catch (\Throwable $error) {
            error_log('vmbackup-web: could not record a login attempt: ' . $error->getMessage());
        }
    }

    // ------------------------------------------------------------- private

    private function resolveLdapRole(AuthResult $result): string
    {
        $resolver = new RoleResolver(
            $this->ldapGroupRoleMap(),
            $this->config->authDefaultRole,
            self::groupScope($this->config->ldap)
        );

        return $resolver->resolve($result->groups)['role'];
    }

    /**
     * Where a group named by its CN alone in group_role_map must be: under
     * group_base_dn, else base_dn - never another domain's or a stray OU's.
     *
     * @param array<string, mixed> $ldap
     */
    public static function groupScope(array $ldap): string
    {
        foreach (['group_base_dn', 'base_dn'] as $key) {
            $value = $ldap[$key] ?? null;
            if (is_string($value) && trim($value) !== '') {
                return trim($value);
            }
        }

        return '';
    }

    /** @return array<string, string> */
    private function ldapGroupRoleMap(): array
    {
        $map = $this->config->ldap['group_role_map'] ?? [];
        if (!is_array($map)) {
            return [];
        }

        $out = [];
        foreach ($map as $group => $role) {
            if (is_string($group) && is_string($role)) {
                $out[$group] = $role;
            }
        }

        return $out;
    }

    /** @return array<string, mixed>|null */
    private function currentUser(): ?array
    {
        if ($this->loaded) {
            return $this->row;
        }

        $this->loaded = true;

        $uid = Session::get(self::SESSION_UID);
        if (!is_int($uid) || $uid <= 0) {
            $this->row = null;

            return null;
        }

        try {
            $this->row = $this->users->findById($uid);
        } catch (\Throwable $error) {
            error_log('vmbackup-web: could not load the signed-in account: ' . $error->getMessage());
            $this->row = null;
        }

        return $this->row;
    }

    private function forget(): void
    {
        $this->row = null;
        $this->loaded = true;
    }
}
