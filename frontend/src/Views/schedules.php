<?php

/**
 * Schedules: GET/POST index.php?r=schedules.
 *
 * Lists the one-per-VM backup schedules and offers a single add/edit form.
 * Weekdays travel as the mon..sun tokens defined in the project's design notes and
 * next_run_utc is rendered as the backend computed it: the due rules are never
 * reimplemented in the browser.
 *
 * @var array<int, array<string, mixed>> $schedules
 * @var string|null $error
 * @var array<int, array<string, mixed>> $vms
 * @var string|null $vmsError
 * @var array<int, string> $weekdays
 * @var string $editVm
 * @var array<string, mixed>|null $editing
 * @var array<int, array<string, mixed>> $disks
 * @var array<int, array<string, mixed>> $agents  GET /sites rows that accept a capture
 * @var array<int, array<string, mixed>> $agentSchedules  schedules agents keep themselves (GET /sites vm_schedules)
 */

$scheduleList = isset($schedules) && is_array($schedules) ? $schedules : [];
$scheduleError = isset($error) && is_string($error) && $error !== '' ? $error : null;
$vmList = isset($vms) && is_array($vms) ? $vms : [];
$vmListError = isset($vmsError) && is_string($vmsError) && $vmsError !== '' ? $vmsError : null;
$weekdayList = (isset($weekdays) && is_array($weekdays) && $weekdays !== [])
    ? array_values($weekdays)
    : ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'];
$editName = isset($editVm) && is_string($editVm) ? $editVm : '';
$editingRow = is_array($editing ?? null) ? $editing : null;
$diskList = isset($disks) && is_array($disks) ? $disks : [];
$standaloneLabel = 'No cluster (standalone hosts)';

$weekdayNames = [
    'mon' => 'Monday',
    'tue' => 'Tuesday',
    'wed' => 'Wednesday',
    'thu' => 'Thursday',
    'fri' => 'Friday',
    'sat' => 'Saturday',
    'sun' => 'Sunday',
];

$weekdayShort = static function (string $token) use ($weekdayNames): string {
    $name = $weekdayNames[$token] ?? $token;
    return substr($name, 0, 3);
};

/**
 * The weekday tokens present in a stored JSON list, in canonical order.
 *
 * @return array<int, string>
 */
$weekdayTokens = static function (mixed $value) use ($weekdayList): array {
    if (!is_array($value)) {
        return [];
    }
    $found = [];
    foreach ($value as $item) {
        if (is_string($item)) {
            $token = strtolower(trim($item));
            if (in_array($token, $weekdayList, true)) {
                $found[$token] = true;
            }
        }
    }
    $tokens = [];
    foreach ($weekdayList as $token) {
        if (isset($found[$token])) {
            $tokens[] = $token;
        }
    }
    return $tokens;
};

/**
 * @param array<int, string> $tokens
 */
$weekdayText = static function (array $tokens) use ($weekdayShort, $weekdayList): string {
    // Said the short way where there is one: a row of seven names made every
    // schedule seven lines tall (the printed page, 2026-10-14).
    if (count($tokens) === 7) {
        return 'Every day';
    }
    if ($tokens === ['mon', 'tue', 'wed', 'thu', 'fri']) {
        return 'Mon–Fri';
    }
    if ($tokens === ['sat', 'sun']) {
        return 'Sat–Sun';
    }
    $labels = [];
    foreach ($tokens as $token) {
        $labels[] = $weekdayShort($token);
    }
    return implode(', ', $labels);
};

// ---------------------------------------------------------------- prefill

$formEnabled = $editingRow === null ? true : \Vmbackup\Format::toBool($editingRow, 'enabled', true);
$formTime = $editingRow === null ? '02:00' : \Vmbackup\Format::str($editingRow, 'time_of_day', '02:00');
$formDays = $editingRow === null ? $weekdayList : $weekdayTokens($editingRow['days'] ?? null);
// A new schedule: every day, a full on Sunday and incrementals between.
$formFullOn = $editingRow === null ? ['sun'] : $weekdayTokens($editingRow['full_on'] ?? null);
$formFullEvery = $editingRow === null ? 0 : (\Vmbackup\Format::toInt($editingRow, 'full_every_days', 0) ?? 0);
if ($formFullEvery < 0) {
    $formFullEvery = 0;
}
$formTimezone = $editingRow === null ? '' : \Vmbackup\Format::str($editingRow, 'timezone', '');
$formVerify = $editingRow === null ? true : \Vmbackup\Format::toBool($editingRow, 'verify', true);
$formOffsite = $editingRow === null ? true : \Vmbackup\Format::toBool($editingRow, 'offsite', true);
// One VM's offsite copy, as the API reports it (state, run, copied_utc,
// alarm_hours). Rendered in both tables, so kept in one place.
$offsiteCell = static function (?array $status): string {
    $state = is_array($status) ? (string) ($status['state'] ?? 'off') : 'off';
    if ($state === 'off') {
        return '<span class="muted">' . e(\Vmbackup\Format::DASH) . '</span>'
            . '<div class="sub muted">site not copied offsite</div>';
    }
    if ($state === 'unticked' || $state === 'config') {
        return '<span class="badge badge-unknown">not copied</span>'
            . '<div class="sub muted">' . ($state === 'unticked' ? 'unticked on this page' : 'left out in the config') . '</div>';
    }
    $copied = (string) ($status['copied_utc'] ?? '');
    if ($state !== 'copied' || $copied === '') {
        return '<span class="badge badge-warning">not copied yet</span>';
    }
    $hours = (int) ($status['alarm_hours'] ?? 36);
    $age = time() - (int) strtotime($copied);
    $late = $hours > 0 && $age > $hours * 3600;
    return '<span class="badge ' . ($late ? 'badge-failed">late' : 'badge-success">copied') . '</span>'
        . '<div class="sub muted">' . e(\Vmbackup\Format::relative($copied)) . '</div>';
};
$agentRows = isset($agents) && is_array($agents) ? $agents : [];
$agentScheduleList = isset($agentSchedules) && is_array($agentSchedules) ? $agentSchedules : [];
$formAgent = $editingRow === null ? '' : \Vmbackup\Format::str($editingRow, 'agent', '');

$formDisks = [];
if ($editingRow !== null) {
    $storedDisks = $editingRow['disks'] ?? null;
    if (is_array($storedDisks)) {
        foreach ($storedDisks as $storedDisk) {
            if (is_string($storedDisk) && trim($storedDisk) !== '') {
                $formDisks[] = trim($storedDisk);
            }
        }
    }
}

$formTitle = 'Add a schedule';
if ($editName !== '') {
    $formTitle = $editingRow !== null ? 'Edit the schedule for ' . $editName : 'Add a schedule for ' . $editName;
}

// ------------------------------------ VM choices grouped by datacenter/cluster

$vmChoices = [];
foreach ($vmList as $vmRow) {
    if (!is_array($vmRow)) {
        continue;
    }
    $name = \Vmbackup\Format::str($vmRow, 'name', '');
    if ($name === '') {
        continue;
    }
    $datacenterValue = $vmRow['datacenter'] ?? null;
    $datacenter = is_string($datacenterValue) ? trim($datacenterValue) : '';
    $clusterValue = $vmRow['cluster'] ?? null;
    $cluster = is_string($clusterValue) ? trim($clusterValue) : '';
    $moid = \Vmbackup\Format::str($vmRow, 'moid', '');
    $vmChoices[$name] = [
        'name' => $name,
        'datacenter' => $datacenter,
        'cluster' => $cluster,
        'moid' => $moid === \Vmbackup\Format::DASH ? '' : $moid,
        'missing' => false,
    ];
}

// A schedule can outlive the VM's presence in the live inventory; keep such a
// VM selectable so the operator can still disable or delete its schedule.
if ($editName !== '' && !isset($vmChoices[$editName])) {
    $vmChoices[$editName] = [
        'name' => $editName,
        'datacenter' => '',
        'cluster' => '',
        'moid' => '',
        'missing' => true,
    ];
}

// A <select> supports only one level of <optgroup>, so the two levels are
// combined into a single label ("datacenter — cluster") rather than nested.
$groupLabel = static function (string $datacenter, string $cluster) use ($standaloneLabel): string {
    $datacenterLabel = $datacenter === '' ? 'Unknown datacenter' : $datacenter;
    $clusterLabel = $cluster === '' ? $standaloneLabel : $cluster;
    return $datacenterLabel . ' — ' . $clusterLabel;
};

$choiceGroups = [];
$groupIndex = [];
foreach (array_values($vmChoices) as $choice) {
    $datacenter = (string) $choice['datacenter'];
    $cluster = (string) $choice['cluster'];

    if ($choice['missing']) {
        $key = "\0missing";
        $label = 'Not in the current VM list';
    } else {
        $key = $datacenter . "\0" . $cluster;
        $label = $groupLabel($datacenter, $cluster);
    }

    if (!isset($groupIndex[$key])) {
        $groupIndex[$key] = count($choiceGroups);
        // Unknown datacenters and clusters sort to the end of their level.
        $choiceGroups[] = [
            'label' => $label,
            'choices' => [],
            'missing' => (bool) $choice['missing'],
            'datacenter' => $datacenter === '' ? "\xff" : $datacenter,
            'cluster' => $cluster === '' ? "\xff" : $cluster,
        ];
    }

    $choiceGroups[$groupIndex[$key]]['choices'][] = $choice;
}

$byName = static function (array $left, array $right): int {
    return strcasecmp((string) $left['name'], (string) $right['name']);
};

usort($choiceGroups, static function (array $left, array $right): int {
    // VMs that are no longer in the inventory come last, together.
    if ($left['missing'] !== $right['missing']) {
        return $left['missing'] ? 1 : -1;
    }
    $byDatacenter = strcasecmp((string) $left['datacenter'], (string) $right['datacenter']);
    if ($byDatacenter !== 0) {
        return $byDatacenter;
    }
    return strcasecmp((string) $left['cluster'], (string) $right['cluster']);
});

foreach ($choiceGroups as $index => $choiceGroup) {
    $rows = $choiceGroup['choices'];
    usort($rows, $byName);
    $choiceGroups[$index]['choices'] = $rows;
}
?>
<div class="pagehead">
  <h1>Schedules</h1>
  <a class="btn btn-quiet" href="<?= e(url('schedules')) ?>">Reload</a>
</div>

<div class="banner banner-info">
  <strong>Full and incremental backups.</strong>
  <em>Days to run</em> chooses the days a VM is backed up; <em>Full backups on</em> chooses
  which of them read the whole disk. The others are <strong>incremental</strong>: they read
  only what changed. Every day with a full on Sunday is a good start.
</div>

<section class="card">
  <h2><?= e($formTitle) ?></h2>

  <form method="post" action="<?= e(url('schedules')) ?>" class="filter-form">
    <input type="hidden" name="_csrf" value="<?= e($csrf ?? '') ?>">
    <input type="hidden" name="action" value="save">

    <?php
    // One suggestion list per choice of "Captured by": this appliance's own
    // inventory for a local schedule, and for an agent what *that agent* says
    // its hypervisor holds (its report's inventory), plus anything it already
    // holds or schedules. Choosing the agent swaps the list, so the field only
    // offers VMs in that agent's scope.
    $agentLists = [];
    foreach ($agentRows as $index => $agentRow) {
        $agentName = \Vmbackup\Format::str($agentRow, 'name', '');
        $hypervisor = strtolower(\Vmbackup\Format::str($agentRow, 'hypervisor', ''));
        $inventory = is_array($agentRow['inventory'] ?? null) ? $agentRow['inventory'] : null;
        $options = [];
        foreach (\Vmbackup\Format::rows($inventory ?? [], 'vms') as $vm) {
            $name = \Vmbackup\Format::str($vm, 'name', '');
            $id = \Vmbackup\Format::str($vm, 'id', '');
            // A Proxmox guest is captured by its VMID; elsewhere by its name.
            $value = $hypervisor === 'kvm' && $id !== '' ? $id : $name;
            $label = $hypervisor === 'kvm' && $id !== '' ? $name . ' (VMID ' . $id . ')' : $name;
            $power = \Vmbackup\Format::str($vm, 'power_state', '');
            $options[$value] = $label . ($power !== '' ? ' · ' . $power : '');
        }
        foreach (array_merge(\Vmbackup\Format::rows($agentRow, 'vm_records'),
                             \Vmbackup\Format::rows($agentRow, 'vm_schedules')) as $held) {
            $value = \Vmbackup\Format::str($held, 'name', '') ?: \Vmbackup\Format::str($held, 'vm', '');
            if ($value !== '' && !isset($options[$value])) {
                $options[$value] = $value . ' · held by ' . $agentName;
            }
        }
        if ($inventory === null) {
            $hint = $agentName . ' does not report its hypervisor\'s VMs yet; only VMs it already holds are suggested.';
        } elseif (\Vmbackup\Format::str($inventory, 'error', '') !== '') {
            $hint = $agentName . ' could not list its hypervisor: ' . \Vmbackup\Format::str($inventory, 'error', '');
        } else {
            $hint = count($options) . ' VM(s) in ' . $agentName . '\'s scope, as it listed them at '
                . \Vmbackup\Format::timestamp(\Vmbackup\Format::str($inventory, 'listed_utc', '') ?: null) . '.';
        }
        $agentLists[$agentName] = ['id' => 'schedule-vms-' . $index, 'options' => $options,
                                   'hint' => $hint, 'hypervisor' => $hypervisor,
                                   'offsite' => \Vmbackup\Format::toBool($agentRow, 'copies_offsite', false)];
    }
    $currentList = $agentLists[$formAgent]['id'] ?? 'schedule-vms-local';
    // Sites whose captures pick full or incremental themselves (the API's
    // schedulemath.AGENT_CHOOSES_FULL): no full days are offered for them.
    $ownFullKinds = ['windows'];
    $formOwnFulls = in_array($agentLists[$formAgent]['hypervisor'] ?? '', $ownFullKinds, true);
    // Copy offsite only at a site that copies offsite, and Verify only for a VMware
    // agent (it checks the conversion of VMware's disks; nothing else converts).
    // Hidden, each keeps its stored value, so it applies if the site starts copying.
    // A new schedule opens on the first agent listed, as the browser selects it.
    $shownAgent = $formAgent !== '' ? $formAgent : (string) (array_key_first($agentLists) ?? '');
    $formShowOffsite = (bool) ($agentLists[$shownAgent]['offsite'] ?? false);
    $formShowVerify = ($agentLists[$shownAgent]['hypervisor'] ?? '') === 'vmware';
    // A Proxmox agent's VMs are named by their VMID: said only when one is listed.
    $anyProxmox = in_array('kvm', array_column($agentLists, 'hypervisor'), true);
    ?>
    <label class="field">
      <span class="field-label">Captured by</span>
      <select name="agent" id="schedule-agent"
              onchange="var o = this.options[this.selectedIndex];
                        document.getElementById('schedule-vm').setAttribute('list', o.getAttribute('data-list'));
                        document.querySelectorAll('[data-vm-hint]').forEach(function (h) { h.hidden = h.getAttribute('data-vm-hint') !== o.getAttribute('data-list'); });
                        var own = o.getAttribute('data-own-fulls') === '1';
                        document.querySelectorAll('[data-full-fields]').forEach(function (f) { f.hidden = own; });
                        document.querySelectorAll('[data-own-fulls-note]').forEach(function (n) { n.hidden = !own; });
                        document.querySelectorAll('[data-offsite-field]').forEach(function (f) { f.hidden = o.getAttribute('data-offsite') !== '1'; });
                        document.querySelectorAll('[data-verify-field]').forEach(function (f) { f.hidden = o.getAttribute('data-verify') !== '1'; });">
        <?php if ($editingRow !== null && $formAgent === ''): ?>
          <option value="" data-list="schedule-vms-local" selected>None (the manager backs up nothing itself: choose its agent)</option>
        <?php endif; ?>
        <?php foreach ($agentLists as $agentName => $list): ?>
          <option value="<?= e($agentName) ?>" data-list="<?= e($list['id']) ?>" data-own-fulls="<?= in_array($list['hypervisor'], $ownFullKinds, true) ? '1' : '0' ?>" data-offsite="<?= $list['offsite'] ? '1' : '0' ?>" data-verify="<?= $list['hypervisor'] === 'vmware' ? '1' : '0' ?>"<?= $formAgent === $agentName ? ' selected' : '' ?>><?= e($agentName) ?> (<?= e($list['hypervisor']) ?> agent)</option>
        <?php endforeach; ?>
        <?php if ($formAgent !== '' && !isset($agentLists[$formAgent])): ?>
          <option value="<?= e($formAgent) ?>" data-list="schedule-vms-none" selected><?= e($formAgent) ?> (does not accept a capture now)</option>
        <?php endif; ?>
      </select>
      <span class="muted small">
        The agent that backs the VM up. The schedule is kept here, and the agent is told when it is due.
      </span>
    </label>

    <label class="field">
      <span class="field-label">Virtual machine</span>
      <?php // autocomplete off: otherwise the browser adds every VM name ever typed
            // into a field called "vm" ("Saved data"), whatever agent is chosen. ?>
      <input type="text" name="vm" id="schedule-vm" list="<?= e($currentList) ?>"
             value="<?= e($editName) ?>" placeholder="VM name" autocomplete="off" required>
      <datalist id="schedule-vms-local">
        <?php foreach ($choiceGroups as $choiceGroup): ?>
          <?php foreach ($choiceGroup['choices'] as $choice): ?>
            <option value="<?= e($choice['name']) ?>" label="<?= e($choiceGroup['label']) ?>"></option>
          <?php endforeach; ?>
        <?php endforeach; ?>
      </datalist>
      <?php foreach ($agentLists as $list): ?>
        <datalist id="<?= e($list['id']) ?>">
          <?php foreach ($list['options'] as $value => $label): ?>
            <option value="<?= e((string) $value) ?>" label="<?= e($label) ?>"></option>
          <?php endforeach; ?>
        </datalist>
      <?php endforeach; ?>
      <span class="muted small" data-vm-hint="schedule-vms-local"<?= $currentList !== 'schedule-vms-local' ? ' hidden' : '' ?>>
        Choose the agent first: the VMs it reports are suggested here.
      </span>
      <?php foreach ($agentLists as $list): ?>
        <span class="muted small" data-vm-hint="<?= e($list['id']) ?>"<?= $currentList !== $list['id'] ? ' hidden' : '' ?>><?= e($list['hint']) ?></span>
      <?php endforeach; ?>
      <span class="muted small">The VM's name exactly as its hypervisor reports it<?= $anyProxmox ? ' (a Proxmox guest: its VMID)' : '' ?>.</span>
    </label>

    <label class="checkbox">
      <input type="hidden" name="enabled" value="0">
      <input type="checkbox" name="enabled" value="1"<?= $formEnabled ? ' checked' : '' ?>>
      <span>Enabled &mdash; untick to keep the schedule without running it</span>
    </label>

    <?php // No time of day: the agent's site decides when (docs/BACKUP-WINDOWS.md). The
          // stored time is kept as it is - it is used only by a site without production hours. ?>
    <input type="hidden" name="time_of_day" value="<?= e($formTime) ?>">
    <p class="muted small">
      <strong>When it runs:</strong> once its agent's backup window opens &mdash; the first minute of the
      day outside the site's production hours, set on the <a href="<?= e(url('sites')) ?>">Agents</a> page.
      The agent runs the night's backups one at a time, smallest first, and does not start one after
      production begins (it is then marked <em>expired</em>, not failed). A site without production hours
      queues it at <?= e($formTime) ?> server time.
    </p>

    <fieldset class="fieldset">
      <legend>Days to run</legend>
      <ul class="checklist checklist-inline">
        <?php foreach ($weekdayList as $weekday): ?>
          <li>
            <label>
              <input type="checkbox" name="days[]" value="<?= e($weekday) ?>"<?= in_array($weekday, $formDays, true) ? ' checked' : '' ?>>
              <span><?= e($weekdayNames[$weekday] ?? $weekday) ?></span>
            </label>
          </li>
        <?php endforeach; ?>
      </ul>
    </fieldset>

    <p class="muted small" data-own-fulls-note<?= $formOwnFulls ? '' : ' hidden' ?>>
      <strong>Full or incremental:</strong> this agent decides (Windows Server Backup makes the first
      backup on its target a full and adds only what changed after that), so there are no full days to
      choose. Each run's own type is shown with the run.
    </p>

    <fieldset class="fieldset" data-full-fields<?= $formOwnFulls ? ' hidden' : '' ?>>
      <legend>Full backups on</legend>
      <p class="muted small">
        A ticked day takes a <strong>full</strong> backup; every other day selected above is an
        <strong>incremental</strong>.
      </p>
      <ul class="checklist checklist-inline">
        <?php foreach ($weekdayList as $weekday): ?>
          <li>
            <label>
              <input type="checkbox" name="full_on[]" value="<?= e($weekday) ?>"<?= in_array($weekday, $formFullOn, true) ? ' checked' : '' ?>>
              <span><?= e($weekdayNames[$weekday] ?? $weekday) ?></span>
            </label>
          </li>
        <?php endforeach; ?>
      </ul>
    </fieldset>

    <label class="field" data-full-fields<?= $formOwnFulls ? ' hidden' : '' ?>>
      <span class="field-label">Also take a full every N days</span>
      <input type="number" name="full_every_days" value="<?= e((string) $formFullEvery) ?>" min="0" step="1">
      <span class="muted small">
        A full is taken once the last one is at least this many days old. <strong>0 disables</strong>
        this cadence, and the <em>Full backups on</em> weekdays above take precedence whenever they
        are set.
      </span>
    </label>

    <?php // The site's time zone (Agents page) is the one that counts; kept for a site without hours. ?>
    <input type="hidden" name="timezone" value="<?= e($formTimezone) ?>">

    <?php if ($editName === ''): ?>
      <p class="muted small">
        Disks can be narrowed once the schedule exists: save it, then choose <em>Edit</em>.
        Leaving the disk set empty means <strong>every</strong> disk.
      </p>
    <?php elseif ($diskList === [] && $formDisks !== []): ?>
      <?php // Kept as they are: saving must never widen a schedule's disks. ?>
      <?php foreach ($formDisks as $keptDisk): ?>
        <input type="hidden" name="disks[]" value="<?= e($keptDisk) ?>">
      <?php endforeach; ?>
      <p class="muted small">This schedule covers disks <?= e(implode(', ', $formDisks)) ?>; saving keeps them.</p>
    <?php elseif ($diskList === []): ?>
      <p class="muted small">The schedule covers every disk.</p>
    <?php else: ?>
      <fieldset class="fieldset">
        <legend>Disks</legend>
        <p class="muted small">
          Leave every box unticked to include <strong>all</strong> disks. An
          <strong>incremental must use the same disk set as its base</strong>, so once disks are
          chosen every run of this schedule keeps that set.
        </p>
        <ul class="checklist">
          <?php foreach ($diskList as $disk): ?>
            <?php $diskKey = \Vmbackup\Format::str($disk, 'key', ''); ?>
            <?php if ($diskKey === '') {
                continue;
            } ?>
            <li>
              <label>
                <input type="checkbox" name="disks[]" value="<?= e($diskKey) ?>"<?= in_array($diskKey, $formDisks, true) ? ' checked' : '' ?>>
                <span class="disk-label"><?= e(\Vmbackup\Format::str($disk, 'label', 'Disk ' . $diskKey)) ?></span>
                <span class="muted">key <code><?= e($diskKey) ?></code>, <?= e(\Vmbackup\Format::bytes($disk['capacity_bytes'] ?? null)) ?></span>
              </label>
            </li>
          <?php endforeach; ?>
        </ul>
      </fieldset>
    <?php endif; ?>

    <label class="checkbox" data-verify-field<?= $formShowVerify ? '' : ' hidden' ?>>
      <input type="hidden" name="verify" value="0">
      <input type="checkbox" name="verify" value="1"<?= $formVerify ? ' checked' : '' ?>>
      <span>Verify each disk image with a checksum after converting it from VMware's format</span>
    </label>

    <label class="checkbox" data-offsite-field<?= $formShowOffsite ? '' : ' hidden' ?>>
      <input type="hidden" name="offsite" value="0">
      <input type="checkbox" name="offsite" value="1"<?= $formOffsite ? ' checked' : '' ?>>
      <span>Copy offsite: the site's nightly offsite copy includes this VM</span>
    </label>

    <p>
      <button type="submit" class="btn btn-primary"><?= $editingRow !== null ? 'Save schedule' : 'Add schedule' ?></button>
      <?php if ($editName !== ''): ?>
        <a class="btn btn-quiet" href="<?= e(url('schedules')) ?>">Cancel</a>
      <?php endif; ?>
    </p>
  </form>
</section>

<section class="card">
  <div class="card-head">
    <h2>Schedules</h2>
    <?php if ($scheduleError === null): ?>
      <span class="muted"><?= e((string) count($scheduleList)) ?> kept here<?php if ($agentScheduleList !== []): ?>, <?= e((string) count($agentScheduleList)) ?> kept by agents<?php endif; ?></span>
    <?php endif; ?>
  </div>

  <?php if ($scheduleError !== null): ?>
    <div class="banner banner-error banner-prominent">
      <strong>Could not load the schedules.</strong>
      <div class="banner-detail"><?= e($scheduleError) ?></div>
    </div>
  <?php elseif ($scheduleList === [] && $agentScheduleList === []): ?>
    <p class="muted">No schedules are configured yet. Use the form above to add the first one.</p>
  <?php else: ?>
    <div class="table-wrap">
      <table class="grid">
        <thead>
          <tr>
            <th>VM</th>
            <th>Captured by</th>
            <th>Enabled</th>
            <th>Days</th>
            <th>Full on</th>
            <th>Next run</th>
            <th>Last run</th>
            <th>Last status</th>
            <th>Offsite</th>
            <th class="actions-col">Actions</th>
          </tr>
        </thead>
        <tbody>
          <?php foreach ($scheduleList as $schedule): ?>
            <?php
            $scheduleVm = \Vmbackup\Format::str($schedule, 'vm', '');
            $scheduleEnabled = \Vmbackup\Format::toBool($schedule, 'enabled', false);
            $scheduleDays = $weekdayTokens($schedule['days'] ?? null);
            $scheduleFullOn = $weekdayTokens($schedule['full_on'] ?? null);
            $scheduleFullEvery = \Vmbackup\Format::toInt($schedule, 'full_every_days', 0) ?? 0;
            if ($scheduleFullEvery < 0) {
                $scheduleFullEvery = 0;
            }
            $scheduleTimezone = \Vmbackup\Format::str($schedule, 'timezone', '');
            $scheduleLastStatus = $schedule['last_status'] ?? null;
            $scheduleLastJob = \Vmbackup\Format::str($schedule, 'last_job_id', '');
            ?>
            <tr>
              <td>
                <?php $scheduleSite = \Vmbackup\Format::str($schedule, 'agent', ''); ?>
                <?php if ($scheduleVm === ''): ?>
                  <?= e(\Vmbackup\Format::DASH) ?>
                <?php elseif ($scheduleSite !== ''): ?>
                  <?php // An agent's VM is not in this appliance's vSphere: its site's record holds it. ?>
                  <a href="<?= e(url('repository') . '#site-' . rawurlencode($scheduleSite)) ?>"
                     title="Backups of <?= e($scheduleVm) ?> at <?= e($scheduleSite) ?>"><?= e($scheduleVm) ?></a>
                <?php else: ?>
                  <?= e($scheduleVm) ?>
                <?php endif; ?>
              </td>
              <td>
                <?php $scheduleAgent = \Vmbackup\Format::str($schedule, 'agent', ''); ?>
                <?php if ($scheduleAgent === ''): ?>
                  <span class="muted">this appliance</span>
                <?php else: ?>
                  <?= e($scheduleAgent) ?>
                <?php endif; ?>
              </td>
              <td>
                <?php if ($scheduleEnabled): ?>
                  <span class="badge badge-success">enabled</span>
                <?php else: ?>
                  <span class="badge badge-unknown">disabled</span>
                  <div class="sub muted">Disabled, so it will not run.</div>
                <?php endif; ?>
              </td>
              <td>
                <?php if ($scheduleDays === []): ?>
                  <span class="muted"><?= e(\Vmbackup\Format::DASH) ?></span>
                <?php else: ?>
                  <?= e($weekdayText($scheduleDays)) ?>
                <?php endif; ?>
              </td>
              <td>
                <?php if (\Vmbackup\Format::toBool($schedule, 'agent_chooses_full', false)): ?>
                  <span class="muted">the agent's choice</span>
                  <div class="sub muted">its backups decide full or incremental themselves</div>
                <?php elseif ($scheduleFullOn !== [] && $scheduleFullOn === $scheduleDays): ?>
                  Every run
                <?php elseif ($scheduleFullOn !== []): ?>
                  <?= e($weekdayText($scheduleFullOn)) ?>
                  <?php if ($scheduleFullEvery > 0): ?>
                    <div class="sub muted">weekdays take precedence over the N-day cadence</div>
                  <?php endif; ?>
                <?php elseif ($scheduleFullEvery > 0): ?>
                  <span class="muted">every <?= e((string) $scheduleFullEvery) ?> days</span>
                <?php else: ?>
                  <span class="muted"><?= e(\Vmbackup\Format::DASH) ?></span>
                  <div class="sub muted">no scheduled full; every run is an incremental</div>
                <?php endif; ?>
              </td>
              <td>
                <?php if ($scheduleEnabled): ?>
                  <?= e(\Vmbackup\Format::timestamp($schedule['next_run_utc'] ?? null)) ?>
                  <?php $queued = \Vmbackup\Format::row($schedule, 'queued_at'); ?>
                  <?php if (\Vmbackup\Format::str($queued, 'source', '') === 'window'): ?>
                    <div class="sub muted">when <?= e(\Vmbackup\Format::str($queued, 'site', '')) ?>'s window opens</div>
                  <?php elseif ($queued !== []): ?>
                    <div class="sub muted"><?= e(\Vmbackup\Format::str($queued, 'time_of_day', '')) ?>
                      <?= e($scheduleTimezone === '' ? 'server time' : $scheduleTimezone) ?>: its site has no production hours</div>
                  <?php endif; ?>
                <?php else: ?>
                  <span class="muted"><?= e(\Vmbackup\Format::timestamp($schedule['next_run_utc'] ?? null)) ?></span>
                  <div class="sub muted">not scheduled while disabled</div>
                <?php endif; ?>
              </td>
              <td>
                <?php if (($schedule['last_run_utc'] ?? null) !== null): ?>
                  <?= e(\Vmbackup\Format::timestamp($schedule['last_run_utc'])) ?>
                  <div class="sub muted"><?= e(\Vmbackup\Format::relative($schedule['last_run_utc'])) ?></div>
                <?php else: ?>
                  <span class="muted">Never</span>
                <?php endif; ?>
              </td>
              <td>
                <?php if ($scheduleLastStatus === null): ?>
                  <span class="muted"><?= e(\Vmbackup\Format::DASH) ?></span>
                <?php else: ?>
                  <span class="<?= e(\Vmbackup\Format::jobStatusClass($scheduleLastStatus)) ?>"><?= e(\Vmbackup\Format::jobStatus($scheduleLastStatus)) ?></span>
                  <?php $laterSuccess = \Vmbackup\Format::str($schedule, 'later_success_utc', ''); ?>
                  <?php if ($laterSuccess !== ''): ?>
                    <div class="sub muted">a later backup succeeded, <?= e(\Vmbackup\Format::relative($laterSuccess)) ?></div>
                  <?php endif; ?>
                <?php endif; ?>
                <?php if ($scheduleLastJob !== '' && $scheduleLastJob !== \Vmbackup\Format::DASH): ?>
                  <?php // The agent's job, on Jobs (the manager runs none of its own, P27). ?>
                  <div class="sub"><a href="<?= e(url('dispatches', ['agent' => \Vmbackup\Format::str($schedule, 'agent', '')])) ?>"><?= e(\Vmbackup\Format::shortId($scheduleLastJob)) ?></a></div>
                <?php endif; ?>
              </td>
              <td><?= $offsiteCell(is_array($schedule['offsite_status'] ?? null) ? $schedule['offsite_status'] : null) ?></td>
              <td class="actions-col">
                <?php if ($scheduleVm !== ''): ?>
                  <a class="btn btn-quiet btn-small" href="<?= e(url('schedules', ['edit' => $scheduleVm])) ?>">Edit</a>
                  <form method="post" action="<?= e(url('schedules')) ?>" class="inline-form"
                        onsubmit="return confirm('Delete this schedule? The virtual machine will no longer be backed up automatically.');">
                    <input type="hidden" name="_csrf" value="<?= e($csrf ?? '') ?>">
                    <input type="hidden" name="action" value="delete">
                    <input type="hidden" name="vm" value="<?= e($scheduleVm) ?>">
                    <button type="submit" class="btn btn-quiet btn-small">Delete</button>
                  </form>
                <?php endif; ?>
              </td>
            </tr>
          <?php endforeach; ?>
          <?php foreach ($agentScheduleList as $kept): ?>
            <?php
            // Kept by the agent, which fires it itself: shown with the same
            // columns, edited on the agent. Whether its captures are fulls is what its
            // held backups show (full_pattern), not a fixed phrase.
            $keptVm = \Vmbackup\Format::str($kept, 'vm', '');
            $keptDays = $weekdayTokens($kept['days'] ?? null);
            $keptAttempt = \Vmbackup\Format::str($kept, 'last_attempt_state', '');
            $keptDetail = \Vmbackup\Format::str($kept, 'last_attempt_detail', '');
            $keptSuccess = \Vmbackup\Format::str($kept, 'last_success_utc', '');
            $keptTimezone = \Vmbackup\Format::str($kept, 'timezone', '');
            ?>
            <tr>
              <td><?= e($keptVm) ?></td>
              <td>
                <?= e(\Vmbackup\Format::str($kept, 'agent', '')) ?>
                <div class="sub muted">kept by the agent</div>
              </td>
              <td>
                <?php if (!empty($kept['enabled'])): ?>
                  <span class="badge badge-success">enabled</span>
                <?php else: ?>
                  <span class="badge badge-unknown">disabled</span>
                <?php endif; ?>
              </td>
              <td>
                <?= e(\Vmbackup\Format::str($kept, 'time_of_day')) ?>
                <div class="sub muted"><?= e($keptTimezone === '' ? 'agent local time' : $keptTimezone) ?></div>
              </td>
              <td><?= e($keptDays === [] ? \Vmbackup\Format::DASH : $weekdayText($keptDays)) ?></td>
              <td>
                <?php $keptPattern = \Vmbackup\Format::str($kept, 'full_pattern', 'unknown'); ?>
                <?php $keptFull = \Vmbackup\Format::str($kept, 'last_full_utc', ''); ?>
                <?php if ($keptPattern === 'incrementals'): ?>
                  <span class="muted">set by the agent</span>
                  <div class="sub muted">incrementals; last full <?= e($keptFull === '' ? \Vmbackup\Format::DASH : \Vmbackup\Format::timestamp($keptFull)) ?></div>
                <?php elseif ($keptPattern === 'every_full'): ?>
                  <span class="muted">every run</span><div class="sub muted">each capture is a full</div>
                <?php else: ?>
                  <span class="muted">set by the agent</span><div class="sub muted">not known yet</div>
                <?php endif; ?>
              </td>
              <td><?= e(\Vmbackup\Format::timestamp(\Vmbackup\Format::str($kept, 'next_due_utc', '') ?: null)) ?></td>
              <td>
                <?php if ($keptSuccess !== ''): ?>
                  <?= e(\Vmbackup\Format::timestamp($keptSuccess)) ?>
                  <div class="sub muted"><?= e(\Vmbackup\Format::relative($keptSuccess)) ?></div>
                <?php else: ?>
                  <span class="muted">Never</span>
                <?php endif; ?>
              </td>
              <td>
                <?php if (!empty($kept['never'])): ?>
                  <span class="badge badge-failed">never captured</span>
                <?php elseif (!empty($kept['overdue'])): ?>
                  <span class="badge badge-warning">overdue</span>
                <?php elseif ($keptSuccess !== ''): ?>
                  <span class="badge badge-success">on time</span>
                <?php endif; ?>
                <?php
                $keptAttemptAt = \Vmbackup\Format::str($kept, 'last_attempt_finished_utc', '')
                    ?: \Vmbackup\Format::str($kept, 'last_attempt_utc', '');
                ?>
                <?php if ($keptAttempt === 'failed'): ?>
                  <div class="sub"><span class="badge badge-failed">last attempt failed</span>
                    <?php if ($keptAttemptAt !== ''): ?>
                      <span class="muted small"><?= e(\Vmbackup\Format::timestamp($keptAttemptAt)) ?>, <?= e(\Vmbackup\Format::relative($keptAttemptAt)) ?></span>
                    <?php endif; ?>
                  </div>
                  <?php if ($keptDetail !== ''): ?>
                    <div class="sub muted small"><?= e($keptDetail) ?></div>
                  <?php endif; ?>
                <?php endif; ?>
              </td>
              <td><span class="muted"><?= e(\Vmbackup\Format::DASH) ?></span><div class="sub muted">offsite.exclude in the config</div></td>
              <td class="actions-col"><span class="muted small">edited on the agent</span></td>
            </tr>
          <?php endforeach; ?>
        </tbody>
      </table>
    </div>
  <?php endif; ?>
</section>
