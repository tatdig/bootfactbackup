<?php

/**
 * Dashboard: GET /health, GET /sites, GET /dispatches (the agents' recent jobs), GET /protection.
 *
 * @var array<string, mixed>|null $health
 * @var string|null $healthError
 * @var string $healthStatus  ok | degraded | unknown
 * @var bool $configOk
 * @var array<int, array<string, mixed>> $sites       GET /sites: the remote agents
 * @var string|null $sitesError
 * @var array<string, string> $activeCaptures       "agent\0vm" => dispatch state
 * @var bool $canDispatch
 * @var array<int, array<string, mixed>> $recent  the newest GET /dispatches rows
 * @var array<string, mixed>|null $protection   GET /protection
 * @var string|null $protectionError
 */

$healthRow = is_array($health ?? null) ? $health : [];
$healthFailed = is_string($healthError ?? null) && $healthError !== '';
$degraded = $healthStatus === 'degraded';
?>
<div class="pagehead">
  <h1>Dashboard</h1>
  <a class="btn btn-quiet" href="<?= e(url('dashboard')) ?>">Refresh</a>
</div>

<?php if ($healthFailed): ?>
  <div class="banner banner-error banner-prominent">
    <strong>Backend unavailable.</strong>
    <?= e((string) $healthError) ?>
  </div>
<?php elseif (!$configOk): ?>
  <div class="banner banner-error banner-prominent">
    <strong>Backend configuration is invalid.</strong>
    The API reports <code>config_ok: false</code>. Backups cannot run until the backend
    configuration file is fixed on the server.
  </div>
<?php elseif ($degraded): ?>
  <div class="banner banner-error banner-prominent">
    <strong>Backend reports a degraded state.</strong>
    <code>GET /health</code> returned <code>status: degraded</code>. Check the backend log before starting a backup.
  </div>
<?php else: ?>
  <div class="banner banner-success">
    <strong>Backend healthy.</strong>
    <span class="dot dot-ok"></span>
  </div>
<?php endif; ?>

<?php include __DIR__ . '/_protection_card.php'; ?>

<section class="card">
  <h2>Service status</h2>
  <?php if ($healthFailed): ?>
    <p class="muted">No health information is available because the backend could not be reached.</p>
  <?php else: ?>
    <dl class="kv">
      <dt>Status</dt>
      <dd><span class="<?= e(\Vmbackup\Format::healthClass($healthStatus)) ?>"><?= e($healthStatus) ?></span></dd>
      <dt>Config valid</dt>
      <dd><?= $configOk ? 'Yes' : 'No' ?></dd>
      <dt>Version</dt>
      <dd><?= e(\Vmbackup\Format::str($healthRow, 'version')) ?></dd>
      <?php if (($healthRow['vsphere_configured'] ?? null) !== false): ?>
      <dt>vCenter (snapshot check)</dt>
      <dd>
        <?php
          // endpoint_type is what the server reported once we connected;
          // endpoint_kind is what the operator configured. Falling back to the
          // configured value keeps the row useful before the first connection.
          $endpointType = \Vmbackup\Format::str($healthRow, 'endpoint_type', '');
          if ($endpointType === '' || $endpointType === \Vmbackup\Format::DASH) {
              $endpointType = \Vmbackup\Format::str($healthRow, 'endpoint_kind', 'unknown');
          }
        ?>
        <?= e(\Vmbackup\Format::str($healthRow, 'endpoint_host')) ?>
        <span class="badge badge-<?= e(strtolower($endpointType)) ?>"><?= e($endpointType) ?></span>
      </dd>
      <?php endif; ?>
    </dl>
  <?php endif; ?>
</section>

<section class="card">
  <div class="card-head">
    <h2>Virtual machines</h2>
    <?php
    $agentCount = count(array_filter(
        is_array($sites ?? null) ? $sites : [],
        static fn ($site): bool => is_array($site) && !empty($site['admitted'])
    ));
    ?>
    <span class="muted">by agent &mdash; <?= e((string) $agentCount) ?> agent<?= $agentCount === 1 ? '' : 's' ?></span>
  </div>

  <?php if (($sitesError ?? null) !== null): ?>
    <div class="banner banner-error">
      <strong>Could not read the agents.</strong>
      No virtual machines can be listed until their reports can be read.
      <div class="banner-detail"><?= e((string) $sitesError) ?></div>
    </div>
  <?php endif; ?>

  <?php // One group per agent; the manager is not one: see _vm_table.php. ?>
  <?php include __DIR__ . '/_vm_table.php'; ?>
  <p class="muted small">
    Back up starts a backup now; follow it on <a href="<?= e(url('dispatches')) ?>">Jobs</a>.
    A VM shows here once it has a schedule or a backup.
  </p>
</section>

<section class="card">
  <div class="card-head">
    <h2>Recent jobs</h2>
    <a class="btn btn-quiet btn-small" href="<?= e(url('dispatches')) ?>">All jobs</a>
  </div>
  <?php $recentRows = is_array($recent ?? null) ? $recent : []; ?>
  <?php if ($recentRows === []): ?>
    <p class="muted">No jobs sent to the agents yet.</p>
  <?php else: ?>
    <div class="table-wrap">
      <table class="grid">
        <thead>
          <tr><th>Agent</th><th>Kind</th><th>VM</th><th>State</th><th>Sent</th><th>Result</th></tr>
        </thead>
        <tbody>
          <?php foreach ($recentRows as $row): ?>
            <?php $state = \Vmbackup\Format::str($row, 'state', ''); ?>
            <tr>
              <td><a href="<?= e(url('dispatches', ['agent' => \Vmbackup\Format::str($row, 'agent', '')])) ?>"><?= e(\Vmbackup\Format::str($row, 'agent', '')) ?></a></td>
              <td><?= e(\Vmbackup\Format::str($row, 'kind', '')) ?></td>
              <td><?= e(\Vmbackup\Format::str($row, 'vm', '')) ?></td>
              <td><span class="badge badge-<?= e($state === 'success' ? 'success' : ($state === 'failed' ? 'failed' : ($state === 'expired' || $state === 'cancelled' ? 'cancelled' : 'running'))) ?>"><?= e($state) ?></span></td>
              <td><?= e(\Vmbackup\Format::relative(\Vmbackup\Format::str($row, 'created_utc', ''))) ?></td>
              <td class="small"><?= e(\Vmbackup\Format::str($row, 'evidence', '') !== '' && \Vmbackup\Format::str($row, 'evidence', '') !== \Vmbackup\Format::DASH ? \Vmbackup\Format::str($row, 'evidence', '') : \Vmbackup\Format::str($row, 'detail', '')) ?></td>
            </tr>
          <?php endforeach; ?>
        </tbody>
      </table>
    </div>
  <?php endif; ?>
</section>
