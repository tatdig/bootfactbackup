<?php

/**
 * Shared page layout.
 *
 * @var string $title
 * @var string $appName
 * @var string $content already-rendered page body
 * @var string $user
 * @var string $csrf
 * @var string $activeRoute
 * @var array<int, array{type: string, message: string}> $flashes
 * @var bool $canManageUsers
 */

$layoutTitle = ($title ?? '') !== '' ? $title . ' - ' . ($appName ?? '') : ($appName ?? '');
$layoutRoute = $activeRoute ?? '';
$layoutFlashes = isset($flashes) && is_array($flashes) ? $flashes : [];
// Ordered by how often each page is opened, in three groups; `group` starts a
// new one, which the menu shows as a gap with a divider.
//   daily:    the overview, what will run, who runs it, what they were sent;
//   stored:   the backups themselves, and the proof they boot;
//   maintain: set once or opened rarely — admins' Users last.
// The routes keep their names (`sites`, `dispatches`), so links and bookmarks
// made before the labels changed still work. Cleanup (orphaned datastore
// folders) is gone since 2026-10-31: not a backup system's job.
$layoutNav = [
    ['route' => 'dashboard', 'label' => 'Dashboard'],
    ['route' => 'schedules', 'label' => 'Schedules'],
    ['route' => 'retention', 'label' => 'Retention'],
    ['route' => 'sites', 'label' => 'Agents'],
    ['route' => 'dispatches', 'label' => 'Jobs'],
    ['route' => 'repository', 'label' => 'Repository', 'group' => true],
    ['route' => 'bootcheck', 'label' => 'Boot checks'],
    ['route' => 'storage', 'label' => 'Storage', 'group' => true],
    ['route' => 'audit', 'label' => 'Audit log'],
    ['route' => 'erasures', 'label' => 'Erasures'],
    ['route' => 'settings', 'label' => 'Settings'],
];
// Account administration is the one admin-only page, so the link is hidden for
// everyone else. The controller still enforces the capability — hiding a link
// is a courtesy, not a control.
if (!empty($canSupport)) {
    $layoutNav[] = ['route' => 'support', 'label' => 'Support'];
}
if (!empty($canManageUsers)) {
    $layoutNav[] = ['route' => 'users', 'label' => 'Users'];
}
?>
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title><?= e($layoutTitle) ?></title>
<link rel="icon" type="image/svg+xml" href="<?= e(asset('assets/favicon.svg')) ?>">
<link rel="stylesheet" href="<?= e(asset('assets/app.css')) ?>">
</head>
<body>
<header class="topbar">
  <div class="topbar-inner">
    <a class="brand" href="<?= e(url('dashboard')) ?>"><img class="brand-mark" src="<?= e(asset('assets/bootfact-mark.svg')) ?>" alt="" width="24" height="24"><?= e($appName ?? 'Bootfact Backup') ?></a>
    <nav class="mainnav">
      <?php foreach ($layoutNav as $item): ?>
        <?php
        $navClasses = array_filter([
            $layoutRoute === $item['route'] ? 'active' : '',
            !empty($item['group']) ? 'nav-group' : '',
        ]);
        ?>
        <a href="<?= e(url($item['route'])) ?>"<?= $navClasses !== [] ? ' class="' . e(implode(' ', $navClasses)) . '"' : '' ?>><?= e($item['label']) ?></a>
      <?php endforeach; ?>
    </nav>
    <div class="topbar-right">
      <a class="help-link<?= $layoutRoute === 'help' ? ' active' : '' ?>" href="<?= e(url('help')) ?>">Get support</a>
      <a class="user" href="<?= e(url('profile')) ?>" title="Your profile and time zone"><?= e($user ?? '') ?></a>
      <form method="post" action="<?= e(url('logout')) ?>" class="inline-form">
        <input type="hidden" name="_csrf" value="<?= e($csrf ?? '') ?>">
        <button type="submit" class="btn btn-quiet">Sign out</button>
      </form>
    </div>
  </div>
</header>

<main class="page">
  <?php if ($layoutFlashes !== []): ?>
    <div class="flashes">
      <?php foreach ($layoutFlashes as $flash): ?>
        <?php
        $flashType = is_array($flash) ? (string) ($flash['type'] ?? 'info') : 'info';
        if (!in_array($flashType, ['success', 'error', 'warning', 'info'], true)) {
            $flashType = 'info';
        }
        $flashMessage = is_array($flash) ? (string) ($flash['message'] ?? '') : '';
        ?>
        <div class="banner banner-<?= e($flashType) ?>"><?= e($flashMessage) ?></div>
      <?php endforeach; ?>
    </div>
  <?php endif; ?>

  <?= $content ?? '' ?>
</main>

<footer class="pagefoot">
  <span>Bootfact Backup</span>
  <span>
    All backend traffic is proxied server-side; no API token is sent to the browser.
    &middot; Recovery procedure: <code>docs/RUNBOOK.md</code> on the appliance.
    &middot; <a href="<?= e(url('help')) ?>">Get support</a>.
    &middot; Times in <a href="<?= e(url('profile')) ?>"><?= e($displayZone ?? 'UTC') ?></a>.
  </span>
</footer>

</body>
</html>
