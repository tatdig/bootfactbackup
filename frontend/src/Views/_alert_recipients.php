<?php

/**
 * Settings, Alert e-mails: who gets them, and how much each address is told
 * (GET /notify/recipients, vmbackup.recipients).
 *
 * A private address gets the messages whole: machine names, the error in the
 * agent's words, file paths. A public one - a shared mailbox, a phone, someone
 * outside the team - gets a short message: what kind of problem, at which site,
 * "look at site X". The tick is the only thing that decides it.
 *
 * @var array<string, mixed>|null $recipients
 * @var string|null $recipientsError
 * @var bool $canManage
 * @var string $csrfToken
 * @var string $user
 */

$rcp = is_array($recipients ?? null) ? $recipients : null;
$rcpRows = $rcp !== null ? \Vmbackup\Format::rows($rcp, 'recipients') : [];
$rcpSource = $rcp !== null ? \Vmbackup\Format::str($rcp, 'source', '') : '';
$rcpSmtp = $rcp !== null && \Vmbackup\Format::toBool($rcp, 'smtp_enabled', false);
// Three empty rows to add addresses into; more after saving.
$rcpBlank = 3;
?>
<section class="card" id="alert-recipients">
  <div class="card-head">
    <h2>Alert e-mails</h2>
    <?php if ($rcp !== null): ?>
      <span class="muted"><?= $rcpSource === 'page' ? 'set on this page' : 'from config.yaml' ?></span>
    <?php endif; ?>
  </div>
  <p class="muted small">
    Tick <strong>Private</strong> for an address that may see the details: machine names,
    the error, file paths. Leave it unticked for a <strong>public</strong> address - a shared
    mailbox, a phone, someone outside the team: it gets a short message naming only the kind of
    problem and the site, for example <em>site ACME-VMWARE: has backups that are overdue - look at
    site ACME-VMWARE</em>.
  </p>

  <?php if (is_string($recipientsError ?? null) && $recipientsError !== ''): ?>
    <div class="banner banner-error banner-prominent">
      <strong>Could not read the alert addresses.</strong>
      <div class="banner-detail"><?= e($recipientsError) ?></div>
    </div>
  <?php elseif ($rcp === null): ?>
    <p class="muted">The backend did not report the alert addresses.</p>
  <?php else: ?>
    <?php if (!$rcpSmtp): ?>
      <div class="banner banner-warning">
        <strong>E-mail alerts are switched off.</strong>
        <div class="banner-detail">The addresses below are kept, but nothing is sent until
          <code>notify.smtp</code> is enabled in <code>config.yaml</code>.</div>
      </div>
    <?php endif; ?>

    <?php if (!$canManage): ?>
      <div class="table-wrap">
        <table class="grid">
          <thead><tr><th>Address</th><th>Gets</th></tr></thead>
          <tbody>
            <?php foreach ($rcpRows as $row): ?>
              <tr>
                <td><?= e(\Vmbackup\Format::str($row, 'address', '')) ?></td>
                <td><?= \Vmbackup\Format::toBool($row, 'private', false) ? 'private: full details' : 'public: short message' ?></td>
              </tr>
            <?php endforeach; ?>
          </tbody>
        </table>
      </div>
      <p class="muted">Changing the addresses needs the <code>storage.manage</code> permission.</p>
    <?php else: ?>
      <form method="post" action="<?= e(url('settings')) ?>">
        <input type="hidden" name="_csrf" value="<?= e($csrfToken) ?>">
        <input type="hidden" name="action" value="recipients-save">
        <div class="table-wrap">
          <table class="grid">
            <thead><tr><th>Address</th><th>Private (full details)</th></tr></thead>
            <tbody>
              <?php $index = 0; ?>
              <?php foreach ($rcpRows as $row): ?>
                <tr>
                  <td><input type="email" name="rcp_address[<?= $index ?>]" id="rcp-address-<?= $index ?>"
                             value="<?= e(\Vmbackup\Format::str($row, 'address', '')) ?>"
                             aria-label="Address"></td>
                  <td><label class="checkbox"><input type="checkbox" name="rcp_private[<?= $index ?>]" value="1"
                             id="rcp-private-<?= $index ?>"<?= \Vmbackup\Format::toBool($row, 'private', false) ? ' checked' : '' ?>>
                      <span>Private</span></label></td>
                </tr>
                <?php $index++; ?>
              <?php endforeach; ?>
              <?php for ($blank = 0; $blank < $rcpBlank; $blank++, $index++): ?>
                <tr>
                  <td><input type="email" name="rcp_address[<?= $index ?>]" id="rcp-address-<?= $index ?>"
                             value="" placeholder="add an address" aria-label="New address"></td>
                  <td><label class="checkbox"><input type="checkbox" name="rcp_private[<?= $index ?>]" value="1"
                             id="rcp-private-<?= $index ?>"><span>Private</span></label></td>
                </tr>
              <?php endfor; ?>
            </tbody>
          </table>
        </div>
        <p class="field-hint">Clear an address to remove it. A new address starts public.</p>
        <p><button type="submit" class="btn btn-primary">Save alert addresses</button></p>
      </form>

      <?php if ($rcpSource === 'page'): ?>
        <form method="post" action="<?= e(url('settings')) ?>" class="inline-form">
          <input type="hidden" name="_csrf" value="<?= e($csrfToken) ?>">
          <input type="hidden" name="action" value="recipients-reset">
          <button type="submit" class="btn btn-quiet">Use config.yaml</button>
          <span class="field-hint">Forgets this list and follows <code>notify.smtp.to</code> (private)
            and <code>to_short</code> (public) again.</span>
        </form>
      <?php endif; ?>
    <?php endif; ?>
  <?php endif; ?>
</section>
