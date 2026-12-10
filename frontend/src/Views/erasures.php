<?php

/**
 * The erasure register (TODO 4b): requests to erase a person's data, and when that
 * data is gone from every copy Bootfact keeps.
 *
 * @var array<string, mixed> $page          GET /erasures
 * @var array<string, array<int, string>> $machines  site => VMs it holds or schedules
 * @var string|null $error
 * @var bool $canManage
 * @var string $csrf
 */

use Vmbackup\Format;

$requests = Format::rows(is_array($page ?? null) ? $page : [], 'requests');
$sites = is_array($machines ?? null) ? $machines : [];
$layerNames = [
    'onsite' => "the site's own backups",
    'nas_snapshots' => "the NAS's own snapshots",
    'offsite' => 'the nightly offsite copies',
    'archive' => 'the monthly archive',
];
?>
<section class="card">
  <div class="card-head"><h2>Erasures</h2></div>
  <p class="muted small">
    A backup is an image of a whole machine, so a person's data can't be cut out of the
    backups already taken. Record each erasure here instead: Bootfact then says when the
    data is gone from every copy, and warns on the restore page whenever a restore could
    bring it back. Record a <strong>reference</strong> (your own case number), never the
    person's name or data.
  </p>
  <?php if (is_string($error ?? null) && $error !== ''): ?>
    <div class="banner banner-error banner-prominent">
      <strong>Could not read the register.</strong>
      <div class="banner-detail"><?= e($error) ?></div>
    </div>
  <?php endif; ?>
</section>

<?php if (!empty($canManage)): ?>
<section class="card" id="erasure-add">
  <h2>Record an erasure</h2>
  <form method="post" action="<?= e(url('erasures')) ?>" class="stack-form">
    <input type="hidden" name="_csrf" value="<?= e((string) ($csrf ?? '')) ?>">
    <input type="hidden" name="action" value="add">
    <label class="field" for="erasure-reference">
      <span class="field-label">Reference</span>
      <input type="text" name="reference" id="erasure-reference" maxlength="80" required
             placeholder="your case number, e.g. DSR-2026-014">
    </label>
    <label class="field" for="erasure-date">
      <span class="field-label">Erased on the live systems on</span>
      <input type="date" name="erased" id="erasure-date" required>
    </label>
    <label class="field" for="erasure-machines">
      <span class="field-label">Machines that held the data</span>
      <select name="machines[]" id="erasure-machines" multiple size="8">
        <?php foreach ($sites as $site => $vms): ?>
          <optgroup label="<?= e((string) $site) ?>">
            <?php foreach ($vms as $vm): ?>
              <option value="<?= e($site . '::' . $vm) ?>"><?= e($vm) ?></option>
            <?php endforeach; ?>
          </optgroup>
        <?php endforeach; ?>
      </select>
      <span class="field-hint">Hold Ctrl (or Cmd) to pick several.</span>
    </label>
    <div class="field">
      <span class="field-label">A machine not listed</span>
      <select name="other_site" id="erasure-other-site" aria-label="Its site">
        <option value="">(none)</option>
        <?php foreach (array_keys($sites) as $site): ?>
          <option value="<?= e((string) $site) ?>"><?= e((string) $site) ?></option>
        <?php endforeach; ?>
      </select>
      <input type="text" name="other_vm" id="erasure-other-vm" aria-label="Its name" placeholder="its name">
    </div>
    <label class="field" for="erasure-note">
      <span class="field-label">Note</span>
      <input type="text" name="note" id="erasure-note" maxlength="500" placeholder="optional; no personal data">
    </label>
    <p><button type="submit" class="btn btn-primary">Record the erasure</button></p>
  </form>
</section>
<?php endif; ?>

<section class="card" id="erasure-register">
  <h2>The register</h2>
  <?php if ($requests === []): ?>
    <p class="muted">No erasure has been recorded.</p>
  <?php else: ?>
    <div class="table-wrap">
      <table class="grid">
        <thead><tr><th>Reference</th><th>Erased</th><th>Machines, and when the data is gone</th><th>Gone from every copy</th><th></th></tr></thead>
        <tbody>
          <?php foreach ($requests as $request): ?>
            <?php $estimate = !empty($request['estimate']); ?>
            <tr>
              <td>
                <strong><?= e(Format::str($request, 'reference', '')) ?></strong>
                <?php if (Format::str($request, 'note', '') !== ''): ?>
                  <div class="sub muted small"><?= e(Format::str($request, 'note', '')) ?></div>
                <?php endif; ?>
                <div class="sub muted small">recorded by <?= e(Format::str($request, 'created_by', '') ?: 'unknown') ?></div>
              </td>
              <td><?= e(Format::str($request, 'erased_utc', '')) ?></td>
              <td>
                <?php foreach (Format::rows($request, 'machines') as $machine): ?>
                  <div><strong><?= e(Format::str($machine, 'site', '') . ' / ' . Format::str($machine, 'vm', '')) ?></strong></div>
                  <ul class="hashlist small">
                    <?php foreach ((is_array($machine['layers'] ?? null) ? $machine['layers'] : []) as $layer => $info): ?>
                      <li>
                        <?= e($layerNames[$layer] ?? (string) $layer) ?>:
                        <?= !empty($info['estimate']) ? 'about ' : '' ?><?= e(Format::str($info, 'clear_by', '')) ?>
                        <?php if (Format::str($info, 'text', '') !== ''): ?>
                          <span class="muted">(<?= e(Format::str($info, 'text', '')) ?>)</span>
                        <?php endif; ?>
                      </li>
                    <?php endforeach; ?>
                  </ul>
                <?php endforeach; ?>
              </td>
              <td><?= $estimate ? 'about ' : '' ?><strong><?= e(Format::str($request, 'gone_by', '')) ?></strong></td>
              <td class="actions-col">
                <?php if (!empty($canManage)): ?>
                  <form method="post" action="<?= e(url('erasures')) ?>" class="inline-form">
                    <input type="hidden" name="_csrf" value="<?= e((string) ($csrf ?? '')) ?>">
                    <input type="hidden" name="action" value="delete">
                    <input type="hidden" name="id" value="<?= e((string) (Format::toInt($request, 'id', 0) ?? 0)) ?>">
                    <input type="hidden" name="reference" value="<?= e(Format::str($request, 'reference', '')) ?>">
                    <button type="submit" class="btn btn-quiet btn-small">Remove</button>
                  </form>
                <?php endif; ?>
              </td>
            </tr>
          <?php endforeach; ?>
        </tbody>
      </table>
    </div>
    <p class="muted small">
      "About" marks an estimate: while a site still holds backups from before the erasure,
      the date is when today's retention would have removed them. The Operator Desktop's file
      browsing is not covered by the restore warning: it runs at the site.
    </p>
  <?php endif; ?>
</section>
