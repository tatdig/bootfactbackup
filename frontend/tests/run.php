<?php

declare(strict_types=1);

/**
 * Frontend unit tests. No framework, no Composer — run with:
 *
 *     php frontend/tests/run.php
 *
 * These cover the parts that are pure logic and therefore worth pinning down:
 * role resolution from directory groups, LDAP URI composition, and the
 * configuration validation that decides whether the app starts at all.
 *
 * Anything that needs a database or a directory is verified live instead; see
 * the project's design notes.
 */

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

$passed = 0;
$failed = 0;
$failures = [];

function check(string $label, bool $condition, string $detail = ''): void
{
    global $passed, $failed, $failures;
    if ($condition) {
        $passed++;
        return;
    }
    $failed++;
    $failures[] = $label . ($detail === '' ? '' : ' — ' . $detail);
}

function same(string $label, $expected, $actual): void
{
    check(
        $label,
        $expected === $actual,
        'expected ' . var_export($expected, true) . ', got ' . var_export($actual, true)
    );
}

function throws(string $label, callable $fn, string $needle = ''): void
{
    try {
        $fn();
    } catch (Throwable $error) {
        if ($needle === '' || strpos($error->getMessage(), $needle) !== false) {
            check($label, true);
            return;
        }
        check($label, false, 'threw but message lacked "' . $needle . '": ' . $error->getMessage());
        return;
    }
    check($label, false, 'no exception thrown');
}

// ===========================================================================
// RoleResolver — decides what a directory user is allowed to do
// ===========================================================================

$map = [
    'CN=VMBackup-Admins,OU=Groups,DC=example,DC=local' => 'admin',
    'VMBackup-Operators' => 'operator',
    'VMBackup-Viewers' => 'viewer',
];
$resolver = new Vmbackup\RoleResolver($map, 'viewer');

same(
    'exact CN match maps to admin',
    'admin',
    $resolver->resolve(['CN=VMBackup-Admins,OU=Groups,DC=example,DC=local'])['role']
);

same(
    'bare CN matches a configured CN key',
    'operator',
    $resolver->resolve(['cn=vmbackup-operators,ou=groups,dc=example,dc=local'])['role']
);

same(
    'case-insensitive matching',
    'admin',
    $resolver->resolve(['cn=vmbackup-admins,ou=groups,dc=example,dc=local'])['role']
);

same(
    'unmatched group falls back to the default role',
    'viewer',
    $resolver->resolve(['CN=Some Other Group,OU=Groups,DC=example,DC=local'])['role']
);

same(
    'no groups at all falls back to the default role',
    'viewer',
    $resolver->resolve([])['role']
);

same(
    'highest role wins when several groups match',
    'admin',
    $resolver->resolve([
        'CN=VMBackup-Viewers,OU=Groups,DC=example,DC=local',
        'CN=VMBackup-Admins,OU=Groups,DC=example,DC=local',
    ])['role']
);

same(
    'a viewers group cannot demote an admin',
    'admin',
    $resolver->resolve([
        'CN=VMBackup-Admins,OU=Groups,DC=example,DC=local',
        'CN=VMBackup-Viewers,OU=Groups,DC=example,DC=local',
    ])['role']
);

same(
    'operator beats viewer',
    'operator',
    $resolver->resolve([
        'CN=VMBackup-Viewers,OU=Groups,DC=example,DC=local',
        'CN=VMBackup-Operators,OU=Groups,DC=example,DC=local',
    ])['role']
);

$matched = $resolver->resolve(['CN=VMBackup-Operators,OU=Groups,DC=example,DC=local']);
check('the matching rule is reported', $matched['matched'] !== null);
same('reported rule is the configured key', 'VMBackup-Operators', $matched['matched']);

$escaped = (new Vmbackup\RoleResolver(['CN=Ops\,Team,DC=x' => 'operator'], 'viewer'))
    ->resolve(['CN=Ops\,Team,DC=x']);
same('escaped commas in a DN are handled', 'operator', $escaped['role']);

$noDefault = (new Vmbackup\RoleResolver([], 'nonsense'))->resolve([]);
same('an invalid default role degrades to viewer, never admin', 'viewer', $noDefault['role']);

$ignoreJunk = (new Vmbackup\RoleResolver(['A' => 'admin', 'B' => 'notarole'], 'viewer'))
    ->resolve(['B']);
same('an invalid mapped role is ignored', 'viewer', $ignoreJunk['role']);

// ===========================================================================
// LDAP URI composition
// ===========================================================================

same('bare host gets the default port', 'ldaps://dc01.example.local:636',
    Vmbackup\LdapAuthenticator::buildUri('dc01.example.local', 636, 'ldaps'));

same('a host that already has a port is not given a second one',
    'ldap://127.0.0.1:3389',
    Vmbackup\LdapAuthenticator::buildUri('127.0.0.1:3389', 389, 'none'));

same('a full URI is passed through unchanged', 'ldaps://dc01.example.local',
    Vmbackup\LdapAuthenticator::buildUri('ldaps://dc01.example.local', 636, 'ldaps'));

same('starttls uses the ldap scheme', 'ldap://dc01:389',
    Vmbackup\LdapAuthenticator::buildUri('dc01', 389, 'starttls'));

same('bracketed IPv6 with a port is respected', 'ldap://[2001:db8::1]:389',
    Vmbackup\LdapAuthenticator::buildUri('[2001:db8::1]:389', 389, 'none'));

same('bare IPv6 gets the port appended', 'ldap://2001:db8::1:389',
    Vmbackup\LdapAuthenticator::buildUri('2001:db8::1', 389, 'none'));

check('hostHasPort: host:port', Vmbackup\LdapAuthenticator::hostHasPort('dc01:389'));
check('hostHasPort: plain host', !Vmbackup\LdapAuthenticator::hostHasPort('dc01'));
check('hostHasPort: bracketed IPv6 with port', Vmbackup\LdapAuthenticator::hostHasPort('[::1]:389'));
check('hostHasPort: bare IPv6 has no port', !Vmbackup\LdapAuthenticator::hostHasPort('2001:db8::1'));

// ===========================================================================
// LdapAuthenticator configuration guards
// ===========================================================================

function ldap(array $overrides = []): Vmbackup\LdapAuthenticator
{
    $base = [
        'hosts' => ['dc01.example.local'],
        'port' => 636,
        'encryption' => 'ldaps',
        'base_dn' => 'DC=example,DC=local',
        'user_filter' => '(&(objectClass=user)(sAMAccountName={username}))',
    ];

    return new Vmbackup\LdapAuthenticator(array_merge($base, $overrides));
}

throws('plaintext LDAP is refused without an explicit opt-in', function (): void {
    ldap(['encryption' => 'none'])->authenticate('alice', 'pw');
}, 'clear text');

throws('a filter without {username} is refused', function (): void {
    ldap(['user_filter' => '(objectClass=user)'])->authenticate('alice', 'pw');
}, '{username}');

throws('a missing base_dn is refused', function (): void {
    ldap(['base_dn' => ''])->authenticate('alice', 'pw');
}, 'base_dn');

throws('no hosts is refused', function (): void {
    ldap(['hosts' => []])->authenticate('alice', 'pw');
}, 'No LDAP servers');

throws('bind_dn without a password file is refused', function (): void {
    ldap(['bind_dn' => 'CN=svc,DC=example,DC=local'])->authenticate('alice', 'pw');
}, 'bind_password_file');

// An empty password must never become an unauthenticated bind.
same('an empty password returns null before any connection', null,
    ldap()->authenticate('alice', ''));
same('an empty username returns null before any connection', null,
    ldap()->authenticate('', 'pw'));

// Active Directory rejects a bare sAMAccountName for a simple bind, so a user
// principal name is assembled from the base DN when no service account is set.
$upnOf = function (string $baseDn, string $username): string {
    $authenticator = ldap(['base_dn' => $baseDn]);
    $method = new ReflectionMethod(Vmbackup\LdapAuthenticator::class, 'upnFor');
    $method->setAccessible(true);
    return (string) $method->invoke($authenticator, $username);
};

same('a bare name gains the realm from the base DN', 'bkptest@lab.local',
    $upnOf('DC=lab,DC=local', 'bkptest'));
same('a multi-label base DN keeps every label', 'alice@corp.example.com',
    $upnOf('DC=corp,DC=example,DC=com', 'alice'));
same('a base DN with an OU is still parsed for DC labels', 'alice@example.local',
    $upnOf('OU=Staff,DC=example,DC=local', 'alice'));
same('an existing user@realm is left alone', 'alice@other.local',
    $upnOf('DC=lab,DC=local', 'alice@other.local'));
same('a DOMAIN\\user form is left alone', 'LAB\\alice',
    $upnOf('DC=lab,DC=local', 'LAB\\alice'));
same('a base DN with no DC labels falls back to the bare name', 'alice',
    $upnOf('O=example', 'alice'));

// People sign in with whatever their directory shows them. Only the bare
// sAMAccountName matches the default user_filter, so the other spellings have to
// be reduced to it — otherwise the bind succeeds and the login is still refused.
$lookupNamesOf = function (string $username): array {
    $authenticator = ldap();
    $method = new ReflectionMethod(Vmbackup\LdapAuthenticator::class, 'lookupNames');
    $method->setAccessible(true);
    return (array) $method->invoke($authenticator, $username);
};

same('a bare name is searched as-is', ['alice'], $lookupNamesOf('alice'));
same('a UPN is searched as typed, then by its local part',
    ['alice@realm.local', 'alice'], $lookupNamesOf('alice@realm.local'));
same('a DOMAIN\\user form is searched as typed, then by the account name',
    ['LAB\\alice', 'alice'], $lookupNamesOf('LAB\\alice'));
same('a DOMAIN\\user@realm oddity reduces all the way down',
    ['LAB\\alice@realm', 'alice@realm', 'alice'], $lookupNamesOf('LAB\\alice@realm'));
same('a trailing @ with no realm still offers the local part',
    ['alice@', 'alice'], $lookupNamesOf('alice@'));
same('an empty local part is never offered', ['@realm'], $lookupNamesOf('@realm'));
same('whitespace around a candidate is trimmed', ['alice'], $lookupNamesOf(' alice '));

// ===========================================================================
// Config validation
// ===========================================================================

function writeConfig(array $values): string
{
    $path = tempnam(sys_get_temp_dir(), 'vmbcfg') . '.php';
    file_put_contents($path, "<?php\nreturn " . var_export($values, true) . ";\n");

    return $path;
}

$minimal = [
    'api_base' => 'http://127.0.0.1:8088/api/v1',
    'database' => ['dsn' => 'mysql:host=127.0.0.1;dbname=vmbackup', 'user' => 'vmbackup'],
    'auth' => ['providers' => ['local']],
];

$path = writeConfig($minimal);
$config = Vmbackup\Config::load($path);
same('a minimal config loads', ['local'], $config->authProviders);
same('default role defaults to viewer', 'viewer', $config->authDefaultRole);
same('the DB password file has a default', '/etc/vmbackup/web-db.pass', $config->dbPasswordFile);
unlink($path);

$path = writeConfig([
    'api_base' => 'http://127.0.0.1:8088/api/v1',
    'database' => ['dsn' => 'mysql:host=REPLACE_WITH_HOST;dbname=x', 'user' => 'y'],
    'auth' => ['providers' => ['local']],
]);
same('an unedited placeholder DSN is rejected', true, (static function () use ($path): bool {
    try {
        Vmbackup\Config::load($path);
    } catch (Throwable $error) {
        return strpos($error->getMessage(), 'placeholder') !== false;
    }
    return false;
})());
unlink($path);

$path = writeConfig([
    'api_base' => 'http://127.0.0.1:8088/api/v1',
    'database' => ['dsn' => 'mysql:host=127.0.0.1;dbname=vmbackup', 'user' => 'vmbackup'],
    'auth' => [
        'providers' => ['local', 'ldap'],
        'ldap' => [
            'hosts' => ['dc01'],
            'base_dn' => 'DC=example,DC=local',
            'user_filter' => '(&(objectClass=user)(cn={username}))',
            'encryption' => 'none',
        ],
    ],
]);
same('ldap with encryption none and no opt-in is rejected at load time', true,
    (static function () use ($path): bool {
        try {
            Vmbackup\Config::load($path);
        } catch (Throwable $error) {
            return strpos($error->getMessage(), 'clear text') !== false;
        }
        return false;
    })());
unlink($path);

// ...and accepted once the operator explicitly opts in.
$path = writeConfig([
    'api_base' => 'http://127.0.0.1:8088/api/v1',
    'database' => ['dsn' => 'mysql:host=127.0.0.1;dbname=vmbackup', 'user' => 'vmbackup'],
    'auth' => [
        'providers' => ['local', 'ldap'],
        'ldap' => [
            'hosts' => ['dc01'],
            'base_dn' => 'DC=example,DC=local',
            'user_filter' => '(&(objectClass=user)(cn={username}))',
            'encryption' => 'none',
            'allow_plaintext' => true,
        ],
    ],
]);
same('plaintext LDAP is accepted with an explicit opt-in', true, (static function () use ($path): bool {
    try {
        return in_array('ldap', Vmbackup\Config::load($path)->authProviders, true);
    } catch (Throwable $error) {
        return false;
    }
})());
unlink($path);

$path = writeConfig(array_merge($minimal, ['auth' => ['providers' => ['local', 'radius']]]));
same('an unknown provider is rejected', true, (static function () use ($path): bool {
    try {
        Vmbackup\Config::load($path);
    } catch (Throwable $error) {
        return strpos($error->getMessage(), 'auth.providers') !== false;
    }
    return false;
})());
unlink($path);

$path = writeConfig(array_merge($minimal, ['auth' => ['default_role' => 'superuser']]));
same('an invalid default_role is rejected', true, (static function () use ($path): bool {
    try {
        Vmbackup\Config::load($path);
    } catch (Throwable $error) {
        return strpos($error->getMessage(), 'auth.default_role') !== false;
    }
    return false;
})());
unlink($path);

// The shipped example must be valid apart from its placeholders.
$example = dirname(__DIR__) . '/config/config.example.php';
check('the shipped example config exists', is_file($example));
check('the shipped example still carries its placeholders',
    strpos((string) file_get_contents($example), '__DB_DSN__') !== false);

// ===========================================================================
// Audit log action vocabulary
// ===========================================================================

foreach (['ACTION_LOGIN', 'ACTION_LOGOUT', 'ACTION_LOCKED', 'ACTION_BACKUP_START',
          'ACTION_BACKUP_CANCEL', 'ACTION_SETTINGS_VIEW'] as $constant) {
    check('AuditLog::' . $constant . ' is defined', defined('Vmbackup\\AuditLog::' . $constant));
}

// ===========================================================================
// VM table grouping: datacenter first, then cluster
// ===========================================================================

// The views call the helpers that normally live in the front controller.
if (!function_exists('e')) {
    function e(mixed $value): string
    {
        return htmlspecialchars((string) $value, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8');
    }
}
if (!function_exists('url')) {
    function url(string $route, array $params = []): string
    {
        return 'index.php?r=' . $route . ($params === [] ? '' : '&' . http_build_query($params));
    }
}
if (!function_exists('app_base_path')) {
    function app_base_path(): string
    {
        return '/vmbackup';
    }
}

/**
 * Render the VM table partial the way a controller would.
 *
 * @param array<int, array<string, mixed>> $vms
 */
function render_vm_table(array $vms, string $csrf = 'test-token'): string
{
    ob_start();
    include dirname(__DIR__) . '/src/Views/_vm_table.php';
    return (string) ob_get_clean();
}

/**
 * Reduce the rendered table to an ordered list of group and VM markers.
 *
 * @return array<int, string>
 */
function table_markers(string $html): array
{
    $markers = [];
    $pattern = '/<tr class="(group-dc|group-cluster)">(.*?)<\/tr>'
        . '|<input type="hidden" name="vm" value="([^"]*)">/s';

    preg_match_all($pattern, $html, $matches, PREG_SET_ORDER);
    foreach ($matches as $match) {
        $kind = $match[1] ?? '';
        if ($kind !== '') {
            $text = html_entity_decode(strip_tags($match[2]), ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8');
            $text = trim((string) preg_replace('/\s+/', ' ', $text));
            $markers[] = ($kind === 'group-dc' ? 'DC:' : 'CL:') . $text;
            continue;
        }
        if (($match[3] ?? '') !== '') {
            $markers[] = 'VM:' . $match[3];
        }
    }

    return $markers;
}

function vm_row(string $name, ?string $datacenter, ?string $cluster): array
{
    return [
        'name' => $name,
        'moid' => 'vm-1',
        'power_state' => 'poweredOn',
        'num_disks' => 1,
        'datacenter' => $datacenter,
        'cluster' => $cluster,
        'last_status' => null,
        'host' => 'esxi-1',
    ];
}

$groupFixture = [
    vm_row('vm-b1', 'DC-B', 'C1'),
    vm_row('vm-a1', 'DC-A', 'C1'),
    vm_row('vm-x', null, null),
];

/** A remote agent as GET /sites reports it. */
function site_row(string $name, string $hypervisor, array $records, array $kinds = ['capture'], array $extra = []): array
{
    return $extra + [
        'name' => $name, 'hypervisor' => $hypervisor, 'admitted' => true, 'stale' => false,
        'job_kinds' => $kinds,
        'vm_records' => array_map(static fn (string $vm): array => [
            'name' => $vm, 'newest_utc' => '2026-10-01T00:00:00Z', 'overdue' => false, 'never_captured' => false,
        ], $records),
        'schedules' => ['vms' => []],
    ];
}

/** Render the table with remote agents beside this appliance. */
function render_agent_table(array $vms, array $sites, array $extra = []): string
{
    $csrf = 'test-token';
    $canDispatch = $extra['canDispatch'] ?? true;
    $activeCaptures = $extra['activeCaptures'] ?? [];
    $protection = $extra['protection'] ?? null;
    $health = ['endpoint_host' => '198.51.100.77'];
    ob_start();
    include dirname(__DIR__) . '/src/Views/_vm_table.php';
    return (string) ob_get_clean();
}

// The manager is not an agent: its own vSphere VMs are never listed here.
same(
    'the manager lists no VMs of its own',
    [],
    table_markers(render_vm_table($groupFixture))
);

$agentSites = [
    site_row('ACME-PVE', 'kvm', ['10000']),
    site_row('ACME-DESK', 'hyperv', ['linux-hv01']),
    site_row('ACME-VMWARE', 'vmware', [], ['verify', 'storage']),
    site_row('NOT-ADMITTED', 'kvm', ['ghost'], ['capture'], ['admitted' => false]),
];
$agentHtml = render_agent_table([vm_row('w11', 'DC-A', 'C1')], $agentSites);
same(
    'every admitted agent gets the same kind of group, in name order',
    [
        'DC:Hyper-V ACME-DESK — 1 VM', 'VM:linux-hv01',
        'DC:Proxmox (KVM) ACME-PVE — 1 VM', 'VM:10000',
        'DC:vSphere ACME-VMWARE — 0 VMs',
    ],
    table_markers($agentHtml)
);
check('a remote agent backs up by dispatching a capture job',
    strpos($agentHtml, 'name="agent" value="ACME-PVE"') !== false
    && substr_count($agentHtml, 'name="kind" value="capture"') === 2);
check('nothing on the table starts a local job on the manager',
    strpos($agentHtml, 'action="index.php?r=job"') === false
    && strpos($agentHtml, 'w11') === false);
check('an agent with no capture path says so instead of offering a button',
    strpos($agentHtml, 'no capture path') !== false);
check('an agent this manager has not admitted is not listed',
    strpos($agentHtml, 'ghost') === false);

// Back up on a vSphere machine offers "Reset change tracking" (cbt_reset) only when its
// newest backup carried evidence that the tracking is broken (2026-10-22); otherwise hidden.
$evidence = ['Disk 3000: vSphere reports the whole thin disk on VMFS allocated, so this full read all of it'];
$resetHtml = render_agent_table([], [site_row('ACME-VMWARE', 'vmware', ['mail-01', 'w11', 'broken-1', 'broken-2'], ['capture'], [
    'capture_outcomes' => [
        'broken-1' => ['skipped' => [], 'notes' => [], 'cbt_evidence' => $evidence],
        'broken-2' => ['skipped' => [], 'notes' => [], 'cbt_evidence' => ['a', 'b']],
        'mail-01' => ['skipped' => [], 'notes' => [], 'cbt_evidence' => []],
    ]]),
    site_row('ACME-PVE', 'kvm', ['10000'], ['capture'], ['capture_outcomes' => [
        '10000' => ['skipped' => [], 'notes' => [], 'cbt_evidence' => ['a']]]])]);
check('only a vSphere machine with evidence carries a Reset change tracking tick, unticked',
    substr_count($resetHtml, 'name="cbt_reset" value="1"') === 2
    && strpos($resetHtml, 'Reset change tracking') !== false
    && strpos($resetHtml, 'name="cbt_reset" value="1" id="cbt-reset-') !== false
    && preg_match('/name="cbt_reset"[^>]*checked/', $resetHtml) === 0);
check('the evidence is shown beside the machine',
    strpos($resetHtml, 'Change tracking looks broken: Disk 3000: vSphere reports the whole thin disk') !== false
    && strpos($resetHtml, '(+1 more)') !== false);
check('each tick has its own id', preg_match_all('/id="(cbt-reset-[0-9a-f]{12})"/', $resetHtml, $resetIds) === 2
    && count(array_unique($resetIds[1])) === 2);
$noEvidence = render_agent_table([], [site_row('ACME-VMWARE', 'vmware', ['mail-01', 'w11'])]);
check('without evidence the tick stays hidden', strpos($noEvidence, 'cbt_reset') === false
    && strpos($noEvidence, 'Change tracking looks broken') === false);
$pveOnly = render_agent_table([], [site_row('ACME-PVE', 'kvm', ['10000'])]);
check('a machine on another hypervisor gets no reset tick', strpos($pveOnly, 'cbt_reset') === false);
$dispatchControllerSource = (string) file_get_contents(dirname(__DIR__) . '/src/Controllers/DispatchController.php');
check('the reset is sent as a full with cbt_reset, and audited as such',
    strpos($dispatchControllerSource, "['backup_type' => 'full', 'cbt_reset' => true]") !== false
    && strpos($dispatchControllerSource, "(full, reset change tracking)") !== false
    && strpos($dispatchControllerSource, "\$kind === 'capture' && \$this->postBool('cbt_reset')") !== false);

$noDispatch = render_agent_table([], [site_row('ACME-PVE', 'kvm', ['10000'])], ['canDispatch' => false]);
check('without permission to start work, a remote agent offers no Back up',
    strpos($noDispatch, 'value="capture"') === false);

$inFlight = render_agent_table([], [site_row('ACME-PVE', 'kvm', ['10000'])],
    ['activeCaptures' => ["ACME-PVE\0" . '10000' => 'running']]);
check('a capture already in flight is linked instead of offered twice',
    strpos($inFlight, 'value="capture"') === false
    && strpos($inFlight, 'capture running') !== false);

// A success that left part of the machine out is never shown as plain success.
$freshUtc = gmdate('Y-m-d\\TH:i:s\\Z', time() - 3600);
$freshRecord = static fn (string $vm): array => [
    'name' => $vm, 'newest_utc' => $freshUtc, 'overdue' => false, 'never_captured' => false,
];
/** GET /protection with the manager's verdict for each VM named. */
$verdictsFor = static fn (array $verdicts): array => ['vms' => array_map(
    static fn (string $vm, array $verdict): array => $verdict + ['name' => $vm, 'scheduled' => true, 'overdue' => false],
    array_keys($verdicts), array_values($verdicts))];
$skippedHtml = render_agent_table([], [site_row('ACME-DOCKER', 'docker', ['gitlab', 'registry'], ['capture'], [
    'vm_records' => [$freshRecord('gitlab'), $freshRecord('registry')],
    'capture_outcomes' => [
        'gitlab' => ['skipped' => ['volume pgdata: not on the host'], 'notes' => ['a live copy']],
        'registry' => ['skipped' => [], 'notes' => ['files changed while they were read']],
    ],
])], ['protection' => $verdictsFor(['gitlab' => [], 'registry' => []])]);
check('a capture that skipped something has its own status and says what',
    strpos($skippedHtml, '>skipped something<') !== false
    && strpos($skippedHtml, 'Not in the backup: volume pgdata: not on the host') !== false);
check('notes alone leave a machine on time, and are counted beside it',
    substr_count($skippedHtml, '>on time<') === 1
    && strpos($skippedHtml, '1 note from the last backup') !== false);

// "On time" is the manager's verdict, the one its overdue alarm reads (review,
// 2026-11-09: month-old backups of unscheduled VMs, and of a frozen site's VM,
// all showed "on time").
$scheduleSites = [
    site_row('ACME-DOCKER', 'docker', [], ['capture'], ['vm_records' => [
        $freshRecord('fresh'), $freshRecord('loose'), $freshRecord('paused'),
        ['name' => 'old', 'newest_utc' => '2026-10-01T00:00:00Z', 'overdue' => false, 'never_captured' => false],
    ]]),
    site_row('ACME-PVE', 'kvm', ['10000'], ['capture'], ['state' => 'frozen']),
];
$scheduleList = $verdictsFor([
    'fresh' => [], 'old' => ['overdue' => true], 'paused' => ['scheduled' => false],
    // The manager calls a frozen site's VM unscheduled; the table says why.
    '10000' => ['scheduled' => false],
]);
$statusOf = static function (string $html, string $vm): string {
    return preg_match('/>' . preg_quote($vm, '/') . '<\/a>.*?<span class="badge [^"]*">([^<]*)</s', $html, $m) === 1
        ? $m[1] : '';
};
$scheduledHtml = render_agent_table([], $scheduleSites, ['protection' => $scheduleList]);
same('a VM is on time, overdue, unscheduled or on a frozen site, as the manager judges it',
    ['fresh' => 'on time', 'old' => 'overdue', 'loose' => 'no schedule', 'paused' => 'no schedule', '10000' => 'site frozen'],
    ['fresh' => $statusOf($scheduledHtml, 'fresh'), 'old' => $statusOf($scheduledHtml, 'old'),
     'loose' => $statusOf($scheduledHtml, 'loose'), 'paused' => $statusOf($scheduledHtml, 'paused'),
     '10000' => $statusOf($scheduledHtml, '10000')]);
// A new schedule's VM is in no report until its first backup (a report lists the
// agent's repository): the manager's verdict gives it a row with Back up (install
// recording, 2026-11-10: "No virtual machines reported." after scheduling web01).
$firstHtml = render_agent_table([], [site_row('KVM-DEMO', 'libvirt', [])], ['protection' => $verdictsFor([
    'web01' => ['agent' => 'KVM-DEMO', 'never_backed_up' => true],
    'db01' => ['agent' => 'KVM-DEMO', 'never_backed_up' => true, 'overdue' => true],
    'elsewhere' => ['agent' => 'ACME-DOCKER', 'never_backed_up' => true],
    'unscheduled' => ['agent' => 'KVM-DEMO', 'scheduled' => false],
])]);
same('a scheduled VM not yet captured is listed under its agent, with Back up',
    ['DC:KVM (libvirt) KVM-DEMO — 2 VMs', 'VM:db01', 'VM:web01'],
    table_markers(str_replace('&mdash;', '—', $firstHtml)));
same('its status: no backup yet, or never captured once it is late',
    ['web01' => 'no backup yet', 'db01' => 'never captured'],
    ['web01' => $statusOf($firstHtml, 'web01'), 'db01' => $statusOf($firstHtml, 'db01')]);
check('no "No virtual machines reported." beside them',
    strpos($firstHtml, 'No virtual machines reported.') === false);
$unknownSchedulesHtml = render_agent_table([], $scheduleSites);
check('without the manager\'s verdicts nothing is called on time or unscheduled',
    strpos($unknownSchedulesHtml, '>on time<') === false
    && strpos($unknownSchedulesHtml, '>no schedule<') === false
    && strpos($unknownSchedulesHtml, '>site frozen<') !== false);


// ===========================================================================
// Repository "on disk" reporting
// ===========================================================================

same('Format::row returns the array when present', ['a' => 1], \Vmbackup\Format::row(['totals' => ['a' => 1]], 'totals'));
same('Format::row returns [] when absent', [], \Vmbackup\Format::row([], 'totals'));
same('Format::row returns [] when not an array', [], \Vmbackup\Format::row(['totals' => 'nope'], 'totals'));

/**
 * Render the repository view the way its controller would.
 *
 * @param array<int, array<string, mixed>> $vms one entry per VM, as /repository/latest returns
 * @param array<string, mixed> $totals
 */
function render_repository(array $vms, array $totals = [], array $overrides = []): string
{
    $vm = $overrides['vm'] ?? '';
    $vmOptions = [];
    $error = $overrides['error'] ?? null;
    $removals = $overrides['removals'] ?? [];
    $canDelete = $overrides['canDelete'] ?? true;
    $canRestore = $overrides['canRestore'] ?? true;
    $canRetention = $overrides['canRetention'] ?? true;
    $sites = $overrides['sites'] ?? [];
    $deleteWord = 'DELETE';
    $csrf = 'csrf-token';
    ob_start();
    include dirname(__DIR__) . '/src/Views/repository.php';
    return (string) ob_get_clean();
}

function backup_row(?int $onDisk, int $virtual, array $overrides = []): array
{
    return array_merge([
        'job_id' => 'abc123',
        'vm' => 'w11',
        'moid' => 'vm-29',
        'status' => 'success',
        'backup_type' => 'full',
        'trigger' => 'schedule',
        'finished_utc' => '2026-09-13T02:55:19Z',
        'created_utc' => '2026-09-13T02:47:00Z',
        'total_bytes' => $virtual,
        'on_disk_bytes' => $onDisk,
        'disk_count' => 1,
        'disks' => [[
            'key' => '2000',
            'label' => 'Hard disk 1',
            'digest' => str_repeat('a', 64),
            'size_bytes' => $virtual,
            'allocated_bytes' => $onDisk,
            'backup_type' => 'full',
        ]],
    ], $overrides);
}

/**
 * One VM's entry, shaped the way /repository/latest returns it.
 *
 * The chain defaults to the one image a full needs — itself — which is the
 * ordinary case: the interesting shapes (longer chains, older backups, a chain
 * that cannot be resolved) are what the caller passes in.
 *
 * @param array<string, mixed> $latest
 * @param array<string, mixed> $overrides
 */
function repo_group(array $latest, array $overrides = []): array
{
    $jobId = (string) ($latest['job_id'] ?? 'abc123');
    $chain = $overrides['chain'] ?? [[
        'image' => '/repo/w11/' . $jobId . '.raw',
        'name' => $jobId . '.raw',
        'job_id' => $jobId,
        'created_utc' => $latest['created_utc'] ?? '2026-09-13T02:47:00Z',
        'backup_type' => $latest['backup_type'] ?? 'full',
        'key' => '2000',
        'label' => 'Hard disk 1',
        'size_bytes' => $latest['total_bytes'] ?? 0,
        'changed_bytes' => null,
        'digest' => str_repeat('a', 64),
        'hash_kind' => 'blake2b-sparse',
        'allocated_bytes' => $latest['on_disk_bytes'] ?? 0,
    ]];
    unset($overrides['chain']);

    return array_merge([
        'vm' => $latest['vm'] ?? 'w11',
        'moid' => $latest['moid'] ?? 'vm-29',
        'latest' => $latest,
        'chain' => $chain,
        'chain_unresolved' => [],
        'others' => [],
        'others_count' => 0,
        'retained' => [
            'count' => 1,
            'total_bytes' => $latest['total_bytes'] ?? 0,
            'on_disk_bytes' => $latest['on_disk_bytes'] ?? 0,
        ],
        // The appliance-wide default is 0 in production, which keeps
        // everything; a group that does not say otherwise follows it.
        'retention' => [
            'override' => null,
            'keep_last' => 0,
            'default_keep_last' => 0,
            'source' => 'default',
        ],
    ], $overrides);
}

/** The repository-wide totals line. */
function repo_totals(int $capacity, int $onDisk, int $vms = 1): array
{
    return [
        'vm_count' => $vms,
        'retained_count' => $vms,
        'total_bytes' => $capacity,
        'on_disk_bytes' => $onDisk,
    ];
}

$GiB = 1024 ** 3;

$sparse = render_repository(
    [repo_group(backup_row(2 * $GiB, 120 * $GiB))],
    repo_totals(120 * $GiB, 2 * $GiB)
);

// An unreadable image (already pruned) is unknown, not zero-sized, so it must
// not claim the backup occupies nothing.
$unknown = render_repository(
    [repo_group(backup_row(null, 120 * $GiB))],
    repo_totals(120 * $GiB, 0)
);



// ===========================================================================
// The hypervisor icon left of each agent's name on the Agents page
// ===========================================================================

function render_hypervisor_icon(mixed $kind): string
{
    $hypervisor = $kind;
    ob_start();
    include dirname(__DIR__) . '/src/Views/_hypervisor_icon.php';
    return (string) ob_get_clean();
}

foreach (['vmware' => 'vSphere', 'hyperv' => 'Hyper-V', 'kvm' => 'Proxmox (KVM)',
          'libvirt' => 'KVM (libvirt)', 'docker' => 'Docker', 'windows' => 'Windows computers'] as $hvKind => $hvLabel) {
    same("hypervisorLabel names $hvKind as $hvLabel", $hvLabel, \Vmbackup\Format::hypervisorLabel($hvKind));
    $hvSvg = render_hypervisor_icon($hvKind);
    check("the $hvKind icon has its own tint", strpos($hvSvg, "hv-icon-$hvKind") !== false);
    check("the $hvKind icon is named for screen readers and on hover",
        strpos($hvSvg, 'aria-label="' . $hvLabel . '"') !== false
        && strpos($hvSvg, '<title>' . $hvLabel . '</title>') !== false);
}
same('an agent declares its hypervisor in any case', 'hyperv', \Vmbackup\Format::hypervisorKind(' HyperV '));
// Each kind is its own shape, not one glyph in four colours.
$hvShapes = array_map(static fn ($k) => preg_replace('/<title>.*?<\/title>|class="[^"]*"|aria-label="[^"]*"/', '',
    render_hypervisor_icon($k)), ['vmware', 'hyperv', 'kvm', 'libvirt', 'docker', 'windows', null]);
same('every kind has a different shape', 7, count(array_unique($hvShapes)));
$hvUnknown = render_hypervisor_icon('xen');
check('an unknown hypervisor gets the question mark, not another kind\'s picture',
    strpos($hvUnknown, 'hv-icon-unknown') !== false);
check('an unknown hypervisor keeps the name it declared', strpos($hvUnknown, 'aria-label="xen"') !== false);
check('an agent that has not said is named as unknown',
    strpos(render_hypervisor_icon(null), 'aria-label="Unknown hypervisor"') !== false);
$agentsPage = (string) file_get_contents(dirname(__DIR__) . '/src/Views/sites.php');
check('the Agents page puts the icon before the agent\'s name',
    preg_match("#_hypervisor_icon\.php'; \?>\s*<strong><\?= e\(\\\$name\) \?></strong>#", $agentsPage) === 1);
check('the Agents page heads the column Agent', strpos($agentsPage, '<th>Agent</th>') !== false);

// ===========================================================================


// ===========================================================================
// Collapsible datacenter / cluster groups
// ===========================================================================

$collapsible = render_agent_table([vm_row('vm-a1', 'DC-A', 'C1')], [
    site_row('ACME-DESK', 'hyperv', ['linux-hv01']),
    site_row('ACME-PVE', 'kvm', ['10000']),
]);

check('group headers are toggle buttons', substr_count($collapsible, 'class="group-toggle') === 2);
check('each agent group on the Dashboard carries its hypervisor icon',
    strpos($collapsible, 'hv-icon-hyperv') !== false && strpos($collapsible, 'hv-icon-kvm') !== false);
check('the icon is named, so the old text badge is not missed',
    strpos($collapsible, 'aria-label="Proxmox (KVM)"') !== false
    && strpos($collapsible, 'class="badge badge-kvm"') === false);
check('the table is marked for the grouping script',
    strpos($collapsible, 'data-grouping=') !== false);
check('the grouping script is inlined after the table',
    strpos($collapsible, 'vmbackup.groups.v1') !== false);
check('every toggle starts expanded in the served markup',
    substr_count($collapsible, 'aria-expanded="true"') === 2);
check('toggles carry a keyboard-accessible element',
    strpos($collapsible, '<button type="button" class="group-toggle') !== false);
same('an agent key is namespaced', true,
    strpos($collapsible, 'data-group-key="agent|ACME-DESK"') !== false
    && strpos($collapsible, 'data-group-key="agent|ACME-PVE"') !== false);

// Names come from agents' reports, so they must be escaped rather than
// trusted, and escaped rather than dropped.
$hostile = render_agent_table([], [site_row('S"<b>', 'kvm', ['vm"<script>', 'C&1'])]);
check('a hostile VM name never appears unescaped',
    strpos($hostile, 'vm"<script>') === false);
check('a hostile VM name is escaped, not dropped',
    strpos($hostile, 'vm&quot;&lt;script&gt;') !== false);
check('an ampersand in a VM name is escaped', strpos($hostile, 'C&amp;1') !== false);
check('a hostile agent name is escaped',
    strpos($hostile, 'S"<b>') === false && strpos($hostile, 'S&quot;&lt;b&gt;') !== false);


// What the guest's agent was doing at capture belongs on the row, because it is
// the difference between "not checked yet" and "cannot ever be checked".
$silentAgent = render_repository([
    repo_group(backup_row(1024, 2048, [
        'guest_agent_status' => 'silent',
        'guest_agent_detail' => 'agent ping failed on the running guest',
    ])),
], repo_totals(2048, 1024));

$answeringAgent = render_repository([
    repo_group(backup_row(1024, 2048, ['guest_agent_status' => 'answering'])),
], repo_totals(2048, 1024));

$unknownAgent = render_repository([repo_group(backup_row(1024, 2048))],
    repo_totals(2048, 1024));

// The page shows one card per VM and answers "what is newest?" before anything
// else, because that is what somebody opening this page is looking for.
$oneVm = render_repository([repo_group(backup_row(1024, 2048))], repo_totals(2048, 1024));

$twoVms = render_repository(
    [
        repo_group(backup_row(1024, 2048)),
        repo_group(backup_row(2048, 4096, ['job_id' => 'def456', 'vm' => 'w12'])),
    ],
    repo_totals(6144, 3072, 2)
);

// The dependency chain is the answer to "what would a restore need?", so it is
// folded directly under the newest backup rather than listed as more rows.
$chainImages = [
    [
        'image' => '/repo/w11/full.raw', 'name' => 'full.raw', 'job_id' => 'full',
        'created_utc' => '2026-09-15T06:00:00Z', 'backup_type' => 'full',
        'key' => '2000', 'label' => 'Hard disk 1', 'size_bytes' => 2048,
        'changed_bytes' => null, 'digest' => str_repeat('b', 64),
        'hash_kind' => 'blake2b-sparse', 'allocated_bytes' => 1024,
    ],
    [
        'image' => '/repo/w11/inc.raw', 'name' => 'inc.raw', 'job_id' => 'inc',
        'created_utc' => '2026-09-17T06:00:00Z', 'backup_type' => 'incremental',
        'key' => '2000', 'label' => 'Hard disk 1', 'size_bytes' => 2048,
        'changed_bytes' => 512, 'digest' => str_repeat('c', 64),
        'hash_kind' => 'blake2b-sparse', 'allocated_bytes' => 512,
    ],
];
$withChain = render_repository(
    [repo_group(
        backup_row(512, 2048, ['job_id' => 'inc', 'backup_type' => 'incremental']),
        ['chain' => $chainImages]
    )],
    repo_totals(2048, 1536)
);

// A lone full is not a "chain of one" to be puzzled over.
$fullOnly = render_repository([repo_group(backup_row(1024, 2048))], repo_totals(2048, 1024));
check('a VM with nothing older shows no history table',
    strpos($fullOnly, '<details class="others">') === false);

// A chain that cannot be resolved is the one thing on this page that must not
// be quiet: it means this backup cannot be restored.
$broken = render_repository(
    [repo_group(
        backup_row(1024, 2048, ['backup_type' => 'incremental']),
        [
            'chain' => [],
            'chain_unresolved' => [
                ['key' => '2000', 'label' => 'Hard disk 1', 'image' => 'inc.raw'],
            ],
        ]
    )],
    repo_totals(2048, 1024)
);

// Everything retained that the newest backup does not depend on stays
// reachable: it is a restore point in its own right.
$older = backup_row(2048, 4096, [
    'job_id' => 'deadbeefcafe',
    'backup_type' => 'full',
    'finished_utc' => '2026-09-12T21:41:58Z',
]);
$withOlder = render_repository(
    [repo_group(backup_row(1024, 2048), ['others' => [$older], 'others_count' => 1])],
    repo_totals(6144, 3072)
);

// The cap is reported rather than silently applied.
$capped = render_repository(
    [repo_group(
        backup_row(1024, 2048),
        ['others' => [$older], 'others_count' => 12]
    )],
    repo_totals(2048, 1024)
);

// Retention is the policy behind "retained here", and the page is where an
// operator notices the list growing, so the policy is stated there and can be
// changed there — through the same route and the same capability as the VM page.
$inherit = render_repository([repo_group(backup_row(1024, 2048))], repo_totals(2048, 1024));

$override = render_repository(
    [repo_group(backup_row(1024, 2048), ['retention' => [
        'override' => 3, 'keep_last' => 3, 'default_keep_last' => 0, 'source' => 'override',
    ]])],
    repo_totals(2048, 1024)
);

$oneChain = render_repository(
    [repo_group(backup_row(1024, 2048), ['retention' => [
        'override' => 1, 'keep_last' => 1, 'default_keep_last' => 0, 'source' => 'override',
    ]])],
    repo_totals(2048, 1024)
);

// The form posts to the route that already exists, and says where to come back
// to: a retention change made from the repository must not throw the operator
// onto the VM page mid-sweep.
$retentionForm = render_repository(
    [repo_group(backup_row(1024, 2048), ['retention' => [
        'override' => 3, 'keep_last' => 3, 'default_keep_last' => 0, 'source' => 'override',
    ]])],
    repo_totals(2048, 1024)
);

$noOverrideForm = render_repository([repo_group(backup_row(1024, 2048))], repo_totals(2048, 1024));
check('a VM following the default is not offered a clear button',
    strpos($noOverrideForm, 'name="clear"') === false);

// A filtered view must come back filtered, or the operator loses their place.
$filtered = render_repository(
    [repo_group(backup_row(1024, 2048))],
    repo_totals(2048, 1024),
    ['vm' => 'w11']
);

// A viewer cannot change retention (the POST is capability-gated), so the form
// is not offered.
$viewerRetention = render_repository(
    [repo_group(backup_row(1024, 2048))],
    repo_totals(2048, 1024),
    ['canRetention' => false]
);
check('a viewer is not offered the retention control',
    strpos($viewerRetention, 'r=vm.retention') === false);

// Deleting a backup is irreversible, so it is behind a typed word and is
// recorded against the signed-in name — a backup deleted here and one that
// vanished must not look the same afterwards.
$repoHtml = render_repository(
    [repo_group(backup_row(1024, 2048))],
    repo_totals(2048, 1024)
);

$noDelete = render_repository(
    [repo_group(backup_row(1024, 2048))],
    repo_totals(2048, 1024),
    ['canDelete' => false]
);
check('a viewer is not offered the delete control',
    strpos($noDelete, 'repository.delete') === false);

$noRestore = render_repository(
    [repo_group(backup_row(1024, 2048))],
    repo_totals(2048, 1024),
    ['canRestore' => false]
);

// Capability: deleting a backup is at least as sensitive as making one.
$capabilities = (new ReflectionClass(Vmbackup\Auth::class))->getConstant('CAPABILITIES');
check('an admin can delete a backup',
    in_array('backup.delete', $capabilities['admin'], true));
check('an operator can delete a backup',
    in_array('backup.delete', $capabilities['operator'], true));
check('a viewer cannot delete a backup',
    !in_array('backup.delete', $capabilities['viewer'], true));

// A removal is recorded so a planned prune and a disappearance can be told
// apart. This is where that record is actually seen.
$noRemovals = render_repository(
    [repo_group(backup_row(1024, 2048))],
    repo_totals(2048, 1024)
);
check('no removal section when nothing was removed',
    strpos($noRemovals, 'class="card removals"') === false);

$withRemovals = render_repository(
    [repo_group(backup_row(1024, 2048))],
    repo_totals(2048, 1024),
    ['removals' => [[
        'job_id' => 'deadbeefcafe', 'vm' => 'w11', 'disk_key' => '2000',
        'image' => '/repo/w11/x-disk2000.raw', 'name' => 'x-disk2000.raw',
        // The guest's disk is 1 MiB apparent; what the delete actually freed is
        // 64 KiB. The table must show the second, not the first.
        'size_bytes' => 1048576, 'removed_bytes' => 65536,
        'backup_type' => 'full',
        'backup_created_utc' => '2026-09-12T21:41:58Z',
        'removed_utc' => '2026-09-14T10:00:00Z',
        'removed_reason' => 'retention', 'removed_by' => 'retention',
    ]]]
);
check('the removal section appears when there is a record',
    strpos($withRemovals, 'class="card removals"') !== false);
check('the removal count is shown',
    strpos($withRemovals, 'Recently removed (1)') !== false);
check('the reason is shown', strpos($withRemovals, 'retention') !== false);
check('who removed it is shown', strpos($withRemovals, '>retention<') !== false);
check('the space freed is shown, not the size of the guest disk',
    strpos($withRemovals, '64 KiB') !== false);
check('the guest disk size is not passed off as space freed',
    strpos($withRemovals, '1.0 MiB') === false && strpos($withRemovals, '1 MiB') === false);
check('the column says Freed rather than Size',
    strpos($withRemovals, '<th title="Space returned to the filesystem') !== false);
check('the page explains that an unrecorded loss is the real alarm',
    strpos($withRemovals, 'without') !== false
    && strpos($withRemovals, 'vmbackup verify') !== false);
check('the section is collapsed by default',
    strpos($withRemovals, '<details class="card removals">') !== false);

// The capability itself.
$capabilities = (new ReflectionClass(Vmbackup\Auth::class))->getConstant('CAPABILITIES');
check('an operator can start a restore',
    in_array('restore.start', $capabilities['operator'], true));
check('an admin can start a restore',
    in_array('restore.start', $capabilities['admin'], true));
check('a viewer cannot start a restore',
    !in_array('restore.start', $capabilities['viewer'], true));

// The route has to exist, or that form 404s. This reads the route table rather
// than the framework, which is what the restore form test does too.
$indexSource = (string) file_get_contents(dirname(__DIR__) . '/public/index.php');

// ===========================================================================
// Storage: choosing where backups go
// ===========================================================================

function storage_state(array $overrides = []): array
{
    return array_merge([
        'target' => null,
        'mode' => null,
        'source' => null,
        'mount_point' => null,
        'repository' => '/backup-local/repository',
        'default_repository' => '/backup-local/repository',
        'appliance_mounted' => false,
        'mounted' => true,
        'writable' => true,
        'free_bytes' => 100 * 1024 ** 3,
        'total_bytes' => 350 * 1024 ** 3,
        'marker' => null,
        'problems' => [],
        'images_outside' => 0,
    ], $overrides);
}

function render_storage(array $overrides = []): string
{
    $datastores = [[
        'name' => 'lab_storage',
        'server' => '10.20.30.2',
        'export' => '/lab_storage',
        'free_bytes' => 1024 ** 4,
        'capacity_bytes' => 5 * 1024 ** 4,
        'mounted' => false,
    ]];

    // Built into the defaults, not assigned first: extract() with EXTR_SKIP
    // would otherwise keep the local value and quietly ignore an override.
    $data = array_merge([
        'state' => storage_state(),
        'error' => null,
        'datastores' => $datastores,
        'datastoresError' => null,
        'canManageStorage' => true,
        'csrf' => 'test-token',
        // No growth report by default: the card is additive, so the tests that
        // predate it keep rendering the page they were written against.
        'growth' => null,
        // Site storage is additive in the same way: with no sites configured the
        // section says so, and every test written before it still sees the page
        // it was written against.
        'sites' => [],
        'sitesError' => null,
        'siteStorage' => [],
        'siteStorageErrors' => [],
        'selectedSite' => '',
    ], $overrides);

    extract($data, EXTR_SKIP);
    ob_start();
    include dirname(__DIR__) . '/src/Views/storage.php';
    return (string) ob_get_clean();
}

$storageHtml = render_storage();
// The manager backs up no machines (TODO P27): the Storage page is the agents'
// storage, and where the manager keeps its own backup is a card on Settings.
check('the storage page no longer offers a place for the manager to back machines up to',
    strpos($storageHtml, 'Where backups should go') === false && strpos($storageHtml, 'A datastore vCenter knows') === false
    && strpos($storageHtml, 'Staging') === false && strpos($storageHtml, 'What changing this does') === false);
check('the storage page says where the manager keeps its own backup instead',
    strpos($storageHtml, 'r=settings') !== false && strpos($storageHtml, '#backup-target') !== false);

/** The Settings card: where the appliance backup is kept. */
function render_backup_target(array $overrides = []): string
{
    $data = array_merge(['storageState' => storage_state(), 'storageError' => null,
                         'canManageStorage' => true, 'csrf' => 'test-token'], $overrides);
    extract($data, EXTR_SKIP);
    ob_start();
    include dirname(__DIR__) . '/src/Views/_backup_target.php';
    return (string) ob_get_clean();
}
$targetHtml = render_backup_target(['inContainer' => false]);
check('the backup target card shows the repository, and that no share is chosen yet',
    strpos($targetHtml, '/backup-local/repository') !== false && strpos($targetHtml, 'no share chosen') !== false);
check('it offers an NFS location and a share mounted by hand, and no datastore',
    strpos($targetHtml, 'name="nfs_uri"') !== false && strpos($targetHtml, 'name="path"') !== false
    && substr_count($targetHtml, 'name="mode"') === 2 && strpos($targetHtml, 'datastore') === false);
preg_match_all('/<form[^>]*method="post"[^>]*action="([^"]*)"/i', $targetHtml, $targetForms);
check('its forms post to the storage route', count($targetForms[1]) === 2
    && count(array_filter($targetForms[1], static fn ($a) => strpos($a, 'r=storage') !== false)) === 2);
$targetChosenHtml = render_backup_target(['inContainer' => false, 'storageState' => storage_state([
    'target' => ['mode' => 'nfs', 'mount_point' => '/mnt/vmbackup/nas', 'appliance_mounted' => true],
    'mode' => 'nfs', 'source' => 'nfs nas.example:/backups', 'mount_point' => '/mnt/vmbackup/nas',
    'repository' => '/mnt/vmbackup/nas/repository', 'appliance_mounted' => true,
])]);
check('a chosen share is shown with who mounted it, and can be mounted again or given back',
    strpos($targetChosenHtml, '/mnt/vmbackup/nas/repository') !== false && strpos($targetChosenHtml, 'by the appliance') !== false
    && strpos($targetChosenHtml, 'value="remount"') !== false && strpos($targetChosenHtml, 'value="clear"') !== false);
$targetBrokenHtml = render_backup_target(['inContainer' => false, 'storageState' => storage_state([
    'mounted' => false, 'writable' => false, 'problems' => ['/mnt/vmbackup/nas is not mounted'],
])]);
check('a share that cannot be written says the appliance backup waits for it',
    strpos($targetBrokenHtml, 'cannot be written to') !== false && strpos($targetBrokenHtml, 'appliance backup will not run') !== false);
$targetReadOnlyHtml = render_backup_target(['canManageStorage' => false, 'inContainer' => false]);
check('without the capability nothing can be submitted, and the card says why',
    strpos($targetReadOnlyHtml, 'type="submit"') === false && strpos($targetReadOnlyHtml, 'storage.manage') !== false);
$targetContainerHtml = render_backup_target(['inContainer' => true, 'storageState' => storage_state([
    'target' => ['mode' => 'nfs'], 'source' => 'nfs x:/y', 'mount_point' => '/mnt/vmbackup/x', 'appliance_mounted' => true])]);
check('in a container (the Docker install) no share is offered: its backup is backup.sh on the host',
    strpos($targetContainerHtml, 'deploy/container/backup.sh') !== false
    && strpos($targetContainerHtml, '<form') === false);
$settingsSource = (string) file_get_contents(dirname(__DIR__) . '/src/Views/settings.php');
check('the card is on Settings, after the appliance backup',
    strpos($settingsSource, "include __DIR__ . '/_backup_target.php'") !== false);
$storageControllerSource = (string) file_get_contents(dirname(__DIR__) . '/src/Controllers/StorageController.php');
check('the storage controller no longer lists datastores, and its target actions come back to Settings',
    strpos($storageControllerSource, '/storage/datastores') === false && strpos($storageControllerSource, "'datastore'") === false
    && substr_count($storageControllerSource, "url('settings') . '#backup-target'") >= 6);

$indexSource = (string) file_get_contents(dirname(__DIR__) . '/public/index.php');
check('the storage route is registered',
    strpos($indexSource, "'storage'") !== false);

// ===========================================================================
// Growth trend and the "full by" projection
// ===========================================================================

/** A /repository/growth payload, shaped the way the backend returns it. */
function growth_report(array $overrides = []): array
{
    $GiB = 1024 ** 3;

    return array_merge([
        'window_days' => 14,
        'days_observed' => 3,
        'from_utc' => '2026-09-18',
        'added_bytes' => 3 * $GiB,
        'freed_bytes' => $GiB,
        'net_bytes' => 2 * $GiB,
        'bytes_per_day' => (int) ((2 * $GiB) / 3),
        'free_bytes' => 963 * $GiB,
        'readable' => 1,
        'sufficient' => 1,
        'days_to_full' => 55,
        'full_by_utc' => '2026-11-14T14:12:04Z',
        'series' => [
            ['day' => '2026-09-18', 'added_bytes' => $GiB, 'freed_bytes' => 0, 'net_bytes' => $GiB],
            ['day' => '2026-09-19', 'added_bytes' => 0, 'freed_bytes' => $GiB, 'net_bytes' => -$GiB],
            ['day' => '2026-09-20', 'added_bytes' => 2 * $GiB, 'freed_bytes' => 0, 'net_bytes' => 2 * $GiB],
        ],
    ], $overrides);
}

$growthHtml = render_storage(['growth' => growth_report()]);

// A repository that is emptying is not going to fill, and must not be given a
// date: "-40 days" is not a projection.
$shrinkingHtml = render_storage(['growth' => growth_report([
    'bytes_per_day' => -1024, 'net_bytes' => -3072,
    'days_to_full' => -1, 'full_by_utc' => '',
])]);

$thinHistoryHtml = render_storage(['growth' => growth_report([
    'days_observed' => 1, 'sufficient' => 0,
    'days_to_full' => -1, 'full_by_utc' => '', 'series' => [],
])]);

$unreadableGrowth = render_storage(['growth' => growth_report([
    'readable' => 0, 'free_bytes' => 0, 'days_to_full' => -1, 'full_by_utc' => '',
])]);

$noGrowth = render_storage();
check('no growth report means no card',
    strpos($noGrowth, 'Repository growth') === false);

/**
 * Render the dashboard the way its controller would.
 *
 * @param array<string, mixed> $overrides
 */
function render_dashboard(array $overrides = []): string
{
    $data = array_merge([
        'health' => [
            'status' => 'ok', 'version' => '0.1.0', 'config_ok' => true,
            'worker_busy' => false, 'queue_depth' => 0,
            'endpoint_host' => '198.51.100.77', 'endpoint_kind' => 'vcenter',
            'endpoint_type' => 'vcenter',
        ],
        'healthError' => null,
        'healthStatus' => 'ok',
        'configOk' => true,
        'vms' => [],
        'vmCount' => 0,
        'vmsError' => null,
        'vmsEsxi' => false,
        'jobs' => [],
        'jobsError' => null,
        'growth' => null,
        'protection' => null,
        'protectionError' => null,
    ], $overrides);

    extract($data, EXTR_SKIP);
    ob_start();
    include dirname(__DIR__) . '/src/Views/dashboard.php';
    return (string) ob_get_clean();
}

// The dashboard is where a looming full volume is worth noticing, so a
// projection appears there as one line — and only when there is one, because
// "no projection" is not news.
$dashGrowth = render_dashboard(['growth' => growth_report()]);

$dashNoProjection = render_dashboard(['growth' => growth_report(['days_to_full' => -1])]);
check('a repository with no projection adds no dashboard line',
    strpos($dashNoProjection, 'projected full in') === false);

$dashNoGrowth = render_dashboard();
check('a manager with a vCenter shows the vCenter row',
    strpos($dashNoGrowth, 'vCenter (snapshot check)') !== false);
// A KVM release manager has no vsphere section: the row would show a dash and
// "auto", which reads as a vCenter that cannot be reached (walk-through, 10-22).
$dashNoVcenter = render_dashboard(['health' => [
    'status' => 'ok', 'version' => '0.1.1', 'config_ok' => true, 'vsphere_configured' => false,
    'endpoint_host' => '', 'endpoint_kind' => 'auto', 'endpoint_type' => null,
]]);
check('a manager with no vCenter leaves the vCenter row out',
    strpos($dashNoVcenter, 'vCenter (snapshot check)') === false && strpos($dashNoVcenter, 'Version') !== false);
check('no growth report at all adds no dashboard line',
    strpos($dashNoGrowth, 'projected full in') === false);

// Protection: whether each VM's newest backup restores from disk, and what is
// wrong at each site. On 2026-10-01 two VMs showed "success" with nothing
// restorable behind it, and three sites were stale for a week unnoticed.
$protectionHealthy = [
    'summary' => ['vms_unrestorable' => 0],
    'vms' => [['name' => 'w11', 'restorable' => true, 'no_restorable_backup' => false]],
    'sites' => ['count' => 3, 'stale' => 0, 'problems' => []],
];
$dashOk = render_dashboard(['protection' => $protectionHealthy]);
check('a fully restorable estate says so on the dashboard',
    strpos($dashOk, 'All clear.') !== false
    && strpos($dashOk, '1 VM restores from its newest backup on this appliance; all 3 remote sites are reporting') !== false);
// A KVM install: its backups are on its agent, so this appliance's own count is 0 (2026-11-12:
// "Everything restorable. 0 VM(s) restore from their newest backup" read as nothing protected).
$dashAgentOnly = render_dashboard(['protection' => ['vms' => [], 'sites' => ['count' => 1, 'problems' => []]]]);
check('with backups only on a remote site the all-clear names no count of 0 and says the site',
    strpos($dashAgentOnly, 'All clear.') !== false
    && strpos($dashAgentOnly, 'The remote site is reporting without problems.') !== false
    && strpos($dashAgentOnly, '0 VM') === false && strpos($dashAgentOnly, '(s)') === false);
$dashNothing = render_dashboard(['protection' => ['vms' => [], 'sites' => ['count' => 0, 'problems' => []]]]);
check('with no backup and no site there is no all-clear',
    strpos($dashNothing, 'Nothing is backed up yet') !== false && strpos($dashNothing, 'All clear') === false);

$dashBroken = render_dashboard(['protection' => [
    'vms' => [[
        'name' => 'mail01', 'restorable' => false, 'no_restorable_backup' => true,
        'restore_problem' => 'disk 3000: 1 image(s) of its chain are missing on disk (full.raw)',
        'restorable_point_utc' => null,
    ]],
    'sites' => ['count' => 3, 'stale' => 1, 'problems' => [
        ['site' => 'ACME-DESK', 'kind' => 'stale', 'text' => 'has not reported for 8 day(s) 0 h', 'key' => 'x'],
    ]],
]]);
check('an unrestorable VM is named with its reason and no fallback point',
    strpos($dashBroken, 'mail01') !== false
    && strpos($dashBroken, 'not restorable') !== false
    && strpos($dashBroken, 'missing on disk') !== false
    && strpos($dashBroken, 'All clear') === false);
check('the unrestorable VM links to its repository page',
    strpos($dashBroken, 'r=repository') !== false && strpos($dashBroken, 'mail01') !== false);
check('a stale site is listed on the dashboard',
    strpos($dashBroken, 'ACME-DESK') !== false && strpos($dashBroken, 'has not reported') !== false);

$dashBadge = render_dashboard([
    'vms' => [['name' => 'mail01', 'moid' => 'vm-1073', 'power_state' => 'poweredOn', 'num_disks' => 1]],
    'vmCount' => 1,
    'protection' => [
        'vms' => [['name' => 'mail01', 'restorable' => false, 'no_restorable_backup' => true,
                   'restore_problem' => 'chain broken', 'restorable_point_utc' => null]],
        'sites' => ['count' => 0, 'problems' => []],
    ],
]);
// The manager's own VMs are no longer on the agent table, so the protection
// card is where an unrestorable one is named.
check('the protection card still marks a VM that cannot be restored',
    substr_count($dashBadge, '>not restorable</span>') >= 1
    && strpos($dashBadge, 'mail01') !== false);

// snapshots anybody left on any VM.
$dashSnaps = render_dashboard(['protection' => $protectionHealthy + ['old_snapshots' => [
    'enabled' => true, 'checked' => true, 'threshold_days' => 7, 'count' => 1,
    'snapshots' => [['vm' => 'solr', 'snapshot' => 'before-upgrade', 'age_days' => 31,
                     'created_utc' => '2026-09-01T00:00:00Z']],
]]]);
check('an old snapshot is listed with its VM, name and age, and spoils the all-clear',
    strpos($dashSnaps, 'Old snapshots') !== false
    && strpos($dashSnaps, 'before-upgrade') !== false
    && strpos($dashSnaps, '31 days') !== false
    && strpos($dashSnaps, 'All clear') === false);
$dashSnapsClean = render_dashboard(['protection' => $protectionHealthy + ['old_snapshots' => [
    'enabled' => true, 'checked' => true, 'threshold_days' => 7, 'count' => 0, 'snapshots' => [],
]]]);
check('no old snapshots is part of the all-clear',
    strpos($dashSnapsClean, 'All clear.') !== false
    && strpos($dashSnapsClean, 'no snapshot older than 7 days') !== false);
$dashSnapsUnchecked = render_dashboard(['protection' => $protectionHealthy + ['old_snapshots' => [
    'enabled' => true, 'checked' => false, 'threshold_days' => 7, 'count' => 0, 'snapshots' => [],
    'error' => 'OSError: no route to host',
]]]);
check('an unchecked snapshot audit is said, never an all-clear',
    strpos($dashSnapsUnchecked, 'not checked recently') !== false
    && strpos($dashSnapsUnchecked, 'no route to host') !== false
    && strpos($dashSnapsUnchecked, 'All clear') === false);

$dashNoProtection = render_dashboard();
check('no protection data is "not available", never an all-clear',
    strpos($dashNoProtection, 'Not available right now') !== false
    && strpos($dashNoProtection, 'All clear') === false);

$dashProtectionError = render_dashboard(['protectionError' => 'HTTP 500']);
check('a failed protection call says why and hides nothing else',
    strpos($dashProtectionError, 'HTTP 500') !== false
    && strpos($dashProtectionError, 'Service status') !== false);

// ===========================================================================
// Site storage: declared versus in effect, and the declaration audit
//
// A remote site owns its repository and this appliance cannot see it, so the
// page holds two claims side by side: the declaration this manager made and the
// site's own report of where it writes. The third answer — "cannot tell" — is
// the one that must never be rendered as agreement.
// ===========================================================================

/** One row of GET /sites, with the storage block the site reports. */
function site_storage_site(array $overrides = []): array
{
    $location = [
        'nas' => '10.20.30.9:/sites',
        'mount' => '/mnt/site',
        'root' => '/mnt/site/agents/desk',
    ];

    return array_merge([
        'name' => 'ACME-DESK',
        'state' => 'active',
        'admitted' => true,
        'reported' => true,
        'hypervisor' => 'hyperv',
        'protocol_version' => 1,
        'capabilities_declared' => true,
        'job_kinds' => ['verify'],
        'unknown_job_kinds' => [], 'supports' => [], 'vms' => 1, 'runs' => 1,
        'stored_bytes' => 0, 'free_bytes' => 0, 'last_error' => '', 'refusal' => '',
        'storage' => $location,
        'storage_status' => [
            'declared' => $location,
            'in_effect' => $location,
            'match' => true,
            'differs' => [],
            'note' => '',
        ],
    ], $overrides);
}

/** One row of GET /sites/{name}/storage, history included. */
function site_storage_detail(array $overrides = []): array
{
    $location = [
        'nas' => '10.20.30.9:/sites',
        'mount' => '/mnt/site',
        'root' => '/mnt/site/agents/desk',
    ];

    return array_merge([
        'site' => 'ACME-DESK',
        'declared' => $location,
        'in_effect' => $location,
        'match' => true,
        'differs' => [],
        'note' => '',
        'state' => 'confirmed',
        'declared_utc' => '2026-09-22T18:00:00Z',
        'declared_by' => 'operator',
        'job_id' => 'job-site-1',
        'detail' => 'the site moved its repository',
        'finished_utc' => '2026-09-22T18:05:00Z',
        'history' => [],
    ], $overrides);
}

/** One row of the declaration history: what was asked, by whom, how it ended. */
function site_storage_history_row(array $overrides = []): array
{
    return array_merge([
        'id' => 7,
        'site' => 'ACME-DESK',
        'nas' => '10.20.30.9:/sites',
        'mount' => '/mnt/site',
        'root' => '/mnt/site/agents/desk',
        'declared_utc' => '2026-09-22T18:00:00Z',
        'declared_by' => 'operator',
        'job_id' => 'job-site-1',
        'state' => 'declared',
        'detail' => 'recorded here; the site has not answered yet',
        'finished_utc' => '',
    ], $overrides);
}

// A matching site: both locations are shown, and the line says so.
$siteStorageHtml = render_storage([
    'sites' => [site_storage_site()],
    'siteStorage' => ['ACME-DESK' => site_storage_detail([
        'history' => [
            site_storage_history_row([
                'id' => 8, 'state' => 'failed', 'declared_by' => 'alice',
                'job_id' => 'job-site-2',
                'declared_utc' => '2026-09-22T19:00:00Z',
                'finished_utc' => '2026-09-22T19:04:00Z',
                'detail' => "'ACME-DESK' refused the move: no route to host",
            ]),
            site_storage_history_row([
                'id' => 7, 'state' => 'confirmed', 'declared_by' => 'operator',
                'job_id' => 'job-site-1',
                'declared_utc' => '2026-09-22T18:00:00Z',
                'finished_utc' => '2026-09-22T18:05:00Z',
                'detail' => 'moved into place',
            ]),
        ],
    ])],
    'selectedSite' => 'ACME-DESK',
]);
check('the storage page has a clearly separated site-storage section',
    strpos($siteStorageHtml, 'id="site-storage"') !== false
    && strpos($siteStorageHtml, 'Site storage') !== false);
check('the site list shows where the site reports writing',
    strpos($siteStorageHtml, '10.20.30.9:/sites') !== false
    && strpos($siteStorageHtml, '/mnt/site/agents/desk') !== false);
check('a declared-versus-in-effect match is shown as a match',
    strpos($siteStorageHtml, '>match<') !== false
    && strpos($siteStorageHtml, '>confirmed<') !== false);
check('the declaration history is rendered as an audit table',
    strpos($siteStorageHtml, 'Declaration history') !== false
    && strpos($siteStorageHtml, '<th>Declared</th>') !== false
    && strpos($siteStorageHtml, '<th>By</th>') !== false
    && strpos($siteStorageHtml, '<th>State</th>') !== false
    && strpos($siteStorageHtml, '<th>Finished</th>') !== false
    && strpos($siteStorageHtml, '<th>Job</th>') !== false);
// The history is what makes a failed move auditable, so the agent's own words
// have to survive as far as the screen.
check('a failed move keeps the agent\'s own detail in the history',
    strpos($siteStorageHtml, 'no route to host') !== false
    && strpos($siteStorageHtml, '>failed<') !== false);
check('the history names who declared and which job carried it',
    strpos($siteStorageHtml, 'alice') !== false
    && strpos($siteStorageHtml, 'job-site-2') !== false);
check('the history shows when the declaration finished',
    strpos($siteStorageHtml, '2026-09-22 19:04:00') !== false);
check('the declare form posts the site and the three fields',
    strpos($siteStorageHtml, 'name="action" value="declare-site"') !== false
    && strpos($siteStorageHtml, 'name="site"') !== false
    && strpos($siteStorageHtml, 'name="nas"') !== false
    && strpos($siteStorageHtml, 'name="mount"') !== false
    && strpos($siteStorageHtml, 'name="root"') !== false);
check('the declare form is pointed at the site the link named',
    preg_match('/<option value="ACME-DESK" selected>/', $siteStorageHtml) === 1);

// A site writing somewhere other than declared: flagged, with both locations.
$mismatchStorageHtml = render_storage([
    'sites' => [site_storage_site([
        'storage_status' => [
            'declared' => ['nas' => '10.20.30.9:/sites', 'mount' => '/mnt/site', 'root' => '/mnt/site/agents/desk'],
            'in_effect' => ['nas' => '10.20.30.9:/sites', 'mount' => '/mnt/other', 'root' => '/mnt/other/agents/desk'],
            'match' => false,
            'differs' => ['mount', 'root'],
            'note' => 'the site is writing somewhere else than declared: mount, root',
        ],
    ])],
]);
check('the site list flags a mismatch with its own styling',
    strpos($mismatchStorageHtml, '>mismatch<') !== false
    && strpos($mismatchStorageHtml, 'badge-failed') !== false);
check('a mismatch shows what differs and both locations',
    strpos($mismatchStorageHtml, 'differs:') !== false
    && strpos($mismatchStorageHtml, 'mount, root') !== false
    && strpos($mismatchStorageHtml, '/mnt/other') !== false
    && strpos($mismatchStorageHtml, '/mnt/site') !== false);

// A declaration with no report since it: this is not a match, and must not be
// dressed as one.
$unconfirmedStorageHtml = render_storage([
    'sites' => [site_storage_site([
        'storage' => null,
        'storage_status' => [
            'declared' => ['nas' => '10.20.30.9:/sites', 'mount' => '/mnt/site', 'root' => '/mnt/site/agents/desk'],
            'in_effect' => null,
            'match' => null,
            'differs' => [],
            'note' => 'this site has not reported where it writes, so the declaration is unconfirmed',
        ],
    ])],
]);
check('an unconfirmed declaration is "cannot tell", not a match',
    strpos($unconfirmedStorageHtml, '>cannot tell<') !== false
    && strpos($unconfirmedStorageHtml, 'declaration is unconfirmed') !== false
    && strpos($unconfirmedStorageHtml, '>match<') === false);

// The per-site history is best effort: losing it must not take the section away.
$unreadableHistoryHtml = render_storage([
    'sites' => [site_storage_site()],
    'siteStorage' => ['ACME-DESK' => null],
    'siteStorageErrors' => ['ACME-DESK' => 'the backend is starting up'],
]);
check('a history that cannot be read is reported without hiding the site',
    strpos($unreadableHistoryHtml, 'ACME-DESK') !== false
    && strpos($unreadableHistoryHtml, 'the backend is starting up') !== false);

// Without the capability the section is read-only, like the rest of the page.
$readOnlySiteStorageHtml = render_storage([
    'sites' => [site_storage_site()],
    'siteStorage' => ['ACME-DESK' => site_storage_detail()],
    'canManageStorage' => false,
]);
check('without the capability there is no site-storage form',
    strpos($readOnlySiteStorageHtml, 'value="declare-site"') === false
    && strpos($readOnlySiteStorageHtml, 'storage.manage') !== false);
check('without the capability the declarations and history are still shown',
    strpos($readOnlySiteStorageHtml, '10.20.30.9:/sites') !== false
    && strpos($readOnlySiteStorageHtml, 'Declaration history') !== false);

// The wiring: the services are final, so the three fields, the actor and the
// audit are pinned at the source, as the other controllers here are. The values
// out of the report are text, never markup.
$storageControllerSource =
    (string) file_get_contents(dirname(__DIR__) . '/src/Controllers/StorageController.php');
$auditLogSource = (string) file_get_contents(dirname(__DIR__) . '/src/AuditLog.php');
$auditControllerSource =
    (string) file_get_contents(dirname(__DIR__) . '/src/Controllers/AuditController.php');

check('declaring a site\'s storage is a POST action',
    strpos($storageControllerSource, "\$action === 'declare-site'") !== false);
check('the declaration forwards all three fields, named as the contract names them',
    strpos($storageControllerSource, "postString('nas')") !== false
    && strpos($storageControllerSource, "postString('mount')") !== false
    && strpos($storageControllerSource, "postString('root')") !== false
    && strpos($storageControllerSource, "postString('site')") !== false);
check('the declaration names the site in the API path',
    strpos($storageControllerSource, "'/sites/' . \$site . '/storage'") !== false);
check('the declaration is posted as the signed-in username',
    strpos($storageControllerSource, "'actor' => \$this->auth->username()") !== false);
check('declaring site storage needs the storage capability',
    strpos($storageControllerSource, "requireCapability('storage.manage')") !== false);
check('a refused declaration is surfaced rather than crashing',
    strpos($storageControllerSource, 'catch (ApiException $apiError)') !== false
    && strpos($storageControllerSource, "flash('error'") !== false
    && strpos($storageControllerSource, "redirect(url('storage'") !== false);

check('the site-storage action is a named audit action',
    defined('Vmbackup\\AuditLog::ACTION_SITE_STORAGE_SET'));
same('the site-storage audit action string is stable',
    'site.storage.set', Vmbackup\AuditLog::ACTION_SITE_STORAGE_SET);
check('the audit constant explains why it is audited',
    strpos($auditLogSource, 'redirects every later backup that site takes') !== false);
check('a submitted declaration records the site and the three fields',
    strpos($storageControllerSource, 'AuditLog::ACTION_SITE_STORAGE_SET') !== false
    && strpos($storageControllerSource, "'nas ' . \$nas . ', mount ' . \$mount . ', root ' . \$root") !== false
    && strpos($storageControllerSource, 'refused:') !== false);
check('the audit page offers the site-storage action in its filter list',
    strpos($auditControllerSource, "'site.storage.set'") !== false);

// A 400 from the API carries the backend's own reason ("no site named ... is
// configured"), and the controller has to show that sentence rather than crash.
// The service classes are final and refuse to be doubled, so the mapping is
// exercised on an instance built without its constructor.
$storageControllerProbe = (new ReflectionClass(Vmbackup\Controllers\StorageController::class))
    ->newInstanceWithoutConstructor();
$apiMessage = new ReflectionMethod(Vmbackup\Controllers\StorageController::class, 'apiMessage');
$apiMessage->setAccessible(true);
$refusal = new Vmbackup\ApiException(
    "no site named 'ACME-TYPO' is configured (configured: ACME-DESK)",
    'bad_request',
    400,
    false
);
same('a 400 from the API is shown with the backend\'s own reason',
    "no site named 'ACME-TYPO' is configured (configured: ACME-DESK)",
    $apiMessage->invoke($storageControllerProbe, $refusal));

// ===========================================================================
// Cleanup (orphaned datastore folders) is not a backup system's job (2026-10-31):
// the page is gone, and nothing routes to it.
// ===========================================================================
$indexForCleanup = (string) file_get_contents(dirname(__DIR__) . '/public/index.php');
check('the cleanup page is not routed, and its controller and view are gone',
    strpos($indexForCleanup, "'cleanup'") === false && strpos($indexForCleanup, 'CleanupController') === false
    && !is_file(dirname(__DIR__) . '/src/Controllers/CleanupController.php')
    && !is_file(dirname(__DIR__) . '/src/Views/cleanup.php'));

// ===========================================================================
// Appliance backup card on the Settings page
// ===========================================================================

/**
 * A payload shaped like GET /appliance.
 *
 * @param array<string, mixed> $overrides
 * @return array<string, mixed>
 */
function appliance_state(array $overrides = []): array
{
    return array_merge([
        'enabled' => true,
        'schedule' => '03:30 on daily',
        'keep' => 2,
        'include_secrets' => true,
        'destination' => '/mnt/vmbackup/lab_storage/repository/backup-appliance',
        'repository' => '/mnt/vmbackup/lab_storage/repository',
        'target' => [
            'mode' => 'datastore',
            'source' => "datastore 'lab_storage'",
            'mount_point' => '/mnt/vmbackup/lab_storage',
        ],
        'count' => 2,
        'bytes' => 409990,
        'newest' => [
            'name' => '20260916T143846Z-229269',
            'created_utc' => '2026-09-16T14:38:46Z',
            'age_seconds' => 446,
            'bytes' => 209697,
            'files' => 12,
        ],
        'bundles' => [[
            'name' => '20260916T143846Z-229269',
            'created_utc' => '2026-09-16T14:38:46Z',
            'age_seconds' => 446,
            'bytes' => 209697,
            'files' => 12,
        ]],
        'last_run' => [
            'status' => 'success',
            'due_utc' => '2026-09-16T07:30:00Z',
            'started_utc' => '2026-09-16T07:30:01Z',
            'finished_utc' => '2026-09-16T07:30:09Z',
            'error' => null,
        ],
        'settings_source' => 'database',
        'schedule_from_config' => '03:30 on daily',
        'verdict' => 'rotate',
        'folder' => [
            'root' => '/mnt/vmbackup/lab_storage/repository/backup-appliance',
            'exists' => true,
            'marker_problem' => null,
            'foreign' => [],
            'siblings' => [],
        ],
        'problems' => [],
    ], $overrides);
}

/**
 * Render the settings page the way its controller would.
 *
 * @param array<string, mixed> $overrides
 */
function render_settings(array $overrides = []): string
{
    // Built into the defaults, not assigned first: extract() with EXTR_SKIP
    // would otherwise keep the local value and quietly ignore an override.
    $data = array_merge([
        'settings' => [['label' => 'Repository path', 'value' => '/mnt/vmbackup/lab_storage/repository']],
        'error' => null,
        'appliance' => appliance_state(),
        'applianceError' => null,
        'backupOutcome' => null,
        'canManageStorage' => true,
        'csrf' => 'test-token',
        'title' => 'Settings',
        'activeRoute' => 'settings',
        'user' => 'alice',
    ], $overrides);

    extract($data, EXTR_SKIP);
    ob_start();
    include dirname(__DIR__) . '/src/Views/settings.php';
    return (string) ob_get_clean();
}

check('the settings controller exists',
    class_exists(Vmbackup\Controllers\SettingsController::class));

$settingsIndexSource = (string) file_get_contents(dirname(__DIR__) . '/public/index.php');
check('the settings route is registered for reading and for posting',
    strpos($settingsIndexSource, "'settings', SettingsController::class, 'index', ['GET', 'POST']") !== false);

$settingsHtml = render_settings();

// ---- the status half: every field the operator needs is on the card -------
check('the appliance backup card is present',
    strpos($settingsHtml, 'Appliance backup') !== false);
check('the card says whether the appliance backup is on',
    strpos($settingsHtml, 'Backing up the appliance') !== false
    && strpos($settingsHtml, 'badge-success') !== false);
check('the card shows the schedule in force',
    strpos($settingsHtml, '03:30 on daily') !== false);
check('the card shows how many bundles are kept',
    strpos($settingsHtml, '2 bundle(s)') !== false
    && strpos($settingsHtml, 'keep 2') !== false);
check('the card shows the total size of the kept bundles',
    strpos($settingsHtml, Vmbackup\Format::bytes(409990)) !== false);
check('the card shows the newest bundle name',
    strpos($settingsHtml, '20260916T143846Z-229269') !== false);
check('the card shows the newest bundle age',
    strpos($settingsHtml, Vmbackup\Format::duration(446) . ' ago') !== false);
check('the card shows the newest bundle size',
    strpos($settingsHtml, Vmbackup\Format::bytes(209697)) !== false);
check('the card shows the destination',
    strpos($settingsHtml, '/mnt/vmbackup/lab_storage/repository/backup-appliance') !== false);
check('the card says which storage the destination is reached through',
    strpos($settingsHtml, 'datastore &#039;lab_storage&#039;') !== false
    && strpos($settingsHtml, 'mounted at <code>/mnt/vmbackup/lab_storage</code>') !== false);
check('the card shows whether secrets are included',
    strpos($settingsHtml, 'Includes secrets') !== false);
check('the card shows the last run outcome',
    strpos($settingsHtml, 'Last run') !== false
    && strpos($settingsHtml, '>Success<') !== false);

// A failed self-backup is the thing this card exists to surface: the backend's
// error text has to be shown, not just a red badge.
$settingsFailed = render_settings(['appliance' => appliance_state([
    'last_run' => [
        'status' => 'failed',
        'due_utc' => '2026-09-16T07:30:00Z',
        'started_utc' => '2026-09-16T07:30:01Z',
        'finished_utc' => '2026-09-16T07:30:04Z',
        'error' => 'destination is not writable: permission denied',
    ],
])]);
check('a failed last run is flagged prominently',
    strpos($settingsFailed, 'The last appliance backup failed') !== false
    && strpos($settingsFailed, 'banner-error') !== false);
check('a failed last run carries the backend error',
    strpos($settingsFailed, 'destination is not writable: permission denied') !== false);

// Backend-reported problems are shown as well.
$settingsProblems = render_settings(['appliance' => appliance_state([
    'problems' => ['the repository is not mounted'],
])]);
check('backend problems are listed on the card',
    strpos($settingsProblems, 'the repository is not mounted') !== false);

// ---- the settings form ----------------------------------------------------
// The appliance card's own forms; the card after it (where the backup is kept)
// posts to the storage route, and is tested on its own.
$applianceCardHtml = strpos($settingsHtml, 'id="backup-target"') === false ? $settingsHtml
    : substr($settingsHtml, 0, strpos($settingsHtml, 'id="backup-target"'));
preg_match_all('/<form[^>]*method="post"[^>]*action="([^"]*)"/i', $applianceCardHtml, $settingsForms);
check('the settings card has POST forms', count($settingsForms[1]) >= 3);
foreach ($settingsForms[1] as $action) {
    check('every appliance POST form carries the route in its action',
        strpos($action, 'r=settings') !== false);
}
check('the settings form offers enabled, time of day and keep',
    strpos($settingsHtml, 'name="enabled"') !== false
    && strpos($settingsHtml, 'name="time_of_day"') !== false
    && strpos($settingsHtml, 'name="keep"') !== false);
check('the settings form posts action=save',
    strpos($settingsHtml, 'name="action" value="save"') !== false);
check('the settings form is pre-filled with the schedule in force',
    strpos($settingsHtml, 'name="time_of_day" value="03:30"') !== false
    && strpos($settingsHtml, 'name="keep" value="2"') !== false);
check('there is a separate reset-to-config.yaml button',
    strpos($settingsHtml, 'name="action" value="reset"') !== false
    && strpos($settingsHtml, 'Use config.yaml') !== false);
check('every appliance POST form carries the CSRF token',
    substr_count($settingsHtml, 'name="_csrf"') >= 3);
check('the manual run posts action=backup',
    strpos($settingsHtml, 'name="action" value="backup"') !== false
    && strpos($settingsHtml, 'Back up now') !== false);

// Which schedule is actually in force must never be a puzzle: when the saved
// settings differ from config.yaml, the page has to say so.
$settingsMismatch = render_settings(['appliance' => appliance_state([
    'settings_source' => 'database',
    'schedule_from_config' => '04:00 on daily',
])]);
check('a conflicting config.yaml schedule is called out',
    strpos($settingsMismatch, 'config.yaml still says') !== false
    && strpos($settingsMismatch, '04:00 on daily') !== false
    && strpos($settingsMismatch, 'not</em> in force') !== false);
check('no conflict is invented when the two schedules agree',
    strpos($settingsHtml, 'config.yaml still says') === false);

// ---- the consent block ----------------------------------------------------
$settingsConfirm = render_settings(['appliance' => appliance_state([
    'verdict' => 'confirm',
    'folder' => [
        'root' => '/mnt/vmbackup/lab_storage/repository/backup-appliance',
        'exists' => true,
        'marker_problem' => 'the marker was written by a different appliance',
        'foreign' => [[
            'name' => 'someone-elses-file.txt',
            'path' => '/mnt/vmbackup/lab_storage/repository/backup-appliance/someone-elses-file.txt',
        ]],
        'siblings' => [[
            'name' => 'other-appliance',
            'path' => '/mnt/vmbackup/lab_storage/repository/backup-appliance/other-appliance',
        ]],
    ],
])]);
check('a destination that is not ours warns prominently',
    strpos($settingsConfirm, 'banner-warning') !== false
    && strpos($settingsConfirm, 'banner-prominent') !== false);
check('the warning names the foreign entry',
    strpos($settingsConfirm, 'someone-elses-file.txt') !== false);
check('the warning names the other appliance folder',
    strpos($settingsConfirm, 'other-appliance') !== false);
check('the marker problem is shown',
    strpos($settingsConfirm, 'written by a different appliance') !== false);
check('the foreign entry is described as not ours',
    strpos($settingsConfirm, 'not written by this appliance') !== false);
check('the confirmation is a checkbox the operator must tick',
    strpos($settingsConfirm, 'name="confirm" value="1" id="appliance-confirm"') !== false
    && strpos($settingsConfirm, 'required') !== false);
check('the confirmation says what ticking means',
    strpos($settingsConfirm, 'want to back up there anyway') !== false);

// Without the verdict there is nothing to confirm, so the page must not ask.
check('an ordinary destination needs no confirmation',
    strpos($settingsHtml, 'name="confirm"') === false);
check('an ordinary destination carries no warning banner',
    strpos($settingsHtml, 'banner-warning') === false);

// ---- the manual run result ------------------------------------------------
$settingsResult = render_settings(['backupOutcome' => [
    'status' => 'success',
    'result' => [
        'path' => '/mnt/vmbackup/lab_storage/repository/backup-appliance/20260916T150000Z-1',
        'bytes' => 123,
        'files' => 12,
        'pruned' => ['20260901T033000Z-9'],
        'warnings' => ['the web-tier database dump was skipped'],
        'count' => 2,
    ],
]]);
check('a successful run shows where the bundle went',
    strpos($settingsResult, '20260916T150000Z-1') !== false);
check('a successful run shows its size and file count',
    strpos($settingsResult, Vmbackup\Format::bytes(123)) !== false
    && strpos($settingsResult, '12 file(s)') !== false);
check('a successful run shows what was pruned',
    strpos($settingsResult, '20260901T033000Z-9') !== false);
check('a successful run shows its warnings',
    strpos($settingsResult, 'the web-tier database dump was skipped') !== false
    && strpos($settingsResult, 'Pruned after this run') !== false);

$settingsRefused = render_settings(['backupOutcome' => [
    'status' => 'refused',
    'message' => 'The destination folder contains 1 entry that is not an appliance backup; pass confirm=true to write there anyway.',
]]);
check('a refused run shows the API message',
    strpos($settingsRefused, 'not an appliance backup') !== false
    && strpos($settingsRefused, 'was refused') !== false);

// A backend that cannot be reached must not take the card down with it.
$settingsNoState = render_settings(['appliance' => null, 'applianceError' => 'The backup backend service is not reachable.']);
check('an unreachable backend is reported on the card',
    strpos($settingsNoState, 'Could not read the appliance backup state') !== false
    && strpos($settingsNoState, 'not reachable') !== false);

// ---- capability -----------------------------------------------------------
$settingsReadOnly = render_settings(['canManageStorage' => false]);
check('without the capability there is nothing to submit',
    strpos($settingsReadOnly, 'type="submit"') === false);
check('without the capability the card still shows the state',
    strpos($settingsReadOnly, '/mnt/vmbackup/lab_storage/repository/backup-appliance') !== false
    && strpos($settingsReadOnly, 'Back up now') === false);
check('without the capability the page explains itself',
    strpos($settingsReadOnly, 'storage.manage') !== false);

// ...but what the folder holds is readable either way, because that is the
// knowledge the confirmation question is about.
$settingsConfirmReadOnly = render_settings([
    'canManageStorage' => false,
    'appliance' => appliance_state([
        'verdict' => 'confirm',
        'folder' => [
            'root' => '/x',
            'exists' => true,
            'marker_problem' => null,
            'foreign' => [['name' => 'someone-elses-file.txt', 'path' => '/x/someone-elses-file.txt']],
            'siblings' => [],
        ],
    ]),
]);
check('the consent warning is readable without the capability',
    strpos($settingsConfirmReadOnly, 'banner-warning') !== false
    && strpos($settingsConfirmReadOnly, 'someone-elses-file.txt') !== false);
check('the confirmation checkbox is not offered without the capability',
    strpos($settingsConfirmReadOnly, 'name="confirm"') === false);

// ---- audit vocabulary and capability --------------------------------------
check('the appliance settings audit action is defined',
    defined('Vmbackup\\AuditLog::ACTION_APPLIANCE_SETTINGS'));
check('the appliance backup audit action is defined',
    defined('Vmbackup\\AuditLog::ACTION_APPLIANCE_BACKUP'));

// The card is only a view; the mutations it offers have to reach the two
// endpoints and leave a trail. That is the controller's half of the contract.
$settingsControllerSource = (string) file_get_contents(dirname(__DIR__) . '/src/Controllers/SettingsController.php');
check('a settings save is audited',
    strpos($settingsControllerSource, 'AuditLog::ACTION_APPLIANCE_SETTINGS') !== false);
check('a manual run is audited',
    strpos($settingsControllerSource, 'AuditLog::ACTION_APPLIANCE_BACKUP') !== false);
check('the controller posts the settings to the API',
    strpos($settingsControllerSource, "post('/appliance/settings'") !== false);
check('the controller posts a manual run to the API',
    strpos($settingsControllerSource, "post('/appliance/backup'") !== false);
check('the manual run passes the confirmation through',
    strpos($settingsControllerSource, "'confirm' => \$confirm") !== false);

$capabilities = (new ReflectionClass(Vmbackup\Auth::class))->getConstant('CAPABILITIES');
check('an admin has the capability the appliance mutations need',
    in_array('storage.manage', $capabilities['admin'], true));
check('a viewer cannot change the appliance backup settings',
    !in_array('storage.manage', $capabilities['viewer'], true));
check('a viewer can still read the settings page',
    in_array('settings.view', $capabilities['viewer'], true));

// ---- log forwarding (vmbackup.logforward) ----------------------------------
function logging_state(array $overrides = []): array
{
    return array_merge([
        'managed' => true,
        'default' => ['host' => 'syslog.lab', 'port' => 514, 'protocol' => 'tcp'],
        'sites' => ['ACME-DOCKER' => null],
        'source' => 'database',
        'agents' => [
            [
                'name' => 'ACME-PVE',
                'desired' => ['managed' => true, 'forward' => ['host' => 'syslog.lab', 'port' => 514, 'protocol' => 'tcp'], 'source' => 'default'],
                'reported' => ['forward' => ['host' => 'syslog.lab', 'port' => 514, 'protocol' => 'tcp'], 'connected' => true],
                'journal' => ['listed' => true, 'newest_utc' => '2026-10-16T14:00:00Z', 'age_seconds' => 1800],
                'push' => ['utc' => '2026-10-16T13:00:00Z', 'ok' => true],
                'problem' => '',
                'offsite' => true,
            ],
            [
                'name' => 'ACME-DOCKER',
                'desired' => ['managed' => true, 'forward' => null, 'source' => 'site'],
                'reported' => null,
                'journal' => ['listed' => false, 'newest_utc' => '', 'age_seconds' => -1],
                'push' => ['utc' => '2026-10-16T13:00:00Z', 'ok' => false],
                'problem' => 'the agent does not report its logging <script>',
                'offsite' => null,
            ],
        ],
    ], $overrides);
}

$loggingHtml = render_settings(['logging' => logging_state(), 'loggingError' => null]);
check('the log forwarding card is present',
    strpos($loggingHtml, 'id="log-forwarding"') !== false);
check('the card says forwarding is managed, and to where by default',
    strpos($loggingHtml, 'managed') !== false && strpos($loggingHtml, 'syslog.lab:514 (tcp)') !== false);
check('each agent has a row, with whether its logs are off the machine',
    strpos($loggingHtml, 'ACME-PVE') !== false && strpos($loggingHtml, 'ACME-DOCKER') !== false
    && strpos($loggingHtml, 'Logs off the machine') !== false);
check('an agent that does not report is said to, not shown as forwarding',
    strpos($loggingHtml, 'not reported') !== false);
check('an agent outside journals.hosts is said to be',
    strpos($loggingHtml, 'not in <code>journals.hosts</code>') !== false);
check('a problem is shown, escaped',
    strpos($loggingHtml, 'does not report its logging &lt;script&gt;') !== false
    && strpos($loggingHtml, '<script>') === false);
check('a site set to none is selected as none in the form',
    preg_match('/name="site_mode\[ACME-DOCKER\]".*?value="none" selected/s', $loggingHtml) === 1);
check('the form posts logging-save with the CSRF token',
    strpos($loggingHtml, 'value="logging-save"') !== false && strpos($loggingHtml, 'value="test-token"') !== false);
$loggingReadOnly = render_settings(['logging' => logging_state(), 'canManageStorage' => false]);
check('without the capability the state is shown and the form is not',
    strpos($loggingReadOnly, 'ACME-PVE') !== false && strpos($loggingReadOnly, 'value="logging-save"') === false);
$loggingFailed = render_settings(['logging' => null, 'loggingError' => 'connection refused']);
check('a failed read says so',
    strpos($loggingFailed, "Could not read the agents' logging.") !== false
    || strpos($loggingFailed, 'Could not read the agents&#039; logging.') !== false);
check('the log forwarding audit action is defined',
    defined('Vmbackup\\AuditLog::ACTION_LOG_FORWARDING'));
check('a log forwarding save and reset are audited and reach the API',
    substr_count($settingsControllerSource, 'AuditLog::ACTION_LOG_FORWARDING') >= 4
    && strpos($settingsControllerSource, "post('/logging/settings'") !== false
    && strpos($settingsControllerSource, "get('/logging')") !== false);

// Alert e-mails: private (full details) or public (a short message), one tick per address.
function recipients_state(array $overrides = []): array
{
    return array_merge([
        'recipients' => [
            ['address' => 'ops@example.invalid', 'private' => true],
            ['address' => 'phone<b>@example.invalid', 'private' => false],
        ],
        'source' => 'page',
        'smtp_enabled' => true,
    ], $overrides);
}
$rcpHtml = render_settings(['recipients' => recipients_state(), 'recipientsError' => null]);
check('the alert addresses card is on the settings page',
    strpos($rcpHtml, 'id="alert-recipients"') !== false && strpos($rcpHtml, 'Alert e-mails') !== false);
check('a private address is shown ticked, a public one not',
    preg_match('/value="ops@example\.invalid".*?name="rcp_private\[0\]" value="1"\s+id="rcp-private-0" checked/s', $rcpHtml) === 1
    && preg_match('/name="rcp_private\[1\]" value="1"\s+id="rcp-private-1">/s', $rcpHtml) === 1);
check('an address is escaped',
    strpos($rcpHtml, 'phone&lt;b&gt;@example.invalid') !== false && strpos($rcpHtml, 'phone<b>') === false);
check('empty rows invite new addresses, unticked',
    strpos($rcpHtml, 'name="rcp_address[2]"') !== false && strpos($rcpHtml, 'name="rcp_address[4]"') !== false
    && preg_match('/id="rcp-private-2" checked/', $rcpHtml) === 0);
check('the form posts recipients-save, and a page list can be reset',
    strpos($rcpHtml, 'value="recipients-save"') !== false && strpos($rcpHtml, 'value="recipients-reset"') !== false
    && strpos($rcpHtml, 'value="test-token"') !== false);
check('the page explains what a public address gets',
    strpos($rcpHtml, 'look at') !== false && strpos($rcpHtml, 'short message') !== false);
$rcpFromFile = render_settings(['recipients' => recipients_state(['source' => 'config.yaml'])]);
check('a list from config.yaml says so and offers no reset',
    strpos($rcpFromFile, 'from config.yaml') !== false && strpos($rcpFromFile, 'value="recipients-reset"') === false);
$rcpOff = render_settings(['recipients' => recipients_state(['smtp_enabled' => false])]);
check('switched-off e-mail is said', strpos($rcpOff, 'E-mail alerts are switched off.') !== false);
$rcpReadOnly = render_settings(['recipients' => recipients_state(), 'canManageStorage' => false]);
check('a viewer sees each address and what it gets, and no form',
    strpos($rcpReadOnly, 'public: short message') !== false && strpos($rcpReadOnly, 'private: full details') !== false
    && strpos($rcpReadOnly, 'value="recipients-save"') === false);
$rcpFailed = render_settings(['recipients' => null, 'recipientsError' => 'connection refused']);
check('an unreadable list says so', strpos($rcpFailed, 'Could not read the alert addresses.') !== false);
check('the alert addresses audit action is defined',
    defined('Vmbackup\\AuditLog::ACTION_ALERT_RECIPIENTS'));
check('a save and a reset of the addresses are audited and reach the API',
    substr_count($settingsControllerSource, 'AuditLog::ACTION_ALERT_RECIPIENTS') >= 4
    && strpos($settingsControllerSource, "post('/notify/recipients'") !== false
    && strpos($settingsControllerSource, "get('/notify/recipients')") !== false);

// ===========================================================================
// The route table's controllers have to be resolvable in index.php's scope
// ===========================================================================

// index.php is a global-namespace script, so `FooController::class` there is the
// string "FooController" unless the file imports it — `::class` does not consult
// the autoloader, and nothing resolves the name until the router does `new
// $class` at dispatch. That failed once, and it failed in the worst way: an
// unauthenticated request is redirected to the sign-in page *before* dispatch,
// so the page looked fine from a terminal while every signed-in visit to it
// answered 500 with "details were written to the server log".
$indexPhp = (string) file_get_contents(dirname(__DIR__) . '/public/index.php');

preg_match_all('/^use\s+([A-Za-z0-9_\\\\]+);/m', $indexPhp, $useMatches);
$imports = [];
foreach ($useMatches[1] as $fqcn) {
    $parts = explode('\\', $fqcn);
    $imports[end($parts)] = $fqcn;
}

preg_match_all(
    '/\$router->add\(\s*\'[^\']+\'\s*,\s*([A-Za-z0-9_\\\\]+)::class/',
    $indexPhp,
    $routeMatches
);
check('the route table was found', count($routeMatches[1]) >= 10);

$unresolved = [];
foreach ($routeMatches[1] as $name) {
    if (str_starts_with($name, '\\')) {
        $resolved = ltrim($name, '\\');
    } else {
        $resolved = $imports[$name] ?? $name;
    }
    if (!class_exists($resolved)) {
        $unresolved[] = $name . ' -> ' . $resolved;
    }
}

check(
    'every controller in the route table resolves (an unimported one is a 500 for signed-in users)',
    $unresolved === [],
    implode(', ', $unresolved)
);

// ===========================================================================
// The backup preview
// ===========================================================================

/**
 * A /backup/plan payload, shaped the way the backend returns it.
 *
 * @param array<string, mixed> $overrides
 */
function backup_plan(array $overrides = []): array
{
    $GiB = 1024 ** 3;

    return array_merge([
        'vm' => 'w11',
        'moid' => 'vm-29',
        'power_state' => 'poweredOn',
        'requested_type' => 'incremental',
        'cbt_enabled' => true,
        'disks' => [[
            'key' => '2000',
            'label' => 'Hard disk 1',
            'capacity_bytes' => 55 * $GiB,
            'source_vmdk' => '[ds] w11/w11.vmdk',
            'backup_type' => 'incremental',
            'reason' => 'would ask vSphere for the blocks changed since changeId cid/1; '
                . 'the extent list needs a snapshot, so its size cannot be known yet',
            'base_image' => '/repo/w11/20260919T060022Z/base.raw',
            'base_change_id' => 'cid/1',
            'base_created_utc' => '2026-09-19T06:00:22Z',
            'changed_bytes' => null,
        ]],
        'chain_started_utc' => '2026-09-15T06:00:07Z',
        'chain_images' => 5,
        'chain_bytes' => 31 * $GiB,
        'starts_new_chain' => false,
        'staging_path' => '/mnt/vmbackup/lab_storage/staging',
        'staging_free_bytes' => 963 * $GiB,
        'repository_path' => '/mnt/vmbackup/lab_storage/repository',
        'repository_free_bytes' => 963 * $GiB,
        'min_free_bytes' => 5 * $GiB,
        'space_ok' => true,
        'space_problem' => '',
        'retention_keep_last' => 2,
        'retention_source' => 'the configured default',
        'snapshot_taken' => false,
        'warnings' => [],
    ], $overrides);
}

// The one button that acts must post the same route and the same choices the
// plan described, or the operator would confirm one run and start another.
$startForm = '';

$planIndexSource = (string) file_get_contents(dirname(__DIR__) . '/public/index.php');


/** The state block's defaults, so an override changes one field and not the shape. */
function render_bootcheck_state_defaults(): array
{
    return [
        'enabled' => 1,
        'datastore' => 'bkp_Vol',
        'folder' => 'vmbackup-bootcheck',
        'timeout_seconds' => 600,
        'checked' => 2,
        'passed' => 1,
        'failed' => 1,
        'inconclusive' => 0,
        'cancelled' => 0,
        'kept' => 1,
        'last_check_age_seconds' => 3600,
        'vms' => [],
    ];
}


// ===========================================================================
// Boot checks — the page that answers "would it come up?"
// ===========================================================================

/**
 * Render the boot-check page the way its controller would.
 *
 * @param array<string, mixed> $overrides
 */
function render_bootcheck(array $overrides = []): string
{
    $data = array_merge([
        'state' => [
            'enabled' => 1,
            'datastore' => 'bkp_Vol',
            'folder' => 'vmbackup-bootcheck',
            'timeout_seconds' => 600,
            'checked' => 2,
            'passed' => 1,
            'failed' => 1,
            'inconclusive' => 0,
            'cancelled' => 0,
            'kept' => 1,
            'last_check_age_seconds' => 3600,
            'vms' => [],
        ],
        'checks' => [[
            'id' => 2,
            'vm' => 'dc-kvm.lab_',
            'at_job' => 'b1',
            'started_utc' => '2026-09-21T05:00:00Z',
            'finished_utc' => '2026-09-21T05:11:00Z',
            'status' => 'passed',
            'evidence' => 'VMware Tools running, guest running, heartbeat green',
            'kept_vm' => '',
            'datastore' => 'bkp_Vol',
            'seconds' => 660.0,
            'actor' => 'operator',
            'error' => '',
            'job_id' => 'job-1',
        ]],
        // The VMs with a backup, which is what the form offers, and the vSphere
        // inventory, which is *not*: `never-backed-up` is in the inventory and must
        // not appear in the chooser, because a check restores the newest backup and
        // there is none.
        'localVms' => [
            ['name' => 'dc-kvm.lab_', 'created_utc' => '2026-09-21T05:00:00Z'],
            ['name' => 'zsorted-vm', 'created_utc' => '2026-09-20T05:00:00Z'],
        ],
        'vms' => [
            ['name' => 'dc-kvm.lab_'],
            ['name' => 'w11'],
            ['name' => 'never-backed-up'],
        ],
        'sites' => [],
        'selectedSite' => '',
        'siteVmNames' => [],
        'siteAcceptsCheck' => false,
        'error' => null,
        'canStart' => true,
        'datastore' => 'bkp_Vol',
        'timeout' => 600,
        'csrf' => 'test-token',
    ], $overrides);

    extract($data, EXTR_SKIP);
    ob_start();
    include dirname(__DIR__) . '/src/Views/bootcheck.php';
    return (string) ob_get_clean();
}

$bootHtml = render_bootcheck();
check('the boot-check page explains what it proves beyond a verify',
    strpos($bootHtml, 'cannot say the machine') !== false);
check('the page says the network is disconnected before power-on',
    strpos($bootHtml, 'disconnected') !== false);
check('the VM chooser leaves out a VM with no backup stored',
    strpos($bootHtml, 'never-backed-up') === false,
    'the vSphere inventory is not the list a check can act on');

// The distinction the whole feature turns on: inconclusive is not a pass.
check('the page says inconclusive is not a pass',
    strpos($bootHtml, 'is not a pass') !== false);

$bootEmpty = render_bootcheck(['checks' => [], 'state' => array_merge(
    render_bootcheck_state_defaults(), ['checked' => 0, 'passed' => 0, 'failed' => 0, 'kept' => 0]
)]);

$bootOff = render_bootcheck(['state' => array_merge(
    render_bootcheck_state_defaults(), ['enabled' => 0, 'datastore' => '']
)]);

// A cancelled check is neither a pass nor a failure, and must not be dressed as
// either: the restore path learned that lesson the hard way.
$bootCancelled = render_bootcheck(['checks' => [[
    'id' => 3,
    'vm' => 'w11',
    'at_job' => null,
    'started_utc' => '2026-09-21T06:00:00Z',
    'finished_utc' => '2026-09-21T06:01:00Z',
    'status' => 'cancelled',
    'evidence' => '',
    'kept_vm' => '',
    'datastore' => 'bkp_Vol',
    'seconds' => 61.0,
    'actor' => 'operator',
    'error' => 'Cancelled by operator',
    'job_id' => 'job-2',
]]]);

$bootKept = render_bootcheck(['checks' => [[
    'id' => 4,
    'vm' => 'mail01.lab_',
    'at_job' => 'b9',
    'started_utc' => '2026-09-21T07:00:00Z',
    'finished_utc' => '2026-09-21T07:40:00Z',
    'status' => 'failed',
    'evidence' => 'the VM did not stay powered on',
    'kept_vm' => 'vmbackup-bootcheck-mail01-20260921T070000Z',
    'datastore' => 'bkp_Vol',
    'seconds' => 2400.0,
    'actor' => 'operator',
    'error' => '',
    'job_id' => 'job-3',
]]]);

$bootIndexSource = (string) file_get_contents(dirname(__DIR__) . '/public/index.php');
check('the boot-check route is registered',
    strpos($bootIndexSource, "'bootcheck'") !== false);

$bootLayoutSource = (string) file_get_contents(dirname(__DIR__) . '/src/Views/layout.php');
check('the navigation links to the boot-check page',
    strpos($bootLayoutSource, "'route' => 'bootcheck'") !== false);

// Starting a check rebuilds a VM on a datastore. That is the restore capability,
// not the backup one, and the controller is where that is enforced.
$bootControllerSource = (string) file_get_contents(dirname(__DIR__) . '/src/Controllers/BootcheckController.php');
check('the boot-check controller requires the restore capability to start one',
    strpos($bootControllerSource, "requireCapability('restore.start')") !== false);
// With no site asked for, the default site's row comes with its name: without it
// the page named ACME-DESK, then said it held no VMs and refused boot checks.
check('the default boot-check site brings its row, so its VMs and job kinds are shown',
    preg_match('/\$selectedSite = Format::str\(\$site, \'name\', \'\'\);\s*\$siteRow = \$site;\s*break;/', $bootControllerSource) === 1);

$bootAuditSource = (string) file_get_contents(dirname(__DIR__) . '/src/AuditLog.php');
check('starting a boot check is an audited action',
    strpos($bootAuditSource, "ACTION_BOOTCHECK_START") !== false);

// ===========================================================================
// The manager/agent split in the UI
// ===========================================================================

// The registry and the job channel are pages rather than API-only because both
// answer questions an operator asks: "who are my agents and what will they
// accept", and "what did I hand over, and what came back". The states are the
// part that cannot be read off a repository listing.

$dispatchControllerSource =
    (string) file_get_contents(dirname(__DIR__) . '/src/Controllers/DispatchController.php');
$sitesControllerSource =
    (string) file_get_contents(dirname(__DIR__) . '/src/Controllers/SitesController.php');
$sitesViewSource =
    (string) file_get_contents(dirname(__DIR__) . '/src/Views/sites.php');
$dispatchesViewSource =
    (string) file_get_contents(dirname(__DIR__) . '/src/Views/dispatches.php');
$indexSource = (string) file_get_contents(dirname(__DIR__) . '/public/index.php');
$layoutSource = (string) file_get_contents(dirname(__DIR__) . '/src/Views/layout.php');
$auditSource = (string) file_get_contents(dirname(__DIR__) . '/src/AuditLog.php');

foreach (['ACTION_DISPATCH_SEND', 'ACTION_DISPATCH_COLLECT', 'ACTION_DISPATCH_RETRY'] as $constant) {
    check('AuditLog::' . $constant . ' is defined',
        defined('Vmbackup\\AuditLog::' . $constant));
}
check('sending a job is audited', strpos($dispatchControllerSource, 'ACTION_DISPATCH_SEND') !== false);
check('collecting results is audited', strpos($dispatchControllerSource, 'ACTION_DISPATCH_COLLECT') !== false);
// Copy seen on the install video's takes (2026-11-11): the banner named the job by its
// long ID and the agent's "own tick"; it now names what was accepted, for which VM.
check('the accepted banner says what was accepted for which VM, not the job ID',
    strpos($dispatchControllerSource, "'The agent accepted the ' . (self::KIND_NAMES[\$kind] ?? \$kind . ' job') . ' of ' . \$vm") !== false
    && strpos($dispatchControllerSource, "'capture' => 'backup'") !== false
    && strpos($dispatchControllerSource, 'own tick') === false
    && strpos($dispatchControllerSource, "'The agent accepted the job (' . \$jobId") === false);
check('the Jobs list keeps its short columns on one line',
    strpos($dispatchesViewSource, '<table class="grid jobs">') !== false
    && strpos((string) file_get_contents(dirname(__DIR__) . '/public/assets/app.css'),
        'table.grid.jobs td:not(:last-child) { white-space: nowrap; }') !== false);
check('the Jobs and Agents pages explain themselves without the protocol\'s words',
    strpos($dispatchesViewSource, 'typed intent') === false && strpos($sitesViewSource, 'typed intent') === false
    && strpos($sitesViewSource, 'far side') === false);
check('re-offering a job is audited', strpos($dispatchControllerSource, 'ACTION_DISPATCH_RETRY') !== false);

check('the sites page is routed', strpos($indexSource, "add('sites'") !== false);
check('the dispatched-jobs page is routed', strpos($indexSource, "add('dispatches'") !== false);
check('the sites page is in the navigation', strpos($layoutSource, "'route' => 'sites'") !== false);
check('the dispatched-jobs page is in the navigation',
    strpos($layoutSource, "'route' => 'dispatches'") !== false);

// Sending is gated on the capability that starts work, not on being signed in.
check('sending a dispatched job needs the backup capability',
    strpos($dispatchControllerSource, "requireCapability('backup.start')") !== false);
// Sending is a POST, so it is behind the CSRF token like every other act.
check('sending a dispatched job is a POST action',
    strpos($dispatchControllerSource, "postString('action')") !== false);

// The two lists the registry compares are not the same list, and the page has to
// say so: a configured name that never reported, and a name reporting that is not
// configured, are both states rather than absences.
check('the sites page distinguishes pending from enrolled',
    strpos($sitesViewSource, "'pending'") !== false
    && strpos($sitesViewSource, "'enrolled'") !== false);
check('the sites page keeps "undeclared" apart from "none"',
    strpos($sitesViewSource, 'undeclared') !== false);
// The site's own claims: an agent that did not report the fact, an image checked
// and failed, and checks never run are three states and must not be collapsed.
check('the sites page keeps "never checked" apart from "did not boot"',
    strpos($sitesViewSource, 'never checked') !== false
    && strpos($sitesViewSource, 'did NOT boot') !== false);
check('the sites page names the VMs whose schedule is being missed',
    strpos($sitesViewSource, 'NEVER CAPTURED') !== false);
// `lost` and `expired` are statements about the manager's knowledge. Folding them
// into a failure count is the conflation the protocol exists to prevent.
check('the dispatched-jobs page keeps lost apart from failed',
    strpos($dispatchesViewSource, 'not a failure') !== false);
check('evidence is attributed to the agent',
    strpos($dispatchesViewSource, "the agent's") !== false);

// ---------------------------------------------------------------------------
// Rendering the two new pages against fixtures
//
// The views are plain templates, so a fixture is enough to prove them: what the
// states look like, that a value out of the database cannot inject markup, and
// that the distinctions the protocol draws survive as far as the screen.
// ---------------------------------------------------------------------------

if (!function_exists('e')) {
    function e(mixed $value): string
    {
        return htmlspecialchars((string) ($value ?? ''), ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8');
    }
}
if (!function_exists('url')) {
    function url(string $route, array $params = []): string
    {
        return '/index.php?' . http_build_query(array_merge(['r' => $route], $params), '', '&');
    }
}
if (!function_exists('asset')) {
    function asset(string $path): string
    {
        return '/' . ltrim($path, '/');
    }
}

/** Render a view with fixture data and return its HTML. */
$renderView = static function (string $view, array $data): string {
    $file = dirname(__DIR__) . '/src/Views/' . $view . '.php';
    extract($data, EXTR_SKIP);
    ob_start();
    include $file;
    return (string) ob_get_clean();
};

$sitesHtml = $renderView('sites', [
    'state' => [
        'registry' => [
            'agents' => 2, 'reporting' => 2, 'never_reported' => 1, 'pending' => 1,
            'active' => 1, 'degraded' => 0, 'stale' => 1, 'accepting_work' => 1,
            'capabilities_undeclared' => 1, 'protocol_skewed' => 1,
        ],
        'sites' => [
            [
                'name' => 'ACME-DESK', 'state' => 'active', 'admitted' => true,
                'reported' => true, 'hypervisor' => 'hyperv', 'agent_version' => '0.1.1',
                'protocol_version' => 1, 'protocol_skewed' => false, 'protocol_note' => '',
                'capabilities_declared' => true, 'job_kinds' => ['verify'],
                'unknown_job_kinds' => [], 'supports' => ['verify' => true, 'capture' => false],
                'first_seen_utc' => '2026-09-22T10:00:00Z',
                'last_report_utc' => '2026-09-22T20:00:00Z', 'last_report_age_seconds' => 60,
                'vms' => 1, 'runs' => 2, 'stored_bytes' => 2013265920, 'free_bytes' => 1200000000000,
                'last_error' => '', 'refusal' => '',
                'bootchecks' => ['never' => 0, 'passed' => 1, 'failed' => 0,
                                 'inconclusive' => 0, 'checked' => 1, 'unproved_newest' => 0],
                'schedules' => ['scheduled' => 1, 'overdue' => 0, 'never' => 0,
                                'unscheduled' => 0, 'vms' => []],
            ],
            [
                'name' => 'STRANGER', 'state' => 'pending', 'admitted' => false,
                'reported' => true, 'hypervisor' => 'vmware', 'protocol_version' => -1,
                'protocol_skewed' => false, 'capabilities_declared' => false,
                'job_kinds' => [], 'unknown_job_kinds' => [], 'supports' => [],
                'last_report_utc' => '2026-09-22T20:00:00Z', 'last_report_age_seconds' => 60,
                'vms' => 0, 'runs' => 0, 'stored_bytes' => 0, 'free_bytes' => 0,
                'last_error' => '', 'refusal' => "is not one of this manager's configured sites",
                'bootchecks' => [], 'schedules' => [],
            ],
        ],
    ],
    'error' => null,
]);
check('the sites page renders an active site', strpos($sitesHtml, 'ACME-DESK') !== false);
check('the sites page renders the pending badge', strpos($sitesHtml, 'badge-pending') !== false);
check('the sites page says why a stranger gets no work',
    strpos($sitesHtml, 'is not one of this manager') !== false);
check('the sites page renders the boot verdict the site reported',
    strpos($sitesHtml, 'last verdict passed (1/1 checked') !== false);
check('the sites page renders the schedule the site is keeping',
    strpos($sitesHtml, 'all captured on time') !== false);
check('the sites page keeps undeclared apart from none',
    strpos($sitesHtml, 'undeclared') !== false);
check('the sites page lists neither the jobs an agent accepts nor the ones it declines',
    strpos($sitesHtml, 'accept:') === false && strpos($sitesHtml, 'accepts:') === false
    && strpos($sitesHtml, '>capture<') === false && strpos($sitesHtml, '>verify<') === false,
    'ACME-DESK takes verify and declines capture: both are normal, so no line');

// The storage line: where the site says it writes, held against the declaration,
// with "cannot tell" kept as its own answer. The three outcomes are rendered one
// site at a time so an assertion cannot be satisfied by a neighbouring row.
$storageMatchHtml = $renderView('sites', [
    'state' => ['registry' => [], 'sites' => [site_storage_site()]],
    'error' => null,
]);
check('the sites page shows where a site says it writes',
    strpos($storageMatchHtml, 'storage: match') !== false
    && strpos($storageMatchHtml, '10.20.30.9:/sites') !== false
    && strpos($storageMatchHtml, 'writing exactly where declared') !== false);
check('the sites page storage line leads to the Storage page',
    strpos($storageMatchHtml, 'r=storage') !== false
    && strpos($storageMatchHtml, '#site-storage') !== false);

$storageMismatchHtml = $renderView('sites', [
    'state' => ['registry' => [], 'sites' => [site_storage_site([
        'storage_status' => [
            'declared' => ['nas' => '10.20.30.9:/sites', 'mount' => '/mnt/site', 'root' => '/mnt/site/agents/desk'],
            'in_effect' => ['nas' => '10.20.30.9:/sites', 'mount' => '/mnt/other', 'root' => '/mnt/other/agents/desk'],
            'match' => false,
            'differs' => ['mount', 'root'],
            'note' => 'the site is writing somewhere else than declared: mount, root',
        ],
    ])]],
    'error' => null,
]);
check('the sites page flags a site writing somewhere else',
    strpos($storageMismatchHtml, 'storage: mismatch') !== false
    && strpos($storageMismatchHtml, 'badge-failed') !== false
    && strpos($storageMismatchHtml, 'somewhere else than declared') !== false);
check('the sites page mismatch names the differing fields and both locations',
    strpos($storageMismatchHtml, 'differs: mount, root') !== false
    && strpos($storageMismatchHtml, 'in effect:') !== false
    && strpos($storageMismatchHtml, 'declared:') !== false
    && strpos($storageMismatchHtml, '/mnt/other') !== false);

$storageUnknownHtml = $renderView('sites', [
    'state' => ['registry' => [], 'sites' => [site_storage_site([
        'storage' => null,
        'storage_status' => [
            'declared' => ['nas' => '10.20.30.9:/sites', 'mount' => '/mnt/site', 'root' => '/mnt/site/agents/desk'],
            'in_effect' => null,
            'match' => null,
            'differs' => [],
            'note' => 'this site has not reported where it writes, so the declaration is unconfirmed',
        ],
    ])]],
    'error' => null,
]);
check('a site that has not confirmed is "cannot tell"',
    strpos($storageUnknownHtml, 'storage: cannot tell') !== false
    && strpos($storageUnknownHtml, 'declaration is unconfirmed') !== false);
check('"cannot tell" still shows the declaration that is waiting',
    strpos($storageUnknownHtml, 'declared:') !== false
    && strpos($storageUnknownHtml, '/mnt/site/agents/desk') !== false);
check('"cannot tell" is never shown as a match',
    strpos($storageUnknownHtml, 'storage: match') === false
    && strpos($storageUnknownHtml, 'writing exactly where declared') === false);

// A site location is a value out of the agent's report, so it is text, never markup.
$storageEscapedHtml = $renderView('sites', [
    'state' => ['registry' => [], 'sites' => [site_storage_site([
        'storage' => ['nas' => '<script>alert(1)</script>', 'mount' => '/mnt/x', 'root' => '/mnt/x/y'],
        'storage_status' => [
            'declared' => ['nas' => '<script>alert(1)</script>', 'mount' => '/mnt/x', 'root' => '/mnt/x/y'],
            'in_effect' => ['nas' => '<script>alert(1)</script>', 'mount' => '/mnt/x', 'root' => '/mnt/x/y'],
            'match' => true,
            'differs' => [],
            'note' => '',
        ],
    ])]],
    'error' => null,
]);
check('a storage location out of a site report cannot inject markup',
    strpos($storageEscapedHtml, '<script>alert(1)') === false
    && strpos($storageEscapedHtml, '&lt;script&gt;') !== false);

$dispatchesHtml = $renderView('dispatches', [
    'dispatches' => [
        [
            'id' => 'abcdef1234567890', 'agent' => 'ACME-DESK', 'kind' => 'verify',
            'vm' => 'linux-hv01', 'state' => 'success', 'created_utc' => '2026-09-22T20:00:00Z',
            'evidence' => 'digest 0ad1eb2f matches the manifest', 'detail' => 're-read 36 runs',
            'progress' => '', 'progress_utc' => '', 'error' => '',
        ],
        [
            'id' => 'fedcba0987654321', 'agent' => 'ACME-DESK', 'kind' => 'verify',
            'vm' => 'linux-hv01', 'state' => 'queued', 'created_utc' => '2026-09-22T20:00:00Z',
            'evidence' => '', 'detail' => '', 'progress' => '', 'progress_utc' => '',
            'error' => "'ACME-DESK' returned no acceptance (exit 1): Permission denied",
        ],
        [
            'id' => 'ffff000011112222', 'agent' => 'ACME-VMWARE', 'kind' => 'verify',
            'vm' => 'TEST-IMAGE-VMWARE', 'state' => 'failed',
            'created_utc' => '2026-09-22T20:00:00Z', 'evidence' => '',
            'detail' => "no run of 'TEST-IMAGE-VMWARE' is stored here",
            'progress' => "claimed 'verify' for 'TEST-IMAGE-VMWARE'",
            'progress_utc' => '2026-09-22T20:01:00Z', 'error' => '',
        ],
        [
            'id' => '0123456789abcdef', 'agent' => 'ACME-DESK', 'kind' => 'verify',
            'vm' => 'linux-hv01', 'state' => 'running', 'created_utc' => '2026-09-22T20:00:00Z',
            'evidence' => '', 'detail' => '',
            'progress' => 'read 2.6 GiB in 34 run(s) of 32.0 GiB in 30s',
            'progress_utc' => '2026-09-22T20:01:00Z', 'error' => '',
        ],
        [
            'id' => 'aaaabbbbccccdddd', 'agent' => 'ACME-DESK', 'kind' => 'capture',
            'vm' => 'X', 'state' => 'lost', 'created_utc' => '2026-09-22T20:00:00Z',
            'evidence' => '', 'detail' => '', 'progress' => '', 'progress_utc' => '', 'error' => '',
        ],
    ],
    'agents' => [['name' => 'ACME-DESK', 'job_kinds' => ['verify']]],
    'sending' => ['name' => 'ACME-DESK', 'job_kinds' => ['verify']],
    'acceptedKinds' => ['verify'],
    'error' => null,
    'canDispatch' => true,
    'csrf' => 'token',
]);
check('the dispatched-jobs page renders evidence as the agent reported it',
    strpos($dispatchesHtml, 'matches the manifest') !== false);
check('the dispatched-jobs page shows a delivery failure as queued, not failed',
    strpos($dispatchesHtml, 'Permission denied') !== false
    && strpos($dispatchesHtml, 'not delivered') !== false
    && strpos($dispatchesHtml, 'the manager could not hand it over; the agent never had it') !== false);
check('the dispatched-jobs page shows what a running job last said',
    strpos($dispatchesHtml, 'read 2.6 GiB in 34 run(s)') !== false);
// A failed job's last progress note is not why it failed. Measured against the
// live page: a job that failed for "no run stored here" displayed the stale
// "claimed ..." line instead of the reason.
check('the dispatched-jobs page shows why a failed job failed, not its last progress',
    strpos($dispatchesHtml, 'no run of') !== false);
check('the dispatched-jobs page keeps lost apart from failed',
    strpos($dispatchesHtml, 'lost (not a failure)') !== false);
// The form offers the intersection of what this manager can send and what the
// chosen agent declares. Offering all four to an agent that declares one is an
// offer to fail: the job is delivered, refused, and the operator learns the rule
// from an error.
check('the send form offers the job the agent declares',
    strpos($dispatchesHtml, '<option value="verify">') !== false);
check('the send form does not offer a job the agent would refuse',
    strpos($dispatchesHtml, '<option value="capture">') === false
        && strpos($dispatchesHtml, '<option value="bootcheck">') === false
        && strpos($dispatchesHtml, '<option value="prune">') === false,
    'capture, bootcheck and prune are all outside this agent\'s declaration');
check('the send form says whose declaration the list came from',
    strpos($dispatchesHtml, 'What ACME-DESK declares it will accept') !== false);

$undeclared = $renderView('dispatches', [
    'dispatches' => [],
    'agents' => [['name' => 'ACME-OLD', 'job_kinds' => []]],
    'sending' => ['name' => 'ACME-OLD', 'job_kinds' => []],
    'acceptedKinds' => [],
    'error' => null, 'canDispatch' => true, 'csrf' => 'token',
]);
check('an agent that declares nothing cannot be sent anything',
    strpos($undeclared, 'declares no job kinds') !== false
        && strpos($undeclared, 'disabled') !== false
        && strpos($undeclared, 'unknown rather than unable') !== false,
    'and it says why the form will not guess');

// Escaping: an agent name out of the database is text, never markup.
$escaped = $renderView('sites', [
    'state' => [
        'registry' => [],
        'sites' => [[
            'name' => '<script>alert(1)</script>', 'state' => 'active', 'admitted' => true,
            'reported' => true, 'hypervisor' => '<b>x</b>', 'protocol_version' => 1,
            'capabilities_declared' => true, 'job_kinds' => ['<i>verify</i>'],
            'unknown_job_kinds' => [], 'supports' => [], 'vms' => 0, 'runs' => 0,
            'stored_bytes' => 0, 'free_bytes' => 0, 'last_report_utc' => '2026-09-22T20:00:00Z',
            'last_report_age_seconds' => 1, 'last_error' => '', 'refusal' => '',
        ]],
    ],
    'error' => null,
]);
check('a site name out of the database cannot inject markup',
    strpos($escaped, '<script>alert(1)') === false && strpos($escaped, '&lt;script&gt;') !== false);

// ---------------------------------------------------------------------------
// Boot checks: the local verdicts and the sites' own
//
// A boot check is a fact about a backup, and this appliance is no longer the
// only place backups live. The site's verdicts are claims made on the far side,
// so the page has to say whose evidence each line is -- and keep apart an image
// proved to boot from one proved on *earlier* bytes that the site no longer
// holds.
// ---------------------------------------------------------------------------

$bootcheckHtml = $renderView('bootcheck', [
    'state' => ['enabled' => 1, 'timeout_seconds' => 600, 'datastore' => 'bkp_Vol'],
    'checks' => [[
        'vm' => 'local-vm', 'status' => 'passed', 'evidence' => 'VMware Tools running',
        'job_id' => 'abc123', 'started_utc' => '2026-09-22T20:00:00Z',
        'finished_utc' => '2026-09-22T20:06:00Z', 'seconds' => 360,
    ]],
    'vms' => [['name' => 'local-vm']],
    'sites' => [
        ['name' => 'ACME-DESK', 'bootchecks' => [
            'checked' => 1, 'failed' => 0, 'unproved_newest' => 1, 'never' => 0,
            'passed' => 1, 'inconclusive' => 0,
            'vms' => [[
                'name' => 'linux-hv01', 'status' => 'passed',
                'checked_utc' => '2026-09-22T19:13:00Z', 'age_seconds' => 120,
                'evidence' => 'the guest answered: integration services heartbeat OK',
                'proves_held_image' => false, 'is_newest_run' => false,
                'run' => '20260922T185408Z-53b04b6e',
            ]],
        ]],
        ['name' => 'ACME-VMWARE', 'bootchecks' => [
            'checked' => 0, 'failed' => 0, 'unproved_newest' => 1, 'never' => 1,
            'passed' => 0, 'inconclusive' => 0,
            'vms' => [[
                'name' => 'TEST-IMAGE-VMWARE', 'status' => 'never',
                'checked_utc' => '', 'age_seconds' => -1, 'evidence' => '',
                'proves_held_image' => false, 'is_newest_run' => true,
                'run' => '20260922T223000Z',
            ]],
        ]],
    ],
    'error' => null,
    'canStart' => false,
    'datastore' => 'bkp_Vol',
    'timeout' => 600,
    'csrf' => 'token',
]);
check('the boot-check page renders the sites\' verdicts',
    strpos($bootcheckHtml, 'What the remote sites report') !== false
    && strpos($bootcheckHtml, 'ACME-DESK') !== false);
check('the boot-check page attributes a site verdict to the site',
    strpos($bootcheckHtml, 'made on the far side') !== false);
check('the boot-check page says when a verdict proved earlier bytes, not the held image',
    strpos($bootcheckHtml, 'not the one it holds now') !== false);
check('the boot-check page shows an image that was never checked as never',
    strpos($bootcheckHtml, 'TEST-IMAGE-VMWARE') !== false
    && strpos($bootcheckHtml, 'never') !== false);

// A Docker project with no health check (2026-11-15): its check is skipped and
// writes no verdict, and the report says why rather than *never*.
$unprovableHtml = $renderView('bootcheck', [
    'state' => ['enabled' => 1, 'timeout_seconds' => 600, 'datastore' => ''], 'checks' => [], 'vms' => [],
    'sites' => [['name' => 'DOCKER-TEST', 'bootchecks' => [
        'checked' => 0, 'failed' => 0, 'unproved_newest' => 0, 'never' => 0, 'unprovable' => 1,
        'passed' => 0, 'inconclusive' => 0,
        'vms' => [[
            'name' => 'nohc', 'status' => 'unprovable', 'checked_utc' => '', 'age_seconds' => -1,
            'evidence' => 'skipped: no container of nohc has a health check (web).',
            'proves_held_image' => false, 'is_newest_run' => true, 'run' => '20261115T052428Z-0df8baf0',
        ]],
    ]]],
    'error' => null, 'canStart' => false, 'datastore' => '', 'timeout' => 600, 'csrf' => 'token',
]);
check('the boot-check page names a project no check can judge, and says why',
    strpos($unprovableHtml, 'cannot be checked') !== false
    && strpos($unprovableHtml, 'has a health check (web)') !== false);

// --- the same form pointed at a site -----------------------------------------

$siteFormFixture = [
    'name' => 'ACME-VMWARE', 'reported' => true, 'hypervisor' => 'vmware',
    'job_kinds' => ['verify'], 'vms_held' => ['TEST-IMAGE-VMWARE'],
];

$remoteForm = render_bootcheck([
    'selectedSite' => 'ACME-VMWARE',
    'siteVmNames' => ['TEST-IMAGE-VMWARE'],
    'siteAcceptsCheck' => false,
    'sites' => [$siteFormFixture],
]);
check('choosing a site offers the VMs that site reports holding',
    strpos($remoteForm, 'TEST-IMAGE-VMWARE') !== false
        && strpos($remoteForm, 'cannot see that repository') !== false);
check('a site whose agent does not take boot-check jobs cannot be asked',
    strpos($remoteForm, 'does not accept boot-check jobs') !== false
        && strpos($remoteForm, 'disabled') !== false
        // Whitespace-tolerant: the sentence wraps in the template, and asserting on
        // where a line happens to break is how two of these checks failed already.
        && preg_match('/it\s+declares/', $remoteForm) === 1
        && strpos($remoteForm, 'verify') !== false,
    'and it says what the agent does accept');
check('the local restore options are not offered for a site',
    strpos($remoteForm, 'name="at"') === false
        && strpos($remoteForm, 'name="timeout_seconds"') === false
        && strpos($remoteForm, 'name="keep"') === false,
    'a scratch datastore here is meaningless on a machine 300 miles away');

$acceptingForm = render_bootcheck([
    'selectedSite' => 'ACME-VMWARE',
    'siteVmNames' => ['TEST-IMAGE-VMWARE'],
    'siteAcceptsCheck' => true,
    'sites' => [array_merge($siteFormFixture, ['job_kinds' => ['verify', 'bootcheck']])],
]);
check('a site that accepts boot-check jobs can be asked',
    strpos($acceptingForm, 'Ask ACME-VMWARE to check it') !== false
        && strpos($acceptingForm, 'disabled') === false);
check('the site request says the restore point is the agent\'s decision',
    strpos($acceptingForm, 'the agent&#039;s own decisions') !== false
        || strpos($acceptingForm, "agent's own decisions") !== false);

// ---------------------------------------------------------------------------
// The Repository page groups its records by the machine that holds them
//
// A repository stopped being one machine when the sites arrived: each holds its
// own, and this appliance holds no runs of its own for them. So the site is the
// record and the backups collapse behind it — and a site's rows are its claims,
// which the page has to say rather than imply it measured them.
// ---------------------------------------------------------------------------

$localOnly = render_repository([backup_row(1024, 2048)]);

$withSites = render_repository([backup_row(1024, 2048)], [], ['sites' => [[
    'name' => 'ACME-VMWARE', 'state' => 'active', 'reported' => true, 'hypervisor' => 'vmware',
    'job_kinds' => ['verify'],
    'vm_records' => [[
        'name' => 'TEST-IMAGE-VMWARE', 'runs' => 1, 'stored_bytes' => 671088640,
        'newest_utc' => '2026-09-22T22:30:00Z', 'newest_digest' => '0ad1eb2f423aa37dac0c9dae',
        'checkpoint_type' => 'full', 'boot_status' => 'never', 'proves_held_image' => false,
        'overdue' => false, 'never_captured' => false,
    ]],
]]]);
check('the repository page names the site that holds other backups',
    strpos($withSites, 'ACME-VMWARE') !== false && strpos($withSites, 'vmware') !== false);
check('a site\'s records are collapsed behind its own record',
    preg_match('/<details class="card site-group" id="site-ACME-VMWARE">\s*<summary[^>]*>\s*<span class="site-name">ACME-VMWARE/',
        $withSites) === 1,
    'the site summary is closed by default, unlike this appliance');
check('a site\'s backup record shows its runs, size, newest run and digest',
    strpos($withSites, 'TEST-IMAGE-VMWARE') !== false
        && strpos($withSites, '2026-09-22 22:30:00 UTC') !== false
        && strpos($withSites, '0ad1eb2f423aa37d') !== false);
check('a site\'s rows are described as the site\'s claims, not measurements',
    strpos($withSites, 'cannot see those bytes') !== false
        && strpos($withSites, 'not per run') !== false);

$quietSite = render_repository([], [], ['sites' => [[
    'name' => 'ACME-DESK', 'state' => 'enrolled', 'reported' => false,
    'hypervisor' => 'hyperv', 'job_kinds' => [], 'vm_records' => [],
]]]);
check('a site that has never reported says so rather than showing nothing',
    strpos($quietSite, 'has never reported') !== false
        && strpos($quietSite, 'knows nothing about') !== false);
check('a site with no local backups still appears',
    strpos($quietSite, 'ACME-DESK') !== false,
    'the page is about the estate, not only about this appliance');

$earlierBytes = render_repository([], [], ['sites' => [[
    'name' => 'ACME-DESK', 'state' => 'active', 'reported' => true, 'hypervisor' => 'hyperv',
    'job_kinds' => ['verify'],
    'vm_records' => [[
        'name' => 'linux-hv01', 'runs' => 2, 'stored_bytes' => 2048,
        'newest_utc' => '2026-09-22T18:54:08Z', 'newest_digest' => 'bb0dff067848',
        'boot_status' => 'passed', 'proves_held_image' => false,
        'overdue' => true, 'never_captured' => false,
    ]],
]]]);
check('a site verdict on earlier bytes says which image it proved',
    strpos($earlierBytes, 'an earlier image, not the one it holds') !== false);
check('a site VM that is behind its schedule is marked',
    strpos($earlierBytes, 'overdue') !== false);

// The Proved column (2026-11-25): each fact about a VM's backups is its own badge,
// and what the manager does not know is shown as not known, never as fine.
$provedRecord = static fn (array $facts): array => [
    'name' => 'web01', 'runs' => 3, 'stored_bytes' => 4096, 'newest_utc' => '2026-11-24T07:00:00Z',
    'newest_digest' => 'aa11', 'boot_status' => 'passed', 'proves_held_image' => true,
    'overdue' => false, 'never_captured' => false, 'facts' => $facts,
];
$provedSite = static fn (array $record): string => render_repository([], [], ['sites' => [[
    'name' => 'KVM-MAIN', 'state' => 'active', 'reported' => true, 'hypervisor' => 'libvirt',
    'job_kinds' => ['capture'], 'vm_records' => [$record],
]]]);
$allProved = $provedSite($provedRecord([
    'scan' => ['verdict' => 'clean', 'run' => '20261124T070000Z', 'scanned_utc' => '2026-11-24T14:30:00Z', 'newest' => true],
    'reread' => ['state' => 'ok', 'finished_utc' => '2026-11-24T14:19:03Z', 'detail' => '', 'newest' => true],
    'offsite' => ['run' => '20261124T070000Z', 'copied_utc' => '2026-11-24T11:00:45Z', 'locked_until' => '2026-12-24T11:00:45Z', 'newest' => true],
    'kept' => ['run' => '20261124T070000Z', 'created_utc' => '2026-11-24T07:00:00Z', 'proof' => 'boot+clean'],
]));
check('the Proved column shows each fact about a VM\'s backups as its own badge',
    strpos($allProved, '<th>Proved</th>') !== false
    && strpos($allProved, '✓ booted') !== false && strpos($allProved, '✓ clean') !== false
    && strpos($allProved, '✓ re-read') !== false && strpos($allProved, '🔒 sealed, locked to 2026-12-24') !== false
    && strpos($allProved, '★ kept 2026-11-24') !== false);
$noneKnown = $provedSite($provedRecord(['scan' => null, 'reread' => null, 'offsite' => null, 'kept' => null]));
check('what is not known about a VM\'s backups is shown as not known, and nothing is claimed for it',
    strpos($noneKnown, '– not scanned') !== false && strpos($noneKnown, '– not re-read') !== false
    && strpos($noneKnown, 'sealed') === false && strpos($noneKnown, '★ kept') === false
    && strpos($noneKnown, '✓ clean') === false && strpos($noneKnown, '✓ re-read') === false);
$badNews = $provedSite($provedRecord([
    'scan' => ['verdict' => 'infected', 'run' => 'r', 'scanned_utc' => '2026-11-24T14:30:00Z', 'newest' => true],
    'reread' => ['state' => 'bad', 'finished_utc' => '2026-11-24T14:19:03Z', 'detail' => 'disk.raw does not match its digest'],
    'offsite' => null, 'kept' => null,
]));
check('an infected scan and a failed re-read are shown as failures, with the reason on the badge',
    strpos($badNews, 'badge-failed" title="Malware scan') !== false && strpos($badNews, '✗ infected') !== false
    && strpos($badNews, '✗ re-read failed') !== false && strpos($badNews, 'does not match its digest') !== false);
$halfRead = $provedSite($provedRecord([
    'scan' => ['verdict' => 'incomplete', 'run' => 'r', 'scanned_utc' => '2026-12-09T07:46:04Z', 'newest' => true,
               'detail' => 'not mounted, so not scanned: /srv/data (PARTUUID=0bad)'],
    'reread' => null, 'offsite' => null, 'kept' => null,
]));
check('an incomplete scan says why on its badge (2026-12-09)',
    strpos($halfRead, 'badge-warning" title="Malware scan of the backup r, 2026-12-09. not mounted, so not scanned: /srv/data (PARTUUID=0bad)') !== false);
$olderScan = $provedSite($provedRecord([
    'scan' => ['verdict' => 'clean', 'run' => '20261123T070000Z', 'scanned_utc' => '2026-11-23T14:30:00Z', 'newest' => false],
    'reread' => null, 'offsite' => null, 'kept' => null,
]));
$levelOf = static fn (string $level, array $failed = [], array $missing = []): string => $provedSite($provedRecord([
    'scan' => null, 'reread' => null, 'offsite' => null, 'kept' => null,
    'assurance' => ['level' => $level, 'failed' => $failed, 'missing' => $missing],
]));
check('one colour sums a VM up: green when all is proved, yellow when part is, red when something failed',
    strpos($levelOf('green'), 'badge-success assurance" title="Every check that applies was done and passed">● all proved') !== false
    && strpos($levelOf('yellow', [], ['not scanned yet', 'not re-read yet']), 'badge-warning assurance" title="not scanned yet; not re-read yet">● partly proved') !== false
    && strpos($levelOf('red', ['infected'], ['not re-read yet']), 'badge-failed assurance" title="infected; not re-read yet">● failed') !== false);
check('a VM with nothing proved yet and nothing failed is grey, not yellow',
    strpos($levelOf('grey', [], ['not booted yet']), 'badge-unknown assurance" title="not booted yet">● not proved yet') !== false);
check('unknown badges are grey with a border and text of their own, readable on the card',
    preg_match('/\.badge-unknown \{[^}]*border-color: #6b7a8f;[^}]*color: var\(--muted\);/', (string) file_get_contents(dirname(__DIR__) . '/public/assets/app.css')) === 1);
check('a record from before the colours shows no colour rather than a guessed one',
    strpos($noneKnown, 'assurance') === false);
$olderFacts = $provedSite($provedRecord([
    'scan' => null, 'kept' => null,
    'reread' => ['state' => 'ok', 'finished_utc' => '2026-11-23T14:19:03Z', 'detail' => '', 'newest' => false],
    'offsite' => ['run' => '20261123T070000Z', 'copied_utc' => '2026-11-23T11:00:45Z', 'locked_until' => '2026-12-23T11:00:45Z', 'newest' => false],
]));
check('a re-read or an offsite copy of an older backup is shown as not yet for the newest',
    strpos($olderFacts, '– newest not re-read yet') !== false && strpos($olderFacts, '✓ re-read') === false
    && strpos($olderFacts, 'badge badge-unknown" title="The newest offsite copy, 20261123T070000Z') !== false
    && strpos($olderFacts, '🔒 sealed (an older backup), locked to 2026-12-23') !== false);
check('a clean scan of an older backup is not shown as the newest one being clean',
    strpos($olderScan, 'not the newest backup yet') !== false
    && strpos($olderScan, 'badge badge-unknown" title="Malware scan') !== false);

// ===========================================================================
// Schedules: the VM field offers only the chosen agent's scope
// ===========================================================================

/** Render the Schedules page the way its controller would. */
function render_schedules(array $agents, string $editVm = '', ?array $editing = null,
                          bool $localBackups = true, array $kept = []): string
{
    $schedules = $editing === null ? [] : [$editing];
    $error = null;
    $vms = [['name' => 'local-vm', 'datacenter' => 'DC', 'cluster' => 'C1']];
    $vmsError = null;
    $weekdays = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'];
    $disks = [];
    $agentSchedules = $kept;
    $csrf = 'csrf-token';
    ob_start();
    include dirname(__DIR__) . '/src/Views/schedules.php';
    return (string) ob_get_clean();
}

// Backup windows: the schedule no longer names a time; its site's window decides.
$windowRow = ['vm' => 'w11', 'agent' => 'ACME-VMWARE', 'enabled' => true, 'time_of_day' => '02:00',
              'days' => ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'], 'full_on' => ['sun'],
              'full_every_days' => 0, 'timezone' => '', 'next_run_utc' => '2026-10-15T04:00:00Z',
              'last_run_utc' => '2026-10-14T06:00:00Z', 'last_status' => 'failed', 'last_job_id' => 'abc',
              'later_success_utc' => '2026-10-14T14:04:08Z',
              'queued_at' => ['source' => 'window', 'site' => 'ACME-VMWARE', 'time_of_day' => '00:00',
                              'timezone' => 'America/New_York']];
$windowSchedules = render_schedules([], 'w11', $windowRow);
check('the schedule form has no time of day or time zone to fill in, and says who decides',
    strpos($windowSchedules, 'type="time"') === false && strpos($windowSchedules, 'Timezone (optional)') === false
    && strpos($windowSchedules, 'name="time_of_day" value="02:00"') !== false
    && strpos($windowSchedules, 'once its agent\'s backup window opens') !== false);
check('the schedule list has no Time column, and days are said the short way',
    strpos($windowSchedules, '<th>Time</th>') === false && strpos($windowSchedules, 'Every day') !== false
    && strpos($windowSchedules, 'Mon, Tue') === false);
check('a schedule queued by its site\'s window says so under its next run',
    strpos($windowSchedules, 'when ACME-VMWARE\'s window opens') !== false);
check('a failed last run that a later backup made good says so',
    strpos($windowSchedules, 'a later backup succeeded') !== false);
$everyRun = $windowRow;
$everyRun['full_on'] = $everyRun['days'];
$everyRun['queued_at'] = ['source' => 'time', 'site' => '', 'time_of_day' => '02:00', 'timezone' => ''];
$everyRunPage = render_schedules([], 'w11', $everyRun);
check('fulls on every scheduled day read "Every run"; a site without hours keeps its time',
    strpos($everyRunPage, 'Every run') !== false
    && strpos($everyRunPage, '02:00') !== false && strpos($everyRunPage, 'its site has no production hours') !== false);

// Each schedule says where its VM stands offsite, and the form can leave it out.
$offsiteRow = $windowRow;
$offsiteRow['offsite'] = true;
$offsiteRow['offsite_status'] = ['state' => 'copied', 'run' => 'r1', 'alarm_hours' => 36,
                                 'copied_utc' => gmdate('Y-m-d\\TH:i:s\\Z', time() - 3600)];
$offsitePage = render_schedules([], 'w11', $offsiteRow);
check('the schedule list has an Offsite column, and a fresh copy reads "copied"',
    strpos($offsitePage, '<th>Offsite</th>') !== false && strpos($offsitePage, 'badge-success">copied') !== false);
check('the form ticks "Copy offsite" for a VM that is copied',
    strpos($offsitePage, 'name="offsite" value="1" checked') !== false);
$offsiteRow['offsite_status']['copied_utc'] = gmdate('Y-m-d\\TH:i:s\\Z', time() - 48 * 3600);
check('a copy older than the alarm reads "late"',
    strpos(render_schedules([], 'w11', $offsiteRow), 'badge-failed">late') !== false);
$offsiteRow['offsite'] = false;
$offsiteRow['offsite_status'] = ['state' => 'unticked', 'alarm_hours' => 36];
$untickedPage = render_schedules([], 'w11', $offsiteRow);
check('a VM unticked here reads "not copied" and the box is clear',
    strpos($untickedPage, 'unticked on this page') !== false
    && strpos($untickedPage, 'name="offsite" value="1">') !== false);
$offsiteRow['offsite_status'] = ['state' => 'off'];
check('a site that does not copy offsite says so',
    strpos(render_schedules([], 'w11', $offsiteRow), 'site not copied offsite') !== false);

// An agent's VM is not in this appliance's vSphere: its name links to its site's record.
check('a schedule of an agent\'s VM links to the site on the Repository page, not the vSphere VM page',
    strpos($windowSchedules, 'r=repository#site-ACME-VMWARE') !== false
    && strpos($windowSchedules, 'name=w11') === false);

// A site that picks its own fulls (wbadmin) is offered no full days.
$winpcAgent = ['name' => 'ACME-WINPC', 'hypervisor' => 'windows', 'inventory' => null];
$ownFulls = $windowRow;
$ownFulls['vm'] = 'w11-desk';
$ownFulls['agent'] = 'ACME-WINPC';
$ownFulls['full_on'] = [];
$ownFulls['agent_chooses_full'] = true;
$ownFullsPage = render_schedules([$winpcAgent], 'w11-desk', $ownFulls);
check('a schedule on a site that picks its own fulls hides the full days and says the agent decides',
    strpos($ownFullsPage, 'the agent\'s choice') !== false
    && strpos($ownFullsPage, 'data-own-fulls="1"') !== false
    && preg_match('/<fieldset class="fieldset" data-full-fields hidden>/', $ownFullsPage) === 1
    && preg_match('/<p class="muted small" data-own-fulls-note>/', $ownFullsPage) === 1);
check('any other site keeps its full days',
    preg_match('/<fieldset class="fieldset" data-full-fields>/', $windowSchedules) === 1
    && preg_match('/data-own-fulls-note hidden/', $windowSchedules) === 1);

// The NAS snapshots card on the Storage page.
$nasPage = render_storage(['nasSnapshots' => ['configured' => true, 'max_age_hours' => 26, 'datasets' => [
    ['nas' => 'vmw', 'dataset' => 'tank/vmbackup', 'checked' => true, 'problem' => '', 'snapshots' => 14,
     'newest_utc' => '2026-10-15T13:00:00Z', 'tasks' => [['schedule' => '0 9 * * *', 'lifetime' => '2 week',
     'enabled' => true, 'state' => 'FINISHED', 'last_run_utc' => '2026-10-15T13:00:00Z']]],
    ['nas' => 'vmw', 'dataset' => 'tank/vmbackup-vmware', 'checked' => true,
     'problem' => 'no snapshot task covers it', 'snapshots' => 0, 'tasks' => []],
    ['nas' => 'hyv', 'dataset' => 'media/vmbackup-hyv', 'checked' => false,
     'problem' => 'not checked: hyv it refused the API key (HTTP 401)', 'snapshots' => 0, 'tasks' => []],
]]]);
check('the Storage page lists every watched dataset with its task and its status',
    strpos($nasPage, 'NAS snapshots of the backup shares') !== false
    && strpos($nasPage, '0 9 * * *, kept 2 week') !== false
    && strpos($nasPage, '>ok<') !== false
    && strpos($nasPage, 'no recent snapshot') !== false && strpos($nasPage, 'no snapshot task covers it') !== false
    && strpos($nasPage, 'not checked') !== false && strpos($nasPage, 'refused the API key') !== false);
check('with no NAS watched the Storage page says nobody would be told',
    strpos(render_storage(['nasSnapshots' => ['configured' => false, 'datasets' => []]]), 'No NAS is watched yet') !== false);

/** The options of one datalist, by id. */
function datalist_values(string $html, string $id): array
{
    if (!preg_match('/<datalist id="' . preg_quote($id, '/') . '">(.*?)<\/datalist>/s', $html, $m)) {
        return [];
    }
    preg_match_all('/<option value="([^"]*)"/', $m[1], $values);
    return $values[1];
}

// The manager backs nothing up itself any more (backup.local_backups off,
// 2026-10-14): a new schedule offers agents only; an old local one still shows
// what it is, so it can be moved to an agent or disabled.
$offPage = render_schedules([['name' => 'ACME-VMWARE', 'hypervisor' => 'vmware', 'job_kinds' => ['capture'],
                               'vm_records' => [], 'vm_schedules' => []]], '', null, false);
check('with local backups off a new schedule offers no local backup',
    strpos($offPage, 'This appliance (local backup)') === false
    && strpos($offPage, 'The agent that backs the VM up.') !== false
    && strpos($offPage, 'ACME-VMWARE (vmware agent)') !== false);
$oldLocal = render_schedules([], 'mail01.lab_',
    ['vm' => 'mail01.lab_', 'agent' => '', 'enabled' => 1, 'time_of_day' => '01:00',
     'days' => ['mon'], 'full_on' => ['wed'], 'timezone' => '', 'disks' => [], 'verify' => 1], false);
check('an old local schedule still shows it is local, and that it is not run',
    strpos($oldLocal, 'the manager backs up nothing itself: choose its agent') !== false);

$scopeAgents = [
    ['name' => 'ACME-PVE', 'hypervisor' => 'kvm', 'job_kinds' => ['capture'],
     'inventory' => ['vms' => [['name' => 'rocky-pve', 'id' => '10000', 'power_state' => 'running']],
                     'error' => '', 'listed_utc' => '2026-10-03T15:00:00Z'],
     'vm_records' => [], 'vm_schedules' => []],
    ['name' => 'ACME-VMWARE', 'hypervisor' => 'vmware', 'job_kinds' => ['capture'],
     'inventory' => ['vms' => [['name' => 'mail01.lab_', 'id' => 'vm-1', 'power_state' => 'poweredOn']],
                     'error' => '', 'listed_utc' => '2026-10-03T15:00:00Z'],
     'vm_records' => [['name' => 'jupyter01.lab_']], 'vm_schedules' => []],
    ['name' => 'ACME-DESK', 'hypervisor' => 'hyperv', 'job_kinds' => ['capture'],
     'inventory' => ['vms' => [], 'error' => 'WinRM refused', 'listed_utc' => ''],
     'vm_records' => [['name' => 'linux-hv01']], 'vm_schedules' => []],
];
$scopeHtml = render_schedules($scopeAgents);
same('a Proxmox agent offers its guests by VMID', ['10000'],
    datalist_values($scopeHtml, 'schedule-vms-0'));
same('a vmware agent offers its own inventory and what it holds',
    ['mail01.lab_', 'jupyter01.lab_'], datalist_values($scopeHtml, 'schedule-vms-1'));
same('an agent whose listing failed still offers what it holds', ['linux-hv01'],
    datalist_values($scopeHtml, 'schedule-vms-2'));
same('this appliance offers its own inventory', ['local-vm'],
    datalist_values($scopeHtml, 'schedule-vms-local'));
check('each agent choice names its own list',
    strpos($scopeHtml, 'value="ACME-VMWARE" data-list="schedule-vms-1"') !== false);
check('a new schedule starts on this appliance\'s list',
    strpos($scopeHtml, 'id="schedule-vm" list="schedule-vms-local"') !== false);
check('the browser adds no names typed for other agents',
    strpos($scopeHtml, 'id="schedule-vm"') !== false
    && preg_match('/id="schedule-vm"[^>]*autocomplete="off"/', $scopeHtml) === 1);
check('a failed listing is explained, not shown as an empty hypervisor',
    strpos($scopeHtml, 'ACME-DESK could not list its hypervisor: WinRM refused') !== false);

$editingAgent = render_schedules($scopeAgents, 'mail01.lab_',
    ['vm' => 'mail01.lab_', 'agent' => 'ACME-VMWARE', 'enabled' => true,
     'time_of_day' => '01:00', 'days' => ['mon'], 'full_on' => ['wed']]);
check('editing an agent\'s schedule opens on that agent\'s list',
    strpos($editingAgent, 'id="schedule-vm" list="schedule-vms-1"') !== false
    && strpos($editingAgent, 'value="ACME-VMWARE" data-list="schedule-vms-1" data-own-fulls="0" data-offsite="0" data-verify="1" selected') !== false);

// The form as a KVM install shows it (2026-11-12, the install recording's shot 10):
// a full on Sunday only, and no Copy offsite or Verify where they do nothing.
$kvmForm = render_schedules([['name' => 'KVM-DEMO', 'hypervisor' => 'libvirt', 'job_kinds' => ['capture'],
                              'vm_records' => [], 'vm_schedules' => [], 'copies_offsite' => false]], '', null, false);
check('schedule form: a new schedule takes a full on Sunday only',
    preg_match('/name="full_on\[\]" value="sun" checked/', $kvmForm) === 1
    && preg_match('/name="full_on\[\]" value="thu" checked/', $kvmForm) === 0);
check('schedule form: Copy offsite and Verify are hidden at a libvirt site that does not copy offsite, and keep their values',
    preg_match('/<label class="checkbox" data-verify-field hidden>/', $kvmForm) === 1
    && preg_match('/<label class="checkbox" data-offsite-field hidden>/', $kvmForm) === 1
    && preg_match('/name="offsite" value="1" checked/', $kvmForm) === 1);
check('schedule form: no developer text, and no VMID note without a Proxmox agent',
    strpos($kvmForm, 'next_run_utc') === false && strpos($kvmForm, 'no longer backs VMs up') === false
    && strpos($kvmForm, 'VMID') === false && strpos($kvmForm, 'Thursday means') === false);
$offsiteForm = render_schedules([['name' => 'ACME-VMWARE', 'hypervisor' => 'vmware', 'job_kinds' => ['capture'],
                                  'vm_records' => [], 'vm_schedules' => [], 'copies_offsite' => true],
                                 ['name' => 'ACME-PVE', 'hypervisor' => 'kvm', 'job_kinds' => ['capture'],
                                  'vm_records' => [], 'vm_schedules' => []]], '', null, false);
check('schedule form: a VMware site that copies offsite shows both, and a Proxmox agent brings the VMID note',
    preg_match('/<label class="checkbox" data-verify-field>/', $offsiteForm) === 1
    && preg_match('/<label class="checkbox" data-offsite-field>/', $offsiteForm) === 1
    && strpos($offsiteForm, 'data-offsite="1" data-verify="1"') !== false
    && strpos($offsiteForm, '(a Proxmox guest: its VMID)') !== false);

// The time of an agent's last attempt, so a failure from today reads differently
// from one a week old (2026-10-03: the report carried no time at all).
$keptHtml = (static function (): string {
    $schedules = [];
    $error = null;
    $vms = [];
    $vmsError = null;
    $weekdays = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'];
    $editVm = '';
    $editing = null;
    $disks = [];
    $agents = [];
    $agentSchedules = [[
        'agent' => 'ACME-DESK', 'vm' => 'linux-hv01', 'enabled' => true, 'days' => ['mon'],
        'time_of_day' => '23:00', 'timezone' => '', 'overdue' => true,
        'last_attempt_state' => 'failed', 'last_attempt_detail' => 'registry key marked for deletion',
        'last_attempt_utc' => '2026-10-03T15:00:12Z', 'last_attempt_finished_utc' => '2026-10-03T15:00:13Z',
    ]];
    $csrf = 'csrf-token';
    ob_start();
    include dirname(__DIR__) . '/src/Views/schedules.php';
    return (string) ob_get_clean();
})();
check('a failed agent attempt says when it happened',
    strpos($keptHtml, 'last attempt failed') !== false
    && strpos($keptHtml, \Vmbackup\Format::timestamp('2026-10-03T15:00:13Z')) !== false);

// ===========================================================================
// Restore from an agent (AgentRestoreController)
// ===========================================================================

use Vmbackup\Controllers\AgentRestoreController;

$held = ['game01.lab_', 'app01'];
$plan = AgentRestoreController::jobParameters(['vm' => 'app01', 'mode' => 'plan'], $held);
check('a plan check sends plan=true and nothing else it was not asked for',
    ($plan['params'] ?? null) === ['plan' => true, 'vm' => 'app01']);
$run = AgentRestoreController::jobParameters(['vm' => 'app01', 'mode' => 'restore', 'confirm' => 'app01',
    'new_vm' => 'app01-copy', 'power_on' => '1', 'folder' => 'vmbackup-restore'], $held);
check('a confirmed restore carries exactly the options chosen',
    ($run['params'] ?? null) === ['new_vm' => 'app01-copy', 'folder' => 'vmbackup-restore',
        'power_on' => true, 'vm' => 'app01']);
foreach (['a run name' => '20261113T070054Z-1f90372a', 'a UTC time' => '2026-11-13T07:00:54Z'] as $what => $at) {
    $point = AgentRestoreController::jobParameters(['vm' => 'app01', 'mode' => 'plan', 'at' => $at], $held);
    check('a restore point is taken as ' . $what, ($point['params']['at'] ?? null) === $at);
}
$refusals = [
    'a VM the agent does not hold' => ['vm' => 'dc-kvm.lab_', 'mode' => 'plan'],
    'the original\'s name for the new VM' => ['vm' => 'app01', 'mode' => 'plan', 'new_vm' => 'APP01'],
    'power on together with the network' => ['vm' => 'app01', 'mode' => 'plan', 'power_on' => '1', 'network' => '1'],
    'a restore without the typed name' => ['vm' => 'app01', 'mode' => 'restore', 'confirm' => 'ucaman'],
    'a name with a path in it' => ['vm' => 'app01', 'mode' => 'plan', 'new_vm' => '../etc'],
    'a restore point that is not a run or a time' => ['vm' => 'app01', 'mode' => 'plan', 'at' => 'yesterday; rm'],
    'no button' => ['vm' => 'app01'],
];
foreach ($refusals as $what => $input) {
    $result = AgentRestoreController::jobParameters($input, $held);
    check('refused before anything is sent: ' . $what, isset($result['error']) && !isset($result['params']));
}
// Instant recovery (TODO P30): a libvirt agent only; it always starts, and may ask
// for the network, which the agent checks before anything starts.
$instant = AgentRestoreController::jobParameters(['vm' => 'app01', 'mode' => 'restore', 'confirm' => 'app01',
    'instant' => '1', 'network' => '1', 'power_on' => '1'], $held, 'libvirt');
check('a start from backup sends instant and the network ask, and no power_on',
    ($instant['params'] ?? null) === ['instant' => true, 'network' => true, 'vm' => 'app01']);
$instantPlan = AgentRestoreController::jobParameters(['vm' => 'app01', 'mode' => 'plan', 'instant' => '1'],
    $held, 'libvirt');
check('a start from backup can be planned', ($instantPlan['params'] ?? null)
    === ['instant' => true, 'plan' => true, 'vm' => 'app01']);
foreach (['vmware' => ['vm' => 'app01', 'mode' => 'plan', 'instant' => '1'],
          'libvirt, unconfirmed' => ['vm' => 'app01', 'mode' => 'restore', 'instant' => '1', 'confirm' => 'x']]
         as $what => $input) {
    $result = AgentRestoreController::jobParameters($input, $held, $what === 'vmware' ? 'vmware' : 'libvirt');
    check('a start from backup is refused before sending: ' . $what, isset($result['error']));
}
$agentRestoreSource = (string) file_get_contents(dirname(__DIR__) . '/src/Controllers/AgentRestoreController.php');
$agentRestoreView = (string) file_get_contents(dirname(__DIR__) . '/src/Views/agent-restore.php');
check('the agent restore page is routed', strpos($indexSource, "add('restore.agent'") !== false);
check('sending a restore needs the restore capability',
    strpos($agentRestoreSource, "requireCapability('restore.start')") !== false
    && strpos($agentRestoreSource, '$this->requirePost();') !== false);
check('a restore sent to an agent is audited', defined('Vmbackup\\AuditLog::ACTION_AGENT_RESTORE')
    && strpos($agentRestoreSource, 'ACTION_AGENT_RESTORE') !== false);
check('every form on the page carries the CSRF token',
    substr_count($agentRestoreView, 'name="_csrf"') === substr_count($agentRestoreView, 'method="post"'));
check('a libvirt agent is asked for a storage pool, not a datastore folder',
    strpos($agentRestoreView, "=== 'libvirt'") !== false && strpos($agentRestoreView, 'Storage pool') !== false);
check('an agent that restores is linked from the Agents page',
    strpos($sitesViewSource, "url('restore.agent'") !== false);

// The API's `actor` is the signed-in *name*: Auth::user() is the whole account
// row, and sending it made the API refuse the request's shape ("The request body
// or parameters are invalid") on the Jobs, Boot checks and agent-restore pages.
foreach (glob(dirname(__DIR__) . '/src/Controllers/*.php') as $controllerFile) {
    check(basename($controllerFile) . ' sends the actor as a name, not the account row',
        strpos((string) file_get_contents($controllerFile), '\'actor\' => $this->auth->user()') === false);
}

// ===========================================================================
// Display time zone (per person; stored times stay UTC)
// ===========================================================================

\Vmbackup\Format::setDisplayZone(null);
same('times default to UTC', '2026-10-07 17:13:00 UTC', \Vmbackup\Format::timestamp('2026-10-07T17:13:00Z'));
same('the default zone is named UTC', 'UTC', \Vmbackup\Format::displayZone());
\Vmbackup\Format::setDisplayZone('America/New_York');
same('a summer time in New York shows as EDT', '2026-10-07 13:13:00 EDT', \Vmbackup\Format::timestamp('2026-10-07T17:13:00Z'));
same('a winter time in New York shows as EST', '2026-12-01 07:00:00 EST', \Vmbackup\Format::timestamp('2026-12-01T12:00:00Z'));
same('a stored time without a zone is read as UTC', '2026-09-01 05:00:00 EDT', \Vmbackup\Format::timestamp('2026-09-01 09:00:00'));
same('an offset in the input is honoured', '2026-10-07 13:13:00 EDT', \Vmbackup\Format::timestamp('2026-10-07T19:13:00+02:00'));
same('the display zone is named', 'America/New_York', \Vmbackup\Format::displayZone());
\Vmbackup\Format::setDisplayZone('Asia/Dubai');
check('a zone without an abbreviation shows its offset',
    \Vmbackup\Format::timestamp('2026-10-07T17:13:00Z') === '2026-10-07 21:13:00 +04');
\Vmbackup\Format::setDisplayZone('Not/AZone');
same('an unknown zone falls back to UTC', '2026-10-07 17:13:00 UTC', \Vmbackup\Format::timestamp('2026-10-07T17:13:00Z'));
\Vmbackup\Format::setDisplayZone(null);
same('an unparsable time is shown as it came', 'soon', \Vmbackup\Format::timestamp('soon'));

check('America/New_York is a time zone', \Vmbackup\UserStore::isTimezone('America/New_York'));
check('UTC is a time zone', \Vmbackup\UserStore::isTimezone('UTC'));
check('an empty name is not a time zone', !\Vmbackup\UserStore::isTimezone(''));
check('a made-up name is not a time zone', !\Vmbackup\UserStore::isTimezone('Mars/Olympus'));
check('a path is not a time zone', !\Vmbackup\UserStore::isTimezone('../../etc/passwd'));

$loginSource = (string) file_get_contents(dirname(__DIR__) . '/src/Views/login.php');
check('the sign-in form carries the browser zone field', strpos($loginSource, 'name="tz"') !== false);
check('the sign-in page loads the detection script', strpos($loginSource, "assets/tz.js") !== false);
$authSource = (string) file_get_contents(dirname(__DIR__) . '/src/Controllers/AuthController.php');
check('sign-in adopts the browser zone only when none is stored',
    strpos($authSource, 'timezoneFor($userId) !== null') !== false);
$schemaSource = (string) file_get_contents(dirname(__DIR__, 2) . '/deploy/sql/schema.sql');
check('the schema adds the column to an existing database',
    strpos($schemaSource, 'ADD COLUMN IF NOT EXISTS timezone') !== false);

// ===========================================================================
// Malware findings on the Agents page: allowing a flagged file
// ===========================================================================

function render_sites_findings(array $findings, array $allowed, bool $canAllow): string
{
    $state = null;
    $error = null;
    $csrf = 'csrf-token';
    ob_start();
    include dirname(__DIR__) . '/src/Views/sites.php';
    return (string) ob_get_clean();
}

// Backup windows: a site's production hours on the Agents page.
function render_sites_window(array $window, bool $canSetWindow): string
{
    $state = ['sites' => [[
        'name' => 'ACME-VMWARE', 'state' => 'active', 'admitted' => true, 'reported' => true,
        'hypervisor' => 'vmware', 'window' => $window,
    ]], 'summary' => []];
    $error = null;
    $csrf = 'csrf-token';
    $findings = [];
    $allowed = [];
    $timezones = ['America/New_York', 'Europe/London', 'UTC'];
    ob_start();
    include dirname(__DIR__) . '/src/Views/sites.php';
    return (string) ob_get_clean();
}

// Freezing a site (vmbackup.lifecycle): administrators only, recorded, audited.
function render_sites_lifecycle(array $site, bool $canFreeze): string
{
    $state = ['sites' => [$site + ['name' => 'ACME-PVE', 'admitted' => true, 'reported' => true,
                                   'hypervisor' => 'kvm']], 'summary' => []];
    $error = null; $csrf = 'csrf-token'; $findings = []; $allowed = []; $timezones = []; $canSetWindow = false;
    ob_start();
    include dirname(__DIR__) . '/src/Views/sites.php';
    return (string) ob_get_clean();
}
// Each agent is one block, so it is clear where one ends and the next starts
// (2026-10-31): a tbody of its own, the rows of the next agent in the next.
$blocksState = ['sites' => [
    ['name' => 'SITE-A', 'state' => 'active', 'admitted' => true, 'reported' => true, 'hypervisor' => 'libvirt',
     'supports' => ['capture' => true, 'verify' => null]],
    ['name' => 'SITE-B', 'state' => 'active', 'admitted' => true, 'reported' => true, 'hypervisor' => 'docker',
     'supports' => ['capture' => true]],
], 'summary' => []];
$blocksPage = (function () use ($blocksState): string {
    $state = $blocksState; $error = null; $csrf = 'csrf-token'; $findings = []; $allowed = [];
    $timezones = []; $canSetWindow = false;
    ob_start();
    include dirname(__DIR__) . '/src/Views/sites.php';
    return (string) ob_get_clean();
})();
$blockA = strpos($blocksPage, '<tbody class="agent-block"');
$blockB = $blockA === false ? false : strpos($blocksPage, '<tbody class="agent-block"', $blockA + 1);
check('each agent is a block of its own: one tbody per agent, every row of the first inside the first',
    substr_count($blocksPage, '<tbody class="agent-block"') === 2 && $blockB !== false
    && strpos($blocksPage, 'SITE-A') > $blockA && strpos($blocksPage, 'SITE-A') < $blockB
    && strpos($blocksPage, 'Has not said whether it accepts:', $blockA) < $blockB
    && strpos($blocksPage, 'SITE-B') > $blockB);
check('an agent that accepts every job gets no line about it',
    $blockB !== false && strpos($blocksPage, 'Does not accept:', $blockB) === false
    && strpos($blocksPage, 'Has not said whether it accepts:', $blockB) === false,
    'SITE-B accepts capture, the only kind it was asked about');
// Each agent folds to its first row, and the page remembers which (2026-10-31);
// without script nothing folds and no toggle shows.
check('each agent has a fold toggle, hidden until the script shows it, and the script is on the page',
    substr_count($blocksPage, 'class="agent-toggle" aria-expanded="true" hidden') === 2
    && strpos($blocksPage, 'data-agent="SITE-A"') !== false
    && strpos($blocksPage, "var STORAGE_KEY = 'bootfact.agents.folded.v1';") !== false);
$foldScript = (string) file_get_contents(dirname(__DIR__) . '/src/Views/_agent_collapse.php');
check('the folds are kept in this browser, and unfolding stores nothing',
    strpos($foldScript, 'window.localStorage.setItem(STORAGE_KEY') !== false
    && strpos($foldScript, 'delete state[name];') !== false);
$troubledPage = (function () use ($blocksState): string {
    $state = $blocksState;
    $state['sites'][0]['bootcheck_failed'] = 1;
    $state['sites'][1]['state'] = 'stale';
    $error = null; $csrf = 'csrf-token'; $findings = []; $allowed = []; $timezones = []; $canSetWindow = false;
    ob_start();
    include dirname(__DIR__) . '/src/Views/sites.php';
    return (string) ob_get_clean();
})();
check('an agent that needs attention is never folded away: a failed boot check, a stale report',
    substr_count($troubledPage, 'data-attention="1"') === 2 && substr_count($blocksPage, 'data-attention="1"') === 0
    && strpos($foldScript, "block.getAttribute('data-attention') === '1'") !== false);
check('a fold never hides a warning: any failed, degraded or warning badge past the first row keeps the agent shown',
    strpos($foldScript, "var WARNING = '.badge-failed, .badge-degraded, .badge-warning';") !== false
    && strpos($foldScript, 'for (var i = 1; i < block.rows.length; i++)') !== false
    && strpos($foldScript, "show(block, state[name] === true && !attention);") !== false);
$deskPartial = (string) file_get_contents(dirname(__DIR__) . '/src/Views/_desk_access.php');
$rememberScript = (string) file_get_contents(dirname(__DIR__) . '/src/Views/_remember_details.php');
$sitesSource = (string) file_get_contents(dirname(__DIR__) . '/src/Views/sites.php');
check('the restore desks section remembers being closed, and never closes over a warning of its own',
    strpos($deskPartial, 'data-remember="desk-access" open>') !== false
    && strpos($sitesSource, "include __DIR__ . '/_desk_access.php'; ?>\n  <?php // It remembers") !== false
    && strpos($rememberScript, "var STORAGE_KEY = 'bootfact.details.closed.v1';") !== false
    && strpos($rememberScript, 'if (owner === section)') !== false);
$appCss = (string) file_get_contents(dirname(__DIR__) . '/public/assets/app.css');
check('between two agents there is space and a line; inside one, no lines',
    strpos($appCss, 'tbody.agent-block + tbody.agent-block > tr:first-child > td { border-top: 2px solid') !== false
    && strpos($appCss, 'tbody.agent-block > tr > td { border-bottom: none;') !== false);

$frozenSite = ['state' => 'frozen', 'lifecycle' => ['state' => 'frozen', 'by' => 'admin',
               'utc' => '2026-10-17T16:00:00Z', 'reason' => 'retiring Proxmox']];
$frozenAdmin = render_sites_lifecycle($frozenSite, true);
check('a frozen site shows who froze it and why, with an Unfreeze for an administrator',
    strpos($frozenAdmin, 'badge-cancelled">frozen') !== false && strpos($frozenAdmin, 'retiring Proxmox') !== false
    && strpos($frozenAdmin, 'by admin') !== false && strpos($frozenAdmin, 'r=sites.unfreeze') !== false
    && strpos($frozenAdmin, 'r=sites.freeze') === false);
$frozenViewer = render_sites_lifecycle($frozenSite, false);
check('a frozen site whose agent paused says so',
    strpos(render_sites_lifecycle(['state' => 'frozen', 'lifecycle' => $frozenSite['lifecycle'] + ['agent_job' => [
        'kind' => 'pause', 'state' => 'success', 'finished_utc' => '2026-10-17T16:01:00Z']]], true), 'agent paused') !== false);
check('a pause not delivered yet says it is offered again',
    strpos(render_sites_lifecycle(['state' => 'frozen', 'lifecycle' => $frozenSite['lifecycle'] + ['agent_job' => [
        'kind' => 'pause', 'state' => 'queued', 'detail' => 'no route to host']]], true), 'offered again every round') !== false);
check('an agent too old to pause is said to keep its own timers',
    strpos($frozenAdmin, 'agent not paused') !== false && strpos($frozenAdmin, 'keep running') !== false);
check('anyone else sees the freeze, never the button',
    strpos($frozenViewer, 'retiring Proxmox') !== false && strpos($frozenViewer, 'r=sites.unfreeze') === false);
$activeAdmin = render_sites_lifecycle(['state' => 'active', 'lifecycle' => ['state' => 'active']], true);
check('an active site offers an administrator Freeze, with a required reason, the name typed again and the CSRF token',
    strpos($activeAdmin, 'r=sites.freeze') !== false && strpos($activeAdmin, 'name="reason" maxlength="500" required') !== false
    && strpos($activeAdmin, 'type ACME-PVE to confirm') !== false
    && strpos($lifecycleSource ?? (string) file_get_contents(dirname(__DIR__) . '/src/Controllers/SitesController.php'),
              "\$verb === 'delete' || \$verb === 'freeze'") !== false
    && substr_count($activeAdmin, '<form method="post"') === substr_count($activeAdmin, 'name="_csrf" value="csrf-token"'));
check('an active site offers no one else anything',
    strpos(render_sites_lifecycle(['state' => 'active'], false), 'sites.freeze') === false);
check('only administrators freeze sites',
    in_array('sites.lifecycle', $capabilities['admin'], true)
    && !in_array('sites.lifecycle', $capabilities['operator'], true)
    && !in_array('sites.lifecycle', $capabilities['viewer'], true));
$lifecycleSource = (string) file_get_contents(dirname(__DIR__) . '/src/Controllers/SitesController.php');
check('freezing needs the capability and a POST, and is audited either way',
    substr_count($lifecycleSource, "requireCapability('sites.lifecycle')") === 1
    && substr_count($lifecycleSource, '$this->audit->record($this->auth->user(), $action, $site') === 3);
check('a frozen site offers an administrator Delete, confirmed by typing its name',
    strpos($frozenAdmin, 'r=sites.delete') !== false && strpos($frozenAdmin, 'name="confirm" required') !== false
    && strpos($frozenAdmin, 'type ACME-PVE to confirm') !== false
    && strpos($activeAdmin, 'r=sites.delete') === false && strpos($frozenViewer, 'r=sites.delete') === false);
$retiredPage = render_sites_lifecycle(['state' => 'retired', 'admitted' => true, 'lifecycle' => ['state' => 'retired',
    'by' => 'admin', 'utc' => '2026-10-17T17:00:00Z', 'reason' => 'Proxmox retired']], true);
check('a deleted site says so, keeps its history, and offers nothing more',
    strpos($retiredPage, 'badge-unknown">deleted') !== false && strpos($retiredPage, 'Proxmox retired') !== false
    && strpos($retiredPage, 'r=sites.freeze') === false && strpos($retiredPage, 'r=sites.delete') === false);
foreach (['freeze', 'unfreeze', 'delete'] as $lifecycleAction) {
    check("the sites.$lifecycleAction route is POST only",
        strpos((string) file_get_contents(dirname(__DIR__) . '/public/index.php'),
            "\$router->add('sites.$lifecycleAction', SitesController::class, '$lifecycleAction', ['POST']);") !== false);
}

// Each agent's code commit beside the manager's.
function render_sites_code(array $site, array $managerCode): string
{
    $state = ['sites' => [$site + ['name' => 'ACME-X', 'state' => 'active', 'admitted' => true, 'reported' => true,
                                   'hypervisor' => 'vmware']], 'summary' => [], 'manager_code' => $managerCode];
    $error = null; $csrf = 'c'; $findings = []; $allowed = []; $timezones = []; $canSetWindow = false;
    ob_start();
    include dirname(__DIR__) . '/src/Views/sites.php';
    return (string) ob_get_clean();
}
$sha = str_repeat('a', 40);
check('an agent running the manager\'s commit says so',
    strpos(render_sites_code(['code_commit' => $sha], ['commit' => $sha]), 'code aaaaaaaaaa') !== false
    && strpos(render_sites_code(['code_commit' => $sha], ['commit' => $sha]), 'same as the manager') !== false);
check('an agent on other code is told apart, with the manager\'s commit',
    strpos(render_sites_code(['code_commit' => $sha], ['commit' => str_repeat('b', 40)]),
           '<strong>differs from the manager</strong> (bbbbbbbbbb)') !== false);
check('an agent updated before agents said so reads "not reported", not a guess',
    strpos(render_sites_code([], ['commit' => $sha]), 'code: not reported') !== false);

$setWindow = ['configured' => true, 'timezone' => 'America/New_York', 'describe' => 'mon-fri 07:00-19:00',
              'production' => ['mon' => '07:00-19:00', 'tue' => '07:00-19:00', 'wed' => '07:00-19:00',
                               'thu' => '07:00-19:00', 'fri' => '07:00-19:00', 'sat' => '', 'sun' => ''],
              'in_production' => false,
              'window' => ['start_utc' => '2026-10-14T23:00:00Z', 'end_utc' => '2026-10-15T11:00:00Z']];
$windowPage = render_sites_window($setWindow, true);
check('a site\'s production hours and its window are shown in the site\'s own time',
    strpos($windowPage, 'Production mon-fri 07:00-19:00 (America/New_York)') !== false
    && strpos($windowPage, 'backup window Wed 19:00') !== false && strpos($windowPage, 'Thu 07:00 site time') !== false);
check('the production-hours form posts every weekday and the site\'s zone, preselected',
    strpos($windowPage, 'action="index.php?r=sites.window"') !== false
    && substr_count($windowPage, 'name="production_') === 7
    && strpos($windowPage, 'name="timezone" list="timezone-names"') !== false
    && strpos($windowPage, 'value="America/New_York">') !== false
    && substr_count($windowPage, '<datalist id="timezone-names">') === 1
    && strpos($windowPage, 'value="07:00-19:00"') !== false && strpos($windowPage, 'value="clear"') !== false);
check('without schedules.manage the hours are shown but not editable',
    strpos(render_sites_window($setWindow, false), 'r=sites.window') === false);
$unsetPage = render_sites_window(['configured' => false, 'production' => []], true);
check('a site without production hours says what that means, and offers to set them',
    strpos($unsetPage, 'No production hours set') !== false && strpos($unsetPage, 'Set production hours') !== false
    && strpos($unsetPage, 'value="clear"') === false);

$edge = ['path' => '/C/Windows/System32/Microsoft-Edge-WebView/msedge.dll', 'signature' => 'Win.Packed.Mikey-9859574-0',
         'check' => 'microsoft', 'sha256' => str_repeat('a', 64), 'bytes' => 299954744, 'signer' => 'Microsoft Corporation'];
$unsigned = ['path' => '/C/Users/u/Downloads/x.exe', 'signature' => 'Win.Trojan.X', 'check' => 'unsigned',
             'sha256' => str_repeat('b', 64), 'bytes' => 1234, 'signer' => ''];
$finding = ['site' => 'ACME-WINPC', 'vm' => 'PC-TEST01', 'backup_utc' => '2026-10-08T06:14:38Z', 'files' => [$edge, $unsigned]];

$adminPage = render_sites_findings([$finding], [], true);
check('the findings section lists each flagged file with its rule',
    strpos($adminPage, 'msedge.dll') !== false && strpos($adminPage, 'Win.Trojan.X') !== false);
check('an administrator may allow a verified Microsoft file, and confirm any other as their own',
    substr_count($adminPage, 'action="index.php?r=sites.allow"') === 2
    && substr_count($adminPage, '>Allow this file</button>') === 1
    && substr_count($adminPage, '>Allow as ours</button>') === 1);
check('the allow form carries the hash, size and CSRF token',
    strpos($adminPage, 'value="' . str_repeat('a', 64) . '"') !== false
    && strpos($adminPage, 'name="bytes" value="299954744"') !== false
    && strpos($adminPage, 'name="_csrf" value="csrf-token"') !== false);
// A file the check did not clear (an admin tool the site runs on purpose) can be
// allowed only as "ours": in so many words, with a reason and a tick, both required.
$ownForm = substr($adminPage, (int) strpos($adminPage, '<details class="confirm-own">'));
check('a file the check did not clear is offered only as "ours", with a reason and a tick required',
    strpos($ownForm, 'value="' . str_repeat('b', 64) . '"') !== false
    && strpos($ownForm, 'name="confirmed" value="1"') !== false
    && preg_match('/name="reason" required minlength="10"/', $ownForm) === 1
    && preg_match('/name="confirm_own" value="1" required/', $ownForm) === 1
    && strpos(substr($adminPage, 0, (int) strpos($adminPage, '<details class="confirm-own">')),
              'name="confirmed"') === false);
$toolAllowed = render_sites_findings([], [['sha256' => str_repeat('b', 64), 'bytes' => 1234, 'name' => 'netscan',
    'path' => '/opt/tools/netscan', 'signature' => 'Unix.Tool.Generic-1', 'signer' => null,
    'kind' => 'confirmed', 'allowed_by' => 'admin', 'allowed_utc' => '2026-10-23T16:00:00Z', 'reason' => 'our network scanner']], true);
check('the allowed list says a file was confirmed as ours, not verified as Microsoft\'s',
    strpos($toolAllowed, 'confirmed as ours') !== false && strpos($toolAllowed, 'Microsoft, verified') === false);
$controllerSource = (string) file_get_contents(dirname(__DIR__) . '/src/Controllers/SitesController.php');
check('confirming as ours needs the tick on the server too, and the audit log says it was confirmed',
    strpos($controllerSource, "if (\$confirmed && !\$this->postBool('confirm_own'))") !== false
    && strpos($controllerSource, "'confirmed as our own; '") !== false);
check('an unsigned file says treat as real', strpos($adminPage, 'not signed: treat as real') !== false);

$operatorPage = render_sites_findings([$finding], [], false);
check('an operator sees the findings but cannot allow anything',
    strpos($operatorPage, 'msedge.dll') !== false && strpos($operatorPage, 'sites.allow') === false);

$grantedPage = render_sites_findings([$finding], [['sha256' => str_repeat('a', 64), 'bytes' => 299954744,
    'name' => 'msedge.dll', 'path' => $edge['path'], 'signature' => $edge['signature'], 'signer' => 'Microsoft Corporation',
    'allowed_by' => 'admin', 'allowed_utc' => '2026-10-10T12:00:00Z', 'reason' => 'ClamAV FP']], true);
check('an allowed file says who allowed it, and offers no second allow (only the file still waiting has a form)',
    strpos($grantedPage, 'allowed by admin') !== false
    && substr_count($grantedPage, 'action="index.php?r=sites.allow"') === 1
    && strpos($grantedPage, '>Allow this file</button>') === false);
check('an administrator can take an allowance back',
    strpos($grantedPage, 'action="index.php?r=sites.unallow"') !== false);
check('without findings or allowances the section is not shown',
    strpos(render_sites_findings([], [], true), 'Malware findings') === false);
check('a flagged file waiting for a decision opens the section and is counted',
    strpos($adminPage, '<details class="card site-group malware-findings" open>') !== false
    && strpos($adminPage, '2 flagged files') !== false && strpos($adminPage, 'in 1 backup') !== false);
check('one file still unallowed keeps it open',
    strpos($grantedPage, 'malware-findings" open>') !== false && strpos($grantedPage, '1 flagged file') !== false);
$allowedRow = ['sha256' => str_repeat('a', 64), 'bytes' => 299954744, 'name' => 'msedge.dll', 'allowed_by' => 'admin'];
$quietPage = render_sites_findings([], [$allowedRow], true);
check('allowed files alone leave the section collapsed, the counts in its summary',
    strpos($quietPage, '<details class="card site-group malware-findings">') !== false
    && strpos($quietPage, 'nothing waiting for a decision') !== false && strpos($quietPage, '1 allowed file') !== false);
$coveredPage = render_sites_findings([['site' => 'S', 'vm' => 'V', 'files' => [$edge]]], [$allowedRow], true);
check('a finding whose every file is allowed (clean at the next fetch) does not open it',
    strpos($coveredPage, 'malware-findings">') !== false);

$capabilities = (new ReflectionClass(Vmbackup\Auth::class))->getConstant('CAPABILITIES');
check('only an administrator holds scans.allow',
    in_array('scans.allow', $capabilities['admin'], true)
    && !in_array('scans.allow', $capabilities['operator'], true)
    && !in_array('scans.allow', $capabilities['viewer'], true));
$sitesSource = (string) file_get_contents(dirname(__DIR__) . '/src/Controllers/SitesController.php');
check('allowing and removing require the capability and a POST',
    substr_count($sitesSource, "requireCapability('scans.allow')") === 2 && substr_count($sitesSource, 'requirePost()') === 5);  // + following a rename
check('production hours are set by whoever may manage schedules, by POST, and audited',
    substr_count($sitesSource, "requireCapability('schedules.manage')") === 2  // hours, and following a rename
    && substr_count($sitesSource, 'AuditLog::ACTION_SITE_WINDOW') === 2);
check('a refused allowance is audited too',
    strpos($sitesSource, "AuditLog::ACTION_SCAN_ALLOW, \$target,\n                'refused: '") !== false
    || strpos($sitesSource, "'refused: ' . \$this->apiMessage(\$apiError), 'failure');") !== false);
$indexSource = (string) file_get_contents(dirname(__DIR__) . '/public/index.php');
check('the production-hours route is POST only',
    strpos($indexSource, "\$router->add('sites.window', SitesController::class, 'window', ['POST']);") !== false);
check('the allow and unallow routes are POST only',
    strpos($indexSource, "\$router->add('sites.allow', SitesController::class, 'allow', ['POST']);") !== false
    && strpos($indexSource, "\$router->add('sites.unallow', SitesController::class, 'unallow', ['POST']);") !== false);

// ===========================================================================
// Operators' tunnel keys for the restore desks (DeskAccessController)
// ===========================================================================

$hostKey = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIKJEvzqfkEKW6PfRj3TynTfxb791TMb82P8M7GrByi8h';
$bat = \Vmbackup\DeskLauncher::render('ACME-RESTORE-VMW', '192.0.2.184', $hostKey, 'anna-20261015');
check('the launcher is CRLF throughout', substr_count($bat, "\r\n") === substr_count($bat, "\n"));
check('the launcher pins the desk and names the key file',
    strpos($bat, 'set "DESK_HOSTKEY=' . $hostKey . '"') !== false
    && strpos($bat, 'set "KEY=%USERPROFILE%\\.ssh\\bootfact-ACME-RESTORE-VMW-anna-20261015"') !== false
    && strpos($bat, 'StrictHostKeyChecking=yes') !== false);
// The working lines are the hand-made launcher's, proven on 2026-10-15. The release
// leaves our own desk's launcher out, so there the comparison is not made.
$handMadePath = dirname(__DIR__, 2) . '/deploy/restore-workstation/operator/connect-ACME-RESTORE-VMW.bat';
if (is_file($handMadePath)) {
    $handMade = (string) file_get_contents($handMadePath);
    $working = static fn (string $text): array => array_values(array_filter(
        explode("\r\n", $text),
        static fn (string $l): bool => $l !== '' && strncmp($l, 'rem', 3) !== 0 && strncmp($l, 'set "KEY=', 9) !== 0
            && strncmp($l, 'if "%DESK_HOSTKEY%"', 19) !== 0 && strncmp($l, 'if not exist "%KEY%"', 20) !== 0
    ));
    same('the generated launcher runs the same commands as the proven one', $working($handMade), $working($bat));
}
check('a key beside the launcher is moved into .ssh before the key is checked or used',
    strpos($bat, 'move "%~dp0%KEYNAME%" "%KEY%"') !== false
    && strpos($bat, ':keyplaced') < strpos($bat, 'if not exist "%KEY%"')
    && strpos($bat, ':keyplaced') < strpos($bat, 'icacls'));
$otherDesk = \Vmbackup\DeskLauncher::render('ACME-RESTORE', '203.0.113.65', $hostKey, 'anna-20261015', 13390);
check('each desk\'s launcher forwards its own local port',
    strpos($bat, 'set "LOCAL_PORT=13389"') !== false && strpos($otherDesk, 'set "LOCAL_PORT=13390"') !== false);
check('an impossible port falls back to the default rather than reaching the batch file',
    strpos(\Vmbackup\DeskLauncher::render('D', '1.2.3.4', $hostKey, 'k', 80), 'set "LOCAL_PORT=13389"') !== false);
check('a different key already in .ssh is never overwritten',
    strpos($bat, 'fc /b "%~dp0%KEYNAME%" "%KEY%"') !== false && strpos($bat, 'move /y') === false);
$hostile = \Vmbackup\DeskLauncher::render('D&calc', '1.2.3.4 & calc', 'ssh-ed25519 AAAA"&calc', 'k|x');
check('nothing from a name or address reaches the batch file as a command',
    strpos($hostile, '&calc') === false && strpos($hostile, '"&calc') === false && strpos($hostile, 'k|x') === false);
check('an unusable host key leaves the launcher refusing to connect',
    strpos($hostile, 'set "DESK_HOSTKEY="') !== false && strpos($hostile, 'set "DESK_ADDR="') !== false);

function render_desk_access(array $desks): string
{
    $deskAccess = $desks;
    $deskGraceHours = 168;
    $csrf = 'test-token';
    ob_start();
    include dirname(__DIR__) . '/src/Views/_desk_access.php';
    return (string) ob_get_clean();
}

$deskHtml = render_desk_access([
    ['desk' => 'ACME-RESTORE-VMW', 'host' => '192.0.2.184', 'enabled' => true, 'managed' => false,
     'keys' => [], 'last_exchange' => ['checked_utc' => '2026-10-15T14:00:00Z', 'ok' => true, 'detail' => '1 key(s) on the desk', 'in_step' => null],
     'unknown_on_desk' => [['id' => 'admin-test', 'fingerprint' => 'SHA256:HsN']]],
    ['desk' => 'ACME-RESTORE', 'host' => '203.0.113.65', 'enabled' => false, 'managed' => false, 'keys' => [],
     'last_exchange' => null, 'unknown_on_desk' => []],
]);
check('a desk\'s hand-installed key is named, and kept until taken over',
    strpos($deskHtml, 'admin-test') !== false && strpos($deskHtml, 'changes nothing there') !== false);
check('a desk without tunnel keys says how to set them up and offers no form',
    strpos($deskHtml, 'not set up on this desk yet') !== false
    && substr_count($deskHtml, 'name="desk" value="ACME-RESTORE"') === 0);
check('an issue form for the set-up desk', strpos($deskHtml, 'action="index.php?r=desks.key.create"') !== false);

$deskHtml = render_desk_access([
    ['desk' => 'ACME-RESTORE-VMW', 'host' => '192.0.2.184', 'enabled' => true, 'managed' => true,
     'last_exchange' => ['checked_utc' => '2026-10-15T14:00:00Z', 'ok' => false, 'detail' => 'No route to host'],
     'unknown_on_desk' => [],
     'keys' => [
        ['key_id' => 'anna-20261015', 'operator' => 'anna', 'fingerprint' => 'SHA256:a', 'status' => 'active', 'origin' => 'generated',
         'created_utc' => '2026-10-15T14:00:00Z', 'created_by' => 'admin', 'last_used_utc' => null],
        ['key_id' => 'ben-20261001', 'operator' => 'ben', 'fingerprint' => 'SHA256:b', 'status' => 'retiring', 'origin' => 'supplied',
         'created_utc' => '2026-10-01T14:00:00Z', 'created_by' => 'admin', 'retires_utc' => '2026-10-20T14:00:00Z'],
        ['key_id' => 'carl-20260901', 'operator' => 'carl', 'fingerprint' => 'SHA256:c', 'status' => 'revoked', 'origin' => 'generated',
         'created_utc' => '2026-09-01T14:00:00Z', 'created_by' => 'admin', 'revoked_utc' => '2026-09-02T14:00:00Z', 'revoked_by' => 'admin', 'revoke_reason' => 'left'],
     ]],
]);
check('an unreachable desk is shown as such', strpos($deskHtml, 'desk not reached') !== false);
same('only the active key can be rotated', 1, substr_count($deskHtml, 'action="index.php?r=desks.key.rotate"'));
same('active and retiring keys can be revoked', 2, substr_count($deskHtml, 'action="index.php?r=desks.key.revoke"'));
check('a revoked key is history, with who and why',
    strpos($deskHtml, '1 retired or revoked') !== false && strpos($deskHtml, 'left') !== false);
check('every form carries the CSRF token',
    substr_count($deskHtml, '<form method="post"') === substr_count($deskHtml, 'name="_csrf" value="test-token"'));

check('only administrators manage desk keys',
    in_array('desks.access', $capabilities['admin'], true)
    && !in_array('desks.access', $capabilities['operator'], true)
    && !in_array('desks.access', $capabilities['viewer'], true));
foreach (['create', 'rotate', 'revoke'] as $deskAction) {
    check("the desks.key.$deskAction route is POST only",
        strpos($indexSource, "\$router->add('desks.key.$deskAction', DeskAccessController::class, '$deskAction', ['POST']);") !== false);
}
$deskController = (string) file_get_contents(dirname(__DIR__) . '/src/Controllers/DeskAccessController.php');
check('the private key is never put in the session, a flash or the audit log',
    preg_match('/(flash|record|Session::)[^;]*\$private/s', $deskController) !== 1
    && strpos($deskController, "\$_SESSION") === false);

// ===========================================================================
// Report
// ===========================================================================

echo "\n";

// --- P27: the manager backs up and restores nothing itself (2026-10-21) -------------

$sitesOnly = render_repository([], [], ['sites' => [site_row('ACME-VMWARE', 'vmware', ['mail01.lab_'])]]);
check('P27: the repository page shows the sites, not a manager record',
    strpos($sitesOnly, 'id="site-ACME-VMWARE"') !== false && strpos($sitesOnly, 'This appliance') === false);
check('P27: the repository page restores through a site\'s agent',
    strpos($sitesOnly, 'r=restore.agent') !== false && strpos($sitesOnly, 'r=restore"') === false
    && strpos($sitesOnly, 'repository.delete') === false);
$bootNow = render_bootcheck();
check('P27: the boot check form offers no "This appliance"', strpos($bootNow, '>This appliance<') === false);
$routes = file_get_contents(dirname(__DIR__) . '/public/index.php');
check('P27: the manager\'s own restore, backup plan and delete routes are gone',
    strpos($routes, "add('restore', ") === false && strpos($routes, "add('backup.plan'") === false
    && strpos($routes, "add('repository.delete'") === false && strpos($routes, "add('vm.retention'") === false
    && strpos($routes, "add('restore.agent'") !== false);


// --- P27 step 2a: every page reads the sites only (2026-10-21) ----------------------

$dashRecent = render_dashboard(['recent' => [
    ['agent' => 'ACME-VMWARE', 'kind' => 'capture', 'vm' => 'w11', 'state' => 'success',
     'created_utc' => '2026-10-21T04:00:30Z', 'evidence' => 'w11 captured into 20261021T040119Z (incremental)'],
]]);
check('P27: the dashboard\'s recent jobs are the agents\' jobs',
    strpos($dashRecent, 'w11 captured into 20261021T040119Z') !== false
    && strpos($dashRecent, 'r=dispatches&amp;agent=ACME-VMWARE') !== false
    && strpos($dashRecent, 'Worker busy') === false && strpos($dashRecent, 'Queue depth') === false);
$bootSites = render_bootcheck(['sites' => [['name' => 'ACME-VMWARE', 'reported' => true, 'hypervisor' => 'vmware',
    'job_kinds' => ['bootcheck'], 'vms_held' => ['w11']]], 'selectedSite' => 'ACME-VMWARE',
    'siteVmNames' => ['w11'], 'siteAcceptsCheck' => true, 'canStart' => true]);
check('P27: the boot check form asks a site\'s agent, and only that',
    strpos($bootSites, 'Ask ACME-VMWARE to check it') !== false
    && strpos($bootSites, 'Start the boot check') === false && strpos($bootSites, 'What the checks found here') === false);
$keptDisks = render_schedules([['name' => 'ACME-VMWARE', 'hypervisor' => 'vmware', 'job_kinds' => ['capture'],
    'vm_records' => [], 'vm_schedules' => []]], 'w11',
    ['vm' => 'w11', 'agent' => 'ACME-VMWARE', 'enabled' => 1, 'time_of_day' => '01:00', 'days' => ['mon'],
     'full_on' => ['sun'], 'timezone' => '', 'disks' => ['2000'], 'verify' => 1], false);
check('P27: a schedule\'s disk set survives a save with no disk list',
    strpos($keptDisks, '<input type="hidden" name="disks[]" value="2000">') !== false);
$routes2 = (string) file_get_contents(dirname(__DIR__) . '/public/index.php');
check('P27: the manager\'s job and VM pages are gone',
    strpos($routes2, "add('job'") === false && strpos($routes2, "add('vm'") === false
    && strpos($routes2, "add('job.log'") === false);

// A VM renamed on the hypervisor is shown with a way to follow it.
function render_sites_rename(array $site, bool $canSetWindow): string
{
    $state = ['sites' => [$site + ['name' => 'ACME-VMWARE', 'state' => 'active', 'admitted' => true,
                                   'reported' => true, 'hypervisor' => 'vmware']], 'summary' => []];
    $error = null; $csrf = 'csrf-token'; $findings = []; $allowed = []; $timezones = []; $canFreeze = false;
    ob_start();
    include dirname(__DIR__) . '/src/Views/sites.php';
    return (string) ob_get_clean();
}
$renamed = ['renamed' => [['old' => 'w11', 'new' => 'w11 <office>', 'id' => 'vm-6005', 'new_held' => false]],
            'job_kinds' => ['capture', 'rename']];
$renameOperator = render_sites_rename($renamed, true);
check('P28: a renamed VM is named with its new name, escaped, and an operator can follow it',
    strpos($renameOperator, 'badge-warning">renamed') !== false
    && strpos($renameOperator, 'w11 &lt;office&gt;') !== false && strpos($renameOperator, 'w11 <office>') === false
    && strpos($renameOperator, 'r=sites.rename') !== false && strpos($renameOperator, 'name="old" value="w11"') !== false
    && strpos($renameOperator, 'still captured there, found by that ID') !== false
    && strpos($renameOperator, 'not being captured') === false);
check('P28: a renamed Hyper-V VM is said not to be captured (its host pushes by name)',
    strpos(render_sites_rename(['hypervisor' => 'hyperv'] + $renamed, true), 'not being captured') !== false);
check('P28: an agent too old to follow renames is not said to capture by ID',
    strpos(render_sites_rename(['job_kinds' => ['capture']] + $renamed, true), 'not being captured') !== false);
check('P28: a viewer sees the rename but no button',
    strpos(render_sites_rename($renamed, false), 'r=sites.rename') === false
    && strpos(render_sites_rename($renamed, false), 'badge-warning">renamed') !== false);
$oldAgent = render_sites_rename(['job_kinds' => ['capture']] + $renamed, true);
check('P28: an agent that cannot follow renames is asked to be updated, not offered a button',
    strpos($oldAgent, 'r=sites.rename') === false && strpos($oldAgent, 'Update ACME-VMWARE') !== false);
$joined = render_sites_rename(['renamed' => [['old' => 'w11', 'new' => 'w11b', 'id' => 'vm-6005', 'new_held' => true]],
                               'job_kinds' => ['rename']], true);
check('P28: two histories are never offered for joining',
    strpos($joined, 'r=sites.rename') === false && strpos($joined, 'cannot be joined') !== false);
check('P28: the follow route is registered and audited',
    strpos($routes2, "add('sites.rename', SitesController::class, 'rename', ['POST'])") !== false
    && strpos((string) file_get_contents(dirname(__DIR__) . '/src/AuditLog.php'), "'site.rename.follow'") !== false);

// Each agent's schedule copy, as the manager's ledger tells it.
$copyCurrent = render_sites_rename(['schedule_copy' => ['state' => 'current', 'problem' => '', 'schedules' => 6,
    'received_utc' => '2026-10-22T08:00:05Z', 'own_captures' => 0, 'own_capture_days' => 7]], false);
check('P29: a current schedule copy is shown with its count',
    strpos($copyCurrent, 'badge-success">schedule copy') !== false && strpos($copyCurrent, '6 schedule(s), received') !== false
    && strpos($copyCurrent, 'started itself') === false);
$copyOld = render_sites_rename(['schedule_copy' => ['state' => 'unsupported', 'problem' => '', 'schedules' => -1,
    'received_utc' => '', 'own_captures' => 0]], false);
check('P29: an agent on older code is said to keep no copy, not shown as a fault',
    strpos($copyOld, 'badge-unknown">schedule copy') !== false && strpos($copyOld, 'older than the schedule copy') !== false);
$copyFailed = render_sites_rename(['schedule_copy' => ['state' => 'failed', 'problem' => 'the newest schedule copy was not taken: <refused>',
    'error' => '<refused>', 'schedules' => 6, 'received_utc' => '2026-10-21T08:00:05Z', 'own_captures' => 2,
    'own_capture_days' => 7]], false);
check('P29: a copy not taken is a fault, escaped, with the copy the agent still holds and its own captures',
    strpos($copyFailed, 'badge-failed">schedule copy') !== false && strpos($copyFailed, '&lt;refused&gt;') !== false
    && strpos($copyFailed, '<refused>') === false && strpos($copyFailed, 'it holds 6 schedule(s)') !== false
    && strpos($copyFailed, '2 capture(s) the agent started itself in 7 days') !== false);
$copyNone = render_sites_rename([], false);
check('P29: a site row without the field reads as no copy kept',
    strpos($copyNone, 'older than the schedule copy') !== false);

// Support bundles (docs/SUPPORT-BUNDLE.md, 2026-10-23): administrators only, every
// step audited; the page reads, removes, packages and downloads, nothing is sent.
function render_support(array $overrides = []): string
{
    $data = array_merge([
        'bundles' => [
            ['id' => 'bootfact-support-20261023T120000Z', 'created_utc' => '2026-10-23T12:00:00Z', 'days' => 3,
             'keep_names' => false, 'files' => 21, 'packaged' => true, 'bundle_bytes' => 312000, 'has_key' => true],
        ],
        'bundleId' => 'bootfact-support-20261023T120000Z',
        'bundle' => ['id' => 'bootfact-support-20261023T120000Z', 'packaged' => true, 'bundle_bytes' => 312000,
                     'has_key' => true],
        'files' => [
            ['path' => 'manager/config.yaml', 'bytes' => 4000, 'edited' => false],
            ['path' => 'manager/journal.txt', 'bytes' => 90000, 'edited' => true],
            ['path' => 'manager/system.txt', 'bytes' => 0, 'removed' => true],
            ['path' => 'manifest.json', 'bytes' => 900, 'edited' => false],
        ],
        'viewing' => ['path' => 'manager/journal.txt', 'bytes' => 90000, 'truncated' => false,
                      'text' => "vmname-1 <script>alert(1)</script>\n"],
        'key' => ['rows' => [['placeholder' => 'vmname-1', 'name' => 'payroll']],
                  'text' => "vmname-1     payroll<b>\n", 'filename' => 'bootfact-support-20261023T120000Z.names.txt'],
        'error' => null, 'csrf' => 'test-token', 'title' => 'Support', 'activeRoute' => 'support',
    ], $overrides);
    extract($data, EXTR_SKIP);
    ob_start();
    include dirname(__DIR__) . '/src/Views/support.php';
    return (string) ob_get_clean();
}

$supportHtml = render_support();
check('support: prepare, review, remove, package and both downloads are on the page',
    strpos($supportHtml, 'value="prepare"') !== false && strpos($supportHtml, 'value="remove"') !== false
    && strpos($supportHtml, 'value="package"') !== false
    && strpos($supportHtml, 'download=bundle') !== false && strpos($supportHtml, 'download=key') !== false
    && strpos($supportHtml, 'value="test-token"') !== false);
check('support: a file is shown escaped, a removed one struck through, the manifest cannot be removed',
    strpos($supportHtml, '&lt;script&gt;') !== false && strpos($supportHtml, '<script>alert') === false
    && strpos($supportHtml, '<s>manager/system.txt</s>') !== false
    && substr_count($supportHtml, 'value="manifest.json"') === 0);
check('support: the key is offered with "don\'t send it"', strpos($supportHtml, "don't send it") !== false);
check('support: below keeping names, the user may offer the bundle as learning material, unticked',
    strpos($supportHtml, 'name="learning" value="1">') !== false
    && strpos($supportHtml, 'name="learning" value="1" checked') === false
    && strpos($supportHtml, 'name="keep_names"') < strpos($supportHtml, 'name="learning"')
    && strpos($supportHtml, 'learning material (names hidden') !== false);
$supportCase = render_support([
    'bundles' => [
        ['id' => 'bootfact-support-20261029T120000Z', 'created_utc' => '2026-10-29T12:00:00Z', 'days' => 3,
         'keep_names' => false, 'files' => 21, 'packaged' => true, 'bundle_bytes' => 312000, 'has_key' => true,
         'case' => 'SB-1042'],
        ['id' => 'bootfact-support-20261029T130000Z', 'created_utc' => '2026-10-29T13:00:00Z', 'days' => 1,
         'keep_names' => false, 'files' => 20, 'packaged' => false, 'bundle_bytes' => 0, 'has_key' => true, 'case' => ''],
    ],
    'bundleId' => '', 'bundle' => null, 'files' => [], 'viewing' => null,
    'cases' => [['number' => 'SB-1042', 'title' => 'late backups', 'opened_utc' => '2026-10-29T12:05:00Z',
                 'closed_utc' => '', 'bundles' => ['bootfact-support-20261029T120000Z'], 'replies' => [['id' => 1]]]],
    'case' => ['number' => 'SB-1042', 'title' => 'late backups', 'opened_utc' => '2026-10-29T12:05:00Z',
               'closed_utc' => '', 'names' => 14, 'bundles' => ['bootfact-support-20261029T120000Z'],
               'bundle_rows' => [['id' => 'bootfact-support-20261029T120000Z', 'packaged' => true]],
               'replies' => [['id' => 1]]],
    'replies' => [['id' => 1, 'received' => 'restart vmname-3 <b>now</b>', 'translated' => 'restart payroll <b>now</b>',
                   'unknown' => ['vmname-77']]],
    'outgoing' => ['text' => 'vmname-3 restarted', 'new_names' => 1],
]);
check('support: a case shows each reply in your names, escaped, with what we wrote and the names it lacks',
    strpos($supportCase, 'restart payroll &lt;b&gt;now&lt;/b&gt;') !== false && strpos($supportCase, '<b>now</b>') === false
    && strpos($supportCase, 'restart vmname-3 &lt;b&gt;') !== false
    && strpos($supportCase, 'left as written: vmname-77') !== false);
check('support: a case takes replies, puts an answer into its placeholders, closes and deletes',
    strpos($supportCase, 'value="case_reply"') !== false && strpos($supportCase, 'value="case_write"') !== false
    && strpos($supportCase, '>vmname-3 restarted</textarea>') !== false
    && strpos($supportCase, 'value="case_close"') !== false && strpos($supportCase, 'value="case_delete"') !== false
    && strpos($supportCase, 'value="case_prepare"') !== false
    && strpos($supportCase, 'value="case_key"') !== false);
check('support: a case\'s next bundle can be offered as learning material, unticked',
    strpos($supportCase, 'name="learning" value="1">', strpos($supportCase, 'value="case_prepare"')) !== false
    && strpos($supportCase, 'also after' . "\n" . '      the case is closed') !== false);
check('support: a case\'s bundle has no Delete of its own; one outside a case can join a new case',
    substr_count($supportCase, 'value="delete"') === 1
    && strpos($supportCase, '<option value="bootfact-support-20261029T130000Z">') !== false
    && strpos($supportCase, '<option value="bootfact-support-20261029T120000Z">') === false);
check('support: the page says what we do with a bundle and for how long',
    strpos($supportHtml, 'deleted 90 days after your case is closed') !== false
    && strpos($supportHtml, 'for your case and nothing else') !== false);
$supportUnpacked = render_support(['bundle' => ['packaged' => false, 'has_key' => false], 'viewing' => null]);
check('support: no download before packaging, no key when names were kept',
    strpos($supportUnpacked, 'download=bundle') === false && strpos($supportUnpacked, 'download=key') === false);
$capabilities = (new ReflectionClass(Vmbackup\Auth::class))->getConstant('CAPABILITIES');
$supportControllerSource = (string) file_get_contents(dirname(__DIR__) . '/src/Controllers/SupportController.php');
check('support: administrators only, and every step is audited',
    in_array('support.bundle', $capabilities['admin'], true)
    && !in_array('support.bundle', $capabilities['operator'], true)
    && !in_array('support.bundle', $capabilities['viewer'], true)
    && strpos($supportControllerSource, "requireCapability('support.bundle')") !== false
    && substr_count($supportControllerSource, 'AuditLog::ACTION_SUPPORT_BUNDLE') >= 6
    && defined('Vmbackup\\AuditLog::ACTION_SUPPORT_BUNDLE'));
check('support: the learning-material leave goes to the API and into the audit log, for a case\'s bundle too',
    substr_count($supportControllerSource, "'learning' => \$learning") === 2
    && substr_count($supportControllerSource, "may be kept as learning material") === 2);
check('support: the page\'s promise names the learning-material exception',
    strpos($supportHtml, 'until you ask us to delete it') !== false);
$indexForSupport = (string) file_get_contents(dirname(__DIR__) . '/public/index.php');
$layoutForSupport = (string) file_get_contents(dirname(__DIR__) . '/src/Views/layout.php');
check('support: the route is registered and the menu shows it only to those who may use it',
    strpos($indexForSupport, "'support', SupportController::class, 'index', ['GET', 'POST']") !== false
    && strpos($layoutForSupport, "if (!empty(\$canSupport)) {\n    \$layoutNav[] = ['route' => 'support'") !== false);

// "Get support" (2026-10-23): every signed-in user, KB-051's terms, the public
// links only once they exist, the bundle for administrators only.
function render_help(array $overrides = []): string
{
    $data = array_merge([
        'health' => ['version' => '0.1.1', 'code' => ['commit' => '02c66f96239bc888c5034ac05a2dad7478df5b6d']],
        'issuesUrl' => '', 'supportEmail' => '', 'dropboxUrl' => '', 'docsUrl' => '', 'canBundle' => true,
        'title' => 'Get support', 'activeRoute' => 'help', 'csrf' => 'test-token',
        'feedback' => null, 'feedbackError' => null,
        'feedbackDraft' => ['kind' => 'feedback', 'message' => '', 'public' => false],
        'feedbackKinds' => Vmbackup\Controllers\HelpController::FEEDBACK_KINDS,
        'feedbackEmail' => 'feedback@bootfact.org',
    ], $overrides);
    extract($data, EXTR_SKIP);
    ob_start();
    include dirname(__DIR__) . '/src/Views/help.php';
    return (string) ob_get_clean();
}

$helpUnpublished = render_help();

// The feedback form (2026-10-31): composed here, sent from the user's own mail
// program to feedback@bootfact.org; the manager sends nothing itself.
check('feedback: the form offers the five kinds, appreciation among them, and posts to this page',
    strpos($helpUnpublished, 'id="feedback"') !== false && substr_count($helpUnpublished, 'name="kind"') === 5
    && strpos($helpUnpublished, 'value="appreciation"') !== false
    && preg_match('/<form method="post" action="[^"]*r=help[^"]*#feedback">/', $helpUnpublished) === 1);
check('feedback: public use is a choice, not the default, and says what stays private',
    preg_match('/<input type="checkbox" name="public" value="1">/', $helpUnpublished) === 1
    && strpos($helpUnpublished, 'without my name, organisation, addresses') !== false);
check('feedback: it goes to feedback@bootfact.org, and says the manager sends nothing',
    strpos($helpUnpublished, 'mailto:feedback@bootfact.org') !== false
    && strpos($helpUnpublished, 'the\n    manager sends nothing itself') !== false || strpos($helpUnpublished, 'manager sends nothing itself') !== false);
$composed = Vmbackup\Controllers\HelpController::composeFeedback(
    'appreciation', "It restored our wiki in minutes.\nThanks!", true, '0.1.1', '02c66f96239b', 'feedback@bootfact.org');
check('feedback: the e-mail says the kind, the public use, the version, then the words',
    $composed['subject'] === '[Bootfact feedback] Appreciation'
    && strpos($composed['body'], "Kind: Appreciation\nPublic use: yes - may be quoted publicly, without my name") === 0
    && strpos($composed['body'], 'Version: 0.1.1 (code 02c66f96239b)') !== false
    && substr($composed['body'], -strlen("It restored our wiki in minutes.\nThanks!")) === "It restored our wiki in minutes.\nThanks!");
check('feedback: the mailto link opens it, with CRLF line ends and nothing left unescaped',
    strpos($composed['mailto'], 'mailto:feedback@bootfact.org?subject=%5BBootfact%20feedback%5D%20Appreciation&body=') === 0
    && strpos($composed['mailto'], '%0D%0A') !== false && strpos($composed['mailto'], "\n") === false
    && strpos($composed['mailto'], ' ') === false);
$private = Vmbackup\Controllers\HelpController::composeFeedback('problem', 'x', false, '0.1.1', '', 'feedback@bootfact.org');
check('feedback: unticked, it is for the project only', strpos($private['body'], 'Public use: no - for the project only') !== false);
$readyPage = render_help(['feedback' => $composed]);
check('feedback: once written, it is offered to open in a mail program and to copy',
    strpos($readyPage, 'Your e-mail is ready.') !== false && strpos($readyPage, 'Open it in my mail program') !== false
    && strpos($readyPage, '<textarea class="feedback-text" rows="10" readonly>Kind: Appreciation') !== false);
$helpConfigPath = writeConfig($minimal);
$feedbackDefault = Vmbackup\Config::load($helpConfigPath)->supportFeedbackEmail;
unlink($helpConfigPath);
check('feedback: the address is feedback@bootfact.org unless set otherwise', $feedbackDefault === 'feedback@bootfact.org');
$indexForFeedback = (string) file_get_contents(dirname(__DIR__) . '/public/index.php');
check('feedback: the help page takes the form', strpos($indexForFeedback, "\$router->add('help', HelpController::class, 'index', ['GET', 'POST']);") !== false);
check('help: best effort said plainly, and the version to quote',
    strpos($helpUnpublished, 'best-effort basis') !== false && strpos($helpUnpublished, '02c66f96239b') !== false
    && strpos($helpUnpublished, '0.1.1') !== false);
// This release (2026-11-12): read on the manager alone - nothing calls home - with
// how this kind of install is updated.
$helpKvm = render_help(['release' => ['commit' => '02c66f96239bc888c5034ac05a2dad7478df5b6d',
    'built_utc' => '2026-11-12T10:00:00Z', 'install' => 'kvm', 'signed' => true]]);
check('help: the release card gives the code, the build time, the signature and the KVM update',
    strpos($helpKvm, 'id="release"') !== false && strpos($helpKvm, '02c66f96239b') !== false
    && strpos($helpKvm, '2026-11-12') !== false && strpos($helpKvm, 'signed with the same release key') !== false
    && strpos($helpKvm, '--update --bundle bootfact-&lt;new version&gt;.tgz --plan') !== false
    && strpos($helpKvm, 'does not check for new releases itself') !== false
    && strpos($helpKvm, 'upgrade.sh') === false && strpos($helpKvm, 'upgrade-manager.sh') === false);
$helpDocker = render_help(['release' => ['commit' => '', 'built_utc' => '', 'install' => 'container', 'signed' => null]]);
check('help: in a container it gives upgrade.sh and claims nothing about the signature (the pin is on the Docker host)',
    strpos($helpDocker, 'container/upgrade.sh /root/bootfact-new --check') !== false
    && strpos($helpDocker, '<dt>Signed</dt>') === false && strpos($helpDocker, '--update --bundle') === false);
$helpDev = render_help(['release' => ['commit' => '', 'built_utc' => '', 'install' => 'manager', 'signed' => false]]);
check('help: a development build says so, and a manager on its own machine gets upgrade-manager.sh',
    strpos($helpDev, 'no release key is pinned (installed from a development build or a checkout)') !== false && strpos($helpDev, 'deploy/upgrade-manager.sh --check') !== false);
check('help: without /release the card still gives the version, and no update steps',
    strpos($helpUnpublished, 'id="release"') !== false && strpos($helpUnpublished, 'Updating it') === false);
check('help: before the public pages exist it says so, with no dead links',
    strpos($helpUnpublished, 'not published yet') !== false && strpos($helpUnpublished, 'Report a problem') === false
    && strpos($helpUnpublished, 'Request a feature') === false
    && strpos($helpUnpublished, 'drop box') === false
    // The only mail links are the feedback form's, whose address is always set.
    && substr_count($helpUnpublished, 'mailto:') === substr_count($helpUnpublished, 'mailto:feedback@bootfact.org'));
check('help: an administrator is offered the support bundle',
    strpos($helpUnpublished, 'href="index.php?r=support"') !== false);
$helpViewer = render_help(['canBundle' => false]);
check('help: anyone else is told to ask an administrator, and gets no bundle link',
    strpos($helpViewer, 'r=support"') === false && strpos($helpViewer, 'Ask them.') !== false);
$helpPublished = render_help(['issuesUrl' => 'https://codeberg.org/bootfact/bootfact/issues',
    'dropboxUrl' => 'https://drop.example.org/', 'docsUrl' => 'https://docs.example.org/']);
check('help: the two buttons open the bug report and the feature request forms',
    strpos($helpPublished, 'href="https://codeberg.org/bootfact/bootfact/issues/new?template=.forgejo%2Fissue_template%2Fbug-report.yaml"') !== false
    && strpos($helpPublished, 'href="https://codeberg.org/bootfact/bootfact/issues/new?template=.forgejo%2Fissue_template%2Ffeature-request.yaml"') !== false
    && strpos($helpPublished, '>Request a feature</a>') !== false);
check('help: once published, issues, drop box and docs are linked, issues warned as public',
    strpos($helpPublished, 'href="https://codeberg.org/bootfact/bootfact/issues"') !== false
    && strpos($helpPublished, 'href="https://drop.example.org/"') !== false
    && strpos($helpPublished, 'href="https://docs.example.org/"') !== false
    && strpos($helpPublished, 'Issues are public') !== false && strpos($helpPublished, 'never the bundle itself') !== false);
$helpMailed = render_help(['issuesUrl' => 'https://codeberg.org/bootfact/bootfact/issues',
    'supportEmail' => 'support@example.org', 'dropboxUrl' => 'https://drop.example.org/']);
check('help: with a support e-mail the bundle is e-mailed, the issue number in the subject, never attached to the issue',
    strpos($helpMailed, 'href="mailto:support@example.org"') !== false && strpos($helpMailed, "issue's number in the subject") !== false
    && strpos($helpMailed, 'never attach the bundle to the issue itself') !== false
    && strpos($helpMailed, 'drop.example.org') === false);
check('help: without the backend the page still helps and says the version is unknown',
    strpos(render_help(['health' => null]), 'version is unknown') !== false);
$layoutForHelp = (string) file_get_contents(dirname(__DIR__) . '/src/Views/layout.php');
$indexForHelp = (string) file_get_contents(dirname(__DIR__) . '/public/index.php');
check('help: "Get support" is in the top bar and the footer, for everyone, and routed',
    substr_count($layoutForHelp, ">Get support</a>") === 2 && strpos($layoutForHelp, "url('help')") !== false
    && strpos($indexForHelp, "\$router->add('help', HelpController::class, 'index', ['GET', 'POST']);") !== false);
$helpConfigPath = writeConfig($minimal + ['support' => ['issues_url' => 'https://codeberg.org/x/issues']]);
$configForHelp = Vmbackup\Config::load($helpConfigPath);
unlink($helpConfigPath);
check('help: the support links come from the configuration', $configForHelp->supportIssuesUrl === 'https://codeberg.org/x/issues'
    && $configForHelp->supportDropboxUrl === ''
    && Vmbackup\Config::load($helpConfigPath = writeConfig($minimal))->supportIssuesUrl === 'https://github.com/tatdig/bootfactbackup/issues');
unlink($helpConfigPath);
check('help: unset, the guides link is the project\'s knowledge base',
    Vmbackup\Config::load($helpConfigPath = writeConfig($minimal))->supportDocsUrl === 'https://www.bootfact.org/kb/');
unlink($helpConfigPath);
// A sealed bundle needs somewhere to go on every install: the project's support
// address unless one is set (found 2026-11-15: the first release named none).
check('help: a sealed bundle goes to support@bootfact.org unless set otherwise',
    $configForHelp->supportEmail === 'support@bootfact.org'
    && Vmbackup\Config::load($helpConfigPath = writeConfig($minimal + ['support' => ['email' => 'help@example.org']]))->supportEmail === 'help@example.org');
unlink($helpConfigPath);
// The template writes every support address as '' until it is published: a new
// install's web settings must load (found 2026-10-31, the first container start).
$helpConfigPath = writeConfig($minimal + ['support' => ['issues_url' => '', 'email' => '', 'dropbox_url' => '', 'docs_url' => '']]);
$emptyOk = Vmbackup\Config::load($helpConfigPath)->supportIssuesUrl === 'https://github.com/tatdig/bootfactbackup/issues';
unlink($helpConfigPath);
check('help: the support addresses may be left empty, as the template writes them', $emptyOk);
$refused = false;
$helpConfigPath = writeConfig($minimal + ['support' => ['issues_url' => 'javascript:alert(1)']]);
try {
    Vmbackup\Config::load($helpConfigPath);
} catch (Vmbackup\ConfigException $exception) {
    $refused = true;
}
unlink($helpConfigPath);
check('help: a support link that is not https is refused at start-up', $refused);
$helpConfigPath = writeConfig($minimal + ['support' => ['email' => 'support@example.org']]);
$mailOk = Vmbackup\Config::load($helpConfigPath)->supportEmail === 'support@example.org';
unlink($helpConfigPath);
$refused = false;
$helpConfigPath = writeConfig($minimal + ['support' => ['email' => 'support@example.org"><script>']]);
try {
    Vmbackup\Config::load($helpConfigPath);
} catch (Vmbackup\ConfigException $exception) {
    $refused = true;
}
unlink($helpConfigPath);
check('help: the support e-mail comes from the configuration, and anything but an address is refused', $mailOk && $refused);

// The Operator Desktop's scan verdicts on the Agents page (2026-11-01): a clean
// result is said, not only an infected one; no line where no desk reports.
function render_sites_scans(?array $scans): string
{
    $site = ['name' => 'KVM-HOST', 'state' => 'active', 'admitted' => true, 'reported' => true,
             'hypervisor' => 'libvirt', 'supports' => ['capture' => true]];
    if ($scans !== null) {
        $site['scans'] = $scans;
    }
    $state = ['sites' => [$site], 'summary' => []];
    $error = null; $csrf = 'csrf-token'; $findings = []; $allowed = []; $timezones = []; $canSetWindow = false;
    ob_start();
    include dirname(__DIR__) . '/src/Views/sites.php';
    return (string) ob_get_clean();
}
$cleanScans = render_sites_scans(['scanned' => 1, 'infected' => 0, 'incomplete' => 0, 'infected_vms' => [],
    'full_outdated' => 0, 'vms' => ['a1-test' => ['verdict' => 'clean', 'scanned_utc' => '2026-11-01T19:34:34Z',
    'desk' => 'bootfact-desk']]]);
check('a desk\'s clean verdict is on the Agents page, with the desk that scanned',
    strpos($cleanScans, '>malware scan</span>') !== false
    && strpos($cleanScans, '1 machine(s)&#039; newest backup scanned, all clean') !== false
    && strpos($cleanScans, 'by bootfact-desk') !== false);
$infectedScans = render_sites_scans(['scanned' => 2, 'infected' => 1, 'incomplete' => 0, 'infected_vms' => ['w11'],
    'full_outdated' => 0, 'vms' => ['w11' => ['verdict' => 'infected'], 'lx' => ['verdict' => 'clean']]]);
check('an infected one is named, on a failed badge',
    strpos($infectedScans, 'INFECTED: w11 (2 machine(s) scanned') !== false
    && strpos($infectedScans, 'badge badge-failed">malware scan') !== false);
check('no scan line where no desk reports on the site',
    strpos(render_sites_scans(null), '>malware scan</span>') === false);
$incompleteScans = render_sites_scans(['scanned' => 2, 'infected' => 0, 'incomplete' => 1, 'infected_vms' => [],
    'incomplete_vms' => ['mail01'], 'full_outdated' => 0,
    'vms' => ['mail01' => ['verdict' => 'incomplete'], 'lx' => ['verdict' => 'clean']]]);
check('an incomplete scan names its machine on the Agents page (2026-12-09)',
    strpos($incompleteScans, '2 machine(s) scanned, 1 incomplete (mail01)') !== false);

// A desk in a container is reached on a port of its Docker host (2026-11-01): the
// launcher tunnels with -p and pins the host key as [address]:port; on 22, as before.
$hk = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIKJEvzqfkEKW6PfRj3TynTfxb791TMb82P8M7GrByi8h';
$onPort = \Vmbackup\DeskLauncher::render('bootfact-desk', '192.0.2.196', $hk, 'k1', 13389, 2222);
check('a launcher for a published desk tunnels to its port and pins [address]:port',
    strpos($onPort, 'ssh -N -p 2222 -i "%KEY%"') !== false
    && strpos($onPort, '> "%KNOWN%" echo [%DESK_ADDR%]:2222 %DESK_HOSTKEY%') !== false
    && strpos($onPort, 'set "DESK_ADDR=192.0.2.196"') !== false);
$on22 = \Vmbackup\DeskLauncher::render('ACME-RESTORE-VMW', '192.0.2.184', $hk, 'k1');
check('a desk on port 22 gets the launcher it had',
    strpos($on22, 'ssh -N -i "%KEY%"') !== false && strpos($on22, '> "%KNOWN%" echo %DESK_ADDR% %DESK_HOSTKEY%') !== false
    && strpos($on22, '-p ') === false);

// The Profile page's own password change (2026-11-12): a local account changes
// its password with its current one; a directory account is sent to the directory.
function render_profile(array $account): string
{
    $data = [
        'account' => $account, 'storedZone' => 'UTC', 'zones' => ['UTC'], 'now' => '2026-11-12T19:00:00Z',
        'displayZone' => 'UTC', 'minPasswordLength' => 12, 'csrf' => 'test-token',
    ];
    extract($data, EXTR_SKIP);
    ob_start();
    include dirname(__DIR__) . '/src/Views/profile.php';
    return (string) ob_get_clean();
}

$profileLocal = render_profile(['id' => 3, 'username' => 'alice', 'role' => 'operator', 'auth_source' => 'local']);
check('profile: a local account gets a password form that posts action=password to this page',
    preg_match('/<form method="post" action="[^"]*r=profile[^"]*" class="filter-form">\s*<input[^>]*>\s*'
        . '<input type="hidden" name="action" value="password">/', $profileLocal) === 1);
check('profile: the form asks for the current password, then the new one twice, at least 12 characters',
    strpos($profileLocal, 'name="current_password" required autocomplete="current-password"') !== false
    && substr_count($profileLocal, 'minlength="12"') === 2
    && strpos($profileLocal, 'name="password_confirm"') !== false);
check('profile: it says wrong passwords count towards the lockout and other browsers are signed out',
    strpos($profileLocal, 'count towards the sign-in lockout') !== false
    && strpos($profileLocal, 'signed in as you is signed out') !== false);
$profileLdap = render_profile(['id' => 4, 'username' => 'bob', 'role' => 'viewer', 'auth_source' => 'ldap']);
check('profile: a directory account has no password form and is told where to change it',
    strpos($profileLdap, 'name="current_password"') === false
    && strpos($profileLdap, 'changed in LDAP/Active Directory') !== false);

same('a new password of 12 characters, confirmed and different, may be set', null,
    Vmbackup\Controllers\ProfileController::newPasswordProblem('old-password-1', 'new-password-12', 'new-password-12'));
check('a new password under 12 characters is refused in words',
    strpos((string) Vmbackup\Controllers\ProfileController::newPasswordProblem('old-password-1', 'short', 'short'),
        'at least 12 characters') !== false);
check('a new password that does not match its confirmation is refused',
    strpos((string) Vmbackup\Controllers\ProfileController::newPasswordProblem('old-password-1', 'new-password-12', 'new-password-13'),
        'do not match') !== false);
check('the current password again is refused as no change',
    strpos((string) Vmbackup\Controllers\ProfileController::newPasswordProblem('same-password-1', 'same-password-1', 'same-password-1'),
        'the one you have now') !== false);

// An agent-kept schedule says what its VM's held backups show about fulls (2026-11-27:
// "each capture is a full" was printed for every one, false of incrementals).
$keptRow = ['vm' => 'w11', 'agent' => 'ACME-VMWARE', 'enabled' => true, 'time_of_day' => '01:00',
            'days' => ['mon'], 'timezone' => '', 'next_due_utc' => '', 'last_success_utc' => '',
            'full_pattern' => 'incrementals', 'last_full_utc' => '2026-11-22T05:01:18Z'];
$keptPage = render_schedules([], '', null, true, [$keptRow]);
check('schedules: an agent-kept schedule taking incrementals says so, with its last full',
    strpos($keptPage, 'incrementals; last full') !== false && strpos($keptPage, 'each capture is a full') === false);
$keptPage = render_schedules([], '', null, true, [array_merge($keptRow, ['full_pattern' => 'every_full'])]);
check('schedules: an agent-kept schedule whose every backup is a full still says so',
    strpos($keptPage, 'each capture is a full') !== false);
$keptPage = render_schedules([], '', null, true, [array_merge($keptRow, ['full_pattern' => 'unknown'])]);
check('schedules: an agent-kept schedule with too few backups says it is not known yet',
    strpos($keptPage, 'not known yet') !== false);

// Sign-in, local review of 0.2.2 slice 4a-api-auth (2026-12-04).
// 3: the throttle counts the account the directory looks up, not the spelling.
same('throttle: DOMAIN\\ and @realm spellings are one account', ['alice', 'alice', 'alice', 'alice'], [
    Vmbackup\Auth::throttleKey('a1\\alice'), Vmbackup\Auth::throttleKey('a2\\alice'),
    Vmbackup\Auth::throttleKey('alice@lab.local'), Vmbackup\Auth::throttleKey(' alice '),
]);
same('throttle: a name that is only a prefix stays itself', '\\', Vmbackup\Auth::throttleKey('\\'));
check('throttle: the key fits its column, a broken character included',
    mb_check_encoding(Vmbackup\Auth::throttleKey(str_repeat('a', 189) . 'é' . "\xff"), 'UTF-8')
    && mb_strlen(Vmbackup\Auth::throttleKey(str_repeat('é', 300))) === 190);
// 8: what goes into the audit log is valid UTF-8, cut by characters.
same('audit: cut by characters, never inside one', str_repeat('a', 254) . 'é',
    Vmbackup\AuditLog::fit(str_repeat('a', 254) . 'éé', 255));
same('audit: bytes that are not UTF-8 are replaced, not refused by the database', 'x?y',
    Vmbackup\AuditLog::fit("x\xffy", 10));
same('audit: empty is null', null, Vmbackup\AuditLog::fit('  ', 10));
$authSource = (string) file_get_contents(dirname(__DIR__) . '/src/Auth.php');
check('sign-in: an attempt is counted before the credentials are checked (7)',
    strpos($authSource, '$attemptId = $username === \'\' || $password === \'\' ? null : $this->beginAttempt($key)')
        < strpos($authSource, '$result = $provider->authenticate($username, $password)')
    && strpos($authSource, '$this->lockRemaining($key, $attemptId === null ? 0 : 1)') !== false);
// 1: a directory account never signs in as the local account of its name.
$userStoreSource = (string) file_get_contents(dirname(__DIR__) . '/src/UserStore.php');
check('sign-in: provisionLdap refuses a row that is not the directory\'s',
    strpos($userStoreSource, "if (\$existing !== null && (\$existing['auth_source'] ?? '') !== 'ldap') {") !== false);
// 6: a session read from its row is only updated, so a revoked one is not written back.
$sessionSource = (string) file_get_contents(dirname(__DIR__) . '/src/DbSessionHandler.php');
check('sessions: a known session is written with UPDATE only',
    strpos($sessionSource, 'if (isset($this->known[$id])) {') < strpos($sessionSource, 'ON DUPLICATE KEY UPDATE'));
// 5: a host's scheme must agree with the encryption.
check('ldap: an ldap:// host under ldaps is refused (clear text)',
    Vmbackup\LdapAuthenticator::schemeProblem('ldap://dc01.example.local', 'ldaps', false) !== null);
check('ldap: an ldap:// host is fine with starttls, or with none and allow_plaintext',
    Vmbackup\LdapAuthenticator::schemeProblem('ldap://dc01', 'starttls', false) === null
    && Vmbackup\LdapAuthenticator::schemeProblem('ldap://dc01', 'none', true) === null);
check('ldap: ldaps:// with ldaps, and a bare host, are fine; ldaps:// under starttls is refused',
    Vmbackup\LdapAuthenticator::schemeProblem('ldaps://dc-kvm.lab.local:636', 'ldaps', false) === null
    && Vmbackup\LdapAuthenticator::schemeProblem('dc01', 'ldaps', false) === null
    && Vmbackup\LdapAuthenticator::schemeProblem('LDAPS://dc01', 'starttls', false) !== null);
throws('ldap: the sign-in refuses an ldap:// host under the default encryption', static function (): void {
    ldap(['hosts' => ['ldap://dc01.example.local']])->authenticate('alice', 'pw');
}, 'clear text');
$ldapClear = writeConfig(array_merge($minimal, ['auth' => ['providers' => ['local', 'ldap'], 'ldap' => [
    'enabled' => true, 'hosts' => ['ldap://dc01.example.local'], 'base_dn' => 'DC=example,DC=local',
    'user_filter' => '(sAMAccountName={username})']]]));
throws('ldap: the config refuses an ldap:// host under the default encryption', static function () use ($ldapClear): void {
    Vmbackup\Config::load($ldapClear);
}, 'clear text');
unlink($ldapClear);
// 2: without a service account, the account found must be the one that bound.
$entryDn = 'CN=Admin,CN=Users,DC=lab,DC=local';
check('ldap: AD says the bound account is this domain\'s', Vmbackup\LdapAuthenticator::boundIdentityMatches(
    'u:LAB\\admin', $entryDn, 'Admin', 'LAB'));
check('ldap: another domain\'s account of the same name is refused', !Vmbackup\LdapAuthenticator::boundIdentityMatches(
    'u:CHILD\\admin', $entryDn, 'admin', 'LAB'));
check('ldap: another name in this domain is refused', !Vmbackup\LdapAuthenticator::boundIdentityMatches(
    'u:LAB\\bob', $entryDn, 'admin', 'LAB'));
check('ldap: without the NetBIOS name, the domain\'s first label stands in', Vmbackup\LdapAuthenticator::boundIdentityMatches(
    'u:lab\\admin', $entryDn, 'admin', null)
    && !Vmbackup\LdapAuthenticator::boundIdentityMatches('u:CHILD\\admin', $entryDn, 'admin', null));
check('ldap: a DN answer must be the entry\'s DN', Vmbackup\LdapAuthenticator::boundIdentityMatches(
    'dn:uid=alice, ou=People,dc=example,dc=org', 'uid=alice,ou=people,dc=example,dc=org', null, null)
    && !Vmbackup\LdapAuthenticator::boundIdentityMatches('dn:uid=mallory,ou=People,dc=example,dc=org',
        'uid=alice,ou=People,dc=example,dc=org', null, null));
check('ldap: no answer, or one in no known form, is a refusal',
    !Vmbackup\LdapAuthenticator::boundIdentityMatches('', $entryDn, 'admin', 'LAB')
    && !Vmbackup\LdapAuthenticator::boundIdentityMatches('u:admin', $entryDn, 'admin', 'LAB'));
same('ldap: the domain of an entry', 'DC=lab,DC=local',
    Vmbackup\LdapAuthenticator::domainOf('CN=Smith\\, Ann,OU=Staff,DC=lab,DC=local'));
// 4: the stored name is the entry's own, from the attribute user_filter compares.
same('ldap: the name attribute comes from user_filter', 'sAMAccountName',
    Vmbackup\LdapAuthenticator::filterAttribute('(&(objectClass=user)(sAMAccountName={username}))'));
same('ldap: the first of several', 'sAMAccountName', Vmbackup\LdapAuthenticator::filterAttribute(
    '(|(sAMAccountName={username})(userPrincipalName={username}))'));
same('ldap: OpenLDAP\'s uid', 'uid', Vmbackup\LdapAuthenticator::filterAttribute('(&(objectClass=person)(uid={username}))'));
$ldapSource = (string) file_get_contents(dirname(__DIR__) . '/src/LdapAuthenticator.php');
check('ldap: neither path stores the spelling typed', strpos($ldapSource, "\$canonical = \$found['name'];") === false
    && substr_count($ldapSource, '$canonical = $this->canonicalName($entry);') === 2
    && strpos($ldapSource, 'if (!$this->boundAs($link, $entry)) {') !== false);
// 10: a group named by its CN alone counts only inside the directory's groups.
$scoped = new Vmbackup\RoleResolver($map, 'viewer', 'OU=Groups,DC=example,DC=local');
same('roles: a bare CN inside the scope maps', 'operator',
    $scoped->resolve(['CN=VMBackup-Operators,OU=Groups,DC=example,DC=local'])['role']);
same('roles: the same CN in another OU does not', 'viewer',
    $scoped->resolve(['CN=VMBackup-Operators,OU=Team,DC=example,DC=local'])['role']);
same('roles: nor in another domain', 'viewer',
    $scoped->resolve(['CN=VMBackup-Operators,OU=Groups,DC=example,DC=local,DC=evil'])['role']);
same('roles: a full DN key is unaffected', 'admin',
    $scoped->resolve(['CN=VMBackup-Admins,OU=Groups,DC=example,DC=local'])['role']);
same('roles: the scope is group_base_dn, else base_dn', ['OU=G,DC=x', 'DC=x', ''], [
    Vmbackup\Auth::groupScope(['group_base_dn' => 'OU=G,DC=x', 'base_dn' => 'DC=x']),
    Vmbackup\Auth::groupScope(['group_base_dn' => '', 'base_dn' => 'DC=x']),
    Vmbackup\Auth::groupScope([]),
]);

// A directory that was never reached is an outage, not a wrong password (2026-12-04:
// a DC name that stopped resolving read as "rejected" for two months).
throws('ldap: no server reached, without a service account, is said, every host tried', static function (): void {
    ldap(['hosts' => ['127.0.0.1:1', '127.0.0.1:2'], 'timeout' => 3])->authenticate('alice', 'pw');
}, '127.0.0.1:2: not reached');
$authControllerSource = (string) file_get_contents(dirname(__DIR__) . '/src/Controllers/AuthController.php');
check('login: a directory not reached is not called a wrong password',
    strpos($authControllerSource, "in_array('ldap', \$this->auth->unavailableProviders(), true)") !== false
    && strpos($authControllerSource, 'The directory could not be reached') !== false);
check('check-ldap: no password typed is said, and nothing sent',
    strpos((string) file_get_contents(dirname(__DIR__, 2) . '/deploy/check-ldap.php'), 'No password was entered') !== false);

if ($failures !== []) {
    echo "FAILURES:\n";
    foreach ($failures as $failure) {
        echo '  - ' . $failure . "\n";
    }
    echo "\n";
}
printf("%d passed, %d failed\n", $passed, $failed);
exit($failed === 0 ? 0 : 1);
