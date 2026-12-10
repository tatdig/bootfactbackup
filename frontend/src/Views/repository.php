<?php

/**
 * Repository: GET index.php?r=repository.
 *
 * Every backup lives on its site's own repository, held by that site's agent:
 * since 2026-10-21 the manager backs up and restores nothing itself (TODO P27),
 * so this page is each site's report of what it holds, and the record of
 * backups removed on purpose. A restore starts from Restore (a site's agent).
 *
 * @var array<int, array<string, mixed>> $sites
 * @var array<int, array<string, mixed>> $removals
 * @var string|null $error
 */
?>
<div class="pagehead">
  <h1>Repository</h1>
  <div class="pagehead-actions">
    <a class="btn btn-primary" href="<?= e(url('restore.agent')) ?>">Restore&hellip;</a>
    <a class="btn btn-quiet" href="<?= e(url('repository')) ?>">Reload</a>
  </div>
</div>

<div class="banner banner-info">
  Each site keeps its backups on its own repository, and its agent backs up and
  restores them. Below is what each site reports it holds.
</div>

<?php if (($error ?? null) !== null): ?>
  <div class="banner banner-error banner-prominent">
    <strong>Could not load the sites.</strong>
    <div class="banner-detail"><?= e((string) $error) ?></div>
  </div>
<?php elseif (($sites ?? []) === []): ?>
  <section class="card"><p class="muted">No sites are configured.</p></section>
<?php endif; ?>

<?php
// The sites, each behind its own record.
if (($sites ?? []) !== []):
?>
  <?php // A link to one site (the Schedules page links an agent's VM here) opens its record. ?>
  <script>
    document.addEventListener('DOMContentLoaded', function () {
      var id = decodeURIComponent(location.hash.slice(1));
      var el = id && document.getElementById(id);
      if (el && el.tagName === 'DETAILS') { el.open = true; el.scrollIntoView(); }
    });
  </script>
  <?php foreach ($sites as $site): ?>
    <?php
    $siteName = \Vmbackup\Format::str($site, 'name', '');
    $siteRecords = \Vmbackup\Format::rows($site, 'vm_records');
    $siteState = \Vmbackup\Format::str($site, 'state', '');
    $reported = \Vmbackup\Format::toBool($site, 'reported', false);
    $siteRuns = 0;
    $siteStored = 0;
    $latestRun = '';
    foreach ($siteRecords as $record) {
        $siteRuns += (int) ($record['runs'] ?? 0);
        $siteStored += (int) ($record['stored_bytes'] ?? 0);
        $newest = (string) ($record['newest_utc'] ?? '');
        if ($newest !== '' && $newest > $latestRun) {
            $latestRun = $newest;
        }
    }
    [$stateClass, $stateText] = match ($siteState) {
        'active' => ['badge-success', 'active'],
        'degraded' => ['badge-degraded', 'degraded'],
        'stale' => ['badge-failed', 'stale'],
        'pending' => ['badge-pending', 'pending'],
        '' => ['badge-unknown', 'unknown'],
        default => ['badge-unknown', $siteState],
    };
    ?>
    <details class="card site-group" id="site-<?= e($siteName) ?>">
      <summary class="site-summary">
        <span class="site-name"><?= e($siteName) ?></span>
        <span class="badge <?= e($stateClass) ?>"><?= e($stateText) ?></span>
        <span class="muted small">
          <?= e(\Vmbackup\Format::str($site, 'hypervisor', 'unknown hypervisor')) ?>
          &middot; <?= e((string) count($siteRecords)) ?>
          <?= count($siteRecords) === 1 ? 'VM' : 'VMs' ?>
          &middot; <?= e((string) $siteRuns) ?> run(s)
          &middot; <?= e(\Vmbackup\Format::bytes($siteStored)) ?> stored
          <?php if ($latestRun !== ''): ?>
            &middot; newest <?= e(\Vmbackup\Format::timestamp($latestRun)) ?>
          <?php endif; ?>
          <?php if (!$reported): ?>
            &middot; <em>this site has never reported</em>
          <?php endif; ?>
        </span>
      </summary>
      <?php if (!$reported): ?>
        <p class="muted">
          It is configured, and it has never reported, so this appliance knows nothing about
          its repository &mdash; not even that it holds no backups.
        </p>
      <?php elseif ($siteRecords === []): ?>
        <p class="muted">Its latest report lists no VMs.</p>
      <?php else: ?>
        <p class="muted small">
          The site's own report of its own repository. The appliance cannot see those bytes, so
          these are claims with an age rather than measurements &mdash; and the report carries
          one entry per VM, not per run, so there is no per-run history here to show.
        </p>
        <div class="table-wrap">
          <table class="grid">
            <thead>
              <tr>
                <th>VM</th>
                <th class="num">Runs</th>
                <th class="num">Stored</th>
                <th>Newest backup</th>
                <th>Newest digest</th>
                <th>Proved</th>
              </tr>
            </thead>
            <tbody>
              <?php foreach ($siteRecords as $record): ?>
                <?php
                $boot = (string) ($record['boot_status'] ?? '');
                $proves = !empty($record['proves_held_image']);
                [$bootClass, $bootText] = match ($boot) {
                    'passed' => ['badge-success', 'booted'],
                    'failed' => ['badge-failed', 'did not boot'],
                    'inconclusive' => ['badge-warning', 'inconclusive'],
                    'unprovable' => ['badge-warning', 'cannot be checked'],
                    'never' => ['badge-unknown', 'never checked'],
                    '' => ['badge-unknown', 'unknown'],
                    default => ['badge-unknown', $boot],
                };
                ?>
                <tr>
                  <td>
                    <?= e(\Vmbackup\Format::str($record, 'name', '')) ?>
                    <?php if (!empty($record['never_captured'])): ?>
                      <span class="badge badge-failed">never captured</span>
                    <?php elseif (!empty($record['overdue'])): ?>
                      <span class="badge badge-warning">overdue</span>
                    <?php endif; ?>
                  </td>
                  <td class="num"><?= (int) ($record['runs'] ?? 0) ?></td>
                  <td class="num"><?= e(\Vmbackup\Format::bytes($record['stored_bytes'] ?? null)) ?></td>
                  <td><?= e(\Vmbackup\Format::timestamp(\Vmbackup\Format::str($record, 'newest_utc', ''))) ?></td>
                  <td>
                    <code class="small"><?= e(\Vmbackup\Format::shortSha(\Vmbackup\Format::str($record, 'newest_digest', ''))) ?></code>
                  </td>
                  <td>
                    <?php
                    $assured = is_array(($record['facts'] ?? [])['assurance'] ?? null) ? $record['facts']['assurance'] : null;
                    if ($assured !== null):
                        $level = (string) ($assured['level'] ?? '');
                        [$levelClass, $levelText] = match ($level) {
                            'green' => ['badge-success', '● all proved'],
                            'red' => ['badge-failed', '● failed'],
                            'grey' => ['badge-unknown', '● not proved yet'],
                            default => ['badge-warning', '● partly proved'],
                        };
                        $why = array_merge(
                            array_map('strval', is_array($assured['failed'] ?? null) ? $assured['failed'] : []),
                            array_map('strval', is_array($assured['missing'] ?? null) ? $assured['missing'] : [])
                        );
                        $levelTitle = $level === 'green' ? 'Every check that applies was done and passed' : implode('; ', $why);
                    ?>
                      <span class="badge <?= e($levelClass) ?> assurance" title="<?= e($levelTitle) ?>"><?= e($levelText) ?></span>
                    <?php endif; ?>
                    <span class="badge <?= e($bootClass) ?>" title="The boot check: a copy started with no network"><?= e(($boot === 'passed' ? '✓ ' : ($boot === 'failed' ? '✗ ' : '')) . $bootText) ?></span>
                    <?php
                    $facts = is_array($record['facts'] ?? null) ? $record['facts'] : [];
                    $day = static fn (string $utc): string => $utc === '' ? '' : substr($utc, 0, 10);
                    $scan = is_array($facts['scan'] ?? null) ? $facts['scan'] : null;
                    $reread = is_array($facts['reread'] ?? null) ? $facts['reread'] : null;
                    $offsite = is_array($facts['offsite'] ?? null) ? $facts['offsite'] : null;
                    $kept = is_array($facts['kept'] ?? null) ? $facts['kept'] : null;
                    if ($scan === null) {
                        [$scanClass, $scanText, $scanTitle] = ['badge-unknown', '– not scanned', 'No malware scan of this machine has reached the manager (the Operator Desktop scans)'];
                    } else {
                        $verdict = (string) ($scan['verdict'] ?? '');
                        [$scanClass, $scanText] = match ($verdict) {
                            'clean' => ['badge-success', '✓ clean'],
                            'infected' => ['badge-failed', '✗ infected'],
                            default => ['badge-warning', $verdict === '' ? 'scan unknown' : $verdict],
                        };
                        $scanTitle = 'Malware scan of the backup ' . (string) ($scan['run'] ?? '') . ', ' . $day((string) ($scan['scanned_utc'] ?? ''))
                            . (empty($scan['newest']) ? ': not the newest backup yet' : '')
                            . ($verdict !== 'clean' && (string) ($scan['detail'] ?? '') !== '' ? '. ' . (string) $scan['detail'] : '');
                        if (empty($scan['newest']) && $verdict === 'clean') {
                            $scanClass = 'badge-unknown';
                        }
                    }
                    ?>
                    <span class="badge <?= e($scanClass) ?>" title="<?= e($scanTitle) ?>"><?= e($scanText) ?></span>
                    <?php if ($reread === null): ?>
                      <span class="badge badge-unknown" title="The integrity sweep has not finished a pass over this repository yet">– not re-read</span>
                    <?php elseif (($reread['state'] ?? '') === 'bad'): ?>
                      <span class="badge badge-failed" title="<?= e('The integrity sweep of ' . $day((string) ($reread['finished_utc'] ?? '')) . ': ' . (string) ($reread['detail'] ?? '')) ?>">✗ re-read failed</span>
                    <?php elseif (empty($reread['newest'])): ?>
                      <span class="badge badge-unknown" title="<?= e('The last integrity sweep (' . $day((string) ($reread['finished_utc'] ?? '')) . ') began before the newest backup was taken; the next one re-reads it') ?>">– newest not re-read yet</span>
                    <?php else: ?>
                      <span class="badge badge-success" title="<?= e('Every stored backup re-read against its digests, ' . $day((string) ($reread['finished_utc'] ?? ''))) ?>">✓ re-read</span>
                    <?php endif; ?>
                    <?php if ($offsite !== null): ?>
                      <?php $until = $day((string) ($offsite['locked_until'] ?? '')); ?>
                      <?php $older = empty($offsite['newest']); ?>
                      <span class="badge <?= $older ? 'badge-unknown' : 'badge-success' ?>" title="<?= e('The newest offsite copy, ' . (string) ($offsite['run'] ?? '') . ', uploaded ' . $day((string) ($offsite['copied_utc'] ?? '')) . ': encrypted before it left, and locked' . ($older ? '. It is of an older backup: the newest is not offsite yet' : '')) ?>">🔒 sealed<?= $older ? ' (an older backup)' : '' ?><?= $until !== '' ? e(', locked to ' . $until) : '' ?></span>
                    <?php endif; ?>
                    <?php if ($kept !== null): ?>
                      <span class="badge badge-success" title="<?= e('Retention keeps this backup whatever its count says: the newest one proved (' . (string) ($kept['proof'] ?? '') . ')') ?>">★ kept <?= e($day((string) ($kept['created_utc'] ?? ''))) ?></span>
                    <?php endif; ?>
                    <?php if ($boot === 'passed' && !$proves): ?>
                      <div class="sub muted small">an earlier image, not the one it holds</div>
                    <?php elseif ($boot === 'unprovable'): ?>
                      <div class="sub muted small">the reason is on Boot checks</div>
                    <?php endif; ?>
                  </td>
                </tr>
              <?php endforeach; ?>
            </tbody>
          </table>
        </div>
      <?php endif; ?>
    </details>
  <?php endforeach; ?>
<?php endif; ?>

<?php // A removal is recorded so a planned prune and a disappearance can be
      // told apart. This is where that record is actually seen, rather than
      // requiring somebody to read the database. ?>
<?php if (($removals ?? []) !== []): ?>
  <details class="card removals">
    <summary>Recently removed (<?= e((string) count($removals)) ?>)</summary>
    <p class="muted small">
      Backups removed on purpose. Retention prunes to keep the newest chains;
      an operator deletion is attributed to the name that asked for it.
      Anything that disappears <em>without</em> an entry here is the case worth
      investigating &mdash; <code>vmbackup verify</code> reports it as missing.
    </p>
    <div class="table-wrap">
      <table class="grid">
        <thead>
          <tr>
            <th>Removed</th>
            <th>VM</th>
            <th>Backup</th>
            <th>Reason</th>
            <th>By</th>
            <th title="Space returned to the filesystem: the allocated size, not the size of the guest's disk">Freed</th>
          </tr>
        </thead>
        <tbody>
          <?php foreach ($removals as $removal): ?>
            <?php
            $removalVm = \Vmbackup\Format::str($removal, 'vm', '');
            $removalJob = \Vmbackup\Format::str($removal, 'job_id', '');
            $reason = \Vmbackup\Format::str($removal, 'removed_reason', '');
            $by = \Vmbackup\Format::str($removal, 'removed_by', '');
            // Space actually freed, which is the allocated size. Rows removed
            // before this was recorded show a dash rather than a zero, because
            // "we did not measure it" and "it freed nothing" are different.
            $size = \Vmbackup\Format::bytes($removal['removed_bytes'] ?? null, '');
            ?>
            <tr>
              <td><?= e(\Vmbackup\Format::timestamp($removal['removed_utc'] ?? null)) ?></td>
              <td>
                <?php if ($removalVm !== ''): ?>
                  <a href="<?= e(url('repository', ['vm' => $removalVm])) ?>"><?= e($removalVm) ?></a>
                <?php else: ?>
                  <?= e(\Vmbackup\Format::DASH) ?>
                <?php endif; ?>
              </td>
              <td>
                <span class="muted small"><?= e(\Vmbackup\Format::timestamp($removal['backup_created_utc'] ?? null)) ?></span>
                <div class="sub muted"><code title="<?= e($removalJob) ?>"><?= e(\Vmbackup\Format::shortId($removalJob)) ?></code> disk <?= e(\Vmbackup\Format::str($removal, 'disk_key', '')) ?></div>
              </td>
              <td>
                <span class="badge <?= $reason === 'retention' ? 'badge-unknown' : 'badge-cancelled' ?>"><?= e($reason !== '' ? $reason : 'unrecorded') ?></span>
              </td>
              <td><?= e($by !== '' ? $by : \Vmbackup\Format::DASH) ?></td>
              <td><?= $size !== '' ? e($size) : e(\Vmbackup\Format::DASH) ?></td>
            </tr>
          <?php endforeach; ?>
        </tbody>
      </table>
    </div>
  </details>
<?php endif; ?>
