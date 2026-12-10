<?php

declare(strict_types=1);

namespace Vmbackup;

/**
 * Web frontend configuration.
 *
 * The real configuration file lives outside the document root (default
 * /etc/vmbackup/web-config.php) and must return a PHP array. See
 * frontend/config/config.example.php for the documented shape.
 *
 * Accounts and sessions now live in MariaDB, so this file holds the database
 * connection and the list of authentication providers rather than a single
 * password hash. Validation is strict and happens here so that a misconfigured
 * deployment fails at start-up with a readable message instead of half-working.
 *
 * Config::load() never renders anything, and its messages never include a
 * filesystem path or a secret; the caller logs those.
 */
final class Config
{
    public const DEFAULT_PATH = '/etc/vmbackup/web-config.php';
    public const DEFAULT_TOKEN_FILE = '/etc/vmbackup/api.token';
    public const DEFAULT_DB_PASSWORD_FILE = '/etc/vmbackup/web-db.pass';
    public const DEFAULT_API_BASE = 'http://127.0.0.1:8088/api/v1';

    public string $apiBase = self::DEFAULT_API_BASE;
    public string $apiTokenFile = self::DEFAULT_TOKEN_FILE;
    public int $apiTimeout = 30;

    // ------------------------------------------------------------ database
    public string $dbDsn = '';
    public string $dbUser = '';
    public string $dbPasswordFile = self::DEFAULT_DB_PASSWORD_FILE;
    public int $dbTimeout = 5;

    // ----------------------------------------------------------- sign-in
    /** @var array<int, string> providers tried in order */
    public array $authProviders = ['local'];
    public string $authDefaultRole = 'viewer';
    public int $authMaxAttempts = 5;
    public int $authLockoutSeconds = 300;
    public string $authSessionName = 'vmbackup_session';
    public int $authIdleTimeout = 1800;

    /** @var array<string, mixed> raw LDAP/AD settings, consumed by LdapAuthenticator */
    public array $ldap = [];

    // ---------------------------------------------------------------- app
    public string $appName = 'Bootfact Backup';
    /** '' when the app is served from the document root, otherwise '/subdir'. */
    public string $appBasePath = '';
    /** Where users ask for help (the "Get support" page); '' until the project's public pages exist. */
    public string $supportIssuesUrl = '';
    public string $supportDropboxUrl = '';
    public string $supportDocsUrl = '';
    /** Where a sealed support bundle is e-mailed: the project's support unless set otherwise. */
    public string $supportEmail = 'support@bootfact.org';
    /** Where the Get support page's feedback form addresses its e-mail. */
    public string $supportFeedbackEmail = 'feedback@bootfact.org';

    private function __construct()
    {
    }

    public static function load(?string $path = null): self
    {
        if ($path === null || trim($path) === '') {
            $path = self::DEFAULT_PATH;
        }

        if (!@is_file($path)) {
            throw new ConfigException(
                'The web configuration file is missing. An administrator must install it '
                . 'before this page can be used.'
            );
        }
        if (!@is_readable($path)) {
            throw new ConfigException(
                'The web configuration file is not readable by the web server user.'
            );
        }

        // Isolate the include so the configuration file cannot see our locals.
        $loader = static function (string $file): mixed {
            return require $file;
        };
        $data = $loader($path);

        if (!is_array($data)) {
            throw new ConfigException(
                'The web configuration file must return a PHP array of settings.'
            );
        }

        $config = new self();

        $config->apiBase = rtrim(self::requiredString($data, 'api_base'), '/');
        if ($config->apiBase === '') {
            throw new ConfigException('Configuration key "api_base" must not be empty.');
        }

        $config->apiTokenFile = self::optionalString($data, 'api_token_file', self::DEFAULT_TOKEN_FILE);
        $config->apiTimeout = self::optionalInt($data, 'api_timeout', 30);
        if ($config->apiTimeout < 1) {
            throw new ConfigException('"api_timeout" must be a positive number of seconds.');
        }

        // ---- database -------------------------------------------------
        $config->dbDsn = self::requiredString($data, 'database.dsn');
        if (strpos($config->dbDsn, 'REPLACE_WITH') !== false) {
            throw new ConfigException(
                'Configuration key "database.dsn" still contains the example placeholder.'
            );
        }
        $config->dbUser = self::requiredString($data, 'database.user');
        $config->dbPasswordFile = self::optionalString(
            $data,
            'database.password_file',
            self::DEFAULT_DB_PASSWORD_FILE
        );
        $config->dbTimeout = self::optionalInt($data, 'database.timeout', 5);
        if ($config->dbTimeout < 0) {
            throw new ConfigException('"database.timeout" cannot be negative.');
        }

        // ---- authentication -------------------------------------------
        $config->authProviders = self::stringList($data, 'auth.providers');
        if ($config->authProviders === []) {
            $config->authProviders = ['local'];
        }
        foreach ($config->authProviders as $provider) {
            if (!in_array($provider, ['local', 'ldap'], true)) {
                throw new ConfigException(
                    'Configuration key "auth.providers" may only contain "local" and "ldap"; '
                    . 'got "' . $provider . '".'
                );
            }
        }

        $config->authDefaultRole = strtolower(self::optionalString($data, 'auth.default_role', 'viewer'));
        if (!UserStore::isRole($config->authDefaultRole)) {
            throw new ConfigException(
                'Configuration key "auth.default_role" must be admin, operator or viewer.'
            );
        }

        $config->authMaxAttempts = self::optionalInt($data, 'auth.max_attempts', 5);
        if ($config->authMaxAttempts < 1) {
            throw new ConfigException('"auth.max_attempts" must be at least 1.');
        }
        $config->authLockoutSeconds = self::optionalInt($data, 'auth.lockout_seconds', 300);
        if ($config->authLockoutSeconds < 1) {
            throw new ConfigException('"auth.lockout_seconds" must be at least 1.');
        }

        $config->authSessionName = self::optionalString($data, 'auth.session_name', 'vmbackup_session');
        if (preg_match('/^[A-Za-z0-9_-]{1,64}$/', $config->authSessionName) !== 1) {
            throw new ConfigException(
                'Configuration key "auth.session_name" may only contain letters, digits, '
                . 'hyphens and underscores.'
            );
        }

        $config->authIdleTimeout = self::optionalInt($data, 'auth.idle_timeout', 1800);
        if ($config->authIdleTimeout < 1) {
            throw new ConfigException('"auth.idle_timeout" must be a positive number of seconds.');
        }

        $ldap = self::get($data, 'auth.ldap');
        $config->ldap = is_array($ldap) ? $ldap : [];

        if (in_array('ldap', $config->authProviders, true)) {
            self::validateLdap($config->ldap);
        }

        // ---- app ------------------------------------------------------
        $config->appName = self::optionalString($data, 'app.name', 'Bootfact Backup');
        $basePath = self::get($data, 'app.base_path');
        $config->appBasePath = is_string($basePath) ? self::normaliseBasePath($basePath) : '';

        // ---- support --------------------------------------------------
        // The "Get support" page's links, each https; empty means the project's own,
        // where it has one (2026-11-18: issues on the GitHub mirror, the knowledge base
        // on www.bootfact.org), as the support address below does.
        $projects = ['issues_url' => 'https://github.com/tatdig/bootfactbackup/issues',
                     'dropbox_url' => '', 'docs_url' => 'https://www.bootfact.org/kb/'];
        foreach (['issues_url' => 'supportIssuesUrl', 'dropbox_url' => 'supportDropboxUrl',
                  'docs_url' => 'supportDocsUrl'] as $key => $property) {
            $value = self::stringOrEmpty($data, 'support.' . $key);
            if ($value !== '' && preg_match('#\Ahttps://[^\s"<>]+\z#', $value) !== 1) {
                throw new ConfigException('"support.' . $key . '" must be an https:// address, or empty.');
            }
            $config->$property = $value !== '' ? $value : $projects[$key];
        }
        // Where a sealed bundle is e-mailed (support bundles go by e-mail, not an upload).
        $email = self::stringOrEmpty($data, 'support.email');
        if ($email !== '' && filter_var($email, FILTER_VALIDATE_EMAIL) === false) {
            throw new ConfigException('"support.email" must be an e-mail address, or empty.');
        }
        $config->supportEmail = $email !== '' ? $email : 'support@bootfact.org';
        // The feedback form's address: the project's unless set otherwise.
        $feedback = self::stringOrEmpty($data, 'support.feedback_email');
        if ($feedback !== '' && filter_var($feedback, FILTER_VALIDATE_EMAIL) === false) {
            throw new ConfigException('"support.feedback_email" must be an e-mail address, or empty.');
        }
        $config->supportFeedbackEmail = $feedback !== '' ? $feedback : 'feedback@bootfact.org';

        return $config;
    }

    /**
     * Fail at start-up rather than at somebody's first sign-in.
     *
     * @param array<string, mixed> $ldap
     */
    private static function validateLdap(array $ldap): void
    {
        if ($ldap === []) {
            throw new ConfigException(
                'auth.providers lists "ldap" but the auth.ldap block is missing.'
            );
        }

        $hosts = $ldap['hosts'] ?? null;
        $hasHost = (is_string($hosts) && trim($hosts) !== '')
            || (is_array($hosts) && $hosts !== []);
        if (!$hasHost) {
            throw new ConfigException('auth.ldap.hosts must list at least one directory server.');
        }

        $baseDn = $ldap['base_dn'] ?? null;
        if (!is_string($baseDn) || trim($baseDn) === '') {
            throw new ConfigException('auth.ldap.base_dn is required when LDAP is enabled.');
        }

        $filter = $ldap['user_filter'] ?? null;
        if (!is_string($filter) || strpos($filter, '{username}') === false) {
            throw new ConfigException(
                'auth.ldap.user_filter must contain the {username} placeholder.'
            );
        }

        $encryption = strtolower((string) ($ldap['encryption'] ?? 'ldaps'));
        if (!in_array($encryption, ['ldaps', 'starttls', 'none'], true)) {
            throw new ConfigException('auth.ldap.encryption must be ldaps, starttls or none.');
        }

        $allowPlaintext = $ldap['allow_plaintext'] ?? false;
        if ($encryption === 'none' && $allowPlaintext !== true) {
            throw new ConfigException(
                'auth.ldap.encryption is "none", which would send passwords in clear text. '
                . 'Use ldaps or starttls, or set auth.ldap.allow_plaintext: true if you '
                . 'genuinely accept that risk.'
            );
        }

        foreach (is_array($hosts) ? $hosts : [$hosts] as $host) {
            $problem = is_string($host)
                ? LdapAuthenticator::schemeProblem($host, $encryption, $allowPlaintext === true)
                : null;
            if ($problem !== null) {
                throw new ConfigException($problem);
            }
        }

        $bindDn = $ldap['bind_dn'] ?? null;
        if (is_string($bindDn) && trim($bindDn) !== '') {
            $file = $ldap['bind_password_file'] ?? null;
            if (!is_string($file) || trim($file) === '') {
                throw new ConfigException(
                    'auth.ldap.bind_password_file is required when bind_dn is set.'
                );
            }
        }
    }

    /**
     * Dotted-key lookup: 'auth.password_hash' => $data['auth']['password_hash'].
     *
     * @param array<mixed> $data
     */
    private static function get(array $data, string $key): mixed
    {
        $cursor = $data;
        foreach (explode('.', $key) as $part) {
            if (!is_array($cursor) || !array_key_exists($part, $cursor)) {
                return null;
            }
            $cursor = $cursor[$part];
        }

        return $cursor;
    }

    /** @param array<mixed> $data */
    private static function requiredString(array $data, string $key): string
    {
        $value = self::get($data, $key);
        if (!is_string($value) || trim($value) === '') {
            throw new ConfigException('Required configuration key "' . $key . '" is missing or empty.');
        }

        return trim($value);
    }

    /** @param array<mixed> $data */
    private static function optionalString(array $data, string $key, string $default): string
    {
        $value = self::get($data, $key);
        if ($value === null) {
            return $default;
        }
        if (!is_string($value) || trim($value) === '') {
            throw new ConfigException('Configuration key "' . $key . '" must be a non-empty string.');
        }

        return trim($value);
    }

    /**
     * A setting that may be left empty on purpose ('' until it is published, as
     * the template writes it): absent or '' is '', anything else must be a string.
     *
     * @param array<mixed> $data
     */
    private static function stringOrEmpty(array $data, string $key): string
    {
        $value = self::get($data, $key);
        if ($value === null) {
            return '';
        }
        if (!is_string($value)) {
            throw new ConfigException('Configuration key "' . $key . '" must be a string.');
        }

        return trim($value);
    }

    /** @param array<mixed> $data */
    private static function optionalInt(array $data, string $key, int $default): int
    {
        $value = self::get($data, $key);
        if ($value === null) {
            return $default;
        }
        if (is_int($value)) {
            return $value;
        }
        if (is_string($value) && preg_match('/^-?\d+$/', trim($value)) === 1) {
            return (int) trim($value);
        }

        throw new ConfigException('Configuration key "' . $key . '" must be an integer.');
    }

    /**
     * @param array<mixed> $data
     * @return array<int, string>
     */
    private static function stringList(array $data, string $key): array
    {
        $value = self::get($data, $key);
        if ($value === null) {
            return [];
        }
        if (is_string($value)) {
            $value = [$value];
        }
        if (!is_array($value)) {
            throw new ConfigException('Configuration key "' . $key . '" must be a list of strings.');
        }

        $out = [];
        foreach ($value as $item) {
            if (is_string($item) && trim($item) !== '') {
                $out[] = strtolower(trim($item));
            }
        }

        return $out;
    }

    private static function normaliseBasePath(string $value): string
    {
        $value = trim($value);
        if ($value === '' || $value === '/') {
            return '';
        }

        return '/' . trim($value, '/');
    }
}

/**
 * Thrown when the web configuration file is missing, unreadable or invalid.
 *
 * It is declared in this file so the front controller only has to autoload
 * Config. Messages here are safe to show in a browser: they never contain a
 * filesystem path, a stack trace or a secret.
 */
final class ConfigException extends \RuntimeException
{
}
