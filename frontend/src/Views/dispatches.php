<?php

/**
 * Jobs handed to agents: what was asked, where it got to, and what came back.
 *
 * The states are the ones docs/MANAGER-AGENT.md defines, and three of them are
 * about *this* side's knowledge rather than the far side's work: `queued` means a
 * job has not been delivered, and `lost`/`expired` mean this appliance no longer
 * knows — which is deliberately not a failure, and is shown as its own thing
 * rather than folded into the failure count.
 *
 * Progress is what a running job last said, with the time it said it: "running"
 * with no detail is a state that has not moved, and the age is the only way to
 * tell that from work in progress.
 *
 * @var array<int, array<string, mixed>> $dispatches
 * @var array<int, array<string, mixed>> $agents
 * @var array<string, mixed> $sending
 * @var array<int, string> $acceptedKinds
 * @var string|null $error
 * @var bool $canDispatch
 * @var string $csrf
 */

use Vmbackup\Format;

// The configured sites, which is where work can be sent: the list comes from the
// same endpoint the Agents page reads, so the two cannot disagree about who exists.
$agentNames = [];
foreach ($agents as $agent) {
    $name = Format::str($agent, 'name', '');
    if ($name !== '') {
        $agentNames[] = $name;
    }
}
sort($agentNames, SORT_NATURAL | SORT_FLAG_CASE);

/** A dispatch state as a badge, keeping "unknown" apart from "failed". */
$badge = static function (string $state): array {
    switch ($state) {
        case 'success':
            return ['badge-success', 'success'];
        case 'failed':
            return ['badge-failed', 'failed'];
        case 'cancelled':
            return ['badge-cancelled', 'cancelled'];
        case 'running':
            return ['badge-running', 'running'];
        case 'claimed':
            return ['badge-running', 'claimed'];
        case 'offered':
            return ['badge-queued', 'accepted'];
        case 'queued':
            return ['badge-queued', 'queued'];
        case 'lost':
            return ['badge-warning', 'lost (not a failure)'];
        case 'expired':
            return ['badge-warning', 'expired (not a failure)'];
        default:
            return ['badge-unknown', $state === '' ? 'unknown' : $state];
    }
};

// What *this manager* can send, in the order the protocol declares them. The form
// offers the intersection with what the chosen agent declares, which is what keeps
// it from offering a job the agent will refuse.
$kinds = ['verify', 'capture', 'bootcheck', 'prune'];
$offered = [];
foreach ($kinds as $kind) {
    if (in_array($kind, $acceptedKinds ?? [], true)) {
        $offered[] = $kind;
    }
}
$sendingRow = is_array($sending ?? null) ? $sending : [];
$sendingName = \Vmbackup\Format::str($sendingRow, 'name', '');
?>

<div class="pagehead">
  <h1>Jobs</h1>
  <p class="sub muted">
    Work sent to the agents (backups, checks, restores), and what each one reported back.
  </p>
</div>

<?php if ($error !== null): ?>
  <div class="banner banner-error">Could not read the job ledger: <?= e($error) ?></div>
<?php endif; ?>

<?php if (!empty($canDispatch)): ?>
  <div class="card">
    <div class="card-head"><h2>Send a job</h2></div>
    <?php if (!$agentNames): ?>
      <p class="muted">
        No agent is set up yet: work goes only to the agents in the <code>sites:</code>
        section of <code>/etc/vmbackup/config.yaml</code>.
      </p>
    <?php else: ?>
      <form method="post" action="<?= e(url('dispatches')) ?>" class="stack-form">
        <input type="hidden" name="_csrf" value="<?= e($csrf) ?>">
        <input type="hidden" name="action" value="send">
        <div class="field">
          <label class="field-label" for="agent">Agent</label>
          <?php /* Changing the agent re-renders the job list below from that agent's own
                   declaration, so the form cannot offer a job it will refuse. */ ?>
          <select id="agent" name="agent" onchange="this.form.submit()">
            <?php foreach ($agentNames as $name): ?>
              <option value="<?= e($name) ?>"<?= $name === $sendingName ? ' selected' : '' ?>>
                <?= e($name) ?>
              </option>
            <?php endforeach; ?>
          </select>
          <noscript><button type="submit" class="btn btn-small">Choose</button></noscript>
        </div>
        <div class="field">
          <label class="field-label" for="kind">Job</label>
          <?php if ($offered === []): ?>
            <select id="kind" name="kind" disabled>
              <option value=""><?= e($sendingName) ?> declares no job kinds</option>
            </select>
            <div class="field-hint">
              It has not said which jobs it accepts (an older agent says nothing), so none is
              offered: that is unknown rather than unable. Update the agent to send it work.
            </div>
          <?php else: ?>
            <select id="kind" name="kind">
              <?php foreach ($offered as $kind): ?>
                <option value="<?= e($kind) ?>"><?= e($kind) ?></option>
              <?php endforeach; ?>
            </select>
            <div class="field-hint">
              What <?= e($sendingName) ?> declares it will accept. Restores start from the
              Restore page, which has its own permission.
            </div>
          <?php endif; ?>
        </div>
        <div class="field">
          <label class="field-label" for="vm">VM</label>
          <input id="vm" name="vm" type="text" required placeholder="the VM the job is about">
        </div>
        <button type="submit" class="btn btn-primary"<?= $offered === [] ? ' disabled' : '' ?>>Send to the agent</button>
      </form>
    <?php endif; ?>
  </div>
<?php endif; ?>

<div class="pagehead-actions">
  <?php if (!empty($canDispatch)): ?>
    <form method="post" action="<?= e(url('dispatches')) ?>" class="inline-form">
      <input type="hidden" name="_csrf" value="<?= e($csrf) ?>">
      <input type="hidden" name="action" value="collect">
      <button type="submit" class="btn">Collect results</button>
    </form>
    <form method="post" action="<?= e(url('dispatches')) ?>" class="inline-form">
      <input type="hidden" name="_csrf" value="<?= e($csrf) ?>">
      <input type="hidden" name="action" value="retry">
      <button type="submit" class="btn btn-quiet">Re-offer undelivered</button>
    </form>
  <?php endif; ?>
</div>

<?php if (!$dispatches): ?>
  <p class="muted">No job has been dispatched yet.</p>
<?php else: ?>
  <div class="table-wrap">
    <table class="grid jobs">
      <thead>
        <tr>
          <th>Job</th>
          <th>Agent</th>
          <th>Kind</th>
          <th>VM</th>
          <th>State</th>
          <th>Sent</th>
          <th>What it last said</th>
        </tr>
      </thead>
      <tbody>
        <?php foreach ($dispatches as $row): ?>
          <?php
          $state = Format::str($row, 'state', '');
          [$badgeClass, $badgeText] = $badge($state);
          $evidence = Format::str($row, 'evidence', '');
          $detail = Format::str($row, 'detail', '');
          $progress = Format::str($row, 'progress', '');
          $progressAt = Format::str($row, 'progress_utc', '');
          $error = Format::str($row, 'error', '');
          // A success that left part of the machine out is its own state.
          $skipped = Format::strings($row, 'skipped');
          if ($state === 'success' && $skipped !== []) {
              [$badgeClass, $badgeText] = ['badge-warning', 'success, skipped something'];
          }
          ?>
          <tr>
            <td><code><?= e(Format::shortId(Format::str($row, 'id', ''), 12)) ?></code></td>
            <td><?= e(Format::str($row, 'agent', '')) ?></td>
            <td><?= e(Format::str($row, 'kind', '')) ?></td>
            <td><?= e(Format::str($row, 'vm', '')) ?></td>
            <td><span class="badge <?= e($badgeClass) ?>"><?= e($badgeText) ?></span></td>
            <td><?= e(Format::timestamp(Format::str($row, 'created_utc', ''))) ?></td>
            <td>
              <?php
              // Backup windows, phase 1: when it had to start by, and its expected size
              // (where it stood in the agent's queue: smallest first).
              $deadline = Format::str($row, 'deadline_utc', '');
              $expected = $row['expected_bytes'] ?? null;
              ?>
              <?php if ($evidence !== ''): ?>
                <?= e($evidence) ?>
                <?php if ($skipped !== []): ?>
                  <div class="sub small">Not in the backup: <?= e(implode('; ', $skipped)) ?></div>
                <?php endif; ?>
                <?php if ($detail !== ''): ?>
                  <div class="sub muted small"><?= e($detail) ?></div>
                <?php endif; ?>
              <?php elseif (in_array($state, ['failed', 'cancelled'], true) && $detail !== ''): ?>
                <?php /* Why it stopped, not what it was doing before it did. */ ?>
                <?= e($detail) ?>
              <?php elseif ($progress !== ''): ?>
                <?= e($progress) ?>
                <?php if ($progressAt !== ''): ?>
                  <div class="sub muted small">at <?= e(Format::timestamp($progressAt)) ?></div>
                <?php endif; ?>
              <?php elseif ($error !== ''): ?>
                <span class="muted"><?= e($error) ?></span>
                <?php if ($state === 'queued'): ?>
                  <div class="sub muted small">
                    not delivered: the manager could not hand it over; the agent never had it
                  </div>
                <?php endif; ?>
              <?php elseif ($state === 'queued'): ?>
                <span class="muted">not delivered yet</span>
              <?php else: ?>
                <span class="muted">&mdash;</span>
              <?php endif; ?>
              <?php if ($deadline !== '' || is_numeric($expected)): ?>
                <div class="sub muted small">
                  <?php if ($deadline !== ''): ?>start by <?= e(Format::timestamp($deadline)) ?><?php endif; ?>
                  <?php if ($deadline !== '' && is_numeric($expected)): ?> &middot; <?php endif; ?>
                  <?php if (is_numeric($expected)): ?>expected <?= e(Format::bytes((float) $expected)) ?><?php endif; ?>
                  <?php if ($state === 'expired'): ?> &middot; not started: the deadline had passed<?php endif; ?>
                </div>
              <?php endif; ?>
            </td>
          </tr>
        <?php endforeach; ?>
      </tbody>
    </table>
  </div>

  <p class="muted small">
    <strong>queued</strong>: not delivered yet, and the error says why.
    <strong>accepted</strong>: the agent has it and hasn't started.
    <strong>lost</strong> / <strong>expired</strong>: the manager lost track of it, or it was not
    started in time. That isn't a failed backup. What a job reports is the agent's own account.
  </p>
<?php endif; ?>
