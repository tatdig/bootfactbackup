<?php

/**
 * Storage: where each agent writes its backups (its declared location, and what
 * its own report says), and the NAS snapshots that make those shares
 * recoverable. The manager backs up no machines (TODO P27); the share for its
 * own backup is chosen on Settings, beside the appliance backup.
 *
 * @var bool $canManageStorage
 * @var string $csrf
 */

$canManage = !empty($canManageStorage);
?>

<div class="pagehead">
  <h1>Storage</h1>
</div>
<p class="muted small">
  Where each agent writes its backups, and the NAS snapshots that keep those shares
  recoverable. Where the manager keeps its own backup is on
  <a href="<?= e(url('settings')) ?>#backup-target">Settings</a>.
</p>


<?php
// ---------------------------------------------------------------------------
// Site storage. The appliance cannot see a remote site's share, so a
// *declaration* here is a request to that site and the site's own report is the
// only evidence of where it actually writes. The two are held side by side and
// never merged: a mismatch is the drift this section exists to expose, and
// "cannot tell" (no declaration yet, or no report since one) is its own answer
// rather than a quiet success.
// ---------------------------------------------------------------------------
$siteList = is_array($sites ?? null) ? $sites : [];
$storageBySite = is_array($siteStorage ?? null) ? $siteStorage : [];
$storageErrors = is_array($siteStorageErrors ?? null) ? $siteStorageErrors : [];
$selected = is_string($selectedSite ?? null) ? $selectedSite : '';

/** "host:/export, mounted at /mnt/backup, root /mnt/backup/agents/desk". */
$where = static function (array $block): string {
    $parts = [];
    $nas = \Vmbackup\Format::str($block, 'nas', '');
    $mount = \Vmbackup\Format::str($block, 'mount', '');
    $root = \Vmbackup\Format::str($block, 'root', '');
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

/** The three-valued match as a badge. "Cannot tell" is never rendered as a match. */
$matchBadge = static function (mixed $match): array {
    if ($match === true) {
        return ['badge-success', 'match'];
    }
    if ($match === false) {
        return ['badge-failed', 'mismatch'];
    }
    return ['badge-unknown', 'cannot tell'];
};

/** Declaration state as a badge; a failed move is the row worth reading. */
$declarationBadge = static function (string $state): array {
    return match ($state) {
        'confirmed' => ['badge-success', 'confirmed'],
        'declared' => ['badge-queued', 'declared'],
        'failed' => ['badge-failed', 'failed'],
        default => ['badge-unknown', $state === '' ? 'unknown' : $state],
    };
};

$siteRows = [];
foreach ($siteList as $site) {
    // Only a configured site can be declared to: the API refuses a name it does
    // not hold, so offering the form for a stranger would be an offer to fail.
    if (!\Vmbackup\Format::toBool($site, 'admitted', true)) {
        continue;
    }
    $name = \Vmbackup\Format::str($site, 'name', '');
    if ($name === '') {
        continue;
    }
    // The per-site endpoint carries the history and the current declaration's
    // own state; the list's storage_status is the fallback when it was not read.
    $detail = is_array($storageBySite[$name] ?? null) ? $storageBySite[$name] : [];
    $status = $detail !== [] ? $detail : \Vmbackup\Format::row($site, 'storage_status');
    $siteRows[] = [
        'name' => $name,
        'error' => $storageErrors[$name] ?? null,
        'declared' => \Vmbackup\Format::row($status, 'declared'),
        'in_effect' => \Vmbackup\Format::row($status, 'in_effect'),
        'match' => $status['match'] ?? null,
        'differs' => \Vmbackup\Format::strings($status, 'differs'),
        'note' => \Vmbackup\Format::str($status, 'note', ''),
        'state' => \Vmbackup\Format::str($status, 'state', ''),
        'job_id' => \Vmbackup\Format::str($status, 'job_id', ''),
        'history' => \Vmbackup\Format::rows($detail, 'history'),
    ];
}
?>

<?php
// Snapshots the NAS itself takes of every backup dataset. An NFS client - an
// agent, or a mistake - cannot delete them, so they are what makes a deleted or
// encrypted backup share recoverable; this says whether each one is being taken.
$nas = is_array($nasSnapshots ?? null) ? $nasSnapshots : [];
$nasRows = \Vmbackup\Format::rows($nas, 'datasets');
?>
<section class="card" id="nas-snapshots">
  <div class="card-head">
    <h2>NAS snapshots of the backup shares</h2>
  </div>
  <?php if (isset($nas['error'])): ?>
    <p class="muted">Could not load them: <?= e((string) $nas['error']) ?></p>
  <?php elseif (!\Vmbackup\Format::toBool($nas, 'configured', false)): ?>
    <p class="muted">No NAS is watched yet (<code>nas_snapshots</code> in config.yaml). Until one is, nobody is
      told if a backup share loses its snapshots.</p>
  <?php else: ?>
    <div class="table-wrap">
      <table class="grid">
        <thead>
          <tr><th>NAS</th><th>Dataset</th><th>Snapshot task</th><th class="num">Snapshots</th><th>Newest</th><th>Status</th></tr>
        </thead>
        <tbody>
          <?php foreach ($nasRows as $row): ?>
            <?php
            $problem = \Vmbackup\Format::str($row, 'problem', '');
            $checked = \Vmbackup\Format::toBool($row, 'checked', false);
            $tasks = \Vmbackup\Format::rows($row, 'tasks');
            ?>
            <tr>
              <td><?= e(\Vmbackup\Format::str($row, 'nas', '')) ?></td>
              <td><code><?= e(\Vmbackup\Format::str($row, 'dataset', '')) ?></code></td>
              <td>
                <?php if ($tasks === []): ?>
                  <span class="muted">none</span>
                <?php endif; ?>
                <?php foreach ($tasks as $task): ?>
                  <div><?= e(\Vmbackup\Format::str($task, 'schedule', '')) ?>, kept <?= e(\Vmbackup\Format::str($task, 'lifetime', '')) ?>
                    <?php if (!\Vmbackup\Format::toBool($task, 'enabled', true)): ?><span class="badge badge-cancelled">disabled</span><?php endif; ?>
                    <?php if (\Vmbackup\Format::str($task, 'last_run_utc', '') !== ''): ?>
                      <div class="sub muted small">last run <?= e(\Vmbackup\Format::relative(\Vmbackup\Format::str($task, 'last_run_utc', ''))) ?>
                        <?= \Vmbackup\Format::str($task, 'state', '') === 'ERROR' ? ' &mdash; failed' : '' ?></div>
                    <?php endif; ?>
                  </div>
                <?php endforeach; ?>
              </td>
              <td class="num"><?= e((string) (int) ($row['snapshots'] ?? 0)) ?></td>
              <td>
                <?php if (\Vmbackup\Format::str($row, 'newest_utc', '') !== ''): ?>
                  <?= e(\Vmbackup\Format::timestamp(\Vmbackup\Format::str($row, 'newest_utc', ''))) ?>
                  <div class="sub muted small"><?= e(\Vmbackup\Format::relative(\Vmbackup\Format::str($row, 'newest_utc', ''))) ?></div>
                <?php else: ?>
                  <span class="muted"><?= e(\Vmbackup\Format::DASH) ?></span>
                <?php endif; ?>
              </td>
              <td>
                <?php if (!$checked): ?>
                  <span class="badge badge-unknown">not checked</span>
                  <div class="sub muted small"><?= e($problem) ?></div>
                <?php elseif ($problem !== ''): ?>
                  <span class="badge badge-failed">no recent snapshot</span>
                  <div class="sub small"><?= e($problem) ?></div>
                <?php else: ?>
                  <span class="badge badge-success">ok</span>
                <?php endif; ?>
              </td>
            </tr>
          <?php endforeach; ?>
        </tbody>
      </table>
    </div>
    <p class="muted small">Asked once an hour, read-only, with each NAS's certificate pinned. A dataset is flagged
      when no enabled snapshot task covers it, its task's last run failed, or its newest snapshot is older than
      <?= e((string) (int) ($nas['max_age_hours'] ?? 26)) ?> hours.</p>
  <?php endif; ?>
</section>

<section class="card" id="site-storage">
  <div class="card-head">
    <h2>Site storage</h2>
  </div>
  <p class="muted small">
    A remote site backs up into its own repository, and this appliance cannot see that
    share. So a <em>declaration</em> here is a request to the site, and what the site
    <em>reports</em> is the only evidence of where it really writes. The two are shown
    side by side: a site writing somewhere other than declared is flagged, and
    &ldquo;cannot tell&rdquo; &mdash; no declaration yet, or no report since one &mdash; is
    its own answer rather than a quiet success.
  </p>

  <?php if (($sitesError ?? null) !== null): ?>
    <div class="banner banner-error">
      Could not read the site registry: <?= e($sitesError) ?>
    </div>
  <?php endif; ?>

  <?php if ($siteRows === [] && ($sitesError ?? null) === null): ?>
    <p class="muted">
      No agent is configured, so there is no site storage to declare. Add a
      <code>sites:</code> section to <code>/etc/vmbackup/config.yaml</code> first &mdash;
      the configuration is the allow-list, and a site this appliance does not hold cannot
      be declared to.
    </p>
  <?php else: ?>
    <div class="table-wrap">
    <table class="grid">
      <thead>
        <tr>
          <th>Site</th>
          <th>Declared</th>
          <th>In effect</th>
          <th>Status</th>
          <th>Current declaration</th>
        </tr>
      </thead>
      <tbody>
        <?php foreach ($siteRows as $row): ?>
          <?php [$matchClass, $matchText] = $matchBadge($row['match']); ?>
          <tr>
            <td><strong><?= e($row['name']) ?></strong></td>
            <td>
              <?php if ($row['declared'] === []): ?>
                <span class="muted">not declared</span>
              <?php else: ?>
                <?= e($where($row['declared'])) ?>
              <?php endif; ?>
            </td>
            <td>
              <?php if ($row['in_effect'] === []): ?>
                <span class="muted">not reported</span>
              <?php else: ?>
                <?= e($where($row['in_effect'])) ?>
              <?php endif; ?>
            </td>
            <td>
              <span class="badge <?= e($matchClass) ?>"><?= e($matchText) ?></span>
              <?php if ($row['note'] !== ''): ?>
                <div class="sub muted"><?= e($row['note']) ?></div>
              <?php endif; ?>
              <?php if ($row['match'] === false && $row['differs'] !== []): ?>
                <div class="sub"><strong>differs:</strong> <?= e(implode(', ', $row['differs'])) ?></div>
              <?php endif; ?>
            </td>
            <td>
              <?php if ($row['state'] === ''): ?>
                <span class="muted">none</span>
              <?php else: ?>
                <?php [$declClass, $declText] = $declarationBadge($row['state']); ?>
                <span class="badge <?= e($declClass) ?>"><?= e($declText) ?></span>
                <?php if ($row['job_id'] !== ''): ?>
                  <div class="sub muted">job <code><?= e($row['job_id']) ?></code></div>
                <?php endif; ?>
              <?php endif; ?>
            </td>
          </tr>
          <?php if ($row['error'] !== null): ?>
            <tr>
              <td colspan="5" class="muted small">
                Could not read this site&rsquo;s declaration history:
                <?= e((string) $row['error']) ?>
              </td>
            </tr>
          <?php endif; ?>
        <?php endforeach; ?>
      </tbody>
    </table>
    </div>

    <?php if (!$canManage): ?>
      <p class="muted">
        Declaring storage for a site needs the <code>storage.manage</code> permission,
        which this account does not have. The declarations and their history are shown
        so you can see what the sites are doing.
      </p>
    <?php else: ?>
      <h3>Declare a location</h3>
      <p class="muted small">
        This moves nothing from here: the declaration is recorded, and the site is asked
        to move its own repository. The backend refuses a malformed location, an unknown
        site or a delivery it could not make, and its reason is shown rather than guessed
        at. Nothing changes at the site until the agent confirms the move.
      </p>
      <form method="post" action="<?= e(url('storage')) ?>" class="stack-form">
        <input type="hidden" name="_csrf" value="<?= e($csrf) ?>">
        <input type="hidden" name="action" value="declare-site">
        <div class="field">
          <label class="field-label" for="site-storage-site">Site</label>
          <select id="site-storage-site" name="site">
            <?php foreach ($siteRows as $row): ?>
              <option value="<?= e($row['name']) ?>"<?= $row['name'] === $selected ? ' selected' : '' ?>>
                <?= e($row['name']) ?>
              </option>
            <?php endforeach; ?>
          </select>
        </div>
        <div class="field">
          <label class="field-label" for="site-storage-nas">NFS location</label>
          <input type="text" id="site-storage-nas" name="nas" placeholder="10.20.30.2:/backups">
          <span class="muted small">
            <code>server:/export</code> &mdash; the same shape the site&rsquo;s own
            configuration uses.
          </span>
        </div>
        <div class="field">
          <label class="field-label" for="site-storage-mount">Mount point</label>
          <input type="text" id="site-storage-mount" name="mount" placeholder="/mnt/backup">
          <span class="muted small">An absolute path where the share is mounted at the site.</span>
        </div>
        <div class="field">
          <label class="field-label" for="site-storage-root">Repository root</label>
          <input type="text" id="site-storage-root" name="root" placeholder="/mnt/backup/agents/desk">
          <span class="muted small">An absolute path inside the mount, where that site&rsquo;s images go.</span>
        </div>
        <div class="field">
          <label><input type="checkbox" name="start_empty" value="1"> Start empty on the new share if the current one cannot be read</label>
          <span class="muted small">
            Only for a share that is gone for good. Without it, a move whose current repository is not mounted
            or not answering is refused, so its backups are never left behind by accident. With it, they stay
            on the old share and this site no longer sees them. A readable repository is always copied.
          </span>
        </div>
        <p><button type="submit" class="btn btn-primary">Declare it for the site</button></p>
      </form>
    <?php endif; ?>

    <h3>Declaration history</h3>
    <p class="muted small">
      Newest first. This is the audit of the declarations above: who asked, which job
      carried it, and what the site answered. A move that failed keeps the agent&rsquo;s own
      explanation here rather than disappearing when the next declaration is made.
    </p>

    <?php foreach ($siteRows as $row): ?>
      <?php $anchor = 'site-storage-' . preg_replace('/[^A-Za-z0-9_-]+/', '-', $row['name']); ?>
      <h4 id="<?= e($anchor) ?>"><?= e($row['name']) ?></h4>
      <?php if ($row['history'] === []): ?>
        <p class="muted small">No declaration has been recorded for <?= e($row['name']) ?>.</p>
      <?php else: ?>
        <div class="table-wrap">
        <table class="grid">
          <thead>
            <tr>
              <th>Declared</th>
              <th>By</th>
              <th>Location</th>
              <th>State</th>
              <th>Detail</th>
              <th>Finished</th>
              <th>Job</th>
            </tr>
          </thead>
          <tbody>
            <?php foreach ($row['history'] as $entry): ?>
              <?php
              $entryState = \Vmbackup\Format::str($entry, 'state', '');
              [$entryClass, $entryText] = $declarationBadge($entryState);
              $entryWhere = $where([
                  'nas' => $entry['nas'] ?? '',
                  'mount' => $entry['mount'] ?? '',
                  'root' => $entry['root'] ?? '',
              ]);
              $entryBy = \Vmbackup\Format::str($entry, 'declared_by', '');
              $entryDetail = \Vmbackup\Format::str($entry, 'detail', '');
              $entryFinished = \Vmbackup\Format::str($entry, 'finished_utc', '');
              $entryJob = \Vmbackup\Format::str($entry, 'job_id', '');
              ?>
              <tr>
                <td><?= e(\Vmbackup\Format::timestamp($entry['declared_utc'] ?? null)) ?></td>
                <td>
                  <?php if ($entryBy === ''): ?>
                    <span class="muted">unknown</span>
                  <?php else: ?>
                    <?= e($entryBy) ?>
                  <?php endif; ?>
                </td>
                <td>
                  <?php if ($entryWhere === ''): ?>
                    <span class="muted"><?= e(\Vmbackup\Format::DASH) ?></span>
                  <?php else: ?>
                    <?= e($entryWhere) ?>
                  <?php endif; ?>
                </td>
                <td><span class="badge <?= e($entryClass) ?>"><?= e($entryText) ?></span></td>
                <td>
                  <?php if ($entryState === 'failed'): ?>
                    <strong><?= e($entryDetail === '' ? 'the site refused the move' : $entryDetail) ?></strong>
                  <?php elseif ($entryDetail !== ''): ?>
                    <?= e($entryDetail) ?>
                  <?php else: ?>
                    <span class="muted"><?= e(\Vmbackup\Format::DASH) ?></span>
                  <?php endif; ?>
                </td>
                <td>
                  <?php if ($entryFinished === ''): ?>
                    <span class="muted">still waiting</span>
                  <?php else: ?>
                    <?= e(\Vmbackup\Format::timestamp($entryFinished)) ?>
                  <?php endif; ?>
                </td>
                <td><code><?= e($entryJob === '' ? \Vmbackup\Format::DASH : $entryJob) ?></code></td>
              </tr>
            <?php endforeach; ?>
          </tbody>
        </table>
        </div>
      <?php endif; ?>
    <?php endforeach; ?>
  <?php endif; ?>
</section>

