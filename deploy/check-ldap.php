<?php

declare(strict_types=1);

/**
 * Diagnose the LDAP / Active Directory authentication path.
 *
 * Answers the question "will this directory configuration actually sign people
 * in, and what role will they get?" without going through the web UI — which
 * matters because the web UI is exactly what you cannot use if nobody can sign
 * in.
 *
 *   php deploy/check-ldap.php --username alice
 *   php deploy/check-ldap.php --username alice --password '...'
 *   php deploy/check-ldap.php --username alice --config /path/to/web-config.php
 *   php deploy/check-ldap.php --show-config
 *
 * The password is read from the terminal without echo when it is not supplied.
 * It is never printed, logged or stored.
 */

if (PHP_SAPI !== 'cli') {
    http_response_code(403);
    exit("This script must be run from the command line.\n");
}

$root = dirname(__DIR__);
$frontend = $root . '/frontend';

spl_autoload_register(static function (string $class) use ($frontend): void {
    $prefix = 'Vmbackup\\';
    if (strncmp($class, $prefix, strlen($prefix)) !== 0) {
        return;
    }
    $relative = substr($class, strlen($prefix));
    if ($relative === 'ConfigException') {
        $relative = 'Config';
    }
    if ($relative === 'DatabaseException') {
        $relative = 'Database';
    }
    $file = $frontend . '/src/' . str_replace('\\', '/', $relative) . '.php';
    if (is_file($file)) {
        require $file;
    }
});

$configPath = '/etc/vmbackup/web-config.php';
$username = '';
$password = null;
$showConfig = false;

$argvCopy = $argv;
array_shift($argvCopy);
while ($argvCopy !== []) {
    $arg = array_shift($argvCopy);
    if ($arg === '--show-config') {
        $showConfig = true;
        continue;
    }
    if ($arg === '--username') {
        $value = array_shift($argvCopy);
        $username = is_string($value) ? $value : '';
        continue;
    }
    if ($arg === '--password') {
        $value = array_shift($argvCopy);
        $password = is_string($value) ? $value : '';
        continue;
    }
    if ($arg === '--config') {
        $value = array_shift($argvCopy);
        if (is_string($value) && $value !== '') {
            $configPath = $value;
        }
        continue;
    }
    fwrite(STDERR, "Unknown argument: $arg\n");
    exit(2);
}

try {
    $config = Vmbackup\Config::load($configPath);
} catch (Throwable $error) {
    fwrite(STDERR, 'Configuration error: ' . $error->getMessage() . "\n");
    exit(1);
}

$ldap = $config->ldap;

if ($showConfig) {
    // Print the effective settings with anything secret removed.
    $safe = $ldap;
    unset($safe['bind_password_file']);
    $safe['bind_password_file'] = ($ldap['bind_password_file'] ?? '') === '' ? '(none)' : '(set)';
    echo "Effective LDAP settings from {$configPath}:\n";
    echo json_encode($safe, JSON_PRETTY_PRINT | JSON_UNESCAPED_SLASHES), "\n";
    echo "\nProviders: ", implode(', ', $config->authProviders), "\n";
    echo "Default role: {$config->authDefaultRole}\n";
    exit(0);
}

if (!in_array('ldap', $config->authProviders, true)) {
    fwrite(STDERR, "auth.providers does not include \"ldap\", so directory logins are disabled.\n");
    exit(1);
}

if ($username === '') {
    fwrite(STDERR, "Usage: php deploy/check-ldap.php --username <name> [--password <pw>] [--config <file>]\n");
    exit(2);
}

if ($password === null) {
    // Read without echo so the password does not land in shell history.
    echo "Password for {$username}: ";
    if (function_exists('shell_exec') && @is_dir('/dev')) {
        @shell_exec('stty -echo 2>/dev/null');
        $password = (string) fgets(STDIN);
        @shell_exec('stty echo 2>/dev/null');
        echo "\n";
        $password = rtrim($password, "\r\n");
    } else {
        $password = rtrim((string) fgets(STDIN), "\r\n");
    }
}

echo "\n";

if ($password === '') {
    // No terminal to ask on (a command run by a tool, input redirected): nothing
    // was typed. Said, rather than sent and reported as a rejection.
    fwrite(STDERR, "No password was entered (no terminal to ask on?): nothing was sent. Run this in a terminal.\n");
    exit(2);
}

$authenticator = new Vmbackup\LdapAuthenticator($ldap);

try {
    $result = $authenticator->authenticate($username, $password);
} catch (Vmbackup\AuthProviderError $error) {
    // A provider error is not a wrong password: the configuration or the
    // directory is broken, and that is worth distinguishing.
    fwrite(STDERR, "DIRECTORY ERROR: " . $error->getMessage() . "\n");
    exit(1);
}

if ($result === null) {
    echo "RESULT: credentials rejected (wrong password, unknown account, or a filter that did not match exactly one entry).\n";
    exit(1);
}

$resolver = new Vmbackup\RoleResolver(
    is_array($ldap['group_role_map'] ?? null) ? $ldap['group_role_map'] : [],
    $config->authDefaultRole,
    Vmbackup\Auth::groupScope($ldap)
);
$resolution = $resolver->resolve($result->groups);

echo "RESULT: credentials accepted\n\n";
echo "  username      : {$result->username}\n";
echo "  display name  : ", ($result->displayName ?? '(none)'), "\n";
echo "  email         : ", ($result->email ?? '(none)'), "\n";
echo "  groups found  : ", count($result->groups), "\n";
foreach ($result->groups as $group) {
    echo "      - {$group}\n";
}
echo "\n  resolved role : {$resolution['role']}";
if ($resolution['matched'] !== null) {
    echo "  (matched rule \"{$resolution['matched']}\")";
} else {
    echo "  (no group matched; auth.default_role applied)";
}
echo "\n\n";

if ($resolution['role'] === 'admin') {
    echo "  This account would be an administrator.\n";
} elseif ($resolution['matched'] === null && $config->authDefaultRole === 'viewer') {
    echo "  Note: no mapped group matched. If this user should have more access,\n";
    echo "  add them to a group listed in auth.ldap.group_role_map.\n";
}
