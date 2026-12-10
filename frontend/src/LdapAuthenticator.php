<?php

declare(strict_types=1);

namespace Vmbackup;

/**
 * Credentials checked against Active Directory or any LDAP v3 directory, with
 * group membership returned so that `RoleResolver` can map it onto a role.
 *
 * Security notes, because this class handles a real password:
 *
 * * The password is never stored, cached or logged. It is used for exactly one
 *   simple bind and then dropped.
 * * `encryption: none` is refused unless `allow_plaintext` is explicitly set,
 *   because a simple bind over cleartext puts the password on the wire.
 * * Certificate verification is on by default. Turning it off is possible but
 *   has to be asked for.
 * * The username is escaped before it is substituted into the search filter, so
 *   a crafted username cannot rewrite the filter and match another account.
 */
final class LdapAuthenticator implements AuthProvider
{
    /** AD's "in chain" matching rule: returns the whole transitive closure. */
    private const AD_MATCHING_RULE_IN_CHAIN = '1.2.840.113556.1.4.1941';

    /**
     * libldap's "the server was never reached": server down, timeout, connect
     * error. Not a rejection of the credentials, and never reported as one.
     */
    private const UNREACHABLE = [-1, -5, -11];

    /** Guard against a directory with a membership cycle. */
    private const MAX_GROUP_DEPTH = 8;

    /**
     * Which objects count as groups.
     *
     * Deliberately permissive rather than hardcoding Active Directory's
     * `group`: OpenLDAP commonly uses `groupOfNames` / `groupOfUniqueNames` /
     * `posixGroup`, and a filter that only matches AD silently finds zero
     * groups and quietly demotes everybody to the default role.
     */
    private const DEFAULT_GROUP_FILTER =
        '(|(objectClass=group)(objectClass=groupOfNames)'
        . '(objectClass=groupOfUniqueNames)(objectClass=posixGroup))';

    /** @var array<int, string> */
    private array $hosts = [];
    private int $port = 636;
    private string $encryption = 'ldaps';
    private bool $tlsVerify = true;
    private string $caFile = '';
    private string $bindDn = '';
    private string $bindPasswordFile = '';
    private string $baseDn = '';
    private string $userFilter = '';
    /** The attribute whose value is the account's one name here (see canonicalName). */
    private string $usernameAttribute = '';
    private string $groupBaseDn = '';
    private string $groupAttribute = 'memberOf';
    private string $groupFilter = self::DEFAULT_GROUP_FILTER;
    private bool $nestedGroups = true;
    private string $displayNameAttribute = 'displayName';
    private string $emailAttribute = 'mail';
    private bool $allowPlaintext = false;
    private int $timeout = 10;

    /** @param array<string, mixed> $config */
    public function __construct(array $config)
    {
        $hosts = $config['hosts'] ?? [];
        if (is_string($hosts)) {
            $hosts = [$hosts];
        }
        if (is_array($hosts)) {
            foreach ($hosts as $host) {
                if (is_string($host) && trim($host) !== '') {
                    $this->hosts[] = trim($host);
                }
            }
        }

        $this->port = self::intOption($config, 'port', 636);
        $this->encryption = strtolower(self::stringOption($config, 'encryption', 'ldaps'));
        $this->tlsVerify = self::boolOption($config, 'tls_verify', true);
        $this->caFile = self::stringOption($config, 'ca_file', '');
        $this->bindDn = self::stringOption($config, 'bind_dn', '');
        $this->bindPasswordFile = self::stringOption($config, 'bind_password_file', '');
        $this->baseDn = self::stringOption($config, 'base_dn', '');
        $this->userFilter = self::stringOption($config, 'user_filter', '');
        $this->usernameAttribute = self::stringOption(
            $config,
            'username_attribute',
            self::filterAttribute($this->userFilter) ?? 'sAMAccountName'
        );
        $this->groupBaseDn = self::stringOption($config, 'group_base_dn', '');
        $this->groupAttribute = self::stringOption($config, 'group_attribute', 'memberOf');
        $this->groupFilter = self::stringOption($config, 'group_filter', self::DEFAULT_GROUP_FILTER);
        $this->nestedGroups = self::boolOption($config, 'nested_groups', true);
        $this->displayNameAttribute = self::stringOption($config, 'display_name_attribute', 'displayName');
        $this->emailAttribute = self::stringOption($config, 'email_attribute', 'mail');
        $this->allowPlaintext = self::boolOption($config, 'allow_plaintext', false);
        $this->timeout = self::intOption($config, 'timeout', 10);
    }

    public function name(): string
    {
        return 'ldap';
    }

    public function authenticate(string $username, string $password): ?AuthResult
    {
        $username = trim($username);

        if ($username === '' || $password === '') {
            // AD treats an empty password as an unauthenticated bind; never
            // let that look like a success.
            return null;
        }

        $this->assertUsable();

        $link = $this->connect();

        try {
            if ($this->bindDn === '') {
                // No service account is configured. Active Directory refuses an
                // anonymous search outright, so the lookup cannot happen before
                // the credentials are checked: bind as the user first and read
                // their own entry and groups on that authenticated connection.
                return $this->authenticateAsUser($link, $username, $password);
            }

            $found = $this->searchUser($link, $username);
            if ($found === null) {
                return null;
            }

            $entry = $found['entry'];
            $userDn = (string) $entry['dn'];
            $canonical = $this->canonicalName($entry);
            if ($canonical === null) {
                return null;
            }

            // The actual credential check: a simple bind as the user.
            if (!@ldap_bind($link, $userDn, $password)) {
                $this->failUnlessRefused($link);

                return null;
            }

            // Re-bind as the service account, because the user may not be
            // allowed to read the group objects.
            $this->bindService($link);

            $groups = $this->collectGroups($link, $entry, $userDn, $canonical);

            return new AuthResult(
                $canonical,
                'ldap',
                null,
                $this->attribute($entry, $this->displayNameAttribute),
                $this->attribute($entry, $this->emailAttribute),
                $groups
            );
        } finally {
            @ldap_unbind($link);
        }
    }

    // -- connection --------------------------------------------------------

    /**
     * Sign in without a service account.
     *
     * Used when ``bind_dn`` is empty. Active Directory refuses anonymous
     * searches, so the usual "look the account up, then bind as it" order
     * cannot work; this binds with the supplied credentials first and reads the
     * account's own entry and groups on that connection. A user can normally
     * read their own attributes and `memberOf`, which is enough to resolve a
     * role.
     *
     * A service account remains the better configuration when one is available:
     * it lets the directory administrator decide what this application may read,
     * rather than relying on every user being able to read group objects.
     */
    private function authenticateAsUser($link, string $username, string $password): ?AuthResult
    {
        if (!@ldap_bind($link, $this->upnFor($username), $password)) {
            // Wrong password, unknown account, or a name form the directory does
            // not accept. All three are a rejection, and none is distinguished
            // to the caller. A directory that was never reached is not one.
            $this->failUnlessRefused($link);

            return null;
        }

        $found = $this->searchUser($link, $username);
        if ($found === null) {
            // The directory accepted the password, so this is not a wrong
            // credential: the account could not be found by the configured
            // filter. The operator sees only "rejected", so record the real
            // reason for whoever reads the log.
            error_log(sprintf(
                'vmbackup: LDAP accepted the credentials for "%s" but user_filter matched '
                . 'no entry (tried: %s). Check auth.ldap.base_dn and auth.ldap.user_filter, '
                . 'and note that the filter searches the sAMAccountName, not the display name.',
                $username,
                implode(', ', $this->lookupNames($username))
            ));
            return null;
        }

        $entry = $found['entry'];
        $userDn = (string) $entry['dn'];
        // The search found an entry by the name; the bind proved a password for
        // whatever account the directory took the typed name to be. They are
        // one account only if the directory says so: "CHILD\admin" binds as
        // the child domain's admin, and the search, by "admin", finds this
        // domain's (ultrareview of 0.2.2).
        if (!$this->boundAs($link, $entry)) {
            return null;
        }
        $canonical = $this->canonicalName($entry);
        if ($canonical === null) {
            return null;
        }

        return new AuthResult(
            $canonical,
            'ldap',
            null,
            $this->attribute($entry, $this->displayNameAttribute),
            $this->attribute($entry, $this->emailAttribute),
            $this->collectGroups($link, $entry, $userDn, $canonical)
        );
    }

    /**
     * The account's one name here: its entry's own value of username_attribute
     * (sAMAccountName unless user_filter names another), never the spelling
     * typed. "alice", "alice@realm" and "DOMAIN\alice" are one users row, and
     * a filter that also matches the UPN cannot make a second row beside a
     * deactivated or demoted one.
     *
     * @param array<string, mixed> $entry
     */
    private function canonicalName(array $entry): ?string
    {
        $name = $this->attribute($entry, $this->usernameAttribute);
        if ($name === null) {
            error_log(sprintf(
                'vmbackup: the directory entry %s has no %s, the attribute its name is taken from: '
                . 'set auth.ldap.username_attribute',
                (string) ($entry['dn'] ?? '?'),
                $this->usernameAttribute
            ));
        }

        return $name;
    }

    /** The attribute user_filter compares with {username}, the first if several. */
    public static function filterAttribute(string $filter): ?string
    {
        return preg_match('/\(\s*([A-Za-z][A-Za-z0-9-]*)\s*=\s*\{username\}\s*\)/', $filter, $match) === 1
            ? $match[1]
            : null;
    }

    /**
     * Whether the connection is bound as $entry: the directory's own answer
     * (RFC 4532 "Who am I?"), never the name typed. Refuses when it cannot tell.
     *
     * @param array<string, mixed> $entry
     */
    private function boundAs($link, array $entry): bool
    {
        $whoami = function_exists('ldap_exop_whoami') ? @ldap_exop_whoami($link) : false;
        if (!is_string($whoami) || $whoami === '') {
            error_log('vmbackup: the directory did not say who signed in (Who am I?); without a service '
                . 'account (auth.ldap.bind_dn) a directory sign-in needs it');

            return false;
        }

        $dn = (string) ($entry['dn'] ?? '');
        $netbios = null;
        if (stripos($whoami, 'u:') === 0 && strpos($whoami, '\\') !== false) {
            $netbios = $this->netbiosName($link, self::domainOf($dn));
        }
        if (self::boundIdentityMatches($whoami, $dn, $this->attribute($entry, 'sAMAccountName'), $netbios)) {
            return true;
        }
        error_log(sprintf('vmbackup: a directory sign-in bound as "%s" but the account found is %s: refused',
            $whoami, $dn));

        return false;
    }

    /**
     * "dn:<DN>" (OpenLDAP and others) is the entry's DN; "u:DOMAIN\name"
     * (Active Directory) is its sAMAccountName in its own domain, whose NetBIOS
     * name is $netbios (from the forest's partitions) or, when that could not
     * be read, the first label of the domain's DNS name - unique in a forest.
     */
    public static function boundIdentityMatches(string $whoami, string $entryDn, ?string $sam, ?string $netbios): bool
    {
        if (stripos($whoami, 'dn:') === 0) {
            $bound = self::dnParts(substr($whoami, 3));

            return $bound !== [] && $bound === self::dnParts($entryDn);
        }
        if (stripos($whoami, 'u:') !== 0 || $sam === null) {
            return false;
        }
        $id = substr($whoami, 2);
        $slash = strpos($id, '\\');
        if ($slash === false) {
            return false;
        }
        $domain = substr($id, 0, $slash);
        $name = substr($id, $slash + 1);
        if (strcasecmp($name, $sam) !== 0) {
            return false;
        }
        if ($netbios === null) {
            $labels = self::dnParts(self::domainOf($entryDn));
            $netbios = $labels === [] ? null : preg_replace('/^dc=/', '', $labels[0]);
        }

        return $netbios !== null && $netbios !== '' && strcasecmp($domain, $netbios) === 0;
    }

    /** The DC= part of a DN: the domain an entry lives in. */
    public static function domainOf(string $dn): string
    {
        $parts = preg_split('/(?<!\\\\),/', $dn) ?: [];
        foreach ($parts as $index => $part) {
            if (stripos(ltrim($part), 'DC=') === 0) {
                return implode(',', array_map('trim', array_slice($parts, $index)));
            }
        }

        return '';
    }

    /** @return array<int, string> a DN's RDNs, trimmed and lower-cased, to compare */
    private static function dnParts(string $dn): array
    {
        $dn = trim($dn);
        if ($dn === '') {
            return [];
        }

        return array_map(
            static fn (string $part): string => strtolower(trim($part)),
            preg_split('/(?<!\\\\),/', $dn) ?: []
        );
    }

    /** Active Directory: a domain's NetBIOS name, from the forest's partitions; null when not readable. */
    private function netbiosName($link, string $domainDn): ?string
    {
        if ($domainDn === '') {
            return null;
        }
        $root = @ldap_read($link, '', '(objectClass=*)', ['configurationNamingContext']);
        $rootEntries = $root === false ? false : ldap_get_entries($link, $root);
        $configDn = is_array($rootEntries) ? ($rootEntries[0]['configurationnamingcontext'][0] ?? null) : null;
        if (!is_string($configDn) || $configDn === '') {
            return null;
        }
        $result = @ldap_search(
            $link,
            'CN=Partitions,' . $configDn,
            '(&(objectClass=crossRef)(nCName=' . ldap_escape($domainDn, '', LDAP_ESCAPE_FILTER) . '))',
            ['nETBIOSName'],
            0,
            2
        );
        $entries = $result === false ? false : ldap_get_entries($link, $result);
        $name = is_array($entries) && (int) ($entries['count'] ?? 0) === 1
            ? ($entries[0]['netbiosname'][0] ?? null)
            : null;

        return is_string($name) && $name !== '' ? $name : null;
    }

    /**
     * The name to bind with when no service account is configured.
     *
     * A bare sAMAccountName is not accepted by Active Directory for a simple
     * bind (it answers "Invalid credentials"), so a user principal name is
     * assembled from the base DN: ``DC=lab,DC=local`` becomes
     * ``username@lab.local``. Exactly one form is tried, deliberately — every
     * rejected attempt counts against the account's bad-password counter, so
     * trying several spellings would multiply the lockout risk of a single
     * mistyped password.
     *
     * A name that already carries a domain (`user@realm` or `DOMAIN\user`) is
     * passed through untouched.
     */
    private function upnFor(string $username): string
    {
        if (strpos($username, '@') !== false || strpos($username, '\\') !== false) {
            return $username;
        }

        if (preg_match_all('/DC=([^,]+)/i', $this->baseDn, $matches) < 1) {
            return $username;
        }

        $labels = array_map(
            static function (string $label): string {
                return trim(str_replace('\\,', ',', $label));
            },
            $matches[1]
        );

        return $username . '@' . strtolower(implode('.', $labels));
    }

    private function assertUsable(): void
    {
        if (!function_exists('ldap_connect')) {
            throw new AuthProviderError('The PHP LDAP extension (php-ldap) is not installed.');
        }
        if ($this->hosts === []) {
            throw new AuthProviderError('No LDAP servers are configured.');
        }
        if ($this->baseDn === '') {
            throw new AuthProviderError('auth.ldap.base_dn is required.');
        }
        if (strpos($this->userFilter, '{username}') === false) {
            throw new AuthProviderError('auth.ldap.user_filter must contain the {username} placeholder.');
        }
        if ($this->encryption === 'none' && !$this->allowPlaintext) {
            throw new AuthProviderError(
                'LDAP is configured with encryption "none", which would send passwords in '
                . 'clear text. Use ldaps or starttls, or set allow_plaintext if you accept that.'
            );
        }
        foreach ($this->hosts as $host) {
            $problem = self::schemeProblem($host, $this->encryption, $this->allowPlaintext);
            if ($problem !== null) {
                throw new AuthProviderError($problem);
            }
        }
    }

    /**
     * A host written as a URL is used as it is, so its scheme must say what
     * encryption says: ldap:// is clear text unless startTLS runs on it, and an
     * ldap:// host under the default "ldaps" bound every password in clear.
     */
    public static function schemeProblem(string $host, string $encryption, bool $allowPlaintext): ?string
    {
        $host = trim($host);
        $encryption = strtolower($encryption);
        if (stripos($host, 'ldaps://') === 0 && $encryption !== 'ldaps') {
            return 'auth.ldap.hosts: ' . $host . ' is ldaps://, but encryption is "' . $encryption
                . '": set encryption to ldaps';
        }
        if (stripos($host, 'ldap://') === 0 && $encryption !== 'starttls'
            && !($encryption === 'none' && $allowPlaintext)) {
            return 'auth.ldap.hosts: ' . $host . ' is ldap://, which sends passwords in clear text under '
                . 'encryption "' . $encryption . '": write the host as ldaps:// (or without a scheme), '
                . 'or use encryption starttls';
        }

        return null;
    }

    private function connect()
    {
        $this->applyTlsOptions();

        $problems = [];

        foreach ($this->hosts as $host) {
            $uri = $this->uriFor($host);
            $link = @ldap_connect($uri);
            if ($link === false) {
                $problems[] = $host . ': cannot initialise a connection';
                continue;
            }

            ldap_set_option($link, LDAP_OPT_PROTOCOL_VERSION, 3);
            // AD returns referrals that a plain search will not chase usefully.
            ldap_set_option($link, LDAP_OPT_REFERRALS, 0);
            if (defined('LDAP_OPT_NETWORK_TIMEOUT')) {
                ldap_set_option($link, LDAP_OPT_NETWORK_TIMEOUT, $this->timeout);
            }

            if ($this->encryption === 'starttls') {
                if (!@ldap_start_tls($link)) {
                    $problems[] = $host . ': startTLS was refused (is the CA trusted?)';
                    @ldap_unbind($link);
                    continue;
                }
            }

            try {
                // With no service account there is nothing to bind as yet: the
                // identity arrives with the credentials. Leave the connection
                // unbound and let authenticate() bind as the user - once the
                // server has answered at all: ldap_connect() sends nothing, so an
                // unreachable server would otherwise surface as the user's bind
                // failing, read as a wrong password, and the next host never tried
                // (a name that stopped resolving, 2026-12-04). The root DSE is
                // readable without signing in, on Active Directory too.
                if ($this->bindDn !== '') {
                    $this->bindService($link);
                } elseif (@ldap_read($link, '', '(objectClass=*)', ['supportedLDAPVersion']) === false
                    && in_array(ldap_errno($link), self::UNREACHABLE, true)) {
                    throw new AuthProviderError('not reached (' . ldap_error($link) . ')');
                }

                return $link;
            } catch (AuthProviderError $error) {
                $problems[] = $host . ': ' . $error->getMessage();
                @ldap_unbind($link);
            }
        }

        throw new AuthProviderError(
            'No directory server could be reached: ' . implode('; ', $problems)
        );
    }

    /** A failed bind that never reached the directory is an outage, not a refusal. */
    private function failUnlessRefused($link): void
    {
        if (in_array(ldap_errno($link), self::UNREACHABLE, true)) {
            throw new AuthProviderError('the directory could not be reached: ' . ldap_error($link));
        }
    }

    private function applyTlsOptions(): void
    {
        // These are library-wide, so they must be set before connecting.
        if (defined('LDAP_OPT_X_TLS_REQUIRE_CERT')) {
            $mode = $this->tlsVerify ? LDAP_OPT_X_TLS_DEMAND : LDAP_OPT_X_TLS_NEVER;
            @ldap_set_option(null, LDAP_OPT_X_TLS_REQUIRE_CERT, $mode);
        }
        if ($this->caFile !== '' && defined('LDAP_OPT_X_TLS_CACERTFILE')) {
            @ldap_set_option(null, LDAP_OPT_X_TLS_CACERTFILE, $this->caFile);
        }
    }

    private function uriFor(string $host): string
    {
        return self::buildUri($host, $this->port, $this->encryption);
    }

    /**
     * Build the LDAP URI for a host.
     *
     * Tolerates every shape an operator is likely to write: a bare host, a
     * host with a port, a full URI, or a bracketed IPv6 literal. Appending a
     * second port to "127.0.0.1:3389" produces "ldap://127.0.0.1:3389:3389",
     * which ldap_connect() rejects outright.
     */
    public static function buildUri(string $host, int $port, string $encryption): string
    {
        $host = trim($host);

        if (stripos($host, 'ldap://') === 0 || stripos($host, 'ldaps://') === 0) {
            return $host;
        }

        $scheme = strtolower($encryption) === 'ldaps' ? 'ldaps' : 'ldap';

        return $scheme . '://' . $host . (self::hostHasPort($host) ? '' : ':' . $port);
    }

    /** True when the host string already carries an explicit port. */
    public static function hostHasPort(string $host): bool
    {
        $host = trim($host);

        // [2001:db8::1]:389
        if (preg_match('/^\[[^\]]+\]:\d+$/', $host) === 1) {
            return true;
        }

        // Exactly one colon means "host:port"; more than one means a bare IPv6
        // literal, which has no port here.
        if (substr_count($host, ':') === 1) {
            return preg_match('/:\d+$/', $host) === 1;
        }

        return false;
    }

    private function bindService($link): void
    {
        if ($this->bindDn === '') {
            // Anonymous search, which some directories permit for user lookups.
            if (!@ldap_bind($link)) {
                throw new AuthProviderError('anonymous bind was refused');
            }

            return;
        }

        if (!@ldap_bind($link, $this->bindDn, $this->readBindPassword())) {
            throw new AuthProviderError('the service account bind was refused');
        }
    }

    private function readBindPassword(): string
    {
        if ($this->bindPasswordFile === '') {
            throw new AuthProviderError('auth.ldap.bind_dn is set but bind_password_file is not.');
        }
        if (!@is_file($this->bindPasswordFile)) {
            throw new AuthProviderError('the LDAP bind password file is missing.');
        }
        $contents = @file_get_contents($this->bindPasswordFile);
        if (!is_string($contents) || trim($contents) === '') {
            throw new AuthProviderError('the LDAP bind password file is empty.');
        }

        return trim($contents);
    }

    // -- search ------------------------------------------------------------

    /**
     * The account names to try against `user_filter`, most specific first.
     *
     * People sign in with whatever their directory shows them: a bare
     * sAMAccountName, a user principal name (`user@realm`) or a
     * `DOMAIN\user` form. Only the first matches `sAMAccountName`, so searching
     * with the string exactly as typed finds nothing for the other two — the
     * bind succeeds and the login is then refused for the wrong reason.
     *
     * A UPN whose local part differs from the sAMAccountName is still matched,
     * because the name as typed is tried first.
     *
     * @return array<int, string>
     */
    private function lookupNames(string $username): array
    {
        // Reduce to the account name: strip a DOMAIN\ prefix, then a trailing
        // @realm. One pass in that order, so an odd "DOMAIN\user@realm" still
        // ends at the account name rather than an unusable middle form.
        $account = $username;
        if (strpos($account, '\\') !== false) {
            $account = substr($account, strrpos($account, '\\') + 1);
        }
        $local = $account;
        if (strpos($account, '@') !== false) {
            $local = substr($account, 0, strpos($account, '@'));
        }

        $candidates = [$username];
        if ($account !== $username) {
            $candidates[] = $account;
        }
        if ($local !== $account) {
            $candidates[] = $local;
        }

        $unique = [];
        foreach ($candidates as $candidate) {
            $candidate = trim($candidate);
            if ($candidate !== '' && !in_array($candidate, $unique, true)) {
                $unique[] = $candidate;
            }
        }

        return $unique;
    }

    /**
     * Find the account the filter identifies, trying each spelling.
     *
     * Returns the entry together with the name form that matched, so the caller
     * can store one canonical username regardless of how the person typed it.
     *
     * @return array{entry: array<string, mixed>, name: string}|null
     */
    private function searchUser($link, string $username): ?array
    {
        $attributes = array_values(array_unique(array_filter([
            $this->displayNameAttribute,
            $this->emailAttribute,
            $this->groupAttribute,
            $this->usernameAttribute,
            // Who the directory says bound (boundAs), on Active Directory.
            'sAMAccountName',
        ], static function ($value): bool {
            return is_string($value) && $value !== '';
        })));

        foreach ($this->lookupNames($username) as $candidate) {
            $escaped = ldap_escape($candidate, '', LDAP_ESCAPE_FILTER);
            $filter = str_replace('{username}', $escaped, $this->userFilter);

            $result = @ldap_search($link, $this->baseDn, $filter, $attributes, 0, 5);
            if ($result === false) {
                throw new AuthProviderError('the user search failed: ' . ldap_error($link));
            }

            $entries = ldap_get_entries($link, $result);
            $count = is_array($entries) ? (int) ($entries['count'] ?? 0) : 0;

            if ($count === 0) {
                continue;
            }

            if ($count > 1) {
                // Guessing here would mean binding as whichever account the
                // server happened to return first. Refuse instead.
                throw new AuthProviderError(
                    'the user filter matched ' . $count . ' entries for "' . $candidate
                    . '"; it must identify exactly one account before directory logins '
                    . 'can be trusted.'
                );
            }

            $entry = is_array($entries[0]) ? $entries[0] : null;
            if ($entry === null) {
                continue;
            }

            return ['entry' => $entry, 'name' => $candidate];
        }

        return null;
    }

    // -- groups ------------------------------------------------------------

    /**
     * @param array<string, mixed> $entry
     * @return array<int, string>
     */
    private function collectGroups($link, array $entry, string $userDn, string $username): array
    {
        $groups = [];

        $attribute = strtolower($this->groupAttribute);
        if (isset($entry[$attribute]) && is_array($entry[$attribute])) {
            $count = (int) ($entry[$attribute]['count'] ?? 0);
            for ($i = 0; $i < $count; $i++) {
                $value = $entry[$attribute][$i] ?? null;
                if (is_string($value) && $value !== '') {
                    $groups[] = $value;
                }
            }
        }

        if ($this->nestedGroups) {
            foreach ($this->transitiveGroups($link, $userDn, $username) as $dn) {
                $groups[] = $dn;
            }
        }

        return array_values(array_unique($groups));
    }

    /** @return array<int, string> */
    private function transitiveGroups($link, string $userDn, string $username): array
    {
        $base = $this->groupBaseDn !== '' ? $this->groupBaseDn : $this->baseDn;
        $escapedDn = ldap_escape($userDn, '', LDAP_ESCAPE_FILTER);

        // Active Directory can answer "every group this account is in,
        // however deeply nested" in a single query.
        $filter = '(&' . $this->groupFilter . '('
            . 'member:' . self::AD_MATCHING_RULE_IN_CHAIN . ':=' . $escapedDn . '))';

        $direct = $this->searchGroupDns($link, $base, $filter);
        if ($direct !== []) {
            return $direct;
        }

        // Otherwise walk the membership graph breadth-first. This also covers
        // OpenLDAP, where the matching rule does not exist.
        $found = [];
        $seen = [];
        $frontier = [$userDn];

        for ($depth = 0; $depth < self::MAX_GROUP_DEPTH && $frontier !== []; $depth++) {
            $clauses = '';
            foreach ($frontier as $index => $dn) {
                $clauses .= '(member=' . ldap_escape($dn, '', LDAP_ESCAPE_FILTER) . ')';
                // posixGroup records membership by user id rather than DN, and
                // only at the first level: a group nested inside another is
                // always a member DN.
                if ($depth === 0 && $index === 0 && $username !== '') {
                    $clauses .= '(memberUid=' . ldap_escape($username, '', LDAP_ESCAPE_FILTER) . ')';
                }
            }

            $dns = $this->searchGroupDns(
                $link,
                $base,
                '(&' . $this->groupFilter . '(|' . $clauses . '))'
            );

            $next = [];
            foreach ($dns as $dn) {
                if (isset($seen[$dn])) {
                    continue;
                }
                $seen[$dn] = true;
                $found[] = $dn;
                $next[] = $dn;
            }
            $frontier = $next;
        }

        return $found;
    }

    /** @return array<int, string> */
    private function searchGroupDns($link, string $base, string $filter): array
    {
        $result = @ldap_search($link, $base, $filter, ['dn'], 0, 500);
        if ($result === false) {
            return [];
        }

        $entries = ldap_get_entries($link, $result);
        $count = is_array($entries) ? (int) ($entries['count'] ?? 0) : 0;

        $dns = [];
        for ($i = 0; $i < $count; $i++) {
            $dn = $entries[$i]['dn'] ?? null;
            if (is_string($dn) && $dn !== '') {
                $dns[] = $dn;
            }
        }

        return $dns;
    }

    // -- helpers -----------------------------------------------------------

    /** @param array<string, mixed> $entry */
    private function attribute(array $entry, string $name): ?string
    {
        if ($name === '') {
            return null;
        }

        $key = strtolower($name);
        $value = $entry[$key][0] ?? null;
        if (!is_string($value)) {
            return null;
        }

        $value = trim($value);

        return $value === '' ? null : $value;
    }

    /** @param array<string, mixed> $config */
    private static function stringOption(array $config, string $key, string $default): string
    {
        $value = $config[$key] ?? null;

        return is_string($value) && trim($value) !== '' ? trim($value) : $default;
    }

    /** @param array<string, mixed> $config */
    private static function intOption(array $config, string $key, int $default): int
    {
        $value = $config[$key] ?? null;
        if (is_int($value)) {
            return $value;
        }
        if (is_string($value) && preg_match('/^\d+$/', trim($value)) === 1) {
            return (int) trim($value);
        }

        return $default;
    }

    /** @param array<string, mixed> $config */
    private static function boolOption(array $config, string $key, bool $default): bool
    {
        $value = $config[$key] ?? null;
        if (is_bool($value)) {
            return $value;
        }
        if (is_int($value)) {
            return $value !== 0;
        }
        if (is_string($value)) {
            $normalised = strtolower(trim($value));
            if (in_array($normalised, ['1', 'true', 'yes', 'on'], true)) {
                return true;
            }
            if (in_array($normalised, ['0', 'false', 'no', 'off'], true)) {
                return false;
            }
        }

        return $default;
    }
}
