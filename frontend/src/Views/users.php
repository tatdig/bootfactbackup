<?php

/**
 * Users: GET/POST index.php?r=users.
 *
 * Lists every account (local and directory-backed), creates local accounts and
 * offers the per-account role, password, activation and session actions. Every
 * form is a POST and carries the CSRF token through Csrf::field().
 *
 * @var array<int, array<string, mixed>> $accounts
 * @var array<int, string> $roles
 * @var string $currentUser
 * @var int $minPasswordLength
 */

$accountsList = isset($accounts) && is_array($accounts) ? $accounts : [];
$roleList = isset($roles) && is_array($roles) ? $roles : ['admin', 'operator', 'viewer'];
$myUsername = isset($currentUser) && is_string($currentUser) ? $currentUser : '';
$minPassword = isset($minPasswordLength) ? (int) $minPasswordLength : 12;

$roleLabel = static function (string $role): string {
    return match ($role) {
        'admin' => 'Administrator',
        'operator' => 'Operator',
        'viewer' => 'Viewer',
        default => $role,
    };
};

$sourceLabel = static function (string $source): string {
    return strtolower($source) === 'ldap' ? 'LDAP' : 'Local';
};

$roleSourceNote = static function (string $source): string {
    return match (strtolower($source)) {
        'local' => 'Pinned locally',
        'ldap' => 'Driven by the directory',
        'default' => 'Default role',
        default => $source === '' ? 'Unknown' : $source,
    };
};
?>
<div class="pagehead">
  <h1>Users</h1>
  <a class="btn btn-quiet" href="<?= e(url('users')) ?>">Reload</a>
</div>

<div class="banner banner-info">
  <strong>Local accounts are the break-glass path.</strong>
  They sign in with a password stored in this application and keep working when the
  directory is unreachable. Directory accounts are provisioned on their first sign-in;
  their password is never stored here, so only their role and active flag can be
  managed on this page.
</div>

<section class="card">
  <h2>Create a local account</h2>
  <form method="post" action="<?= e(url('users')) ?>" class="filter-form">
    <?= \Vmbackup\Csrf::field() ?>
    <input type="hidden" name="action" value="create">
    <label class="field">
      <span class="field-label">User name</span>
      <input type="text" name="username" value="" required minlength="3" maxlength="190"
             pattern="[A-Za-z0-9._@-]+" autocomplete="off" placeholder="jdoe">
    </label>
    <label class="field">
      <span class="field-label">Display name (optional)</span>
      <input type="text" name="display_name" value="" maxlength="190" autocomplete="off">
    </label>
    <label class="field">
      <span class="field-label">E-mail (optional)</span>
      <input type="email" name="email" value="" maxlength="190" autocomplete="off">
    </label>
    <label class="field">
      <span class="field-label">Role</span>
      <select name="role">
        <?php foreach ($roleList as $role): ?>
          <option value="<?= e($role) ?>"<?= $role === 'viewer' ? ' selected' : '' ?>><?= e($roleLabel((string) $role)) ?></option>
        <?php endforeach; ?>
      </select>
    </label>
    <label class="field">
      <span class="field-label">Password (at least <?= e((string) $minPassword) ?> characters)</span>
      <input type="password" name="password" required minlength="<?= e((string) $minPassword) ?>" autocomplete="new-password">
    </label>
    <label class="field">
      <span class="field-label">Confirm password</span>
      <input type="password" name="password_confirm" required minlength="<?= e((string) $minPassword) ?>" autocomplete="new-password">
    </label>
    <button type="submit" class="btn btn-primary">Create account</button>
  </form>
  <p class="muted small">
    Accounts created here always authenticate locally. A local row is never created for a
    directory user name, and a directory account's role can be pinned locally at any time.
  </p>
</section>

<section class="card">
  <div class="card-head">
    <h2>Accounts</h2>
    <span class="muted"><?= e((string) count($accountsList)) ?> account<?= count($accountsList) === 1 ? '' : 's' ?></span>
  </div>

  <?php if ($accountsList === []): ?>
    <p class="muted">No accounts are recorded yet.</p>
  <?php else: ?>
    <div class="table-wrap">
      <table class="grid">
        <thead>
          <tr>
            <th>User name</th>
            <th>Source</th>
            <th>Role</th>
            <th>Role source</th>
            <th>Active</th>
            <th>Last sign-in</th>
            <th>Created</th>
            <th class="actions-col">Actions</th>
          </tr>
        </thead>
        <tbody>
          <?php foreach ($accountsList as $account): ?>
            <?php
            if (!is_array($account)) {
                continue;
            }
            $accountId = \Vmbackup\Format::toInt($account, 'id');
            $accountUser = \Vmbackup\Format::str($account, 'username', '');
            $accountSource = strtolower(\Vmbackup\Format::str($account, 'auth_source', 'local'));
            $accountRole = strtolower(\Vmbackup\Format::str($account, 'role', 'viewer'));
            $accountRoleSource = strtolower(\Vmbackup\Format::str($account, 'role_source', 'default'));
            $accountActive = \Vmbackup\Format::toBool($account, 'is_active', true);
            $accountDisplay = \Vmbackup\Format::str($account, 'display_name', '');
            $isLdap = $accountSource === 'ldap';
            $isSelf = $accountUser !== '' && strcasecmp($accountUser, $myUsername) === 0;
            // Never build a CSS class straight from stored data.
            $roleKey = in_array($accountRole, $roleList, true) ? $accountRole : 'unknown';
            ?>
            <tr>
              <td>
                <?= e($accountUser !== '' ? $accountUser : \Vmbackup\Format::DASH) ?>
                <?php if ($accountDisplay !== ''): ?>
                  <div class="sub muted"><?= e($accountDisplay) ?></div>
                <?php endif; ?>
                <?php if ($isSelf): ?>
                  <div class="sub muted">This is your account</div>
                <?php endif; ?>
              </td>
              <td><?= e($sourceLabel($accountSource)) ?></td>
              <td>
                <span class="badge badge-<?= e($roleKey) ?>"><?= e($roleLabel($accountRole)) ?></span>
              </td>
              <td class="muted small"><?= e($roleSourceNote($accountRoleSource)) ?></td>
              <td>
                <span class="badge badge-<?= $accountActive ? 'success' : 'failed' ?>"><?= $accountActive ? 'Active' : 'Inactive' ?></span>
              </td>
              <td>
                <?php if (($account['last_login_utc'] ?? null) !== null): ?>
                  <?= e(\Vmbackup\Format::timestamp($account['last_login_utc'])) ?>
                  <div class="sub muted"><?= e(\Vmbackup\Format::relative($account['last_login_utc'])) ?></div>
                <?php else: ?>
                  <span class="muted">Never</span>
                <?php endif; ?>
              </td>
              <td><?= e(\Vmbackup\Format::timestamp($account['created_utc'] ?? null)) ?></td>
              <td class="actions-col">
                <?php if ($accountId === null || $accountId <= 0): ?>
                  <span class="muted"><?= e(\Vmbackup\Format::DASH) ?></span>
                <?php else: ?>
                  <form method="post" action="<?= e(url('users')) ?>" class="inline-form">
                    <?= \Vmbackup\Csrf::field() ?>
                    <input type="hidden" name="action" value="role">
                    <input type="hidden" name="id" value="<?= e((string) $accountId) ?>">
                    <select name="role" aria-label="Role for <?= e($accountUser) ?>">
                      <?php foreach ($roleList as $role): ?>
                        <option value="<?= e($role) ?>"<?= $role === $accountRole ? ' selected' : '' ?>><?= e($roleLabel((string) $role)) ?></option>
                      <?php endforeach; ?>
                    </select>
                    <button type="submit" class="btn btn-quiet btn-small">Save role</button>
                  </form>

                  <form method="post" action="<?= e(url('users')) ?>" class="inline-form">
                    <?= \Vmbackup\Csrf::field() ?>
                    <input type="hidden" name="action" value="active">
                    <input type="hidden" name="id" value="<?= e((string) $accountId) ?>">
                    <input type="hidden" name="active" value="<?= $accountActive ? '0' : '1' ?>">
                    <?php if ($accountActive && $isSelf): ?>
                      <button type="submit" class="btn btn-quiet btn-small" disabled
                              title="You cannot deactivate your own account.">Deactivate</button>
                    <?php else: ?>
                      <button type="submit" class="btn <?= $accountActive ? 'btn-danger' : 'btn-primary' ?> btn-small">
                        <?= $accountActive ? 'Deactivate' : 'Activate' ?>
                      </button>
                    <?php endif; ?>
                  </form>

                  <form method="post" action="<?= e(url('users')) ?>" class="inline-form">
                    <?= \Vmbackup\Csrf::field() ?>
                    <input type="hidden" name="action" value="revoke">
                    <input type="hidden" name="id" value="<?= e((string) $accountId) ?>">
                    <button type="submit" class="btn btn-quiet btn-small"
                            title="Sign this account out of every browser session.">Revoke sessions</button>
                  </form>

                  <?php if ($isLdap): ?>
                    <div class="muted small">
                      Password is managed by the directory and cannot be reset here.
                    </div>
                  <?php else: ?>
                    <details>
                      <summary class="muted small">Reset password</summary>
                      <form method="post" action="<?= e(url('users')) ?>" class="inline-form">
                        <?= \Vmbackup\Csrf::field() ?>
                        <input type="hidden" name="action" value="password">
                        <input type="hidden" name="id" value="<?= e((string) $accountId) ?>">
                        <label class="field">
                          <span class="field-label">New password</span>
                          <input type="password" name="password" required
                                 minlength="<?= e((string) $minPassword) ?>" autocomplete="new-password">
                        </label>
                        <label class="field">
                          <span class="field-label">Confirm password</span>
                          <input type="password" name="password_confirm" required
                                 minlength="<?= e((string) $minPassword) ?>" autocomplete="new-password">
                        </label>
                        <button type="submit" class="btn btn-quiet btn-small">Reset password</button>
                      </form>
                    </details>
                  <?php endif; ?>
                <?php endif; ?>
              </td>
            </tr>
          <?php endforeach; ?>
        </tbody>
      </table>
    </div>
  <?php endif; ?>
</section>
