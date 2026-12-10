<?php

/**
 * Partial: every VM under this manager's control, grouped by the agent that
 * backs it up.
 *
 * The manager is not an agent: it lists no VMs of its own here, and it backs
 * nothing up itself. Every agent gets the same group header, columns and
 * actions. Its VMs are the ones its report says it holds or schedules
 * (GET /sites), and Back up dispatches a `capture` job to it. A report carries
 * no hypervisor inventory, so a VM the agent has neither captured nor
 * scheduled is not known here. An agent that does not declare `capture` (an
 * ESXi agent has no capture path) gets its rows without the button, and the
 * header says why.
 *
 * One <tbody> per agent; the header row reuses the `group-dc` class so the
 * collapse script in _vm_grouping.php drives it unchanged.
 *
 * @var array<int, array<string, mixed>> $sites GET /sites rows
 * @var array<string, string> $activeCaptures   "agent\0vm" => dispatch state
 * @var array<string, mixed>|null $protection    GET /protection; null when it could not be read
 * @var bool $canDispatch                       may send jobs to agents
 * @var string $csrf                            current CSRF token
 */

use Vmbackup\Format;

$vmCsrf = isset($csrf) && is_string($csrf) ? $csrf : '';
$vmColumns = 4;
$captureStates = is_array($activeCaptures ?? null) ? $activeCaptures : [];

// "On time" is a claim about a schedule, so it is the manager's verdict, the one
// its overdue alarm reads (GET /protection), not one judged again here. The
// manager keys schedules by VM name, and so does this. Without the verdicts
// nothing is called on time; a VM with no schedule is said to have none
// (review 2026-11-09: month-old backups of unscheduled VMs showed "on time").
$verdicts = null;
if (isset($protection) && is_array($protection) && is_array($protection['vms'] ?? null)) {
    $verdicts = [];
    foreach (Format::rows($protection, 'vms') as $verdict) {
        $verdicts[Format::str($verdict, 'name', '')] = $verdict;
    }
}

$byName = static function (array $left, array $right): int {
    return strcasecmp((string) $left['name'], (string) $right['name']);
};

$agentGroups = [];

// --- agents ----------------------------------------------------------------
$siteRows = isset($sites) && is_array($sites) ? $sites : [];
usort($siteRows, static fn (array $l, array $r): int
    => strcasecmp(Format::str($l, 'name', ''), Format::str($r, 'name', '')));
foreach ($siteRows as $site) {
    $agent = Format::str($site, 'name', '');
    if ($agent === '' || empty($site['admitted'])) {
        continue;
    }
    $hypervisor = strtolower(Format::str($site, 'hypervisor', ''));
    $canCapture = in_array('capture', Format::strings($site, 'job_kinds'), true);
    $frozen = Format::str($site, 'state', '') === 'frozen';

    // The VMs it holds images for, then any it schedules but never captured.
    $entries = [];
    foreach (Format::rows($site, 'vm_records') as $record) {
        $entries[Format::str($record, 'name', '')] ??= $record;
    }
    $schedules = is_array($site['schedules'] ?? null) ? $site['schedules'] : [];
    foreach (Format::rows($schedules, 'vms') as $late) {
        $entries[Format::str($late, 'name', '')] ??= [
            'never_captured' => !empty($late['never']),
            'overdue' => !empty($late['overdue']),
        ];
    }
    // Then those this manager schedules on it that its report does not name yet:
    // a report lists what the agent's repository holds, so a new schedule's VM had
    // no row, and no Back up for its first backup (install recording, 2026-11-10).
    foreach ($verdicts ?? [] as $name => $verdict) {
        if (Format::str($verdict, 'agent', '') === $agent && !empty($verdict['scheduled'])) {
            $entries[(string) $name] ??= ['first_pending' => true];
        }
    }
    unset($entries['']);
    // What the newest successful capture skipped, and what it only noted.
    $outcomes = is_array($site['capture_outcomes'] ?? null) ? $site['capture_outcomes'] : [];

    $agentVms = [];
    foreach ($entries as $name => $record) {
        $name = (string) $name;
        $newest = Format::str($record, 'newest_utc', '');
        $status = null;
        if (!empty($record['first_pending'])) {
            $status = !empty($verdicts[$name]['overdue'])
                ? ['badge badge-failed', 'never captured'] : ['badge badge-unknown', 'no backup yet'];
        } elseif (!empty($record['never_captured'])) {
            $status = ['badge badge-failed', 'never captured'];
        } elseif (!empty($record['overdue'])) {
            $status = ['badge badge-warning', 'overdue'];
        } elseif ($frozen) {
            // A frozen site is sent no work, whatever its schedules say.
            $status = ['badge badge-unknown', 'site frozen'];
        } elseif ($newest !== '' && $verdicts !== null) {
            $verdict = $verdicts[$name] ?? [];
            if (empty($verdict['scheduled'])) {
                $status = ['badge badge-unknown', 'no schedule'];
            } elseif (!empty($verdict['overdue'])) {
                $status = ['badge badge-warning', 'overdue'];
            } else {
                $status = ['badge badge-success', 'on time'];
            }
        }
        $outcome = is_array($outcomes[$name] ?? null) ? $outcomes[$name] : [];
        $skipped = Format::strings($outcome, 'skipped');
        $notes = Format::strings($outcome, 'notes');
        // Evidence from the newest backup that the VM's change tracking is broken
        // (vSphere): the only case Reset change tracking is offered (2026-10-22).
        $cbtEvidence = Format::strings($outcome, 'cbt_evidence');
        // A success that left part of the machine out is never shown as plain
        // success; overdue and never-captured still come first.
        if ($skipped !== [] && ($status === null || $status[1] === 'on time')) {
            $status = ['badge badge-warning', 'skipped something'];
        }
        $active = $captureStates[$agent . "\0" . $name] ?? null;
        $agentVms[] = [
            'name' => $name,
            // This appliance holds no runs for an agent; the repository page
            // shows what the agent reports, under the agent's own name.
            'link' => url('repository'),
            'last_backup_utc' => $newest !== '' ? $newest : null,
            'status' => $status,
            'skipped' => $skipped,
            'notes' => $notes,
            'cbt_evidence' => $cbtEvidence,
            'active' => $active !== null
                ? [url('dispatches'), 'capture ' . ($active === 'offered' ? 'accepted' : $active)]
                : null,
            'backup' => $canCapture && !empty($canDispatch)
                ? ['action' => url('dispatches'),
                   'fields' => ['action' => 'send', 'agent' => $agent, 'kind' => 'capture', 'vm' => $name],
                   // vSphere only: a full that first resets the VM's changed-block
                   // tracking, without a power cycle (cbt_reset, proved 2026-10-22).
                   'reset' => $hypervisor === 'vmware' && $cbtEvidence !== []
                       ? 'cbt-reset-' . substr(sha1($agent . "\0" . $name), 0, 12) : null]
                : null,
        ];
    }
    usort($agentVms, $byName);

    $note = [];
    if (!empty($site['stale'])) {
        $note[] = 'its last report is stale';
    }
    if (!$canCapture) {
        $note[] = $hypervisor === 'vmware'
            ? 'it cannot take a backup on request (an ESXi agent has no capture path)'
            : ($hypervisor === 'docker'
                ? 'it does not accept a backup job yet (install-agent.sh puts in the job channel, zstd and the share)'
                : ($hypervisor === 'windows'
                    ? 'it lists its computers but cannot take an image yet (vmbackup-windows-setup-capture sets up its iSCSI target)'
                    : 'it does not accept a backup job'));
    }

    $agentGroups[] = [
        'name' => $agent,
        'hypervisor' => $hypervisor,
        'note' => $note === [] ? null : ucfirst(implode('; ', $note)) . '.',
        'vms' => $agentVms,
    ];
}
?>
<div class="table-wrap">
  <table class="grid" data-grouping="agent">
    <thead>
      <tr>
        <th>Name</th>
        <th>Last backup</th>
        <th>Last status</th>
        <th class="actions-col">Action</th>
      </tr>
    </thead>
    <?php foreach ($agentGroups as $group): ?>
      <?php
      $groupCount = count($group['vms']);
      $groupHv = (string) $group['hypervisor'];
      ?>
      <tbody>
        <tr class="group-dc">
          <th colspan="<?= e((string) $vmColumns) ?>" class="sub">
            <?php // A button, not a click handler on the row: it is focusable, it
                  // answers Enter and Space for free, and aria-expanded tells a
                  // screen reader what state the group is in. ?>
            <button type="button" class="group-toggle"
                    aria-expanded="true"
                    data-group-key="agent|<?= e($group['name']) ?>">
              <span class="group-caret" aria-hidden="true"></span>
              <?php // The same icon as the Agents page, named on hover and for screen readers. ?>
              <?php $hypervisor = $groupHv; include __DIR__ . '/_hypervisor_icon.php'; ?>
              <span><?= e($group['name']) ?>
              &mdash; <?= e((string) $groupCount) ?> VM<?= $groupCount === 1 ? '' : 's' ?></span>
            </button>
          </th>
        </tr>
        <?php if ($group['note'] !== null): ?>
          <tr><td colspan="<?= e((string) $vmColumns) ?>" class="muted small"><?= e($group['note']) ?></td></tr>
        <?php endif; ?>
        <?php if ($groupCount === 0): ?>
          <tr><td colspan="<?= e((string) $vmColumns) ?>" class="muted">No virtual machines reported.</td></tr>
        <?php endif; ?>
        <?php foreach ($group['vms'] as $vm): ?>
          <tr>
            <td>
              <a href="<?= e($vm['link']) ?>"><?= e($vm['name']) ?></a>
            </td>
            <td>
              <?php if ($vm['last_backup_utc']): ?>
                <?= e(Format::timestamp($vm['last_backup_utc'])) ?>
                <div class="sub muted"><?= e(Format::relative($vm['last_backup_utc'])) ?></div>
              <?php else: ?>
                <span class="muted">never</span>
              <?php endif; ?>
            </td>
            <td>
              <?php if ($vm['status'] === null): ?>
                <span class="muted"><?= e(Format::DASH) ?></span>
              <?php else: ?>
                <span class="<?= e($vm['status'][0]) ?>"><?= e($vm['status'][1]) ?></span>
              <?php endif; ?>
              <?php if ($vm['skipped'] !== []): ?>
                <div class="sub small">Not in the backup: <?= e(implode('; ', $vm['skipped'])) ?></div>
              <?php endif; ?>
              <?php if (($vm['cbt_evidence'] ?? []) !== []): ?>
                <div class="sub small" title="<?= e(implode("\n", $vm['cbt_evidence'])) ?>">Change tracking looks broken: <?= e($vm['cbt_evidence'][0]) ?><?= count($vm['cbt_evidence']) > 1 ? e(' (+' . (count($vm['cbt_evidence']) - 1) . ' more)') : '' ?></div>
              <?php endif; ?>
              <?php if ($vm['notes'] !== []): ?>
                <div class="sub muted small" title="<?= e(implode("\n", $vm['notes'])) ?>"><?= e((string) count($vm['notes'])) ?> note<?= count($vm['notes']) === 1 ? '' : 's' ?> from the last backup</div>
              <?php endif; ?>
            </td>
            <td class="actions-col">
              <?php if ($vm['active'] !== null): ?>
                <?php // Already queued or running: link to it rather than offer a second. ?>
                <a class="btn btn-quiet btn-small" href="<?= e($vm['active'][0]) ?>"><?= e($vm['active'][1]) ?> &mdash; view job</a>
              <?php elseif ($vm['backup'] !== null): ?>
                <form method="post" action="<?= e($vm['backup']['action']) ?>" class="inline-form">
                  <input type="hidden" name="_csrf" value="<?= e($vmCsrf) ?>">
                  <?php foreach ($vm['backup']['fields'] as $field => $value): ?>
                    <input type="hidden" name="<?= e($field) ?>" value="<?= e($value) ?>">
                  <?php endforeach; ?>
                  <button type="submit" class="btn btn-primary btn-small">Back up</button>
                  <?php if (($vm['backup']['reset'] ?? null) !== null): ?>
                    <label class="checkbox small" for="<?= e($vm['backup']['reset']) ?>"
                           title="Takes a full backup, and first resets this VM's changed-block tracking while it keeps running. Offered because the newest backup showed the tracking is broken. Refused while the VM has snapshots.">
                      <input type="checkbox" name="cbt_reset" value="1" id="<?= e($vm['backup']['reset']) ?>">
                      <span>Reset change tracking</span>
                    </label>
                  <?php endif; ?>
                </form>
              <?php endif; ?>
              <a class="btn btn-quiet btn-small" href="<?= e($vm['link']) ?>">Details</a>
            </td>
          </tr>
        <?php endforeach; ?>
      </tbody>
    <?php endforeach; ?>
  </table>
</div>

<?php // Collapse state is applied before the first paint; see the partial.
?>
<?php include __DIR__ . '/_vm_grouping.php'; ?>
