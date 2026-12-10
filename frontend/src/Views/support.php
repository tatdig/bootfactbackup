<?php

/**
 * Support bundles (docs/SUPPORT-BUNDLE.md): prepare, read through, remove what you
 * would rather not send, package, download. Administrators only.
 *
 * @var array<int, array<string, mixed>> $bundles   GET /support-bundles
 * @var string $bundleId                            the one open, or ''
 * @var array<string, mixed>|null $bundle           its summary
 * @var array<int, array<string, mixed>> $files     its files
 * @var array<string, mixed>|null $viewing          one file's text
 * @var array<int, array<string, mixed>> $cases     GET /support-cases
 * @var array<string, mixed>|null $case             the case open, with its bundle rows
 * @var array<int, array<string, mixed>> $replies   its replies, as received and translated
 * @var array<string, mixed>|null $outgoing         an answer just put into the case's placeholders
 * @var string|null $error
 * @var string $csrf
 */

use Vmbackup\Format;

$csrfValue = (string) ($csrf ?? '');
$open = is_array($bundle ?? null) ? $bundle : null;
$packaged = $open !== null && !empty($open['packaged']);
$cases = is_array($cases ?? null) ? $cases : [];
$caseOpen = is_array($case ?? null) ? $case : null;
$caseNo = $caseOpen !== null ? Format::str($caseOpen, 'number', '') : '';
$replies = is_array($replies ?? null) ? $replies : [];
$outgoing = is_array($outgoing ?? null) ? $outgoing : null;
$loose = array_values(array_filter($bundles, static fn ($b) => Format::str($b, 'case', '') === ''));
?>
<section class="card">
  <div class="card-head"><h2>Support</h2></div>
  <p class="muted small">
    A support bundle holds what we need to diagnose a problem: this manager's checks,
    configuration, health, recent jobs and logs, and each agent's last report and logs.
    Passwords, keys, tokens and e-mail addresses are always removed. Names and addresses
    are replaced by placeholders (<code>vmname-1</code>, <code>hostname-2</code>) unless
    you keep them. The key back to your names stays on this manager, never in the bundle: once
    you open a <strong>support case</strong> under the number we give you, our replies are shown
    here in your own names, and deleting the case deletes the key with it. <strong>Nothing is
    sent by Bootfact</strong>: you read it, remove what you'd rather not send, download it and
    send it yourself.
  </p>
  <p class="muted small">
    What we do with it: only Bootfact support sees it, for your case and nothing else; it is
    deleted 90 days after your case is closed (sooner if you ask), and we keep only our notes and
    which checks fired, nothing of yours. Unless you tick <em>You may keep it as learning
    material</em>: we may then keep that bundle, names hidden, to test and improve our analysis,
    until you ask us to delete it. In full: <code>docs/SUPPORT-BUNDLE.md</code>,
    "What we do with it".
  </p>
  <?php if (is_string($error ?? null) && $error !== ''): ?>
    <div class="banner banner-error banner-prominent">
      <strong>Could not read the support bundles.</strong>
      <div class="banner-detail"><?= e($error) ?></div>
    </div>
  <?php endif; ?>

  <form method="post" action="<?= e(url('support')) ?>" class="stack-form">
    <input type="hidden" name="_csrf" value="<?= e($csrfValue) ?>">
    <input type="hidden" name="action" value="prepare">
    <label class="field" for="support-days">
      <span class="field-label">Logs from the last</span>
      <select name="days" id="support-days">
        <?php foreach ([1, 3, 7, 14] as $days): ?>
          <option value="<?= $days ?>"<?= $days === 3 ? ' selected' : '' ?>><?= $days ?> day<?= $days === 1 ? '' : 's' ?></option>
        <?php endforeach; ?>
      </select>
    </label>
    <label class="field" for="support-problem">
      <span class="field-label">What went wrong</span>
      <textarea name="problem" id="support-problem" rows="3" maxlength="2000"
                placeholder="A sentence or two: what you saw, and since when"></textarea>
    </label>
    <label class="check">
      <input type="checkbox" name="keep_names" value="1">
      Keep names and addresses (only if you are happy for us to see them)
    </label>
    <label class="check">
      <input type="checkbox" name="learning" value="1">
      You may keep it as learning material (names hidden, to test and improve our analysis, also after
      the issue is closed)
    </label>
    <p><button type="submit" class="btn btn-primary">1. Prepare a bundle</button>
      <span class="muted small">takes up to a minute</span></p>
  </form>
</section>

<section class="card" id="support-cases">
  <h2>Support cases</h2>
  <p class="muted small">Open one when we answer with a case number. Its bundles share one names key, so
    <code>vmname-3</code> is the same machine in all of them, and every reply you add is shown in your names.</p>
  <?php if ($cases !== []): ?>
  <div class="table-wrap">
    <table class="grid">
      <thead><tr><th>Case</th><th>Subject</th><th>Opened</th><th>State</th><th>Bundles</th><th>Replies</th><th></th></tr></thead>
      <tbody>
      <?php foreach ($cases as $row): $no = Format::str($row, 'number', ''); ?>
        <tr>
          <td><a href="<?= e(url('support', ['case' => $no])) ?>#support-case"><?= e($no) ?></a></td>
          <td><?= e(Format::str($row, 'title', '')) ?></td>
          <td><?= e(Format::timestamp($row['opened_utc'] ?? null)) ?></td>
          <td><?= Format::str($row, 'closed_utc', '') !== '' ? 'closed' : 'open' ?></td>
          <td><?= count(is_array($row['bundles'] ?? null) ? $row['bundles'] : []) ?></td>
          <td><?= count(is_array($row['replies'] ?? null) ? $row['replies'] : []) ?></td>
          <td class="actions-col">
            <form method="post" action="<?= e(url('support')) ?>" class="inline-form"
                  onsubmit="return confirm('Delete this case with its names key, its bundles and its replies?');">
              <input type="hidden" name="_csrf" value="<?= e($csrfValue) ?>">
              <input type="hidden" name="action" value="case_delete">
              <input type="hidden" name="case" value="<?= e($no) ?>">
              <button type="submit" class="btn btn-quiet btn-small">Delete case</button>
            </form>
          </td>
        </tr>
      <?php endforeach; ?>
      </tbody>
    </table>
  </div>
  <?php endif; ?>
  <form method="post" action="<?= e(url('support')) ?>" class="stack-form">
    <input type="hidden" name="_csrf" value="<?= e($csrfValue) ?>">
    <input type="hidden" name="action" value="case_open">
    <label class="field" for="support-case-number">
      <span class="field-label">Our case number</span>
      <input type="text" name="case" id="support-case-number" maxlength="40" required pattern="[A-Za-z0-9][A-Za-z0-9._-]{0,39}">
    </label>
    <label class="field" for="support-case-title">
      <span class="field-label">Subject (for you)</span>
      <input type="text" name="title" id="support-case-title" maxlength="200">
    </label>
    <?php if ($loose !== []): ?>
    <label class="field" for="support-case-bundle">
      <span class="field-label">The bundle you sent</span>
      <select name="bundle" id="support-case-bundle">
        <option value="">none yet</option>
        <?php foreach ($loose as $row): ?>
          <option value="<?= e(Format::str($row, 'id', '')) ?>"><?= e(Format::str($row, 'id', '')) ?></option>
        <?php endforeach; ?>
      </select>
    </label>
    <?php endif; ?>
    <p><button type="submit" class="btn btn-primary">Open a case</button></p>
  </form>
</section>

<?php if ($caseOpen !== null): ?>
<section class="card" id="support-case">
  <h2>Case <?= e($caseNo) ?><?= Format::str($caseOpen, 'title', '') !== '' ? ': ' . e(Format::str($caseOpen, 'title', '')) : '' ?></h2>
  <p class="muted small">
    Opened <?= e(Format::timestamp($caseOpen['opened_utc'] ?? null)) ?><?php if (Format::str($caseOpen, 'closed_utc', '') !== ''): ?>,
    closed <?= e(Format::timestamp($caseOpen['closed_utc'] ?? null)) ?><?php endif; ?>.
    Its names key holds <?= e(Format::str($caseOpen, 'names', '0')) ?> name(s) and stays on this manager until you
    delete the case.
  </p>
  <form method="post" action="<?= e(url('support')) ?>" class="inline-form">
    <input type="hidden" name="_csrf" value="<?= e($csrfValue) ?>">
    <input type="hidden" name="case" value="<?= e($caseNo) ?>">
    <?php if (Format::str($caseOpen, 'closed_utc', '') === ''): ?>
      <input type="hidden" name="action" value="case_close">
      <button type="submit" class="btn btn-quiet btn-small">Close the case</button>
    <?php else: ?>
      <input type="hidden" name="action" value="case_reopen">
      <button type="submit" class="btn btn-quiet btn-small">Reopen</button>
    <?php endif; ?>
  </form>

  <h3>Bundles</h3>
  <?php foreach (Format::rows($caseOpen, 'bundle_rows') as $row): $rowId = Format::str($row, 'id', ''); ?>
    <p><a href="<?= e(url('support', ['id' => $rowId])) ?>#support-review"><?= e($rowId) ?></a>
      <span class="muted small"><?= !empty($row['packaged']) ? 'packaged' : 'not packaged yet' ?></span></p>
  <?php endforeach; ?>
  <form method="post" action="<?= e(url('support')) ?>" class="inline-form">
    <input type="hidden" name="_csrf" value="<?= e($csrfValue) ?>">
    <input type="hidden" name="action" value="case_prepare">
    <input type="hidden" name="case" value="<?= e($caseNo) ?>">
    <select name="days" aria-label="Logs from the last">
      <?php foreach ([1, 3, 7, 14] as $days): ?>
        <option value="<?= $days ?>"<?= $days === 3 ? ' selected' : '' ?>><?= $days ?> day<?= $days === 1 ? '' : 's' ?></option>
      <?php endforeach; ?>
    </select>
    <input type="text" name="problem" maxlength="2000" aria-label="What this bundle is for"
           placeholder="What this bundle is for">
    <label class="check">
      <input type="checkbox" name="learning" value="1">
      You may keep it as learning material (names hidden, to test and improve our analysis, also after
      the case is closed)
    </label>
    <button type="submit" class="btn btn-quiet btn-small">Prepare another bundle for this case</button>
  </form>

  <details>
    <summary class="muted small">A bundle made on a KVM host before the manager was up</summary>
    <form method="post" action="<?= e(url('support', ['case' => $caseNo])) ?>" class="stack-form">
      <input type="hidden" name="_csrf" value="<?= e($csrfValue) ?>">
      <input type="hidden" name="action" value="case_key">
      <input type="hidden" name="case" value="<?= e($caseNo) ?>">
      <label class="field" for="support-key-text">
        <span class="field-label">Paste its names key (the <code>.names.txt</code> that <code>--support</code> wrote beside it)</span>
        <textarea name="text" id="support-key-text" rows="5" required></textarea>
      </label>
      <p><button type="submit" class="btn btn-quiet btn-small">Keep it with the case</button>
        <span class="muted small">our replies about the host then read back too; where its placeholders mean other
          machines than the case's, both names are shown</span></p>
    </form>
  </details>

  <h3>Replies</h3>
  <?php foreach ($replies as $reply): $replyId = Format::str($reply, 'id', ''); ?>
    <div class="support-reply" id="support-reply-<?= e($replyId) ?>">
      <p class="muted small">Reply <?= e($replyId) ?>, in your names</p>
      <pre class="support-file"><?= e(Format::str($reply, 'translated', '')) ?></pre>
      <?php $unknown = is_array($reply['unknown'] ?? null) ? $reply['unknown'] : []; ?>
      <?php if ($unknown !== []): ?>
        <p class="muted small">Not in this case's key, left as written: <?= e(implode(', ', array_map('strval', $unknown))) ?></p>
      <?php endif; ?>
      <details><summary class="muted small">As we wrote it</summary>
        <pre class="support-file"><?= e(Format::str($reply, 'received', '')) ?></pre></details>
    </div>
  <?php endforeach; ?>
  <form method="post" action="<?= e(url('support', ['case' => $caseNo])) ?>" class="stack-form">
    <input type="hidden" name="_csrf" value="<?= e($csrfValue) ?>">
    <input type="hidden" name="action" value="case_reply">
    <input type="hidden" name="case" value="<?= e($caseNo) ?>">
    <label class="field" for="support-reply-text">
      <span class="field-label">Paste our reply</span>
      <textarea name="text" id="support-reply-text" rows="6" required></textarea>
    </label>
    <p><button type="submit" class="btn btn-primary">Add the reply</button></p>
  </form>

  <h3>Your answer</h3>
  <form method="post" action="<?= e(url('support', ['case' => $caseNo])) ?>#support-answer" class="stack-form">
    <input type="hidden" name="_csrf" value="<?= e($csrfValue) ?>">
    <input type="hidden" name="action" value="case_write">
    <input type="hidden" name="case" value="<?= e($caseNo) ?>">
    <label class="field" for="support-answer-text">
      <span class="field-label">Write it in your own names</span>
      <textarea name="text" id="support-answer-text" rows="5" required></textarea>
    </label>
    <p><button type="submit" class="btn btn-quiet">Put it into the case's placeholders</button>
      <span class="muted small">secrets and the names this case knows are replaced; check the result before you send it</span></p>
  </form>
  <?php if ($outgoing !== null): ?>
    <div id="support-answer">
      <p class="muted small">Copy this into your e-mail to us<?= (int) ($outgoing['new_names'] ?? 0) > 0
          ? ' (' . (int) $outgoing['new_names'] . ' new name(s) added to the case\'s key)' : '' ?>:</p>
      <textarea class="support-key-text" readonly rows="6" aria-label="Your answer, ready to send"><?= e(Format::str($outgoing, 'text', '')) ?></textarea>
    </div>
  <?php endif; ?>
</section>
<?php endif; ?>

<?php if ($bundles !== []): ?>
<section class="card">
  <h2>Prepared bundles</h2>
  <p class="muted small">The newest five are kept on this manager, besides those a case holds; a case's bundles go
    when the case is deleted.</p>
  <div class="table-wrap">
    <table class="grid">
      <thead><tr><th>Bundle</th><th>Prepared</th><th>Logs</th><th>Names</th><th>Files</th><th>Packaged</th><th>Case</th><th></th></tr></thead>
      <tbody>
      <?php foreach ($bundles as $row): $rowId = Format::str($row, 'id', ''); ?>
        <tr>
          <td><a href="<?= e(url('support', ['id' => $rowId])) ?>"><?= e($rowId) ?></a></td>
          <td><?= e(Format::timestamp($row['created_utc'] ?? null)) ?></td>
          <td><?= e(Format::str($row, 'days')) ?> day(s)</td>
          <td><?= !empty($row['keep_names']) ? 'kept' : 'replaced' ?></td>
          <td><?= e(Format::str($row, 'files')) ?></td>
          <td><?= !empty($row['packaged']) ? e(Format::bytes($row['bundle_bytes'] ?? 0)) : '<span class="muted">not yet</span>' ?></td>
          <?php $inCase = Format::str($row, 'case', ''); ?>
          <td><?= $inCase !== '' ? '<a href="' . e(url('support', ['case' => $inCase])) . '#support-case">' . e($inCase) . '</a>' : '' ?></td>
          <td class="actions-col">
            <?php if ($inCase === ''): ?>
            <form method="post" action="<?= e(url('support')) ?>" class="inline-form"
                  onsubmit="return confirm('Delete this bundle, its key and its packed file from the manager?');">
              <input type="hidden" name="_csrf" value="<?= e($csrfValue) ?>">
              <input type="hidden" name="action" value="delete">
              <input type="hidden" name="id" value="<?= e($rowId) ?>">
              <button type="submit" class="btn btn-quiet btn-small">Delete</button>
            </form>
            <?php endif; ?>
          </td>
        </tr>
      <?php endforeach; ?>
      </tbody>
    </table>
  </div>
</section>
<?php endif; ?>

<?php if ($open !== null): ?>
<section class="card" id="support-review">
  <h2><?= e($bundleId) ?></h2>
  <p class="muted small">
    <strong>2. Read through it.</strong> Open any file to see exactly what would be sent;
    remove any you'd rather not send. <code>manifest.json</code> says what the bundle is and stays.
    To edit lines rather than remove files, use <code>vmbackup support-bundle</code> on the manager
    (docs/SUPPORT-BUNDLE.md).
  </p>
  <div class="table-wrap">
    <table class="grid">
      <thead><tr><th>File</th><th>Size</th><th></th></tr></thead>
      <tbody>
      <?php foreach ($files as $file): $path = Format::str($file, 'path', ''); ?>
        <?php if (!empty($file['removed'])): ?>
          <tr class="muted"><td><s><?= e($path) ?></s></td><td>removed</td><td></td></tr>
          <?php continue; endif; ?>
        <tr>
          <td><a href="<?= e(url('support', ['id' => $bundleId, 'file' => $path])) ?>#support-file"><?= e($path) ?></a>
            <?php if (!empty($file['edited'])): ?><span class="badge badge-warning">edited</span><?php endif; ?></td>
          <td><?= e(Format::bytes($file['bytes'] ?? 0)) ?></td>
          <td class="actions-col">
            <?php if ($path !== 'manifest.json'): ?>
            <form method="post" action="<?= e(url('support')) ?>" class="inline-form">
              <input type="hidden" name="_csrf" value="<?= e($csrfValue) ?>">
              <input type="hidden" name="action" value="remove">
              <input type="hidden" name="id" value="<?= e($bundleId) ?>">
              <input type="hidden" name="path" value="<?= e($path) ?>">
              <button type="submit" class="btn btn-quiet btn-small">Remove</button>
            </form>
            <?php endif; ?>
          </td>
        </tr>
      <?php endforeach; ?>
      </tbody>
    </table>
  </div>

  <form method="post" action="<?= e(url('support')) ?>" class="stack-form">
    <input type="hidden" name="_csrf" value="<?= e($csrfValue) ?>">
    <input type="hidden" name="action" value="package">
    <input type="hidden" name="id" value="<?= e($bundleId) ?>">
    <p><button type="submit" class="btn btn-primary">3. Package<?= $packaged ? ' again' : '' ?></button>
      <span class="muted small">checks every file once more for secrets and names, then packs it and seals
        it so that only Bootfact support can open it</span></p>
  </form>

  <?php if ($packaged): ?>
    <p>
      <a class="btn btn-primary" href="<?= e(url('support', ['id' => $bundleId, 'download' => 'bundle'])) ?>">4. Download the bundle</a>
      <span class="muted small"><?= e(Format::bytes($open['bundle_bytes'] ?? 0)) ?><?= !empty($open['sealed']) ? ', sealed' : '' ?>
        &mdash; this is the file to send. Sealed, it is unreadable to anyone but us wherever it travels; what is
        inside is exactly what you reviewed above.</span>
    </p>
  <?php endif; ?>
  <?php if (!empty($open['has_key'])): ?>
    <p>
      <a class="btn btn-quiet" href="<?= e(url('support', ['id' => $bundleId, 'download' => 'key'])) ?>">Download the names key</a>
      <span class="muted small"><strong>don't send it</strong>. It stays on this manager<?= Format::str($open, 'case', '') !== ''
          ? ' with case ' . e(Format::str($open, 'case', '')) . ', which shows our replies in your names'
          : '; open a case under our number to have our replies shown in your names' ?>.</span>
    </p>
  <?php endif; ?>
</section>
<?php endif; ?>

<?php if (is_array($viewing ?? null)): ?>
<section class="card" id="support-file">
  <h2><?= e(Format::str($viewing, 'path')) ?></h2>
  <?php if (!empty($viewing['truncated'])): ?>
    <p class="muted small">The first 512 KiB of <?= e(Format::bytes($viewing['bytes'] ?? 0)) ?>; the whole file is in the bundle.</p>
  <?php endif; ?>
  <pre class="support-file"><?= e(Format::str($viewing, 'text', '')) ?></pre>
</section>
<?php endif; ?>
