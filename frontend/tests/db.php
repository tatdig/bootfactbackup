<?php

declare(strict_types=1);

/**
 * The sign-in's database behaviour, against a real MariaDB with deploy/sql/schema.sql
 * loaded - what run.php cannot show without one. Skipped unless given a database
 * it may empty:
 *
 *   VMBACKUP_TEST_DSN='mysql:unix_socket=/path/sock;dbname=t;charset=utf8mb4' \
 *   VMBACKUP_TEST_USER=t VMBACKUP_TEST_PASSWORD_FILE=/path/pass php tests/db.php
 *
 * Every table the tests touch is emptied first. Never point it at a manager's database.
 */

$dsn = getenv('VMBACKUP_TEST_DSN');
if (!is_string($dsn) || $dsn === '') {
    echo "skipped: VMBACKUP_TEST_DSN is not set\n";
    exit(0);
}

$src = dirname(__DIR__) . '/src';
spl_autoload_register(static function (string $class) use ($src): void {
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
    $file = $src . '/' . str_replace('\\', '/', $relative) . '.php';
    if (is_file($file)) {
        require $file;
    }
});

$failures = [];
$passed = 0;
function check(string $label, bool $condition): void
{
    global $failures, $passed;
    if ($condition) {
        $passed++;
    } else {
        $failures[] = $label;
    }
}

function config(): Vmbackup\Config
{
    $config = (new ReflectionClass(Vmbackup\Config::class))->newInstanceWithoutConstructor();
    $config->dbDsn = (string) getenv('VMBACKUP_TEST_DSN');
    $config->dbUser = (string) getenv('VMBACKUP_TEST_USER');
    $config->dbPasswordFile = (string) getenv('VMBACKUP_TEST_PASSWORD_FILE');

    return $config;
}

/** A directory that accepts every password for one name, slowly, as a real bind is. */
final class SlowDirectory implements Vmbackup\AuthProvider
{
    public function __construct(private string $accepts = '', private int $micros = 0)
    {
    }

    public function name(): string
    {
        return 'ldap';
    }

    public function authenticate(string $username, string $password): ?Vmbackup\AuthResult
    {
        usleep($this->micros);
        // As the directory reads a name: without a DOMAIN\ prefix.
        $account = substr($username, (int) strrpos('\\' . $username, '\\'));

        return $account === $this->accepts ? new Vmbackup\AuthResult($account, 'ldap') : null;
    }
}

function auth(Vmbackup\Database $database, Vmbackup\AuthProvider $provider): Vmbackup\Auth
{
    $config = config();

    return new Vmbackup\Auth(
        $config,
        $database,
        new Vmbackup\UserStore($database),
        new Vmbackup\AuditLog($database),
        new Vmbackup\DbSessionHandler($database),
        [$provider]
    );
}

$database = new Vmbackup\Database(config());
$pdo = $database->pdo();
function reset_tables(PDO $pdo): void
{
    foreach (['sessions', 'audit_log', 'login_attempts', 'users'] as $table) {
        $pdo->exec('DELETE FROM ' . $table);
    }
    $pdo->exec("INSERT INTO users (username, auth_source, password_hash, role, role_source, is_active, created_utc, updated_utc)
                VALUES ('admin', 'local', 'x', 'admin', 'local', 1, UTC_TIMESTAMP(), UTC_TIMESTAMP())");
}
function count_rows(string $sql): int
{
    global $pdo;

    return (int) $pdo->query($sql)->fetchColumn();
}

// 1: a directory account named like a local one never gets its row (case and accents ignored).
reset_tables($pdo);
$users = new Vmbackup\UserStore($database);
check('a directory "Admin" is refused the local admin row', $users->provisionLdap('Admin', 'viewer', 'ldap') === null);
check('a directory sign-in of that name is refused and says why',
    auth($database, new SlowDirectory('ádmin'))->attempt('ádmin', 'directory-password') === false
    && count_rows("SELECT COUNT(*) FROM audit_log WHERE detail LIKE '%a local account has that name%'") === 1);
check('the local admin row is as it was', count_rows("SELECT COUNT(*) FROM users WHERE username = 'admin' AND auth_source = 'local' AND role = 'admin'") === 1
    && count_rows('SELECT COUNT(*) FROM users') === 1);
check('a directory account of its own name still gets one', ($users->provisionLdap('alice', 'operator', 'ldap')['role'] ?? '') === 'operator');

// 3: five failures under five DOMAIN\ spellings lock the one account.
reset_tables($pdo);
$auth = auth($database, new SlowDirectory());
for ($i = 1; $i <= 5; $i++) {
    $auth->attempt('d' . $i . '\\alice', 'guess-' . $i);
}
check('five spellings of one account lock it', $auth->lockRemaining('alice') > 0 && $auth->lockRemaining('d9\\alice') > 0);
check('a locked attempt is refused and not counted as one more failure',
    $auth->attempt('d6\\alice', 'guess-6') === false && count_rows('SELECT COUNT(*) FROM login_attempts') === 5);

// 7: parallel attempts each see the others': no more than max_attempts get checked.
reset_tables($pdo);
$children = [];
for ($i = 0; $i < 12; $i++) {
    $pid = pcntl_fork();
    if ($pid === 0) {
        $child = new Vmbackup\Database(config());
        $checked = auth($child, new SlowDirectory('', 300000))->attempt('bob', 'guess-' . $i);
        exit(0);
    }
    $children[] = $pid;
}
foreach ($children as $pid) {
    pcntl_waitpid($pid, $status);
}
// The children took the connection they inherited down with them.
$database = new Vmbackup\Database(config());
$pdo = $database->pdo();
$checked = count_rows("SELECT COUNT(*) FROM login_attempts WHERE username = 'bob'");
check('12 parallel guesses: at most max_attempts checked (' . $checked . ')', $checked >= 1 && $checked <= 5);

// 8: a name cut inside a character, or not UTF-8 at all, still leaves its trace.
reset_tables($pdo);
$auth = auth($database, new SlowDirectory());
$auth->attempt(str_repeat('a', 189) . 'é', 'x');
$auth->attempt("bad\xffname", 'x');
check('failed sign-ins with awkward names are in login_attempts', count_rows('SELECT COUNT(*) FROM login_attempts') === 2);
check('and in the audit log', count_rows("SELECT COUNT(*) FROM audit_log WHERE action = 'auth.login' AND outcome = 'failure'") === 2);

// 6: a session revoked while a request ran is not written back by it; a new one is stored.
reset_tables($pdo);
$uid = count_rows("SELECT id FROM users WHERE username = 'admin'");
$handler = new Vmbackup\DbSessionHandler($database);
$handler->write('known-session', 'a|i:1;');
$pdo->exec("UPDATE sessions SET user_id = $uid");
$handler = new Vmbackup\DbSessionHandler($database);
$handler->read('known-session');
$pdo->exec("DELETE FROM sessions WHERE user_id = $uid");   // sign out everywhere
$handler->bindUser($uid);
$handler->write('known-session', 'a|i:2;');
check('a revoked session stays revoked', count_rows("SELECT COUNT(*) FROM sessions WHERE id = 'known-session'") === 0);
$handler->write('new-session', 'b|i:1;');
$handler->read('new-session');
$handler->write('new-session', 'b|i:2;');
check('a new session is stored, then updated', $pdo->query("SELECT data FROM sessions WHERE id = 'new-session'")->fetchColumn() === 'b|i:2;');

foreach ($failures as $failure) {
    echo '  - ' . $failure . "\n";
}
printf("%d passed, %d failed\n", $passed, count($failures));
exit($failures === [] ? 0 : 1);
