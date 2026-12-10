# Web authentication contract

Normative for the frontend's account layer. Two engineers are working against
it: the core (Database, UserStore, AuditLog, Auth, providers, session handler)
and the admin pages (Users, Audit log). Do not change a class, method or column
name on one side only.

## Roles and capabilities

Three roles, ordered. A role is an *application* concept; directory groups are
mapped onto it.

| Capability | admin | operator | viewer |
|---|:--:|:--:|:--:|
| `dashboard.view` | ✓ | ✓ | ✓ |
| `vm.view` | ✓ | ✓ | ✓ |
| `repository.view` | ✓ | ✓ | ✓ |
| `settings.view` | ✓ | ✓ | ✓ |
| `audit.view` | ✓ | ✓ | ✓ |
| `backup.start` | ✓ | ✓ | |
| `backup.cancel` | ✓ | ✓ | |
| `schedules.manage` | ✓ | ✓ | |
| `restore.start` | ✓ | ✓ | |
| `backup.delete` | ✓ | ✓ | |
| `users.manage` | ✓ | | |

`users.manage` is admin-only; `schedules.manage` and `restore.start` are admin
and operator.

`restore.start` is separate from `backup.start` rather than folded into it.
Restoring can replace the disk a VM boots from, which is a different kind of
decision from taking a copy, and an installation that wants backups taken
automatically but restores performed only by a named administrator can now
express that.

 The audit log is readable by everyone signed
in, because operators need to see what happened to their own jobs; it is
append-only and contains no secrets.

```php
Auth::can(string $capability): bool
Auth::role(): string            // 'admin' | 'operator' | 'viewer'
Auth::requireCapability(string $capability): void   // renders 403 and exits
```

## Authentication sources

`auth.providers` lists the providers to try, in order. Local is always
available and should stay first so that a directory outage cannot lock an
administrator out.

| `users.auth_source` | Credential authority | `password_hash` |
|---|---|---|
| `local` | `password_verify()` against the column | bcrypt, required |
| `ldap` | Simple bind to the directory | `NULL` |

An LDAP user is **provisioned just in time**: the first successful bind creates
the `users` row (`auth_source='ldap'`, `role_source='ldap'`). That gives the
audit log a stable `user_id`, and gives an administrator somewhere to deactivate
the account or pin a role locally. A local row for an LDAP username must never
be silently overwritten.

`role_source` records where the role came from:

- `local` — an administrator set it in the UI; directory changes must not
  override it.
- `ldap` — derived from group mapping on the last sign-in.
- `default` — fell back to `auth.default_role`.

## Classes

### `Vmbackup\Database`

```php
__construct(Config $config)
pdo(): PDO                                  // throws DatabaseException if unusable
isAvailable(): bool                          // cheap probe, never throws
serverVersion(): string
```

PDO with `ERRMODE_EXCEPTION`, `ATTR_EMULATE_PREPARES => false`, and a utf8mb4
charset. All access goes through it; nothing else opens a connection.

### `Vmbackup\UserStore`

```php
findByUsername(string $username): ?array    // row as assoc array, or null
findById(int $id): ?array
all(): array                                // ordered by username
createLocal(string $username, string $passwordHash, string $role, ?string $displayName = null, ?string $email = null): int
provisionLdap(string $username, string $role, string $roleSource, ?string $displayName = null, ?string $email = null): array
recordLogin(int $userId): void
setRole(int $userId, string $role): void        // also sets role_source='local'
setActive(int $userId, bool $active): void
setPassword(int $userId, string $passwordHash): void
destroySessions(int $userId): void              // force sign-out
```

`provisionLdap` must preserve an existing `role_source='local'` role and an
existing `is_active=0`. It updates `display_name`, `email` and
`last_login_utc`, and refreshes the role only when `role_source` is not
`local`.

### `Vmbackup\AuditLog`

```php
record(?array $user, string $action, ?string $target = null, ?string $detail = null, string $outcome = 'success', ?string $authSource = null): void
recent(int $limit = 100, ?string $action = null, ?string $username = null, ?string $outcome = null): array
count(): int
```

`record` never throws: a failure to write an audit row must not break the
action being audited. It writes to the PHP error log instead.

Actions (exact strings, keep this list in step with the pages):

| Action | When |
|---|---|
| `auth.login` | sign-in attempt, `outcome` success/failure |
| `auth.logout` | explicit sign-out |
| `auth.locked` | sign-in refused because of throttling |
| `backup.start` | a job was enqueued; `target` = VM name |
| `restore.start` | a restore was queued; `target` = VM name |
| `backup.delete` | a backup was deleted; `target` = VM name |
| `backup.cancel` | cancellation requested; `target` = job id |
| `user.create` / `user.role` / `user.password` / `user.active` | account administration; `user.password` is also an account changing its own password on the Profile page (with its current one; a wrong one is recorded as a failure and counts towards the sign-in lockout) |
| `user.sessions_revoked` | force sign-out |
| `settings.view` | settings page opened |
| `schedule.save` / `schedule.delete` | a schedule was created, changed or removed |

### `Vmbackup\AuthProvider` (interface)

```php
name(): string                                       // 'local' | 'ldap'
authenticate(string $username, string $password): ?AuthResult
```

Returns `null` when the provider does not accept the credentials. Throws
`AuthProviderError` when the provider itself is broken (e.g. the directory is
unreachable) so the caller can distinguish "wrong password" from "cannot tell".

### `Vmbackup\AuthResult`

Read-only value object: `username`, `displayName`, `email`, `role` (nullable),
`groups` (string[]), `source` (`'local'|'ldap'`).

### `Vmbackup\RoleResolver`

```php
__construct(array $groupRoleMap, string $defaultRole)
resolve(array $groups): array   // ['role' => string, 'matched' => ?string]
```

Pure and unit-testable. Map keys may be a full DN, a CN, or a bare name; a
group matches if it equals the key, ends with `<key>`, or its CN equals the key.
The **highest** role wins when several groups match, so adding someone to a
viewer group cannot demote an admin.

## Configuration

Added to `web-config.php`; see `frontend/config/config.example.php`.

```php
'database' => [
    'dsn'      => 'mysql:host=127.0.0.1;port=3306;dbname=vmbackup;charset=utf8mb4',
    'user'     => 'vmbackup',
    'password_file' => '/etc/vmbackup/web-db.pass',
    'timeout'  => 5,
],

'auth' => [
    'providers'    => ['local', 'ldap'],
    'default_role' => 'viewer',
    'idle_timeout' => 1800,
    'max_attempts' => 5,
    'lockout_seconds' => 300,
    'ldap' => [
        'enabled' => false,
        'hosts'   => ['ldaps://dc01.example.local'],
        'port'    => 636,
        'encryption' => 'ldaps',        // ldaps | starttls | none
        'tls_verify' => true,
        'ca_file' => '',
        'bind_dn' => '',                // empty = bind as the user instead (see below)
        'bind_password_file' => '',
        'base_dn' => 'DC=example,DC=local',
        'user_filter' => '(&(objectClass=user)(sAMAccountName={username}))',
        'group_base_dn' => '',
        'group_attribute' => 'memberOf',
        // Which objects count as groups. The default covers AD's `group` and
        // OpenLDAP's groupOfNames / groupOfUniqueNames / posixGroup. A filter
        // that only matches AD finds zero groups on OpenLDAP and silently
        // demotes everyone to default_role, so keep this permissive.
        'group_filter' => '(|(objectClass=group)(objectClass=groupOfNames)(objectClass=groupOfUniqueNames)(objectClass=posixGroup))',
        'nested_groups' => true,
        'display_name_attribute' => 'displayName',
        'email_attribute' => 'mail',
        'group_role_map' => [
            'VMBackup-Admins'    => 'admin',
            'VMBackup-Operators' => 'operator',
            'VMBackup-Viewers'   => 'viewer',
        ],
    ],
],
```

`encryption: none` sends the password in clear text and must be refused unless
`auth.ldap.allow_plaintext` is explicitly true. A host written as a URL must agree
with `encryption`: `ldaps://` only with `ldaps`, `ldap://` only with `starttls` (or
`none` with `allow_plaintext`). An `ldap://` host under the default `ldaps` was used
as written, and bound every password in clear text; the config is now refused
instead.

### Who performs the search

There are two modes, chosen by whether `bind_dn` is set.

**With a service account** (`bind_dn` + `bind_password_file`): bind as the
service account, search for the user, bind as the user to check the password,
re-bind as the service account and read the groups. This is the better
configuration where one is available — the directory administrator can grant the
service account read access to exactly what is needed, instead of relying on
every user being able to read group objects.

**Without a service account** (`bind_dn` empty): the credentials arrive first.
The authenticator binds as the user, then reads that account's own entry and
groups over the same authenticated connection. Users can normally read their own
`memberOf`, which is enough to resolve a role.

The entry found by the search must be the account that bound, and the directory
is asked which that was (RFC 4532 *Who am I?*), never the name typed: `CHILD\admin`
binds as the child domain's `admin`, and a search by `admin` finds this domain's.
Active Directory answers `u:DOMAIN\name`, which must be the entry's sAMAccountName
in the entry's own domain (its NetBIOS name read from the forest's partitions, or,
when that cannot be read, the first label of the domain's DNS name); OpenLDAP
answers `dn:...`, which must be the entry's DN. A directory that does not answer is
refused, with the reason in the error log: use a service account there.

The second mode exists because **Active Directory refuses anonymous searches**.
With an empty `bind_dn` the original code bound anonymously and the search failed
with `Operations error`, so AD could not be used at all without a service
account.

The bind name is derived as a **user principal name**: `DC=lab,DC=local` turns
`bkptest` into `bkptest@lab.local`. Exactly one form is tried. A bare
sAMAccountName is not accepted by AD for a simple bind (it answers "Invalid
credentials"), and trying several spellings would count each failure against the
account's bad-password counter, multiplying the lockout risk of one mistyped
password. A name already containing `@` or `\` is passed through untouched.

### The name searched for is not the name typed

`user_filter` searches on the **sAMAccountName** (`(&(objectClass=user)(sAMAccountName={username}))`),
but people sign in with whatever their directory shows them. Substituting the
typed string directly means:

| Typed | Filter becomes | Matches? |
|---|---|---|
| `bkptest` | `sAMAccountName=bkptest` | yes |
| `bkptest@lab.local` | `sAMAccountName=bkptest@lab.local` | **no** |
| `LAB\bkptest` | `sAMAccountName=LAB\bkptest` | **no** |

The last two are worse than a plain failure: the **bind succeeds**, because the
credentials are correct, and the login is then refused because the account could
not be found. The person sees "credentials rejected" and concludes their password
is wrong.

So every spelling is tried in turn, most specific first: the name as typed, then
with a `DOMAIN\` prefix removed, then with the `@realm` suffix removed. The name
typing first also means a UPN whose local part differs from the sAMAccountName
still resolves.

The **canonical username**, which is what gets stored and audited, is the entry's
own value of `username_attribute` - by default the attribute `user_filter` compares
with `{username}` (sAMAccountName above; `uid` on OpenLDAP) - never the spelling
typed. `bkptest`, `bkptest@lab.local` and `LAB\bkptest` therefore land on one
account row; `users.username` is unique, so storing the typed string would create
several accounts for one person, and a filter that also matches the UPN let
`alice@realm` make a second, active row beside a deactivated or demoted `alice`.
The database collation (`utf8mb4_unicode_ci`) compares usernames without case or
accents.

**A directory account never signs in as a local one.** If a local account has the
canonical name - `admin` for a directory `Admin` - the directory sign-in is refused
and the audit log says why: the local account keeps its password and role.

**The lockout counts the account, not the spelling:** failures are kept under the
name without a `DOMAIN\` prefix or `@realm`, so `a1\alice`, `a2\alice`, ... are one
count. Every attempt is recorded before its credentials are checked, so attempts
sent in parallel see each other: no more than `max_attempts` are checked in a
lockout window, however many arrive at once.

When the bind succeeds but no entry matches, the reason is written to the error
log, because the operator-facing message cannot say it.

A directory that cannot be reached is not a wrong password. Without a service
account nothing is sent before the user's bind, so each server is first asked for
its root DSE (readable without signing in): one that does not answer is skipped for
the next, and when none answers the sign-in page says the directory could not be
reached (local accounts still sign in), and the audit log names the provider. Found
2026-12-04: the DC's name had stopped resolving on the manager, and two months of
directory sign-ins read as "incorrect user name or password".

### Active Directory notes

- **Signing is required.** A default AD refuses a simple bind over plaintext
  port 389 with `Strong(er) authentication required`. `encryption: none` cannot
  work; use `ldaps` or `starttls`.
- **The DC certificate must be trusted.** AD certificates are usually issued by
  an internal CA that is not in a Linux trust store, and the DC normally sends
  only its leaf certificate, so the chain cannot be completed from the
  handshake. Either install the CA (`ca_file` pointing at it, `tls_verify: true`)
  or accept `tls_verify: false`, which encrypts the session but does not
  authenticate the server — a machine in the middle could then capture
  passwords. Pinning the DC's leaf certificate in `ca_file` does **not** work:
  the leaf is not self-signed, so the chain still cannot terminate.
- Group membership is resolved with AD's
  `LDAP_MATCHING_RULE_IN_CHAIN` (`1.2.840.113556.1.4.1941`), which returns the
  whole transitive closure in one query. If that returns nothing the code walks
  the membership graph breadth-first, which is what makes OpenLDAP work.
- `group_role_map` keys may be full DNs or bare CNs; a DN suffix also matches,
  and the map is consulted longest-key-first so a specific DN wins over a bare
  name. A bare CN matches only a group inside `group_base_dn` (or `base_dn` when
  that is empty): otherwise anyone allowed to create a group in another OU or a
  trusted domain could name it after a mapped one. Full DNs are the precise
  choice, above all for `admin`.

## Pages

Two new routes, both rendered through the existing layout:

- `?r=users` — `users.manage` required. Lists accounts with source, role,
  role source, active flag and last sign-in. Actions: create a local user, set
  role, reset password, activate/deactivate, revoke sessions.
- `?r=audit` — `audit.view` required (everyone signed in). Filter by action,
  username and outcome; newest first; paginated.

Both must escape every value with `e()` and carry a CSRF token on every POST.

## Controller wiring

The base controller's constructor is extended so every controller receives the
services. This is the **exact** signature the front controller will use:

```php
abstract class Controller
{
    public function __construct(
        protected Config $config,
        protected ApiClient $api,
        protected Auth $auth,
        protected UserStore $users,
        protected AuditLog $audit
    ) {
    }
}
```

`UsersController` and `AuditController` extend `Controller` and use
`$this->users`, `$this->audit`, `$this->auth` and `$this->config`. They must not
construct their own `Database`, `UserStore` or `AuditLog`.

Routes are registered in `public/index.php` and navigation lives in
`src/Views/layout.php`; both are owned by the core work, not by the page work.

## Target PHP version

The runtime is **PHP 8.0.30** (Rocky Linux 9's default). Do not use 8.1+
syntax: no enums, `readonly` properties, `never` return type, first-class
callable syntax `foo(...)`, `new` in initializers, or `array_is_list()`.
Constructor promotion, `match`, named arguments, nullsafe `?->` and `mixed`
are all fine (8.0).
