<?php

/**
 * Standalone sign-in page (no main layout: there is no session yet).
 *
 * @var string $title
 * @var string $appName
 * @var string $csrf
 * @var string|null $error
 * @var bool $expired
 * @var string $username
 */

$loginTitle = ($title ?? '') !== '' ? $title . ' - ' . ($appName ?? '') : ($appName ?? '');
?>
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title><?= e($loginTitle) ?></title>
<link rel="stylesheet" href="<?= e(asset('assets/app.css')) ?>">
</head>
<body class="login-body">
<main class="login-wrap">
  <h1 class="login-title"><?= e($appName ?? 'Bootfact Backup') ?></h1>
  <p class="login-sub">Backups for KVM and Docker</p>

  <?php if (!empty($expired)): ?>
    <div class="banner banner-warning">Your session ended after a period of inactivity. Sign in again to continue.</div>
  <?php endif; ?>

  <?php if (isset($error) && is_string($error) && $error !== ''): ?>
    <div class="banner banner-error"><?= e($error) ?></div>
  <?php endif; ?>

  <form method="post" action="<?= e(url('login')) ?>" class="card login-card" autocomplete="on">
    <input type="hidden" name="_csrf" value="<?= e($csrf ?? '') ?>">
    <input type="hidden" name="tz" value="">

    <label class="field">
      <span class="field-label">User name</span>
      <input type="text" name="username" value="<?= e($username ?? '') ?>" autocomplete="username" autofocus required>
    </label>

    <label class="field">
      <span class="field-label">Password</span>
      <input type="password" name="password" value="" autocomplete="current-password" required>
    </label>

    <button type="submit" class="btn btn-primary btn-block">Sign in</button>
  </form>
</main>
<script src="<?= e(asset('assets/tz.js')) ?>" defer></script>
</body>
</html>
