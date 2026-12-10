<?php

/**
 * Restore from an agent's repository: pick the agent and the VM, check the plan,
 * then restore into a NEW VM. Both buttons send a `restore` job; the result is
 * read back when results are collected, and the recent ones are listed below.
 *
 * @var array<int, array<string, mixed>> $agents
 * @var array<string, mixed>|null $agent
 * @var array<int, array<string, mixed>> $records
 * @var string $vm
 * @var array<int, array<string, mixed>> $recent
 * @var string|null $error
 * @var bool $canRestore
 * @var string $csrf
 */

use Vmbackup\Format;

$agentName = is_array($agent ?? null) ? Format::str($agent, 'name', '') : '';
// A plain KVM host (libvirt) puts disks in a storage pool and has no folders.
$isLibvirt = is_array($agent ?? null) && Format::hypervisorKind($agent['hypervisor'] ?? null) === 'libvirt';
$vmNames = [];
foreach ($records as $record) {
    $name = Format::str($record, 'name', '');
    if ($name !== '') {
        $vmNames[] = $name;
    }
}
$chosenVm = in_array($vm, $vmNames, true) ? $vm : ($vmNames[0] ?? '');
$route = url('restore.agent');

/** What a job asked for, from its stored payload. */
$asked = static function (array $row): array {
    $payload = json_decode((string) ($row['payload'] ?? ''), true);
    $params = is_array($payload) ? ($payload['job']['params'] ?? []) : [];

    return is_array($params) ? $params : [];
};
$badge = static function (string $state): array {
    switch ($state) {
        case 'success':
            return ['badge-success', 'success'];
        case 'failed':
            return ['badge-failed', 'failed'];
        case 'running':
        case 'claimed':
            return ['badge-running', $state];
        case 'accepted':
        case 'queued':
            return ['badge-queued', $state];
        default:
            return ['badge-unknown', $state === '' ? 'unknown' : $state];
    }
};
?>
<div class="pagehead">
  <h1>Restore</h1>
</div>

<p class="muted">
  An agent restores from its <strong>own</strong> repository, into a <strong>new</strong> VM:
  never over the original, under a name no VM has, on its scratch datastore in the
  <code>vmbackup-restore</code> folder unless you say otherwise, and with its network
  <strong>disconnected</strong> and powered off unless you ask. Check the plan first —
  it writes nothing.
</p>

<?php if (is_string($error ?? null) && $error !== ''): ?>
  <div class="banner banner-error">The agents could not be read.
    <div class="banner-detail"><?= e($error) ?></div></div>
<?php endif; ?>

<?php if ($agents === []): ?>
  <section class="card"><p>No agent accepts restore jobs yet. A KVM (libvirt) or Docker agent does once its
    tools are in place.</p></section>
<?php else: ?>

<section class="card">
  <h2>1. The agent and the VM</h2>
  <form method="get" action="<?= e($route) ?>" class="stack-form">
    <input type="hidden" name="r" value="restore.agent">
    <label class="field">
      <span class="field-label">Agent</span>
      <select name="agent" onchange="this.form.submit()">
        <?php foreach ($agents as $site): ?>
          <?php $siteName = Format::str($site, 'name', ''); ?>
          <option value="<?= e($siteName) ?>"<?= $siteName === $agentName ? ' selected' : '' ?>><?= e($siteName) ?></option>
        <?php endforeach; ?>
      </select>
    </label>
    <noscript><button class="btn" type="submit">Show its VMs</button></noscript>
  </form>

  <?php if ($records === []): ?>
    <p class="muted">This agent's report lists no backups.</p>
  <?php else: ?>
    <div class="table-wrap"><table class="grid">
      <thead><tr><th>VM</th><th>Runs</th><th>Newest backup</th><th>Boot check</th><th></th></tr></thead>
      <tbody>
      <?php foreach ($records as $record): ?>
        <?php $name = Format::str($record, 'name', ''); ?>
        <tr>
          <td><?= $name === $chosenVm ? '<strong>' . e($name) . '</strong>' : e($name) ?></td>
          <td><?= e((string) (Format::toInt($record, 'runs', 0) ?? 0)) ?></td>
          <td><?= e(Format::timestamp($record['newest_utc'] ?? null)) ?></td>
          <td><?= e(Format::str($record, 'boot_status', 'never')) ?></td>
          <td><a href="<?= e(url('restore.agent', ['agent' => $agentName, 'vm' => $name])) ?>">choose</a></td>
        </tr>
      <?php endforeach; ?>
      </tbody>
    </table></div>
  <?php endif; ?>
</section>

<?php if ($chosenVm !== ''): ?>
<section class="card">
  <h2>2. Restore <?= e($chosenVm) ?> into a new VM</h2>
  <?php
  // Erasure requests this restore could undo: erased after the oldest backup the
  // site still holds of the machine (vmbackup.erasures).
  $erasureWarnings = [];
  foreach ((is_array($erasures ?? null) ? $erasures : []) as $request) {
      foreach (Format::rows($request, 'machines') as $machine) {
          if (Format::str($machine, 'site', '') === $agentName && Format::str($machine, 'vm', '') === $chosenVm
              && !empty($machine['restore_warning'])) {
              $erasureWarnings[] = $request;
          }
      }
  }
  ?>
  <?php if ($erasureWarnings !== []): ?>
    <div class="banner banner-warning">
      <strong>Backups of <?= e($chosenVm) ?> taken before an erasure are still held.</strong>
      <div class="banner-detail">
        A restore from one of them brings the erased data back. Re-apply the erasure on the
        restored machine before it is used:
        <?php foreach ($erasureWarnings as $index => $request): ?>
          <?= $index > 0 ? '; ' : '' ?><?= e(Format::str($request, 'reference', '')) ?>
          (erased <?= e(Format::str($request, 'erased_utc', '')) ?>)
        <?php endforeach; ?>.
      </div>
    </div>
  <?php endif; ?>
  <?php if (empty($canRestore)): ?>
    <p class="muted">Your account may look but not restore.</p>
  <?php else: ?>
  <form method="post" action="<?= e($route) ?>" class="stack-form">
    <input type="hidden" name="_csrf" value="<?= e($csrf) ?>">
    <input type="hidden" name="agent" value="<?= e($agentName) ?>">
    <input type="hidden" name="vm" value="<?= e($chosenVm) ?>">

    <label class="field">
      <span class="field-label">Restore point</span>
      <input type="text" name="at" placeholder="newest — or a run name / UTC time, e.g. 20261005T061418Z">
    </label>
    <label class="field">
      <span class="field-label">New VM's name</span>
      <input type="text" name="new_vm" placeholder="<?= e($chosenVm) ?>-restored-&lt;time&gt; (default)">
    </label>
    <?php if ($isLibvirt): ?>
    <label class="field">
      <span class="field-label">Storage pool</span>
      <input type="text" name="datastore" placeholder="the site's restore pool (default)">
    </label>
    <?php else: ?>
    <label class="field">
      <span class="field-label">Datastore</span>
      <input type="text" name="datastore" placeholder="the agent's scratch datastore (default)">
    </label>
    <label class="field">
      <span class="field-label">VM folder</span>
      <input type="text" name="folder" placeholder="vmbackup-restore (default)">
    </label>
    <?php endif; ?>
    <?php if ($isLibvirt): ?>
    <label class="check"><input type="checkbox" name="instant" value="1">
      <span><strong>Start it from the backup</strong> (instant recovery): it runs within a minute or two,
        straight from the backup, and moves to the storage pool while it runs. Only a backup that
        passed its boot check is used.</span></label>
    <?php endif; ?>
    <label class="check"><input type="checkbox" name="power_on" value="1">
      <span>Power it on (its network stays disconnected)</span></label>
    <label class="check"><input type="checkbox" name="network" value="1">
      <span>Connect its network adapters — <strong>not</strong> together with power on: a twin of a
        production machine must not start on the network<?php if ($isLibvirt): ?>. With
        <em>Start it from the backup</em> it starts connected only if the agent finds that safe: the
        original is not running on the host and its networks are there; otherwise nothing starts and
        the result says why<?php endif; ?></span></label>

    <div><button class="btn" type="submit" name="mode" value="plan">Check plan</button>
      <span class="muted small">writes nothing</span></div>
    <div class="danger-box">
      <label class="field">
        <span class="field-label">To restore, type the VM's name: <code><?= e($chosenVm) ?></code></span>
        <input type="text" name="confirm" autocomplete="off">
      </label>
      <button class="btn btn-primary" type="submit" name="mode" value="restore">Restore into a new VM</button>
    </div>
  </form>
  <?php endif; ?>
</section>
<?php endif; ?>

<section class="card">
  <div class="card-head">
    <h2>Recent restores on <?= e($agentName) ?></h2>
    <?php if (!empty($canRestore)): ?>
      <form method="post" action="<?= e($route) ?>" class="inline-form">
        <input type="hidden" name="_csrf" value="<?= e($csrf) ?>">
        <input type="hidden" name="action" value="collect">
        <input type="hidden" name="agent" value="<?= e($agentName) ?>">
        <input type="hidden" name="vm" value="<?= e($chosenVm) ?>">
        <button class="btn btn-quiet" type="submit">Collect results</button>
      </form>
    <?php endif; ?>
  </div>
  <?php if ($recent === []): ?>
    <p class="muted">None yet.</p>
  <?php else: ?>
    <div class="table-wrap"><table class="grid">
      <thead><tr><th>Sent</th><th>VM</th><th>What</th><th>State</th><th>Result</th></tr></thead>
      <tbody>
      <?php foreach ($recent as $row): ?>
        <?php
          $params = $asked($row);
          [$class, $label] = $badge(Format::str($row, 'state', ''));
          $what = (!empty($params['instant']) ? 'start from backup' : 'restore')
              . (!empty($params['plan']) ? ', plan check' : '');
          if (!empty($params['power_on'])) {
              $what .= ', power on';
          }
          if (!empty($params['network'])) {
              $what .= ', network on';
          }
          $result = Format::str($row, 'evidence', '') ?: Format::str($row, 'detail', '') ?: Format::str($row, 'progress', '');
        ?>
        <tr>
          <td><?= e(Format::timestamp($row['created_utc'] ?? null)) ?></td>
          <td><?= e(Format::str($row, 'vm', '')) ?></td>
          <td><?= e($what) ?></td>
          <td><span class="badge <?= e($class) ?>"><?= e($label) ?></span></td>
          <td><?= e($result) ?></td>
        </tr>
      <?php endforeach; ?>
      </tbody>
    </table></div>
  <?php endif; ?>
</section>
<?php endif; ?>
