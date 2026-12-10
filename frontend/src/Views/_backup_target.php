<?php

/**
 * Partial (Settings, under "Appliance backup"): where the manager keeps its own
 * backup - its settings, job history and accounts (vmbackup.appliance). The
 * manager backs up no machines (TODO P27); this share is what its own backup
 * needs, and the Storage page is about the agents'. Set here, it is the
 * backend's storage target (/storage/target): an NFS location the manager mounts
 * itself, or a share mounted by hand that it only checks. Posts go through the
 * storage route, which comes back here.
 *
 * @var array<string, mixed>|null $storageState
 * @var string|null $storageError
 * @var bool $canManageStorage
 * @var string $csrf
 */

$targetState = is_array($storageState ?? null) ? $storageState : null;
$targetCanManage = !empty($canManageStorage);
$targetChosen = is_array($targetState['target'] ?? null) ? $targetState['target'] : null;
$targetProblems = is_array($targetState['problems'] ?? null) ? $targetState['problems'] : [];
$targetMounted = \Vmbackup\Format::toBool($targetState ?? [], 'mounted', false);
$targetWritable = \Vmbackup\Format::toBool($targetState ?? [], 'writable', false);
$targetFree = $targetState['free_bytes'] ?? null;
$targetTotal = $targetState['total_bytes'] ?? null;
// In the Docker install the manager is a container, which mounts no share: its
// own backup is backup.sh on the host (docs/DOCKER.md), so no share is offered.
$targetInContainer = isset($inContainer) ? (bool) $inContainer : (is_file('/.dockerenv') || is_file('/run/.containerenv'));
?>
<section class="card" id="backup-target">
  <h2>Where the manager keeps its own backup</h2>
  <p class="muted small">
    The appliance backup above (its settings, job history and accounts) is written to
    a share, so it survives the manager. The backups of your machines are the agents'
    and are not kept here: each agent's storage is on the Storage page.
  </p>

  <?php if (($storageError ?? null) !== null): ?>
    <div class="banner banner-error">Could not read where it is kept: <?= e((string) $storageError) ?></div>
  <?php elseif ($targetState !== null): ?>
    <dl class="kv">
      <dt>Repository</dt>
      <dd><code><?= e(\Vmbackup\Format::str($targetState, 'repository')) ?></code></dd>
      <dt>Where it comes from</dt>
      <dd>
        <?php if ($targetChosen === null): ?>
          <span class="muted">The path in <code>config.yaml</code>, on this machine's own disk: no share chosen</span>
        <?php else: ?>
          <?= e(\Vmbackup\Format::str($targetState, 'source', '')) ?>
          <div class="sub muted">
            mounted at <code><?= e(\Vmbackup\Format::str($targetState, 'mount_point')) ?></code>
            by <?= $targetState['appliance_mounted'] ?? false ? 'the appliance' : 'you' ?>
          </div>
        <?php endif; ?>
      </dd>
      <dt>Ready</dt>
      <dd>
        <?php if ($targetMounted && $targetWritable && $targetProblems === []): ?>
          <span class="badge badge-success">yes</span>
        <?php else: ?>
          <span class="badge badge-failed">no</span>
        <?php endif; ?>
        <?php if ($targetFree !== null && $targetTotal): ?>
          <span class="muted">
            <?= e(\Vmbackup\Format::bytes($targetFree)) ?> free of <?= e(\Vmbackup\Format::bytes($targetTotal)) ?>
          </span>
        <?php endif; ?>
      </dd>
    </dl>

    <?php if ($targetProblems !== []): ?>
      <div class="banner banner-error">
        <strong>This share cannot be written to.</strong>
        <ul>
          <?php foreach ($targetProblems as $problem): ?>
            <li><?= e((string) $problem) ?></li>
          <?php endforeach; ?>
        </ul>
        The appliance backup will not run until it can.
      </div>
    <?php endif; ?>

    <?php if ($targetCanManage && $targetChosen !== null && !$targetInContainer): ?>
      <form method="post" action="<?= e(url('storage')) ?>" class="inline-form">
        <input type="hidden" name="_csrf" value="<?= e($csrf) ?>">
        <input type="hidden" name="action" value="remount">
        <button type="submit" class="btn btn-quiet">Mount it again</button>
      </form>
      <form method="post" action="<?= e(url('storage')) ?>" class="inline-form">
        <input type="hidden" name="_csrf" value="<?= e($csrf) ?>">
        <input type="hidden" name="action" value="clear">
        <button type="submit" class="btn btn-quiet">Go back to the configured path</button>
      </form>
    <?php endif; ?>
  <?php endif; ?>

  <?php if ($targetInContainer): ?>
  <p class="muted">
    This manager runs in a container, which mounts no share. Its own backup is made on
    the Docker host instead, with everything it keeps:
    <code>sudo /opt/bootfact-docker/bootfact/deploy/container/backup.sh</code>
    (the Docker guide, "Back up the manager") - copy the file it writes to another
    machine.
  </p>
  <?php else: ?>
  <details class="target-change">
    <summary>Keep it on another share</summary>
    <?php if (!$targetCanManage): ?>
      <p class="muted">
        Choosing the share needs the <code>storage.manage</code> permission, which this
        account does not have.
      </p>
    <?php endif; ?>
    <p class="muted small">
      The manager mounts an NFS location itself, under its mount root
      (<code>storage.mount_root</code>, by default <code>/mnt/vmbackup</code>); a share
      you mounted yourself it only checks. A folder on this machine's own disk is
      refused: that is what the path in <code>config.yaml</code> is for. Bundles already
      written stay where they are.
    </p>
    <form method="post" action="<?= e(url('storage')) ?>">
      <input type="hidden" name="_csrf" value="<?= e($csrf) ?>">
      <input type="hidden" name="action" value="set">
      <input type="hidden" name="mode" value="nfs">
      <label class="field">
        <span class="field-label">An NFS location</span>
        <input type="text" name="nfs_uri" placeholder="nas.example:/backups/manager"<?= $targetCanManage ? '' : ' disabled' ?>>
        <span class="muted small"><code>server:/export</code>, mounted read-write.</span>
      </label>
      <?php if ($targetCanManage): ?>
        <p><button type="submit" class="btn btn-primary">Mount it and use it</button></p>
      <?php endif; ?>
    </form>
    <form method="post" action="<?= e(url('storage')) ?>">
      <input type="hidden" name="_csrf" value="<?= e($csrf) ?>">
      <input type="hidden" name="action" value="set">
      <input type="hidden" name="mode" value="path">
      <label class="field">
        <span class="field-label">Or a share you mounted yourself, at</span>
        <input type="text" name="path" placeholder="/mnt/backup"<?= $targetCanManage ? '' : ' disabled' ?>>
        <span class="muted small">
          The mount point itself; the repository is made in <code>&lt;path&gt;/repository</code>.
        </span>
      </label>
      <?php if ($targetCanManage): ?>
        <p><button type="submit" class="btn btn-primary">Use this path</button></p>
      <?php endif; ?>
    </form>
  </details>
  <?php endif; ?>
</section>
