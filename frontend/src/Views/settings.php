<?php

/**
 * Settings: read-only view of GET /config, plus the appliance's own backup.
 *
 * @var array<int, array{label: string, value: string}>|null $settings
 * @var string|null $error
 * @var array<string, mixed>|null $appliance
 * @var string|null $applianceError
 * @var array<string, mixed>|null $backupOutcome
 * @var array<string, mixed>|null $logging
 * @var string|null $loggingError
 * @var array<string, mixed>|null $recipients
 * @var string|null $recipientsError
 * @var bool $canManageStorage
 * @var string $csrf
 * @var string $user
 */

$applianceRow = is_array($appliance ?? null) ? $appliance : null;
$canManage = !empty($canManageStorage);
$csrfToken = (string) ($csrf ?? '');

// ---- what the backend reported -------------------------------------------
$appEnabled = $applianceRow !== null && \Vmbackup\Format::toBool($applianceRow, 'enabled', false);
$appSchedule = $applianceRow !== null ? \Vmbackup\Format::str($applianceRow, 'schedule', '') : '';
$appKeep = $applianceRow !== null ? \Vmbackup\Format::toInt($applianceRow, 'keep', null) : null;
$appCount = $applianceRow !== null ? (\Vmbackup\Format::toInt($applianceRow, 'count', 0) ?? 0) : 0;
$appBytes = $applianceRow['bytes'] ?? null;
$appDestination = $applianceRow !== null
    ? \Vmbackup\Format::str($applianceRow, 'destination', '')
    : '';
$appRepository = $applianceRow !== null ? \Vmbackup\Format::str($applianceRow, 'repository', '') : '';
$appTarget = $applianceRow !== null ? \Vmbackup\Format::row($applianceRow, 'target') : [];
$appTargetSource = \Vmbackup\Format::str($appTarget, 'source', '');
$appTargetMount = \Vmbackup\Format::str($appTarget, 'mount_point', '');
$appSecrets = $applianceRow !== null && \Vmbackup\Format::toBool($applianceRow, 'include_secrets', false);
$appNewest = $applianceRow !== null ? \Vmbackup\Format::row($applianceRow, 'newest') : [];
$appBundles = $applianceRow !== null ? \Vmbackup\Format::rows($applianceRow, 'bundles') : [];
$appLastRun = $applianceRow !== null ? \Vmbackup\Format::row($applianceRow, 'last_run') : [];
$appFolder = $applianceRow !== null ? \Vmbackup\Format::row($applianceRow, 'folder') : [];
$appForeign = \Vmbackup\Format::rows($appFolder, 'foreign');
$appSiblings = \Vmbackup\Format::rows($appFolder, 'siblings');
$appMarkerProblem = \Vmbackup\Format::str($appFolder, 'marker_problem', '');
$appFolderExists = \Vmbackup\Format::toBool($appFolder, 'exists', false);
$appProblems = $applianceRow !== null ? \Vmbackup\Format::strings($applianceRow, 'problems') : [];
$appVerdict = $applianceRow !== null ? \Vmbackup\Format::str($applianceRow, 'verdict', '') : '';
$appSource = $applianceRow !== null ? \Vmbackup\Format::str($applianceRow, 'settings_source', '') : '';
$appConfigSchedule = $applianceRow !== null
    ? \Vmbackup\Format::str($applianceRow, 'schedule_from_config', '')
    : '';

// A destination that already holds something that is not ours is the one case
// that needs an explicit answer: the backend refuses with 409 until the
// operator confirms, so the tick has to be on the page.
$needsConfirm = $appVerdict === 'confirm';

$appTime = '';
if (preg_match('/\A([01]\d|2[0-3]):([0-5]\d)/', $appSchedule, $appTimeMatch) === 1) {
    $appTime = $appTimeMatch[0];
}

$newestAgeSeconds = \Vmbackup\Format::toInt($appNewest, 'age_seconds', null);
$newestAge = $newestAgeSeconds === null
    ? \Vmbackup\Format::relative($appNewest['created_utc'] ?? null)
    : \Vmbackup\Format::duration($newestAgeSeconds) . ' ago';

$runStatus = \Vmbackup\Format::str($appLastRun, 'status', '');
$runError = \Vmbackup\Format::str($appLastRun, 'error', '');
$runFailed = $runStatus === 'failed' || $runError !== '';

$outcome = is_array($backupOutcome ?? null) ? $backupOutcome : null;
$outcomeStatus = $outcome !== null ? \Vmbackup\Format::str($outcome, 'status', '') : '';
$outcomeResult = $outcome !== null ? \Vmbackup\Format::row($outcome, 'result') : [];
$outcomePruned = \Vmbackup\Format::strings($outcomeResult, 'pruned');
$outcomeWarnings = \Vmbackup\Format::strings($outcomeResult, 'warnings');
?>
<div class="pagehead">
  <h1>Settings</h1>
  <a class="btn btn-quiet" href="<?= e(url('settings')) ?>">Reload</a>
</div>

<div class="banner banner-info">
  <strong>Secrets are not shown.</strong>
  Passwords, keys and the API token never leave the server, so this page cannot
  display them. To change one, edit the configuration file on the server.
</div>

<section class="card" id="appliance-backup">
  <div class="card-head">
    <h2>Appliance backup</h2>
    <?php if ($applianceRow !== null && $appSchedule !== ''): ?>
      <span class="muted">next: <code><?= e($appSchedule) ?></code></span>
    <?php endif; ?>
  </div>
  <p class="muted small">
    The appliance writes its own catalogue — its SQLite history, its configuration,
    its secrets and the web-tier database dump — into a folder inside the repository.
    Without it there is no record of what was backed up, and the appliance cannot be
    rebuilt after it is lost.
  </p>

  <?php if (is_string($applianceError ?? null) && $applianceError !== ''): ?>
    <div class="banner banner-error banner-prominent">
      <strong>Could not read the appliance backup state.</strong>
      <div class="banner-detail"><?= e($applianceError) ?></div>
    </div>
  <?php elseif ($applianceRow === null): ?>
    <p class="muted">The backend did not report an appliance backup state.</p>
  <?php else: ?>
    <dl class="kv">
      <dt>Backing up the appliance</dt>
      <dd>
        <?php if ($appEnabled): ?>
          <span class="badge badge-success">on</span>
          on the schedule below
        <?php else: ?>
          <span class="badge badge-failed">off</span>
          nothing is backing up the appliance itself
        <?php endif; ?>
      </dd>

      <dt>Schedule in force</dt>
      <dd>
        <?php if ($appSchedule === ''): ?>
          <span class="muted">none</span>
        <?php else: ?>
          <code><?= e($appSchedule) ?></code>
        <?php endif; ?>
        <div class="sub muted">
          <?php if ($appSource === 'database'): ?>
            From the settings saved on this page.
            <?php if ($appConfigSchedule !== '' && $appConfigSchedule !== $appSchedule): ?>
              <strong>config.yaml still says <code><?= e($appConfigSchedule) ?></code>, but it is
              <em>not</em> in force — the saved settings override it.</strong>
            <?php endif; ?>
          <?php elseif ($appSource === 'config'): ?>
            From <code>config.yaml</code>. Saving the form below stores an override.
          <?php else: ?>
            Source: <?= e($appSource) ?>
          <?php endif; ?>
        </div>
      </dd>

      <dt>Bundles kept</dt>
      <dd>
        <?= e((string) $appCount) ?> bundle(s), <?= e(\Vmbackup\Format::bytes($appBytes)) ?> in total
        <?php if ($appKeep !== null): ?>
          <span class="muted">(&ldquo;keep <?= e((string) $appKeep) ?>&rdquo;)</span>
        <?php endif; ?>
      </dd>

      <dt>Newest bundle</dt>
      <dd>
        <?php if ($appNewest === []): ?>
          <span class="muted">none yet</span>
        <?php else: ?>
          <code><?= e(\Vmbackup\Format::str($appNewest, 'name')) ?></code>
          <div class="sub muted">
            <?= e($newestAge) ?>
            &middot; <?= e(\Vmbackup\Format::bytes($appNewest['bytes'] ?? null)) ?>
            <?php $newestFiles = \Vmbackup\Format::toInt($appNewest, 'files', null); ?>
            <?php if ($newestFiles !== null): ?>
              &middot; <?= e((string) $newestFiles) ?> file(s)
            <?php endif; ?>
            &middot; written <?= e(\Vmbackup\Format::timestamp($appNewest['created_utc'] ?? null)) ?>
          </div>
        <?php endif; ?>
      </dd>

      <dt>Destination</dt>
      <dd>
        <code><?= e($appDestination) ?></code>
        <div class="sub muted">
          inside the repository <code><?= e($appRepository) ?></code>
          <?php if ($appFolder !== []): ?>
            &middot; <?= $appFolderExists ? 'the folder exists' : 'the folder does not exist yet' ?>
          <?php endif; ?>
        </div>
        <?php if ($appTargetSource !== ''): ?>
          <div class="sub muted">
            reached via <?= e($appTargetSource) ?>
            <?php if ($appTargetMount !== ''): ?>
              mounted at <code><?= e($appTargetMount) ?></code>
            <?php endif; ?>
          </div>
        <?php endif; ?>
      </dd>

      <dt>Includes secrets</dt>
      <dd>
        <?php if ($appSecrets): ?>
          <span class="badge badge-warning">yes</span>
          the bundle contains the appliance's own secrets, so the repository must be
          at least as well protected as the appliance
        <?php else: ?>
          no
        <?php endif; ?>
      </dd>

      <dt>Last run</dt>
      <dd>
        <?php if ($appLastRun === []): ?>
          <span class="muted">No run has been recorded yet.</span>
        <?php else: ?>
          <span class="<?= e(\Vmbackup\Format::jobStatusClass($runStatus)) ?>"><?= e(\Vmbackup\Format::jobStatus($runStatus)) ?></span>
          <?php if (\Vmbackup\Format::str($appLastRun, 'due_utc', '') !== ''): ?>
            <span class="muted">due <?= e(\Vmbackup\Format::timestamp($appLastRun['due_utc'] ?? null)) ?></span>
          <?php endif; ?>
          <?php if (\Vmbackup\Format::str($appLastRun, 'finished_utc', '') !== ''): ?>
            <div class="sub muted">
              finished <?= e(\Vmbackup\Format::timestamp($appLastRun['finished_utc'] ?? null)) ?>
              (<?= e(\Vmbackup\Format::durationBetween($appLastRun['started_utc'] ?? null, $appLastRun['finished_utc'] ?? null)) ?>)
            </div>
          <?php endif; ?>
        <?php endif; ?>
      </dd>
    </dl>

    <?php // A failed self-backup is the thing this card exists to surface, so the
          // backend's error text is shown in full rather than summarised. ?>
    <?php if ($runFailed): ?>
      <div class="banner banner-error banner-prominent" role="alert">
        <strong>The last appliance backup failed.</strong>
        <div class="banner-detail">
          <?= $runError !== '' ? e($runError) : 'The backend recorded a failed run without an error message.' ?>
        </div>
      </div>
    <?php endif; ?>

    <?php if ($appProblems !== []): ?>
      <div class="banner banner-error">
        <strong>The appliance backup cannot run as configured.</strong>
        <ul class="hashlist">
          <?php foreach ($appProblems as $problem): ?>
            <li><?= e($problem) ?></li>
          <?php endforeach; ?>
        </ul>
      </div>
    <?php endif; ?>

    <?php // What the destination folder holds. This is rendered whether or not a
          // confirmation is needed, because "everything there is ours" is worth
          // seeing too. ?>
    <?php if ($appForeign !== [] || $appSiblings !== [] || $appMarkerProblem !== ''): ?>
      <h3>What is already in the destination</h3>
      <?php if ($appMarkerProblem !== ''): ?>
        <div class="banner banner-warning">
          <strong>The folder's marker is a problem.</strong>
          <div class="banner-detail"><?= e($appMarkerProblem) ?></div>
        </div>
      <?php endif; ?>
      <?php if ($appForeign !== []): ?>
        <p class="muted small">These entries were <strong>not written by this appliance</strong>:</p>
        <ul class="hashlist">
          <?php foreach ($appForeign as $item): ?>
            <li>
              <code><?= e(\Vmbackup\Format::str($item, 'name', '')) ?></code>
              <?php $foreignPath = \Vmbackup\Format::str($item, 'path', ''); ?>
              <?php if ($foreignPath !== ''): ?>
                <span class="muted"><?= e($foreignPath) ?></span>
              <?php endif; ?>
            </li>
          <?php endforeach; ?>
        </ul>
      <?php endif; ?>
      <?php if ($appSiblings !== []): ?>
        <p class="muted small">These look like other appliances' folders:</p>
        <ul class="hashlist">
          <?php foreach ($appSiblings as $item): ?>
            <li>
              <code><?= e(\Vmbackup\Format::str($item, 'name', '')) ?></code>
              <?php $siblingPath = \Vmbackup\Format::str($item, 'path', ''); ?>
              <?php if ($siblingPath !== ''): ?>
                <span class="muted"><?= e($siblingPath) ?></span>
              <?php endif; ?>
            </li>
          <?php endforeach; ?>
        </ul>
      <?php endif; ?>
    <?php endif; ?>

    <?php if ($needsConfirm): ?>
      <div class="banner banner-warning banner-prominent" role="alert">
        <strong>Backing up here could mix this appliance's bundles with something that is not ours.</strong>
        <div class="banner-detail">
          The destination already holds
          <?php if ($appForeign !== []): ?>
            <?= e((string) count($appForeign)) ?> entr<?= count($appForeign) === 1 ? 'y' : 'ies' ?>
            this appliance did not write
            (<?= e(implode(', ', array_map(
                static fn (array $item): string => \Vmbackup\Format::str($item, 'name', ''),
                $appForeign
            ))) ?>)
          <?php endif; ?>
          <?php if ($appForeign !== [] && $appSiblings !== []): ?>
            and
          <?php endif; ?>
          <?php if ($appSiblings !== []): ?>
            <?= e((string) count($appSiblings)) ?> folder(s) that look like another appliance's
            (<?= e(implode(', ', array_map(
                static fn (array $item): string => \Vmbackup\Format::str($item, 'name', ''),
                $appSiblings
            ))) ?>)
          <?php endif; ?>
          <?php if ($appForeign === [] && $appSiblings === [] && $appMarkerProblem !== ''): ?>
            a marker this appliance does not recognise
          <?php endif; ?>.
          Backing up here will not delete any of it, but the folder will no longer be
          unambiguously ours. Tick the box to say you have read this and want to go ahead.
        </div>
      </div>
    <?php endif; ?>

    <?php if (!$canManage): ?>
      <p class="muted">
        Changing the appliance backup settings and running one by hand need the
        <code>storage.manage</code> permission, which this account does not have. The
        state above is shown so you can see it; ask an administrator to act on it.
      </p>
    <?php endif; ?>

    <?php if ($canManage): ?>
      <form method="post" action="<?= e(url('settings')) ?>">
        <input type="hidden" name="_csrf" value="<?= e($csrfToken) ?>">
        <input type="hidden" name="action" value="save">
        <input type="hidden" name="actor" value="<?= e((string) ($user ?? '')) ?>">

        <label class="checkbox">
          <input type="checkbox" name="enabled" value="1"<?= $appEnabled ? ' checked' : '' ?>>
          <span>Back up the appliance on a schedule</span>
        </label>

        <label class="field">
          <span class="field-label">Time of day (24-hour)</span>
          <input type="text" name="time_of_day" value="<?= e($appTime) ?>" placeholder="03:30"
                 pattern="(?:[01][0-9]|2[0-3]):[0-5][0-9]" title="A 24-hour time, for example 03:30" required>
          <span class="field-hint">The appliance's local time. The schedule is daily.</span>
        </label>

        <label class="field">
          <span class="field-label">Bundles to keep</span>
          <input type="number" name="keep" value="<?= e($appKeep === null ? '' : (string) $appKeep) ?>"
                 min="1" step="1" required>
          <span class="field-hint">The newest this many bundles are kept; older ones are pruned after a run.</span>
        </label>

        <p><button type="submit" class="btn btn-primary">Save appliance backup settings</button></p>
      </form>

      <form method="post" action="<?= e(url('settings')) ?>" class="inline-form">
        <input type="hidden" name="_csrf" value="<?= e($csrfToken) ?>">
        <input type="hidden" name="action" value="reset">
        <input type="hidden" name="actor" value="<?= e((string) ($user ?? '')) ?>">
        <button type="submit" class="btn btn-quiet">Use config.yaml</button>
        <span class="field-hint">
          Forgets the choices made on this page and follows <code>config.yaml</code> again.
        </span>
      </form>

      <hr>

      <form method="post" action="<?= e(url('settings')) ?>">
        <input type="hidden" name="_csrf" value="<?= e($csrfToken) ?>">
        <input type="hidden" name="action" value="backup">
        <input type="hidden" name="actor" value="<?= e((string) ($user ?? '')) ?>">

        <?php if ($needsConfirm): ?>
          <label class="checkbox">
            <input type="checkbox" name="confirm" value="1" id="appliance-confirm" required>
            <span>
              I have read what is in the destination folder and want to back up there anyway.
            </span>
          </label>
        <?php endif; ?>

        <p><button type="submit" class="btn btn-primary">Back up now</button></p>
      </form>
    <?php endif; ?>

    <?php if ($outcome !== null): ?>
      <?php if ($outcomeStatus === 'success'): ?>
        <div class="banner banner-success">
          <strong>Appliance backup written.</strong>
          <div class="banner-detail">
            <code><?= e(\Vmbackup\Format::str($outcomeResult, 'path', '')) ?></code>
            &middot; <?= e(\Vmbackup\Format::bytes($outcomeResult['bytes'] ?? null)) ?>
            &middot; <?= e((string) (\Vmbackup\Format::toInt($outcomeResult, 'files', 0) ?? 0)) ?> file(s)
            &middot; <?= e((string) (\Vmbackup\Format::toInt($outcomeResult, 'count', 0) ?? 0)) ?> bundle(s) kept
          </div>
        </div>
        <?php if ($outcomePruned !== []): ?>
          <p class="muted small">Pruned after this run:</p>
          <ul class="hashlist">
            <?php foreach ($outcomePruned as $pruned): ?>
              <li><code><?= e($pruned) ?></code></li>
            <?php endforeach; ?>
          </ul>
        <?php endif; ?>
        <?php if ($outcomeWarnings !== []): ?>
          <div class="banner banner-warning">
            <strong>Warnings from the run.</strong>
            <ul class="hashlist">
              <?php foreach ($outcomeWarnings as $warning): ?>
                <li><?= e($warning) ?></li>
              <?php endforeach; ?>
            </ul>
          </div>
        <?php endif; ?>
      <?php else: ?>
        <div class="banner banner-error banner-prominent" role="alert">
          <strong>The appliance backup was refused and nothing was written.</strong>
          <div class="banner-detail"><?= e(\Vmbackup\Format::str($outcome, 'message', '')) ?></div>
        </div>
      <?php endif; ?>
    <?php endif; ?>

    <?php if ($appBundles !== []): ?>
      <details class="card removals">
        <summary>Bundles on disk (<?= e((string) count($appBundles)) ?>)</summary>
        <div class="table-wrap">
          <table class="grid">
            <thead>
              <tr>
                <th>Bundle</th>
                <th>Written</th>
                <th>Age</th>
                <th>Size</th>
                <th>Files</th>
              </tr>
            </thead>
            <tbody>
              <?php foreach ($appBundles as $bundle): ?>
                <?php $bundleAge = \Vmbackup\Format::toInt($bundle, 'age_seconds', null); ?>
                <tr>
                  <td><code><?= e(\Vmbackup\Format::str($bundle, 'name', '')) ?></code></td>
                  <td><?= e(\Vmbackup\Format::timestamp($bundle['created_utc'] ?? null)) ?></td>
                  <td>
                    <?= e($bundleAge === null
                        ? \Vmbackup\Format::relative($bundle['created_utc'] ?? null)
                        : \Vmbackup\Format::duration($bundleAge) . ' ago') ?>
                  </td>
                  <td><?= e(\Vmbackup\Format::bytes($bundle['bytes'] ?? null)) ?></td>
                  <td><?= e((string) (\Vmbackup\Format::toInt($bundle, 'files', 0) ?? 0)) ?></td>
                </tr>
              <?php endforeach; ?>
            </tbody>
          </table>
        </div>
      </details>
    <?php endif; ?>
  <?php endif; ?>
</section>

<?php include __DIR__ . '/_backup_target.php'; ?>

<?php include __DIR__ . '/_alert_recipients.php'; ?>

<?php include __DIR__ . '/_log_forwarding.php'; ?>

<section class="card">
  <h2>Backend configuration</h2>

  <?php if (is_string($error ?? null) && $error !== ''): ?>
    <div class="banner banner-error banner-prominent">
      <strong>Could not read the backend configuration.</strong>
      <div class="banner-detail"><?= e($error) ?></div>
    </div>
  <?php elseif (!is_array($settings ?? null)): ?>
    <p class="muted">No configuration was returned.</p>
  <?php else: ?>
    <dl class="kv">
      <?php foreach ($settings as $item): ?>
        <dt><?= e((string) ($item['label'] ?? '')) ?></dt>
        <dd><?= e((string) ($item['value'] ?? '')) ?></dd>
      <?php endforeach; ?>
    </dl>
  <?php endif; ?>
</section>

<section class="card">
  <h2>Web frontend</h2>
  <dl class="kv">
    <dt>API token handling</dt>
    <dd>Read from the token file by PHP on every request and sent only in the <code>X-API-Token</code> header. It is never rendered into HTML or JavaScript.</dd>
    <dt>Session</dt>
    <dd>Cookie-based, HttpOnly, SameSite=Lax, Secure on HTTPS, with an idle timeout.</dd>
    <dt>CSRF</dt>
    <dd>Every POST form carries a per-session token that is verified with <code>hash_equals()</code>.</dd>
  </dl>
</section>
