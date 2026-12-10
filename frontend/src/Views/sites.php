<?php

/**
 * The remote sites: what each one says about itself, and what its agent will do.
 *
 * Two lists are compared on this page and they are not the same list: what the
 * appliance *expects* (the `sites:` section of config.yaml) and what it has
 * *heard from* (the reports in its database). A configured name that has never
 * reported is `enrolled` — expected, and silent. A name that reports without
 * being configured is `pending`: recorded, visible, and given no work. Neither is
 * a smaller agent; they are different situations, and a page that showed only the
 * database would hide both.
 *
 * @var array<string, mixed>|null $state
 * @var string|null $error
 */

use Vmbackup\Format;

$sites = Format::rows(is_array($state ?? null) ? $state : [], 'sites');
$registry = Format::row(is_array($state ?? null) ? $state : [], 'registry');

/** A state as a badge. Anything unrecognised is shown as itself, never as healthy. */
$stateBadge = static function (string $state): array {
    switch ($state) {
        case 'active':
            return ['badge-success', 'active'];
        case 'degraded':
            return ['badge-degraded', 'degraded'];
        case 'stale':
            return ['badge-failed', 'stale'];
        case 'pending':
            return ['badge-pending', 'pending'];
        case 'enrolled':
            return ['badge-unknown', 'enrolled'];
        case 'draining':
            return ['badge-warning', 'draining'];
        case 'retired':
            return ['badge-unknown', 'retired'];
        case 'frozen':
            return ['badge-cancelled', 'frozen'];
        default:
            return ['badge-unknown', $state === '' ? 'unknown' : $state];
    }
};

/** The agent's own figures, said as claims with an age rather than as measurements. */
/** The site's own words about booting, kept in the three states the CLI keeps. */
$bootText = static function (array $site): array {
    $checks = Format::row($site, 'bootchecks');
    $failed = (int) ($checks['failed'] ?? -1);
    if ($failed < 0) {
        return ['unknown', "not reported by this site's agent"];
    }
    if ($failed > 0) {
        return ['failed', $failed . ' image(s) checked and did NOT boot'];
    }
    $checked = (int) ($checks['checked'] ?? 0);
    if ($checked === 0) {
        return ['unknown', 'never checked (' . (int) ($site['vms'] ?? 0) . ' image(s) stored, none proved)'];
    }
    $unproved = (int) ($checks['unproved_newest'] ?? 0);
    return ['ok', 'last verdict passed (' . $checked . '/' . (int) ($site['vms'] ?? 0)
        . ' checked, ' . $unproved . ' held image(s) unproved)'];
};

/**
 * The Operator Desktop's malware scans of this site's backups: each machine's
 * newest scanned backup, as the desk last reported. Infected and incomplete said
 * as they were already; a clean result said too, so "all clean" is a fact on the
 * page and not only the absence of an alarm. Null: no desk reports on this site.
 *
 * @return array{0: string, 1: string}|null [ok|failed|pending, line]
 */
$scanText = static function (array $site): ?array {
    $scans = Format::row($site, 'scans');
    if ($scans === []) {
        return null;
    }
    $scanned = (int) ($scans['scanned'] ?? 0);
    $vms = Format::row($scans, 'vms');
    $newest = '';
    $desks = [];
    foreach ($vms as $vm) {
        if (!is_array($vm)) {
            continue;
        }
        $newest = max($newest, (string) ($vm['scanned_utc'] ?? ''));
        $desk = (string) ($vm['desk'] ?? '');
        if ($desk !== '') {
            $desks[$desk] = true;
        }
    }
    $by = ($newest !== '' ? ', newest ' . Format::timestamp($newest) : '')
        . ($desks ? ', by ' . implode(', ', array_keys($desks)) : '');
    $outdated = (int) ($scans['full_outdated'] ?? 0);
    $tail = $outdated > 0 ? '; ' . $outdated . ' without a recent full scan' : '';
    $infected = Format::strings($scans, 'infected_vms');
    if ($infected) {
        return ['failed', 'INFECTED: ' . implode(', ', $infected) . ' (' . $scanned . ' machine(s) scanned' . $by . ')' . $tail];
    }
    $incomplete = (int) ($scans['incomplete'] ?? 0);
    if ($incomplete > 0) {
        $which = Format::strings($scans, 'incomplete_vms');
        return ['pending', $scanned . ' machine(s) scanned, ' . $incomplete . ' incomplete'
            . ($which ? ' (' . implode(', ', $which) . ')' : '') . $by . $tail];
    }
    return ['ok', $scanned . ' machine(s)\' newest backup scanned, all clean' . $by . $tail];
};

/** The schedule the site holds, and whether it is keeping it. */
$scheduleText = static function (array $site): array {
    $tally = Format::row($site, 'schedules');
    if ((int) ($tally['overdue'] ?? -1) < 0) {
        return ['unknown', 'not reported by this site\'s agent'];
    }
    $scheduled = (int) ($tally['scheduled'] ?? 0);
    $late = Format::rows($tally, 'vms');
    $never = [];
    $overdue = [];
    foreach ($late as $vm) {
        if (!empty($vm['never'])) {
            $never[] = Format::str($vm, 'name', '?');
        } elseif (!empty($vm['overdue'])) {
            $overdue[] = Format::str($vm, 'name', '?');
        }
    }
    if ($never || $overdue) {
        $parts = [];
        if ($never) {
            $parts[] = 'NEVER CAPTURED: ' . implode(', ', $never);
        }
        if ($overdue) {
            $parts[] = 'overdue: ' . implode(', ', $overdue);
        }
        return ['failed', $scheduled . ' VM(s), ' . implode('; ', $parts)];
    }
    if ($scheduled === 0) {
        return ['unknown', 'none (' . (int) ($tally['unscheduled'] ?? 0) . ' VM(s) pushed by hand)'];
    }
    return ['ok', $scheduled . ' VM(s), all captured on time'];
};

/**
 * The agent's own copy of its schedules (TODO P29), as this manager's ledger
 * tells it: the copy it runs a slot from when the manager sends nothing. An
 * agent on older code keeps none, and that is said plainly, not as a fault.
 *
 * @return array{0: string, 1: string} [ok|failed|unknown|pending, line]
 */
$copyText = static function (array $site): array {
    $copy = Format::row($site, 'schedule_copy');
    $state = Format::str($copy, 'state', 'unsupported');
    $count = (int) ($copy['schedules'] ?? -1);
    $received = Format::str($copy, 'received_utc', '');
    $held = $count >= 0 && $received !== ''
        ? $count . ' schedule(s), received ' . Format::timestamp($received)
        : '';
    $own = (int) ($copy['own_captures'] ?? 0);
    $ownLine = $own > 0
        ? '; ' . $own . ' capture(s) the agent started itself in ' . (int) ($copy['own_capture_days'] ?? 7) . ' days'
        : '';
    $problem = Format::str($copy, 'problem', '');
    $line = match ($state) {
        'unsupported' => 'not kept: this agent\'s code is older than the schedule copy',
        'frozen' => 'not sent while the site is frozen',
        'never' => 'none sent yet; the next site round sends it',
        'current' => $held,
        'sending' => 'sent ' . Format::timestamp(Format::str($copy, 'sent_utc', '')) . ', waiting for the agent'
            . ($held !== '' ? '; it holds ' . $held : ''),
        'changed' => 'the schedules changed; the next site round sends them'
            . ($held !== '' ? '; it holds ' . $held : ''),
        'late' => 'the daily resend has not been taken for over a day; it holds ' . $held,
        'failed' => 'not taken: ' . Format::str($copy, 'error', '?')
            . ($held !== '' ? '; it holds ' . $held : '; it holds none'),
        default => $state,
    };
    if ($problem !== '' && $state !== 'failed') {
        $line .= ' (' . $problem . ')';
    }
    $tone = $problem !== '' ? 'failed'
        : ($state === 'current' ? 'ok' : (in_array($state, ['sending', 'changed', 'late'], true) ? 'pending' : 'unknown'));
    return [$tone, $line . $ownLine];
};

/**
 * Where a site says it writes, against where it was told to write.
 *
 * Three answers, and the third is the one that must never be dressed as success:
 * a declaration with no report since it, or an agent too old to report storage at
 * all, leaves nothing to compare. Showing that as agreement would hide exactly
 * the drift this line exists to expose, so "cannot tell" is its own answer with
 * the reason the backend gave.
 *
 * @return array{0: string, 1: string, 2: string, 3: string} tone, badge, text, detail
 */
$storageText = static function (array $site): array {
    $status = Format::row($site, 'storage_status');
    $declared = Format::row($status, 'declared');
    $inEffect = Format::row($status, 'in_effect');
    if ($inEffect === []) {
        // storage_status normally carries the site's own claim, but reading the
        // raw report as a fallback keeps a reported location from being shown as
        // "cannot tell" if the status block is ever absent.
        $inEffect = Format::row($site, 'storage');
    }
    $match = $status['match'] ?? null;
    $note = Format::str($status, 'note', '');
    $differs = Format::strings($status, 'differs');

    /** "host:/export, mounted at /mnt/backup, root /mnt/backup/agents/desk". */
    $where = static function (array $block): string {
        $parts = [];
        $nas = Format::str($block, 'nas', '');
        $mount = Format::str($block, 'mount', '');
        $root = Format::str($block, 'root', '');
        if ($nas !== '') {
            $parts[] = $nas;
        }
        if ($mount !== '') {
            $parts[] = 'mounted at ' . $mount;
        }
        if ($root !== '') {
            $parts[] = 'root ' . $root;
        }
        return implode(', ', $parts);
    };

    if ($match === true) {
        return ['success', 'match', 'writing exactly where declared', $where($inEffect)];
    }
    if ($match === false) {
        return [
            'failed',
            'mismatch',
            $note !== '' ? $note : 'writing somewhere else than declared',
            'in effect: ' . $where($inEffect) . '; declared: ' . $where($declared)
                . ($differs !== [] ? ' (differs: ' . implode(', ', $differs) . ')' : ''),
        ];
    }

    // "Cannot tell" still owes the operator whatever is known: a declaration with
    // no report since it has a declared location worth showing, and a site that
    // reported without a declaration has an in-effect one.
    $known = [];
    if ($declared !== []) {
        $known[] = 'declared: ' . $where($declared);
    }
    if ($inEffect !== []) {
        $known[] = ($declared !== [] ? 'reported now: ' : 'reported: ') . $where($inEffect);
    }

    return [
        'unknown',
        'cannot tell',
        $note !== '' ? $note : 'the site has not reported where it writes',
        implode('; ', $known),
    ];
};

$counters = [
    ['agents', 'configured'],
    ['reporting', 'reporting'],
    ['never_reported', 'never reported'],
    ['pending', 'pending'],
    ['active', 'active'],
    ['degraded', 'degraded'],
    ['stale', 'stale'],
    ['accepting_work', 'accepting work'],
    ['capabilities_undeclared', 'capabilities undeclared'],
    ['protocol_skewed', 'newer protocol'],
];
?>

<div class="pagehead">
  <h1>Agents</h1>
  <p class="sub muted">
    Each agent backs up its own hypervisor to its own storage and reports here every 15
    minutes. The figures are from its latest report, with its age.
  </p>
</div>

<?php if ($error !== null): ?>
  <div class="banner banner-error">Could not read the registry: <?= e($error) ?></div>
<?php endif; ?>

<?php
/*
 * The operator desktops' malware findings. Each flagged file with the rule that
 * matched and what the desk's check found. An administrator can allow a file the
 * check showed to be a genuine Microsoft file, unchanged since signing, or confirm
 * any other flagged file as the site's own on purpose (a tool it runs on
 * purpose), with a reason - both by exact hash and size, so a changed file is
 * flagged again. The allowed list says which of the two each was.
 */
$findings = is_array($findings ?? null) ? $findings : [];
$allowed = is_array($allowed ?? null) ? $allowed : [];
$allowedBy = [];
foreach ($allowed as $row) {
    $allowedBy[strtolower(Format::str($row, 'sha256', ''))] = $row;
}
$checkText = [
    'microsoft' => 'signed by Microsoft, unchanged: likely a false positive',
    'other-signer' => 'signed, not by Microsoft: treat as real',
    'unsigned' => 'not signed: treat as real',
    'modified' => 'changed after signing: treat as real',
    'unverified' => 'signature not verified: treat as real',
    'missing' => 'not found in the backup: treat as real',
    '' => 'not checked yet: Check a malware finding on the operator desktop',
];
// Open by itself only while a flagged file waits for a decision (no allowance
// covers it); allowed files alone are reference, so the section stays collapsed.
$waiting = 0;
$flaggedBackups = 0;
foreach ($findings as $finding) {
    $open = 0;
    foreach (Format::rows($finding, 'files') as $file) {
        if (!isset($allowedBy[strtolower(Format::str($file, 'sha256', ''))])) {
            $open++;
        }
    }
    $waiting += $open;
    $flaggedBackups += $open > 0 ? 1 : 0;
}
?>
<?php if ($findings || $allowed): ?>
  <details class="card site-group malware-findings"<?= $waiting > 0 ? ' open' : '' ?>>
  <summary class="site-summary">
    <span class="site-name">Malware findings from the operator desktops</span>
    <span class="muted small">
      <?php if ($waiting > 0): ?>
        <span class="badge badge-failed"><?= $waiting ?> flagged <?= $waiting === 1 ? 'file' : 'files' ?>
          in <?= $flaggedBackups ?> <?= $flaggedBackups === 1 ? 'backup' : 'backups' ?></span>
      <?php else: ?>
        nothing waiting for a decision
      <?php endif; ?>
      &middot; <?= count($allowed) ?> allowed <?= count($allowed) === 1 ? 'file' : 'files' ?>
    </span>
  </summary>
  <?php if ($findings): ?>
    <div class="table-wrap">
    <table class="grid">
      <thead><tr><th>Site</th><th>Machine</th><th>Backup</th><th>File</th><th>Rule</th><th>Check</th><th></th></tr></thead>
      <tbody>
      <?php foreach ($findings as $finding): ?>
        <?php foreach (Format::rows($finding, 'files') as $file): ?>
          <?php
          $sha = strtolower(Format::str($file, 'sha256', ''));
          $check = Format::str($file, 'check', '');
          $grant = $allowedBy[$sha] ?? null;
          ?>
          <tr>
            <td><?= e(Format::str($finding, 'site', '')) ?></td>
            <td><?= e(Format::str($finding, 'vm', '')) ?></td>
            <td><?= e(Format::str($finding, 'backup_utc', '')) ?></td>
            <td><code><?= e(Format::str($file, 'path', '')) ?></code></td>
            <td><?= e(Format::str($file, 'signature', '')) ?></td>
            <td>
              <span class="badge <?= $check === 'microsoft' ? 'badge-warning' : 'badge-failed' ?>">
                <?= e($checkText[$check] ?? $check) ?>
              </span>
              <?php if (Format::str($file, 'signer', '') !== ''): ?>
                <br><span class="muted"><?= e(Format::str($file, 'signer', '')) ?></span>
              <?php endif; ?>
            </td>
            <td>
              <?php if ($grant !== null): ?>
                <span class="muted">allowed by <?= e(Format::str($grant, 'allowed_by', '')) ?></span>
              <?php elseif ($check === 'microsoft' && $sha !== '' && ($canAllow ?? false)): ?>
                <form method="post" action="<?= e(url('sites.allow')) ?>">
                  <input type="hidden" name="_csrf" value="<?= e($csrf ?? '') ?>">
                  <input type="hidden" name="sha256" value="<?= e($sha) ?>">
                  <input type="hidden" name="bytes" value="<?= (int) ($file['bytes'] ?? 0) ?>">
                  <input type="hidden" name="path" value="<?= e(Format::str($file, 'path', '')) ?>">
                  <input type="text" name="reason" placeholder="why (for the audit log)" maxlength="200">
                  <button type="submit" class="btn btn-small">Allow this file</button>
                </form>
              <?php elseif ($sha !== '' && $check !== '' && ($canAllow ?? false)): ?>
                <?php /* Not Microsoft's: only an administrator's word makes it allowed, so it
                         must be said in so many words, with a reason (2026-10-23). */ ?>
                <details class="confirm-own">
                  <summary class="muted small">This file is ours&hellip;</summary>
                  <form method="post" action="<?= e(url('sites.allow')) ?>">
                    <input type="hidden" name="_csrf" value="<?= e($csrf ?? '') ?>">
                    <input type="hidden" name="sha256" value="<?= e($sha) ?>">
                    <input type="hidden" name="bytes" value="<?= (int) ($file['bytes'] ?? 0) ?>">
                    <input type="hidden" name="path" value="<?= e(Format::str($file, 'path', '')) ?>">
                    <input type="hidden" name="confirmed" value="1">
                    <input type="text" name="reason" required minlength="10" maxlength="200"
                           placeholder="what it is and why it is there (audit log)">
                    <label class="check small"><input type="checkbox" name="confirm_own" value="1" required>
                      I confirm this exact file is on this machine on purpose. A changed file is flagged again.</label>
                    <button type="submit" class="btn btn-small btn-danger">Allow as ours</button>
                  </form>
                </details>
              <?php endif; ?>
            </td>
          </tr>
        <?php endforeach; ?>
      <?php endforeach; ?>
      </tbody>
    </table>
    </div>
  <?php endif; ?>
  <?php if ($allowed): ?>
    <h3>Allowed files</h3>
    <p class="muted">These exact files (by SHA-256 and size) are never flagged; every rule stays active for every other file.</p>
    <div class="table-wrap">
    <table class="grid">
      <thead><tr><th>File</th><th>Rule it matched</th><th>Why allowed</th><th>Allowed</th><th></th></tr></thead>
      <tbody>
      <?php foreach ($allowed as $row): ?>
        <tr>
          <td><code><?= e(Format::str($row, 'path', Format::str($row, 'name', ''))) ?></code><br>
            <span class="muted"><?= e(Format::str($row, 'sha256', '')) ?></span></td>
          <td><?= e(Format::str($row, 'signature', '')) ?></td>
          <td><?php if (Format::str($row, 'kind', 'microsoft') === 'confirmed'): ?>
              <span class="badge badge-warning">confirmed as ours</span>
            <?php else: ?>
              Microsoft, verified<?php if (Format::str($row, 'signer', '') !== ''): ?><br><span class="muted"><?= e(Format::str($row, 'signer', '')) ?></span><?php endif; ?>
            <?php endif; ?></td>
          <td><?= e(Format::str($row, 'allowed_by', '')) ?>, <?= e(Format::str($row, 'allowed_utc', '')) ?>
            <?php if (Format::str($row, 'reason', '') !== ''): ?><br><span class="muted"><?= e(Format::str($row, 'reason', '')) ?></span><?php endif; ?></td>
          <td>
            <?php if ($canAllow ?? false): ?>
              <form method="post" action="<?= e(url('sites.unallow')) ?>">
                <input type="hidden" name="_csrf" value="<?= e($csrf ?? '') ?>">
                <input type="hidden" name="sha256" value="<?= e(Format::str($row, 'sha256', '')) ?>">
                <button type="submit" class="btn btn-quiet btn-small">Remove</button>
              </form>
            <?php endif; ?>
          </td>
        </tr>
      <?php endforeach; ?>
      </tbody>
    </table>
    </div>
  <?php endif; ?>
  </details>
<?php endif; ?>

<?php if (($deskAccessError ?? null) !== null): ?>
  <div class="banner banner-error" id="desk-access">Could not read the restore desks' operator keys: <?= e((string) $deskAccessError) ?></div>
<?php elseif (is_array($deskAccess ?? null) && $deskAccess !== []): ?>
  <?php include __DIR__ . '/_desk_access.php'; ?>
  <?php // It remembers whether it was left open (in this browser). ?>
  <?php include __DIR__ . '/_remember_details.php'; ?>
<?php endif; ?>

<?php if (!$sites): ?>
  <p class="muted">
    No agent is set up yet. Agents are named in the <code>sites:</code> section of
    <code>/etc/vmbackup/config.yaml</code>; an agent not named there is given no work.
  </p>
<?php else: ?>

  <?php if ((int) ($registry['pending'] ?? 0) > 0): ?>
    <div class="banner banner-error">
      <strong><?= (int) $registry['pending'] ?></strong>
      agent(s) are reporting that this appliance does not have configured. They are given no
      work; either add them to <code>config.yaml</code>, or revoke the credential &mdash;
      holding one is the only way they can report at all.
    </div>
  <?php endif; ?>

  <dl class="metrics">
    <?php foreach ($counters as [$key, $label]): ?>
      <?php $value = $registry[$key] ?? null; ?>
      <div class="metric">
        <dt><?= e($label) ?></dt>
        <dd><?= $value === null ? '&mdash;' : (int) $value ?></dd>
      </div>
    <?php endforeach; ?>
  </dl>

  <div class="table-wrap">
  <table class="grid">
    <thead>
      <tr>
        <th>Agent</th>
        <th>State</th>
        <th>Hypervisor</th>
        <th>Accepts</th>
        <th>Protocol</th>
        <th>Last report</th>
        <th class="num">VMs</th>
        <th class="num">Runs</th>
        <th class="num">Stored</th>
        <th class="num">Free at the site</th>
      </tr>
    </thead>
      <?php foreach ($sites as $site): ?>
        <?php
        $name = Format::str($site, 'name', '');
        $siteState = Format::str($site, 'state', '');
        [$badgeClass, $badgeText] = $stateBadge($siteState);
        $kinds = Format::strings($site, 'job_kinds');
        $supports = Format::row($site, 'supports');
        $protocol = (int) ($site['protocol_version'] ?? -1);
        $declared = Format::toBool($site, 'capabilities_declared', false);
        $reported = Format::toBool($site, 'reported', true);
        ?>
      <?php // One tbody per agent: its rows read as one block, set apart from the next;
            // the toggle folds it to its first row (_agent_collapse.php remembers which). ?>
      <?php
      // An agent that needs looking at is never folded away, whatever was saved.
      $attention = !in_array($siteState, ['active', 'frozen'], true)
          || (int) ($site['bootcheck_failed'] ?? 0) > 0 || (int) ($site['vms_overdue'] ?? 0) > 0
          || !empty($site['host_bad']) || !empty($site['repository_bad'])
          || (string) ($site['last_error'] ?? '') !== '';
      ?>
      <tbody class="agent-block" data-agent="<?= e($name) ?>"<?= $attention ? ' data-attention="1"' : '' ?>>
        <tr>
          <td class="agent-name">
            <button type="button" class="agent-toggle" aria-expanded="true" hidden
                    aria-label="Show or hide the details of <?= e($name) ?>" title="Show or hide the details"><span class="group-caret" aria-hidden="true"></span></button>
            <?php $hypervisor = $site['hypervisor'] ?? null; include __DIR__ . '/_hypervisor_icon.php'; ?>
            <strong><?= e($name) ?></strong>
            <?php if (!Format::toBool($site, 'admitted', true)): ?>
              <span class="muted">&mdash; not in config.yaml</span>
            <?php endif; ?>
            <?php
            // Which commit its code was built from, beside the manager's own: the
            // version string never changes, so it could not say whether an update landed.
            $agentCode = Format::str($site, 'code_commit', '');
            $managerCode = is_array($state['manager_code'] ?? null) ? Format::str($state['manager_code'], 'commit', '') : '';
            ?>
            <?php if ($reported): ?>
              <div class="sub muted small" title="<?= e($agentCode !== '' ? $agentCode . ' built ' . Format::str($site, 'code_built_utc', '') : 'This agent was updated before agents reported their code.') ?>">
                <?php if ($agentCode === ''): ?>
                  code: not reported
                <?php else: ?>
                  code <?= e(substr($agentCode, 0, 10)) ?>
                  <?php if ($managerCode !== '' && $agentCode === $managerCode): ?>
                    &middot; same as the manager
                  <?php elseif ($managerCode !== ''): ?>
                    &middot; <strong>differs from the manager</strong> (<?= e(substr($managerCode, 0, 10)) ?>)
                  <?php endif; ?>
                <?php endif; ?>
              </div>
            <?php endif; ?>
          </td>
          <td><span class="badge <?= e($badgeClass) ?>"><?= e($badgeText) ?></span></td>
          <td><?= e(Format::str($site, 'hypervisor', '') !== '' ? Format::hypervisorLabel($site['hypervisor']) : Format::DASH) ?></td>
          <td>
            <?php if ($kinds): ?>
              <?= e(implode(', ', $kinds)) ?>
              <?php if (in_array('restore', $kinds, true)): ?>
                <br><a href="<?= e(url('restore.agent', ['agent' => Format::str($site, 'name', '')])) ?>">Restore&hellip;</a>
              <?php endif; ?>
            <?php elseif (!$declared): ?>
              <span class="muted" title="An agent older than the capability block declares nothing; unknown is not the same as unable.">undeclared</span>
            <?php else: ?>
              <span class="muted">none</span>
            <?php endif; ?>
            <?php $unknown = Format::strings($site, 'unknown_job_kinds'); ?>
            <?php if ($unknown): ?>
              <br><span class="muted" title="This agent is newer than the appliance: the kinds it names are stored, not interpreted.">
                also names: <?= e(implode(', ', $unknown)) ?>
              </span>
            <?php endif; ?>
          </td>
          <td>
            <?php if ($protocol > 0): ?>
              <?= (int) $protocol ?>
              <?php if (Format::toBool($site, 'protocol_skewed', false)): ?>
                <br><span class="muted"><?= e(Format::str($site, 'protocol_note', 'newer than this appliance')) ?></span>
              <?php endif; ?>
            <?php else: ?>
              <span class="muted">unknown</span>
            <?php endif; ?>
          </td>
          <td>
            <?php if (!$reported): ?>
              <span class="muted">never</span>
            <?php else: ?>
              <?= e(Format::relative(Format::str($site, 'last_report_utc', ''))) ?>
            <?php endif; ?>
            <?php if ($site['first_seen_utc'] ?? null): ?>
              <br><span class="muted">first seen <?= e(Format::timestamp($site['first_seen_utc'])) ?></span>
            <?php endif; ?>
          </td>
          <td class="num"><?= (int) ($site['vms'] ?? 0) ?></td>
          <td class="num"><?= (int) ($site['runs'] ?? 0) ?></td>
          <td class="num"><?= e(Format::bytes($site['stored_bytes'] ?? null)) ?></td>
          <?php // A nearly full repository (health.repository_problem) is said beside its free space. ?>
          <?php $repoProblem = Format::str($site, 'repository_problem', ''); ?>
          <td class="num"<?= $repoProblem !== '' ? ' title="' . e($repoProblem) . '"' : '' ?>>
            <?= e(Format::bytes($site['free_bytes'] ?? null)) ?>
            <?php if ($repoProblem !== ''): ?>
              <br><span class="badge badge-failed">nearly full</span>
            <?php endif; ?>
          </td>
        </tr>
        <?php if (($site['last_error'] ?? '') !== '' || ($site['refusal'] ?? '') !== ''): ?>
          <tr>
            <td colspan="10" class="muted small">
              <?php if (($site['last_error'] ?? '') !== ''): ?>
                <span class="muted">The agent reported an error:</span> <?= e((string) $site['last_error']) ?><br>
              <?php endif; ?>
              <?php if (($site['refusal'] ?? '') !== ''): ?>
                <span class="muted">No work is sent to it: it <?= e((string) $site['refusal']) ?>.</span>
              <?php endif; ?>
            </td>
          </tr>
        <?php endif; ?>
        <?php $renames = Format::rows($site, 'renamed'); ?>
        <?php if ($renames): ?>
          <tr id="renames-<?= e($name) ?>">
            <td colspan="10" class="small">
              <?php foreach ($renames as $rename): ?>
                <?php
                $old = Format::str($rename, 'old', '');
                $new = Format::str($rename, 'new', '');
                ?>
                <div>
                  <span class="badge badge-warning">renamed</span>
                  <strong><?= e($old) ?></strong> is now called <strong><?= e($new) ?></strong> on the
                  hypervisor (<?= e(Format::str($rename, 'id', '')) ?>). Its backups, schedule and retention
                  are still under <?= e($old) ?>,
                  <?php // P28 part 4: a vSphere or libvirt agent that can follow renames finds the VM by that ID. ?>
                  <?php if (in_array(Format::str($site, 'hypervisor', ''), ['vmware', 'libvirt'], true) && in_array('rename', $kinds, true)): ?>
                    and it is still captured there, found by that ID, until the rename is followed.
                  <?php else: ?>
                    so it is not being captured.
                  <?php endif; ?>
                  <?php if (Format::toBool($rename, 'new_held', false)): ?>
                    <span class="muted"><?= e($new) ?> already has backups of its own, so the two histories
                      cannot be joined here.</span>
                  <?php elseif (($canSetWindow ?? false) && in_array('rename', $kinds, true)): ?>
                    <form method="post" action="<?= e(url('sites.rename')) ?>" class="inline-form">
                      <input type="hidden" name="_csrf" value="<?= e($csrf ?? '') ?>">
                      <input type="hidden" name="site" value="<?= e($name) ?>">
                      <input type="hidden" name="old" value="<?= e($old) ?>">
                      <button type="submit" class="btn btn-small">Follow the rename</button>
                    </form>
                    <span class="muted">The agent checks the hypervisor again, moves the backups to the new
                      name with the chain intact (the next capture is an incremental), then the schedule and
                      retention follow. Its offsite copies start again under the new name; the old ones expire.</span>
                  <?php elseif (!in_array('rename', $kinds, true)): ?>
                    <span class="muted">Update <?= e($name) ?>'s agent to follow it from here.</span>
                  <?php endif; ?>
                </div>
              <?php endforeach; ?>
            </td>
          </tr>
        <?php endif; ?>
        <?php
        // An administrator's freeze (vmbackup.lifecycle): the setup is kept and
        // nothing is fetched, sent or alarmed about until it is unfrozen.
        $life = Format::row($site, 'lifecycle');
        $frozen = $siteState === 'frozen';
        $retired = $siteState === 'retired';
        $admitted = Format::toBool($site, 'admitted', true);
        ?>
        <?php if ($retired): ?>
          <tr id="lifecycle-<?= e($name) ?>">
            <td colspan="10" class="muted small">
              <span class="badge badge-unknown">deleted</span>
              <?= e(Format::timestamp(Format::str($life, 'utc', ''))) ?> by <?= e(Format::str($life, 'by', '')) ?>:
              <?= e(Format::str($life, 'reason', '')) ?>.
              Its setup is gone; its jobs and results stay in the history, and its backups stay on the NAS.
            </td>
          </tr>
        <?php elseif ($frozen || (($canFreeze ?? false) && $admitted)): ?>
          <tr id="lifecycle-<?= e($name) ?>">
            <td colspan="10" class="muted small">
              <?php if ($frozen): ?>
                <span class="badge badge-cancelled">frozen</span>
                <?= e(Format::timestamp(Format::str($life, 'utc', ''))) ?> by <?= e(Format::str($life, 'by', '')) ?>:
                <?= e(Format::str($life, 'reason', '')) ?>.
                Its setup is kept; nothing is fetched from it, sent to it or alarmed about.
                <?php
                // The agent's half: whether its own timers were paused too.
                $agentJob = is_array($life['agent_job'] ?? null) ? $life['agent_job'] : null;
                $jobState = $agentJob !== null ? Format::str($agentJob, 'state', '') : '';
                $jobKind = $agentJob !== null ? Format::str($agentJob, 'kind', '') : '';
                ?>
                <br>
                <?php if ($agentJob !== null && $jobKind === 'pause' && $jobState === 'success'): ?>
                  <span class="badge badge-success">agent paused</span>
                  <?= e(Format::timestamp(Format::str($agentJob, 'finished_utc', ''))) ?>: its own schedule, sweep
                  and boot check do nothing until it is unfrozen.
                <?php elseif ($agentJob !== null && $jobKind === 'pause' && $jobState === 'queued'): ?>
                  <span class="badge badge-warning">pause not delivered</span>
                  <?= e(Format::str($agentJob, 'detail', '')) ?> &mdash; offered again every round.
                <?php elseif ($agentJob !== null && $jobKind === 'pause' && in_array($jobState, ['offered', 'claimed', 'running'], true)): ?>
                  <span class="badge badge-pending">pause delivered</span> waiting for the agent's answer.
                <?php elseif ($agentJob !== null && $jobKind === 'pause'): ?>
                  <span class="badge badge-failed">pause <?= e($jobState) ?></span>
                  <?= e(Format::str($agentJob, 'detail', '')) ?>
                <?php else: ?>
                  <span class="badge badge-warning">agent not paused</span>
                  Its agent does not declare pause (older than it), so its own schedule, sweep and boot check
                  keep running until it is updated or switched off.
                <?php endif; ?>
                <?php if ($canFreeze ?? false): ?>
                  <form method="post" action="<?= e(url('sites.unfreeze')) ?>" class="inline-form">
                    <input type="hidden" name="_csrf" value="<?= e($csrf ?? '') ?>">
                    <input type="hidden" name="site" value="<?= e($name) ?>">
                    <input type="text" name="reason" maxlength="500" placeholder="why (optional)">
                    <button type="submit" class="btn btn-small">Unfreeze</button>
                  </form>
                  <details>
                    <summary>Delete this site&hellip;</summary>
                    <form method="post" action="<?= e(url('sites.delete')) ?>" class="inline-form">
                      <input type="hidden" name="_csrf" value="<?= e($csrf ?? '') ?>">
                      <input type="hidden" name="site" value="<?= e($name) ?>">
                      <input type="text" name="reason" maxlength="500" required placeholder="why (kept with the decision)">
                      <input type="text" name="confirm" required autocomplete="off" placeholder="type <?= e($name) ?> to confirm">
                      <button type="submit" class="btn btn-danger btn-small">Delete</button>
                    </form>
                    <span class="muted">Removes its entries from config.yaml, its schedules, production hours and
                      last report, and closes its unsettled jobs. Keeps its jobs, results and audit, and never
                      touches its backups on the NAS; a desk's mount of its repository stays until removed by hand.</span>
                  </details>
                <?php endif; ?>
              <?php else: ?>
                <details>
                  <summary>Freeze this site&hellip;</summary>
                  <form method="post" action="<?= e(url('sites.freeze')) ?>" class="inline-form">
                    <input type="hidden" name="_csrf" value="<?= e($csrf ?? '') ?>">
                    <input type="hidden" name="site" value="<?= e($name) ?>">
                    <input type="text" name="reason" maxlength="500" required placeholder="why (kept with the decision)">
                    <input type="text" name="confirm" required autocomplete="off" placeholder="type <?= e($name) ?> to confirm">
                    <button type="submit" class="btn btn-danger btn-small">Freeze</button>
                  </form>
                  <span class="muted">Keeps its setup and history. Stops its report fetch, jobs, schedules,
                    scan lists, journal pulls, log-forwarding pushes and updates, and every alarm about it,
                    until it is unfrozen.</span>
                </details>
              <?php endif; ?>
            </td>
          </tr>
        <?php endif; ?>
        <?php if ($reported): ?>
          <?php [$bootState, $bootLine] = $bootText($site); ?>
          <?php [$schedState, $schedLine] = $scheduleText($site); ?>
          <tr>
            <td colspan="10" class="muted small">
              <span class="badge badge-<?= $bootState === 'failed' ? 'failed' : ($bootState === 'ok' ? 'success' : 'unknown') ?>">boot</span>
              <?= e($bootLine) ?>
              &nbsp;&mdash;&nbsp;
              <span class="badge badge-<?= $schedState === 'failed' ? 'failed' : ($schedState === 'ok' ? 'success' : 'unknown') ?>">schedule</span>
              <?= e($schedLine) ?>
              <?php [$copyState, $copyLine] = $copyText($site); ?>
              &nbsp;&mdash;&nbsp;
              <span class="badge badge-<?= $copyState === 'failed' ? 'failed' : ($copyState === 'ok' ? 'success' : ($copyState === 'pending' ? 'pending' : 'unknown')) ?>">schedule copy</span>
              <?= e($copyLine) ?>
              <?php $scanned = $scanText($site); ?>
              <?php if ($scanned !== null): ?>
                &nbsp;&mdash;&nbsp;
                <span class="badge badge-<?= $scanned[0] === 'failed' ? 'failed' : ($scanned[0] === 'ok' ? 'success' : 'pending') ?>">malware scan</span>
                <?= e($scanned[1]) ?>
              <?php endif; ?>
              <?php // The agent's scan of its own system: its problem, or why it has none (a decision, not an alarm). ?>
              <?php $ownScanProblem = Format::str($site, 'syscan_problem', ''); ?>
              <?php $ownScanOff = Format::str($site, 'syscan_off', ''); ?>
              <?php if ($ownScanProblem !== ''): ?>
                &nbsp;&mdash;&nbsp;
                <span class="badge badge-failed">system scan</span>
                <?= e($ownScanProblem) ?>
              <?php elseif ($ownScanOff !== ''): ?>
                &nbsp;&mdash;&nbsp;
                <span class="badge badge-unknown">system scan: off</span>
                <?= e($ownScanOff) ?>
              <?php elseif (is_array($site['system_scan'] ?? null)): ?>
                &nbsp;&mdash;&nbsp;
                <span class="badge badge-success">system scan</span>
                <?php $ownLast = Format::row($site['system_scan'], 'last'); ?>
                <?= e($ownLast !== [] ? Format::str($ownLast, 'verdict', '') . ' ' . Format::relative(Format::str($ownLast, 'finished_utc', '')) : 'set up, no scan yet') ?>
              <?php endif; ?>
            </td>
          </tr>
        <?php endif; ?>
        <?php
        // Storage is a site's own claim about where it writes, held against the
        // declaration this manager made. It is drawn for every site, reported or
        // not, because "cannot tell" is a fact an operator needs to see — and a
        // row that vanished would read as agreement.
        [$storageTone, $storageBadge, $storageLine, $storageDetail] = $storageText($site);
        ?>
        <tr>
          <td colspan="10" class="muted small">
            <span class="badge badge-<?= e($storageTone) ?>">storage: <?= e($storageBadge) ?></span>
            <?php if ($storageTone === 'failed'): ?>
              <strong><?= e($storageLine) ?></strong>
            <?php else: ?>
              <?= e($storageLine) ?>
            <?php endif; ?>
            <?php if ($storageDetail !== ''): ?>
              <br><span class="muted"><?= e($storageDetail) ?></span>
            <?php endif; ?>
            &nbsp;&mdash;&nbsp;
            <a href="<?= e(url('storage', ['site' => $name]) . '#site-storage') ?>">declare or audit site storage</a>
          </td>
        </tr>
        <?php
        // Production hours and the backup window they leave (the project's design notes),
        // in the site's own time zone: that is the clock its production runs on.
        $window = Format::row($site, 'window');
        $windowSet = Format::toBool($window, 'configured', false);
        $windowZone = Format::str($window, 'timezone', '');
        $windowHours = Format::row($window, 'production');
        $siteTime = static function (string $stamp) use ($windowZone): string {
            if ($stamp === '' || $windowZone === '') {
                return Format::DASH;
            }
            try {
                $moment = new DateTimeImmutable($stamp);
                return $moment->setTimezone(new DateTimeZone($windowZone))->format('D H:i');
            } catch (Exception $badStamp) {
                return Format::DASH;
            }
        };
        $span = Format::row($window, 'window');
        ?>
        <tr id="window-<?= e($name) ?>">
          <td colspan="10" class="muted small">
            <span class="badge badge-<?= $windowSet ? 'success' : 'unknown' ?>">window</span>
            <?php if ($windowSet): ?>
              Production <?= e(Format::str($window, 'describe', '')) ?> (<?= e($windowZone) ?>).
              <?php if ($span !== []): ?>
                <?= Format::toBool($window, 'in_production', false) ? 'Busy now; next' : 'Current' ?>
                backup window <?= e($siteTime(Format::str($span, 'start_utc', ''))) ?>
                &ndash; <?= e($siteTime(Format::str($span, 'end_utc', ''))) ?> site time.
              <?php endif; ?>
            <?php else: ?>
              No production hours set: scheduled backups may start up to 6 hours late.
            <?php endif; ?>
            <?php if ($canSetWindow ?? false): ?>
              <details class="window-edit">
                <summary><?= $windowSet ? 'Change production hours' : 'Set production hours' ?></summary>
                <form method="post" action="<?= e(url('sites.window')) ?>" class="window-form">
                  <input type="hidden" name="_csrf" value="<?= e($csrf ?? '') ?>">
                  <input type="hidden" name="site" value="<?= e($name) ?>">
                  <label>Time zone
                    <?php // One shared list of zones (below the table), not one per site. ?>
                    <input type="text" name="timezone" list="timezone-names" required size="24"
                           value="<?= e($windowZone !== '' ? $windowZone : 'America/New_York') ?>">
                  </label>
                  <div class="window-days">
                    <?php foreach (['mon' => 'Mon', 'tue' => 'Tue', 'wed' => 'Wed', 'thu' => 'Thu', 'fri' => 'Fri', 'sat' => 'Sat', 'sun' => 'Sun'] as $day => $label): ?>
                      <label><?= e($label) ?>
                        <input type="text" name="production_<?= e($day) ?>" size="11" inputmode="numeric"
                               pattern="\s*([01]\d|2[0-3]):[0-5]\d\s*-\s*([01]\d|2[0-4]):[0-5]\d\s*"
                               placeholder="<?= in_array($day, ['sat', 'sun'], true) ? 'none' : '07:00-19:00' ?>"
                               value="<?= e(Format::str($windowHours, $day, '')) ?>">
                      </label>
                    <?php endforeach; ?>
                  </div>
                  <p class="muted small">
                    When the site is busy, in its own time. Leave a day empty when it has no production
                    hours. A backup scheduled outside these hours does not start once production begins;
                    one scheduled inside them (a computer backed up in the day) is left as it is.
                  </p>
                  <button type="submit" name="action" value="save" class="btn btn-primary btn-small">Save</button>
                  <?php if ($windowSet): ?>
                    <button type="submit" name="action" value="clear" class="btn btn-quiet btn-small"
                            formnovalidate>Clear</button>
                  <?php endif; ?>
                </form>
              </details>
            <?php endif; ?>
          </td>
        </tr>
        <?php
        // Only what an agent has not said: one that declines a job is normal (most kinds
        // belong to other hypervisors, and the Jobs form offers only what it accepts), and
        // listing them read as developer text on the install video (2026-11-11, and again
        // on acme-kvm 2026-11-14: "Does not accept: prune cleanup offsite probe survey").
        // null is "has not said", not "cannot": an agent older than its declaration.
        $unsaid = array_keys(array_filter($supports, static fn ($answer): bool => $answer === null));
        ?>
        <?php if ($unsaid !== []): ?>
          <tr>
            <td colspan="10" class="muted small">
              Has not said whether it accepts:
              <?php foreach ($unsaid as $kind): ?>
                <span class="badge badge-unknown"><?= e((string) $kind) ?></span>
              <?php endforeach; ?>
            </td>
          </tr>
        <?php endif; ?>
      </tbody>
      <?php endforeach; ?>
  </table>
  </div>
  <?php include __DIR__ . '/_agent_collapse.php'; ?>

  <?php if ($canSetWindow ?? false): ?>
    <datalist id="timezone-names">
      <?php foreach (($timezones ?? []) as $zone): ?>
        <option value="<?= e($zone) ?>"></option>
      <?php endforeach; ?>
    </datalist>
  <?php endif; ?>

  <p class="muted small">
    <strong>pending</strong>: an agent reports under a name this manager doesn't know; it is
    shown and given no work. <strong>enrolled</strong>: set up, and no report yet.
    <strong>stale</strong>: its reports stopped coming. <strong>frozen</strong>: an
    administrator set it aside; it is kept, not watched. The figures, boot checks and
    schedules are what the agent reports.
  </p>
<?php endif; ?>
