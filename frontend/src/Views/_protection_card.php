<?php

/**
 * Dashboard card: can each VM be restored, and are the remote sites well?
 *
 * Fed by GET /protection, the same computation the alerts and the daily digest
 * use. A "success" in the job list is not the same claim: on 2026-10-01 two VMs
 * showed success while their newest backups could not be restored.
 *
 * @var array<string, mixed>|null $protection
 * @var string|null $protectionError
 */

use Vmbackup\Format;

$protectionData = is_array($protection ?? null) ? $protection : [];
$vmRows = Format::rows($protectionData, 'vms');
$notRestorable = array_values(array_filter(
    $vmRows,
    static fn (array $row): bool => !empty($row['no_restorable_backup'])
));
// For the VM table below the card: name => row of a VM that cannot be restored.
$notRestorableByName = [];
foreach ($notRestorable as $row) {
    $notRestorableByName[(string) ($row['name'] ?? '')] = $row;
}
$restorableCount = count(array_filter(
    $vmRows,
    static fn (array $row): bool => ($row['restorable'] ?? null) === true
));
$sitesData = is_array($protectionData['sites'] ?? null) ? $protectionData['sites'] : [];
$siteIssues = Format::rows($sitesData, 'problems');
$siteTotal = (int) ($sitesData['count'] ?? 0);
// The manager's and the desks' weekly scans of their own systems (an agent's is a site problem).
$scanData = is_array($protectionData['system_scans'] ?? null) ? $protectionData['system_scans'] : [];
$scanIssues = Format::rows($scanData, 'problems');
// Snapshots anybody left on any VM, from the backend's hourly inventory walk.
$snapData = is_array($protectionData['old_snapshots'] ?? null) ? $protectionData['old_snapshots'] : [];
$oldSnapshots = Format::rows($snapData, 'snapshots');
$snapEnabled = !empty($snapData['enabled']);
$snapUnchecked = $snapEnabled && empty($snapData['checked']);
// The all-clear says only what holds: the VMs in this appliance's own repository (none on
// a KVM install, whose backups are on its agent: "0 VM(s) restore" read as nothing
// protected), the remote sites, the snapshot audit; nothing at all is not an all-clear.
$clearParts = [];
if ($restorableCount > 0) {
    $clearParts[] = $restorableCount . ($restorableCount === 1 ? ' VM restores' : ' VMs restore')
        . ' from ' . ($restorableCount === 1 ? 'its' : 'their') . ' newest backup on this appliance';
}
if ($siteTotal === 1) {
    $clearParts[] = 'the remote site is reporting without problems';
} elseif ($siteTotal > 1) {
    $clearParts[] = 'all ' . $siteTotal . ' remote sites are reporting without problems';
}
$nothingYet = $clearParts === [];
if ($snapEnabled) {
    $clearParts[] = 'no snapshot older than ' . (string) ($snapData['threshold_days'] ?? '') . ' days';
}
$clearText = ucfirst(implode('; ', $clearParts)) . '.';
// No data is "not available", never "everything is fine".
$failedToLoad = (is_string($protectionError ?? null) && $protectionError !== '')
    || !is_array($protection ?? null);
if ($failedToLoad && !(is_string($protectionError ?? null) && $protectionError !== '')) {
    $protectionError = 'the backend did not answer GET /protection';
}
?>
<section class="card">
  <div class="card-head">
    <h2>Protection</h2>
    <a class="muted small" href="<?= e(url('sites')) ?>">Agents</a>
  </div>

  <?php if ($failedToLoad): ?>
    <p class="muted">Not available right now: <?= e((string) $protectionError) ?></p>
  <?php elseif ($notRestorable === [] && $siteIssues === [] && $scanIssues === [] && $oldSnapshots === [] && !$snapUnchecked): ?>
    <?php if ($nothingYet): ?>
      <p class="muted">Nothing is backed up yet: no VM has a backup on this appliance and no remote site is set up.</p>
    <?php else: ?>
      <div class="banner banner-success">
        <strong>All clear.</strong>
        <?= e($clearText) ?>
      </div>
    <?php endif; ?>
  <?php else: ?>
    <?php if ($notRestorable !== []): ?>
      <h3>Not restorable</h3>
      <p class="muted small">
        The newest backup of these scheduled VMs cannot be restored from what is on disk.
        Their next scheduled run is a full backup.
      </p>
      <div class="table-wrap">
        <table class="grid">
          <thead>
            <tr><th>VM</th><th>Why</th><th>Newest point that restores</th></tr>
          </thead>
          <tbody>
            <?php foreach ($notRestorable as $row): ?>
              <?php $vmLabel = (string) ($row['name'] ?? ''); ?>
              <tr>
                <td>
                  <a href="<?= e(url('repository', ['vm' => $vmLabel])) ?>"><?= e($vmLabel) ?></a>
                  <span class="badge badge-failed">not restorable</span>
                </td>
                <td><?= e((string) ($row['restore_problem'] ?? '')) ?></td>
                <td>
                  <?php if (!empty($row['restorable_point_utc'])): ?>
                    <?= e(Format::timestamp($row['restorable_point_utc'])) ?>
                  <?php else: ?>
                    <span class="badge badge-failed">none</span>
                  <?php endif; ?>
                </td>
              </tr>
            <?php endforeach; ?>
          </tbody>
        </table>
      </div>
    <?php endif; ?>

    <?php if ($siteIssues !== []): ?>
      <h3>Remote sites</h3>
      <div class="table-wrap">
        <table class="grid">
          <thead>
            <tr><th>Site</th><th>Problem</th></tr>
          </thead>
          <tbody>
            <?php foreach ($siteIssues as $issue): ?>
              <?php $kind = (string) ($issue['kind'] ?? ''); ?>
              <tr>
                <td><a href="<?= e(url('sites')) ?>"><?= e((string) ($issue['site'] ?? '')) ?></a></td>
                <td>
                  <span class="badge <?= $kind === 'stale' || $kind === 'error' ? 'badge-failed' : 'badge-warning' ?>"><?= e($kind) ?></span>
                  <?= e((string) ($issue['text'] ?? '')) ?>
                </td>
              </tr>
            <?php endforeach; ?>
          </tbody>
        </table>
      </div>
    <?php elseif ($siteTotal > 0): ?>
      <p class="muted small"><?= e($siteTotal === 1 ? 'The remote site is reporting without problems.'
          : 'All ' . $siteTotal . ' remote sites are reporting without problems.') ?></p>
    <?php endif; ?>

    <?php if ($scanIssues !== []): ?>
      <h3>The appliance machines</h3>
      <p class="muted small">Each machine scans its own system weekly with ClamAV, with the signatures the manager
        sends, and runs the manager's release (deploy/update-agents.sh updates them); a restore desk mounts
        every repository it is configured to scan.</p>
      <div class="table-wrap">
        <table class="grid">
          <thead>
            <tr><th>Machine</th><th>Problem</th></tr>
          </thead>
          <tbody>
            <?php foreach ($scanIssues as $issue): ?>
              <tr>
                <td><?= e((string) ($issue['machine'] ?? '')) ?></td>
                <td>
                  <?php $kind = (string) ($issue['kind'] ?? ''); ?>
                  <?php $badge = !empty($issue['infected']) ? 'malware' : (in_array($kind, ['stale', 'update', 'mount'], true) ? $kind : 'scan'); ?>
                  <span class="badge <?= $badge === 'malware' ? 'badge-failed' : 'badge-warning' ?>"><?= e($badge) ?></span>
                  <?= e((string) ($issue['text'] ?? '')) ?>
                </td>
              </tr>
            <?php endforeach; ?>
          </tbody>
        </table>
      </div>
    <?php endif; ?>

    <?php if ($oldSnapshots !== []): ?>
      <h3>Old snapshots</h3>
      <p class="muted small">
        Snapshots older than <?= e((string) ($snapData['threshold_days'] ?? '')) ?> days on any VM,
        whoever took them. A snapshot is not a backup; delete it on its hypervisor if nothing needs it.
      </p>
      <div class="table-wrap">
        <table class="grid">
          <thead>
            <tr><th>VM</th><th>Snapshot</th><th>Age</th><th>Taken</th></tr>
          </thead>
          <tbody>
            <?php foreach ($oldSnapshots as $snap): ?>
              <tr>
                <td><?= e((string) ($snap['vm'] ?? '')) ?></td>
                <td><code><?= e((string) ($snap['snapshot'] ?? '')) ?></code></td>
                <td><span class="badge badge-warning"><?= e((string) ($snap['age_days'] ?? '')) ?> days</span></td>
                <td><?= e(Format::timestamp($snap['created_utc'] ?? null)) ?></td>
              </tr>
            <?php endforeach; ?>
          </tbody>
        </table>
      </div>
    <?php endif; ?>
    <?php if ($snapUnchecked): ?>
      <p class="muted small">
        Old snapshots: not checked recently<?php if (!empty($snapData['error'])): ?>
        (<?= e((string) $snapData['error']) ?>)<?php endif; ?>.
      </p>
    <?php endif; ?>
  <?php endif; ?>
</section>
