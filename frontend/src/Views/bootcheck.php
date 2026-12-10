<?php

/**
 * Boot checks: which backups have been proved to come up.
 *
 * Every check is a site's: its agent restores the newest backup into a
 * throwaway machine on its own hypervisor and boots it. Since 2026-10-21 the
 * manager runs none itself (TODO P27); this page asks a site's agent for one and
 * shows what each site reports.
 *
 * @var array<int, array<string, mixed>> $sites
 * @var string $selectedSite
 * @var array<int, string> $siteVmNames
 * @var bool $siteAcceptsCheck
 * @var bool $canStart
 * @var string $csrf
 */

$selectedSite = (string) ($selectedSite ?? '');
$sites = is_array($sites ?? null) ? $sites : [];
$siteVmNames = is_array($siteVmNames ?? null) ? $siteVmNames : [];
$siteAcceptsCheck = (bool) ($siteAcceptsCheck ?? false);

// The site the form is showing. Found by name so the row can be re-read when the
// agent's declaration is needed.
$siteRow = null;
foreach (($sites ?? []) as $candidate) {
    if (\Vmbackup\Format::str($candidate, 'name', '') === ($selectedSite ?? '')) {
        $siteRow = $candidate;
        break;
    }
}

/** A verdict as a badge. Anything unrecognised is shown as itself, never as a pass. */
$badge = static function (string $status): array {
    switch ($status) {
        case 'passed':
            return ['badge-success', 'booted'];
        case 'failed':
            return ['badge-failed', 'did not boot'];
        case 'inconclusive':
            return ['badge-warning', 'inconclusive'];
        case 'unprovable':
            return ['badge-warning', 'cannot be checked'];
        case 'running':
            return ['badge-running', 'running'];
        case 'cancelled':
            return ['badge-cancelled', 'cancelled'];
        default:
            return ['badge-unknown', $status === '' ? 'unknown' : $status];
    }
};
?>

<div class="pagehead">
  <h1>Boot checks</h1>
  <p class="sub muted">
    Integrity verification proves the bytes are the bytes. It cannot say the machine
    comes up &mdash; and coming up is what a backup is for. A site's agent restores the
    newest backup into a throwaway VM, powers it on with its network adapters
    <strong>disconnected</strong>, and waits for the guest to answer through the
    hypervisor rather than over the network, so a restored machine never reaches
    production. A guest that never answers is <em>inconclusive</em>, which is not a pass.
  </p>
</div>

<?php if (!empty($canStart) && $selectedSite !== ''): ?>
  <section class="card">
    <h2>Check a VM now</h2>
    <form method="post" action="<?= e(url('bootcheck')) ?>" class="filter-form">
      <input type="hidden" name="_csrf" value="<?= e($csrf) ?>">

      <label class="field">
        <span class="field-label">Where</span>
        <?php /* Changing this re-renders the form for that site: the VM list below is the
                 VMs *that* machine holds a backup for, and for a remote site the only
                 honest action is to ask its agent. */ ?>
        <select name="site" onchange="this.form.submit()">
          <?php foreach ($sites as $siteOption): ?>
            <?php $optionName = \Vmbackup\Format::str($siteOption, 'name', ''); ?>
            <?php if ($optionName === '' || !\Vmbackup\Format::toBool($siteOption, 'reported', false)) { continue; } ?>
            <option value="<?= e($optionName) ?>"<?= $selectedSite === $optionName ? ' selected' : '' ?>>
              <?= e($optionName) ?> (<?= e(\Vmbackup\Format::str($siteOption, 'hypervisor', 'unknown')) ?>)
            </option>
          <?php endforeach; ?>
        </select>
        <noscript><button type="submit" class="btn btn-small">Choose</button></noscript>
      </label>

      <label class="field">
        <span class="field-label">Virtual machine</span>
          <?php if ($siteVmNames === []): ?>
            <select name="vm" disabled>
              <option value=""><?= e($selectedSite) ?> reports no VMs</option>
            </select>
            <span class="muted small">
              Its latest report lists no VMs, so there is nothing there to check yet.
            </span>
          <?php else: ?>
            <select name="vm" required<?= $siteAcceptsCheck ? '' : ' disabled' ?>>
              <option value="" selected>Choose a virtual machine&hellip;</option>
              <?php foreach ($siteVmNames as $vmName): ?>
                <option value="<?= e($vmName) ?>"><?= e($vmName) ?></option>
              <?php endforeach; ?>
            </select>
            <span class="muted small">
              The VMs <?= e($selectedSite) ?> reports holding images for &mdash; this appliance
              cannot see that repository, so the site's own report is the only list there is.
            </span>
          <?php endif; ?>
      </label>

        <?php if ($siteAcceptsCheck): ?>
          <p>
            <button type="submit" class="btn btn-primary">Ask <?= e($selectedSite) ?> to check it</button>
          </p>
          <p class="muted small">
            The check runs on the agent, against its own repository, on its own hypervisor. It
            comes back as a job on the Jobs page, and its verdict arrives in the
            site's next report. The restore point, the scratch datastore and the timeout are
            the agent's own decisions — this appliance does not get to make them.
          </p>
        <?php else: ?>
          <p>
            <button type="submit" class="btn" disabled>Ask <?= e($selectedSite) ?> to check it</button>
          </p>
          <p class="muted small">
            <strong><?= e($selectedSite) ?></strong> does not accept boot-check jobs: it
            declares
            <?php $declared = $siteRow ? \Vmbackup\Format::strings($siteRow, 'job_kinds') : []; ?>
            <?= $declared ? e(implode(', ', $declared)) : 'no job kinds' ?>.
            Its own checks are reported below &mdash; the agent runs them on its own timer.
          </p>
        <?php endif; ?>
    </form>
  </section>
<?php endif; ?>

<?php
// The sites' own verdicts. A site runs its own boot checks against its own
// repository — the appliance cannot see those bytes and never will — so every
// line here is the site's claim, with the age of the report it arrived in.
$sitesWithChecks = [];
foreach (($sites ?? []) as $site) {
    $name = \Vmbackup\Format::str($site, 'name', '');
    if ($name === '') {
        continue;
    }
    $sitesWithChecks[] = $site;
}
?>
<?php if ($sitesWithChecks): ?>
<section class="card">
  <h2>What the remote sites report</h2>
  <p class="sub muted">
    Each site checks the images it holds and says what it found. These are its own claims,
    made on the far side and carried here in its report; this appliance cannot verify them
    any more than it can see the bytes. A verdict on identical content answers for the image
    a site is <em>holding</em>, which is why a run captured since the last check still counts
    as proved when the digest has not changed.
  </p>
  <?php foreach ($sitesWithChecks as $site): ?>
    <?php
    $name = \Vmbackup\Format::str($site, 'name', '');
    $tally = \Vmbackup\Format::row($site, 'bootchecks');
    $verdicts = \Vmbackup\Format::rows($tally, 'vms');
    $checked = (int) ($tally['checked'] ?? -1);
    $failed = (int) ($tally['failed'] ?? -1);
    $unproved = (int) ($tally['unproved_newest'] ?? -1);
    [$siteBadge, $siteText] = $failed > 0
        ? ['badge-failed', $failed . ' image(s) did not boot']
        : ($checked < 0
            ? ['badge-unknown', 'this agent does not report boot checks']
            : ($unproved > 0
                ? ['badge-warning', $checked . ' checked, ' . $unproved . ' held image(s) unproved']
                : ['badge-success', 'every held image is proved']));
    ?>
    <h3>
      <?= e($name) ?>
      <span class="badge <?= e($siteBadge) ?>"><?= e($siteText) ?></span>
    </h3>
    <?php if (!$verdicts): ?>
      <p class="muted">It reports no verdicts per VM.</p>
    <?php else: ?>
      <div class="table-wrap">
        <table class="grid">
          <thead>
            <tr>
              <th>VM</th>
              <th>Verdict</th>
              <th>Evidence</th>
              <th>Run checked</th>
              <th>When</th>
            </tr>
          </thead>
          <tbody>
            <?php foreach ($verdicts as $verdict): ?>
              <?php
              $status = \Vmbackup\Format::str($verdict, 'status', '');
              [$rowBadge, $rowText] = $badge($status);
              $proves = !empty($verdict['proves_held_image']);
              $age = (int) ($verdict['age_seconds'] ?? -1);
              ?>
              <tr>
                <td><?= e(\Vmbackup\Format::str($verdict, 'name')) ?></td>
                <td>
                  <span class="badge <?= e($rowBadge) ?>"><?= e($rowText) ?></span>
                  <?php if ($status === 'passed' && !$proves): ?>
                    <div class="sub muted small">
                      proved an earlier image, not the one it holds now
                    </div>
                  <?php endif; ?>
                </td>
                <td><?= e(\Vmbackup\Format::str($verdict, 'evidence', '')) ?></td>
                <td><code class="small"><?= e(\Vmbackup\Format::str($verdict, 'run', '')) ?></code></td>
                <td>
                  <?php if ($age < 0): ?>
                    <span class="muted">never</span>
                  <?php else: ?>
                    <?= e(\Vmbackup\Format::relative(\Vmbackup\Format::str($verdict, 'checked_utc', ''))) ?>
                  <?php endif; ?>
                </td>
              </tr>
            <?php endforeach; ?>
          </tbody>
        </table>
      </div>
    <?php endif; ?>
  <?php endforeach; ?>
</section>
<?php endif; ?>

