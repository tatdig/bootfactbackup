<?php

/**
 * Profile: GET/POST index.php?r=profile — the signed-in person's own settings.
 *
 * @var array<string, mixed> $account
 * @var string|null $storedZone
 * @var array<int, string> $zones
 * @var string $now  RFC 3339 UTC, formatted here so it uses the display zone
 * @var string $displayZone
 * @var int $minPasswordLength
 */

$profileAccount = isset($account) && is_array($account) ? $account : [];
$zoneList = isset($zones) && is_array($zones) ? $zones : ['UTC'];
$currentZone = isset($storedZone) && is_string($storedZone) ? $storedZone : null;
$isLdapAccount = strtolower(\Vmbackup\Format::str($profileAccount, 'auth_source', '')) === 'ldap';
$minPassword = isset($minPasswordLength) ? (int) $minPasswordLength : 12;
?>
<div class="pagehead">
  <h1>Profile</h1>
</div>

<section class="card">
  <h2><?= e(\Vmbackup\Format::str($profileAccount, 'username')) ?></h2>
  <dl class="kv">
    <dt>Display name</dt><dd><?= e(\Vmbackup\Format::str($profileAccount, 'display_name')) ?></dd>
    <dt>Role</dt><dd><?= e(\Vmbackup\Format::str($profileAccount, 'role')) ?></dd>
    <dt>Signs in with</dt><dd><?= e($isLdapAccount ? 'the directory (LDAP)' : 'a local password') ?></dd>
  </dl>
</section>

<section class="card" id="password">
  <h2>Password</h2>
  <?php if ($isLdapAccount): ?>
    <p class="muted small">
      You sign in against the directory, so your password is changed in LDAP/Active Directory,
      not here.
    </p>
  <?php else: ?>
    <p class="muted small">
      Change the password you sign in with. Your current password is asked first; wrong
      passwords here count towards the sign-in lockout. Once it is changed, any other browser
      signed in as you is signed out.
    </p>
    <form method="post" action="<?= e(url('profile')) ?>" class="filter-form">
      <?= \Vmbackup\Csrf::field() ?>
      <input type="hidden" name="action" value="password">
      <input type="text" name="username" value="<?= e(\Vmbackup\Format::str($profileAccount, 'username')) ?>"
             autocomplete="username" hidden>
      <label class="field">
        <span class="field-label">Current password</span>
        <input type="password" name="current_password" required autocomplete="current-password">
      </label>
      <label class="field">
        <span class="field-label">New password (at least <?= e((string) $minPassword) ?> characters)</span>
        <input type="password" name="password" required minlength="<?= e((string) $minPassword) ?>"
               autocomplete="new-password">
      </label>
      <label class="field">
        <span class="field-label">Confirm new password</span>
        <input type="password" name="password_confirm" required minlength="<?= e((string) $minPassword) ?>"
               autocomplete="new-password">
      </label>
      <button type="submit" class="btn btn-primary">Change password</button>
    </form>
  <?php endif; ?>
</section>

<section class="card">
  <h2>Time zone</h2>
  <p class="muted small">
    Every time on these pages is shown in this zone. Backups, schedules and logs keep their
    own times (UTC); only how they are shown to you changes.
    <?php if ($currentZone === null): ?>
      <strong>None is set yet</strong>, so times are shown in UTC. Your next sign-in sets it
      from your browser, or choose one here.
    <?php endif; ?>
  </p>
  <form method="post" action="<?= e(url('profile')) ?>" class="filter-form">
    <?= \Vmbackup\Csrf::field() ?>
    <label class="field">
      <span class="field-label">Show times in</span>
      <select name="timezone" id="tz-select">
        <?php foreach ($zoneList as $zone): ?>
          <option value="<?= e($zone) ?>"<?= $zone === ($currentZone ?? 'UTC') ? ' selected' : '' ?>><?= e($zone) ?></option>
        <?php endforeach; ?>
      </select>
    </label>
    <button type="button" class="btn" id="tz-detect" hidden>Use this browser's zone</button>
    <button type="submit" class="btn btn-primary">Save</button>
  </form>
  <p class="muted small">
    Now: <?= e(\Vmbackup\Format::timestamp($now ?? null)) ?>
    <span id="tz-browser" class="muted"></span>
  </p>
</section>
<script src="<?= e(asset('assets/tz.js')) ?>" defer></script>
