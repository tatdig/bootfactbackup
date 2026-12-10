<?php

declare(strict_types=1);

/**
 * Create or update an operator account from the command line.
 *
 * Run as root on the web host. Generates a password when one is not supplied and
 * prints it once.
 *
 *   php deploy/create-admin.php --username admin
 *   php deploy/create-admin.php --username alice --role operator
 *   php deploy/create-admin.php --username bob --password 'correct horse' --role viewer
 *   php deploy/create-admin.php --username admin --reset-password --password-stdin < file
 *   php deploy/create-admin.php --list
 *
 * This is a bootstrap and recovery tool: it is how the first administrator comes
 * into existence, and how you get back in if every admin account is lost. It
 * talks to MariaDB directly rather than through the web UI, so it keeps working
 * when the web tier does not.
 *
 * --password puts the password on the command line, where any local account can
 * read it from /proc while this runs and an execve audit rule keeps it in the
 * journal: scripts pass it on standard input with --password-stdin (one line).
 * --reset-password also makes the account a local, active one again: it is the way
 * back in, so a deactivated 'admin', or a directory account of that name, is not
 * left unable to sign in.
 */

if (PHP_SAPI !== 'cli') {
    http_response_code(403);
    exit("This script must be run from the command line.\n");
}

$root = dirname(__DIR__);
$frontend = $root . '/frontend';
$configPath = getenv('VMBACKUP_WEB_CONFIG') ?: '/etc/vmbackup/web-config.php';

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

// ------------------------------------------------------------------ arguments

$options = [
    'username' => null,
    'password' => null,
    'role' => null,
    'display-name' => null,
    'email' => null,
    'config' => $configPath,
    'list' => false,
    'reset-password' => false,
    'password-stdin' => false,
];

$argvCopy = $argv;
array_shift($argvCopy);
while ($argvCopy !== []) {
    $arg = array_shift($argvCopy);
    if (!is_string($arg)) {
        continue;
    }
    if ($arg === '--list') {
        $options['list'] = true;
        continue;
    }
    if ($arg === '--reset-password') {
        $options['reset-password'] = true;
        continue;
    }
    if ($arg === '--password-stdin') {
        $options['password-stdin'] = true;
        continue;
    }
    if (strpos($arg, '--') === 0) {
        $key = substr($arg, 2);
        $value = array_shift($argvCopy);
        if (!array_key_exists($key, $options)) {
            fwrite(STDERR, "Unknown option: --$key\n");
            exit(2);
        }
        if (!is_string($value)) {
            fwrite(STDERR, "Option --$key needs a value\n");
            exit(2);
        }
        $options[$key] = $value;
        continue;
    }
    fwrite(STDERR, "Unexpected argument: $arg\n");
    exit(2);
}

// -------------------------------------------------------------------- connect

try {
    $config = Vmbackup\Config::load($options['config']);
} catch (Throwable $error) {
    fwrite(STDERR, 'Configuration error: ' . $error->getMessage() . "\n");
    fwrite(STDERR, "Looked for: {$options['config']}\n");
    exit(1);
}

try {
    $database = new Vmbackup\Database($config);
    $users = new Vmbackup\UserStore($database);
    $database->pdo();
} catch (Throwable $error) {
    fwrite(STDERR, 'Database error: ' . $error->getMessage() . "\n");
    exit(1);
}

if ($options['list']) {
    $rows = $users->all();
    if ($rows === []) {
        echo "No accounts exist yet.\n";
        exit(0);
    }
    printf("%-4s %-28s %-8s %-10s %-12s %-8s %s\n", 'ID', 'USERNAME', 'SOURCE', 'ROLE', 'ROLE SOURCE', 'ACTIVE', 'LAST LOGIN');
    foreach ($rows as $row) {
        printf(
            "%-4s %-28s %-8s %-10s %-12s %-8s %s\n",
            (string) $row['id'],
            (string) $row['username'],
            (string) $row['auth_source'],
            (string) $row['role'],
            (string) $row['role_source'],
            ((int) $row['is_active'] === 1 ? 'yes' : 'no'),
            (string) ($row['last_login_utc'] ?? 'never')
        );
    }
    exit(0);
}

$username = is_string($options['username']) ? trim($options['username']) : '';
if ($username === '') {
    fwrite(STDERR, "Usage: php deploy/create-admin.php --username <name> [--role admin|operator|viewer]\n");
    fwrite(STDERR, "       php deploy/create-admin.php --username <name> --password <pw>\n");
    fwrite(STDERR, "       php deploy/create-admin.php --list\n");
    exit(2);
}

// A new account is an administrator unless --role says otherwise. A reset keeps
// the account's role unless --role is given: before 2026-11-12 it set the
// default, so resetting an operator's password made them an administrator.
$roleGiven = is_string($options['role']);
$role = strtolower($roleGiven ? (string) $options['role'] : 'admin');
if (!Vmbackup\UserStore::isRole($role)) {
    fwrite(STDERR, "Role must be admin, operator or viewer.\n");
    exit(2);
}

$password = is_string($options['password']) ? $options['password'] : '';
if ($options['password-stdin']) {
    if ($password !== '') {
        fwrite(STDERR, "Give --password or --password-stdin, not both.\n");
        exit(2);
    }
    $password = rtrim((string) fgets(STDIN), "\r\n");
    if ($password === '') {
        fwrite(STDERR, "No password on standard input.\n");
        exit(2);
    }
}
$generated = false;

if ($password === '') {
    // Readable but not trivially guessable, and safe to paste into a prompt.
    $alphabet = 'abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789';
    $password = '';
    for ($i = 0; $i < 20; $i++) {
        $password .= $alphabet[random_int(0, strlen($alphabet) - 1)];
    }
    $generated = true;
}

if (strlen($password) < 12) {
    fwrite(STDERR, "Refusing: the password must be at least 12 characters.\n");
    exit(2);
}

$hash = password_hash($password, PASSWORD_BCRYPT);
if (!is_string($hash)) {
    fwrite(STDERR, "Could not hash the password.\n");
    exit(1);
}

$existing = $users->findByUsername($username);

try {
    if ($existing === null) {
        $id = $users->createLocal(
            $username,
            $hash,
            $role,
            is_string($options['display-name']) ? $options['display-name'] : null,
            is_string($options['email']) ? $options['email'] : null
        );
        echo "Created {$username} (id {$id}) with role {$role}.\n";
    } elseif ($options['reset-password']) {
        $users->setPassword((int) $existing['id'], $hash);
        if ((string) $existing['auth_source'] !== 'local') {
            $users->setLocal((int) $existing['id']);
            echo "{$username} was not a local account (" . (string) $existing['auth_source'] . "): it is one now.\n";
        }
        if ((int) $existing['is_active'] !== 1) {
            $users->setActive((int) $existing['id'], true);
            echo "{$username} was deactivated: it is active again.\n";
        }
        if ($roleGiven) {
            $users->setRole((int) $existing['id'], $role);
            echo "Reset the password for {$username} and set role {$role}.\n";
        } else {
            echo "Reset the password for {$username}; its role stays " . (string) $existing['role'] . ".\n";
        }
    } else {
        fwrite(STDERR, "Account '{$username}' already exists. Use --reset-password to change it.\n");
        exit(1);
    }
} catch (Throwable $error) {
    fwrite(STDERR, 'Could not write the account: ' . $error->getMessage() . "\n");
    exit(1);
}

if ($generated) {
    echo "\n";
    echo "  Username: {$username}\n";
    echo "  Password: {$password}\n";
    echo "\n";
    echo "  This password is shown once and is not stored anywhere in plain text.\n";
    echo "  Change it after signing in, or re-run with --reset-password.\n\n";
}
