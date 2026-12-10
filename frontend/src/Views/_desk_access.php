<?php

declare(strict_types=1);

use Vmbackup\Format;

/**
 * Who may reach each restore desk's desktop: the operators' tunnel keys
 * (administrators only; DeskAccessController). One block per desk, its keys with
 * their status and last use, and the forms that issue, rotate and revoke them.
 *
 * @var array<int, array<string, mixed>> $deskAccess GET /desks/access ['desks']
 * @var int $deskGraceHours
 * @var string $csrf
 */
$statusClass = ['active' => 'badge-ok', 'retiring' => 'badge-warning', 'retired' => 'badge-cancelled', 'revoked' => 'badge-failed'];
$graceChoices = [0 => 'none', 24 => '1 day', 72 => '3 days', 168 => '7 days', 336 => '14 days'];
?>
<details class="card site-group desk-access" id="desk-access" data-remember="desk-access" open>
  <summary class="site-summary">
    <span class="site-name">Operator access to the restore desks</span>
    <span class="muted small">tunnel keys: one per operator per desk; the manager keeps public keys only</span>
  </summary>
  <?php foreach ($deskAccess as $deskRow): ?>
    <?php
    $desk = Format::str($deskRow, 'desk', '');
    $keys = Format::rows($deskRow, 'keys');
    $last = is_array($deskRow['last_exchange'] ?? null) ? $deskRow['last_exchange'] : null;
    $unknown = Format::rows($deskRow, 'unknown_on_desk');
    $current = array_filter($keys, static fn (array $k): bool => in_array(Format::str($k, 'status', ''), ['active', 'retiring'], true));
    $history = array_filter($keys, static fn (array $k): bool => !in_array(Format::str($k, 'status', ''), ['active', 'retiring'], true));
    ?>
    <section class="desk-access-desk" id="desk-access-<?= e($desk) ?>">
      <h3><?= e($desk) ?> <span class="muted small"><?= e(Format::str($deskRow, 'host', '')) ?><?php if ($deskRow['enabled'] ?? false): ?>,
        launcher on 127.0.0.1:<?= (int) ($deskRow['launcher_port'] ?? 13389) ?><?php endif; ?></span></h3>
      <?php if (!($deskRow['enabled'] ?? false)): ?>
        <p class="muted">Tunnel keys are not set up on this desk yet (vmbackup-desk-access-setup on the desk,
          then <code>access_id_file</code> in its <code>desks</code> entry in config.yaml).</p>
        </section>
        <?php continue; ?>
      <?php endif; ?>

      <p class="muted small">
        <?php if ($last === null): ?>
          Not contacted yet.
        <?php elseif (($last['ok'] ?? false) === true): ?>
          Last exchange <?= e(Format::timestamp($last['checked_utc'] ?? null)) ?>: <?= e(Format::str($last, 'detail', '')) ?>
          <?php if (($last['in_step'] ?? null) === false): ?><span class="badge badge-warning">the desk's list differs</span><?php endif; ?>
        <?php else: ?>
          <span class="badge badge-failed">desk not reached</span> <?= e(Format::timestamp($last['checked_utc'] ?? null)) ?>:
          <?= e(Format::str($last, 'detail', '')) ?>
        <?php endif; ?>
      </p>

      <?php if ($unknown): ?>
        <div class="banner banner-warning">
          The desk has <?= count($unknown) ?> <?= count($unknown) === 1 ? 'key' : 'keys' ?> the manager does not:
          <?php foreach ($unknown as $u): ?>
            <code><?= e(Format::str($u, 'id', '')) ?></code> (<?= e(Format::str($u, 'fingerprint', '')) ?>)
          <?php endforeach; ?>.
          <?= ($deskRow['managed'] ?? false) ? 'It goes at the next delivery.' : 'Until the manager holds a key for this desk it changes nothing there; to keep such a key, add its public half below.' ?>
        </div>
      <?php endif; ?>

      <?php if ($current): ?>
        <div class="table-wrap">
        <table class="grid">
          <thead><tr><th>Operator</th><th>Key</th><th>Status</th><th>Issued</th><th>Last used</th><th></th></tr></thead>
          <tbody>
          <?php foreach ($current as $k): ?>
            <?php $state = Format::str($k, 'status', ''); $keyId = Format::str($k, 'key_id', ''); ?>
            <tr>
              <td><?= e(Format::str($k, 'operator', '')) ?></td>
              <td><code><?= e($keyId) ?></code><br><span class="muted small"><?= e(Format::str($k, 'fingerprint', '')) ?></span></td>
              <td><span class="badge <?= e($statusClass[$state] ?? '') ?>"><?= e($state) ?></span>
                <?php if ($state === 'retiring'): ?><br><span class="muted small">until <?= e(Format::timestamp($k['retires_utc'] ?? null)) ?> or the new key's first use</span><?php endif; ?></td>
              <td><?= e(Format::timestamp($k['created_utc'] ?? null)) ?><br><span class="muted small">by <?= e(Format::str($k, 'created_by', '')) ?>, <?= e(Format::str($k, 'origin', '')) ?></span></td>
              <td><?= e(Format::timestamp($k['last_used_utc'] ?? null, 'never')) ?></td>
              <td>
                <?php if ($state === 'active'): ?>
                  <form method="post" action="<?= e(url('desks.key.rotate')) ?>" class="inline-form">
                    <input type="hidden" name="_csrf" value="<?= e($csrf ?? '') ?>">
                    <input type="hidden" name="desk" value="<?= e($desk) ?>">
                    <input type="hidden" name="key_id" value="<?= e($keyId) ?>">
                    <label class="small">old key works for
                      <select name="grace_hours">
                        <?php foreach ($graceChoices as $hours => $label): ?>
                          <option value="<?= $hours ?>"<?= $hours === $deskGraceHours ? ' selected' : '' ?>><?= e($label) ?></option>
                        <?php endforeach; ?>
                      </select></label>
                    <button type="submit" class="btn btn-small">Rotate</button>
                  </form>
                <?php endif; ?>
                <form method="post" action="<?= e(url('desks.key.revoke')) ?>" class="inline-form"
                      onsubmit="return confirm('Revoke <?= e($keyId) ?>? It stops opening <?= e($desk) ?> at once.');">
                  <input type="hidden" name="_csrf" value="<?= e($csrf ?? '') ?>">
                  <input type="hidden" name="desk" value="<?= e($desk) ?>">
                  <input type="hidden" name="key_id" value="<?= e($keyId) ?>">
                  <input type="text" name="reason" placeholder="why (audit log)" maxlength="200">
                  <button type="submit" class="btn btn-quiet btn-small">Revoke</button>
                </form>
              </td>
            </tr>
          <?php endforeach; ?>
          </tbody>
        </table>
        </div>
      <?php else: ?>
        <p class="muted">No operator can reach this desk's desktop through the manager's keys.</p>
      <?php endif; ?>

      <form method="post" action="<?= e(url('desks.key.create')) ?>" class="desk-key-create">
        <input type="hidden" name="_csrf" value="<?= e($csrf ?? '') ?>">
        <input type="hidden" name="desk" value="<?= e($desk) ?>">
        <label>Operator <input type="text" name="operator" required maxlength="40" pattern="[A-Za-z0-9][A-Za-z0-9._\-]{0,39}"
               placeholder="e.g. anna"></label>
        <details>
          <summary class="small">The operator made their own key? Paste its public half instead</summary>
          <textarea name="public_key" rows="2" cols="70" placeholder="ssh-ed25519 AAAA... (leave empty: the manager generates the pair)"></textarea>
        </details>
        <button type="submit" class="btn btn-small">Issue a key</button>
      </form>

      <?php if ($history): ?>
        <details>
          <summary class="small muted"><?= count($history) ?> retired or revoked</summary>
          <table class="grid">
            <thead><tr><th>Operator</th><th>Key</th><th>Status</th><th>Issued</th><th>Ended</th></tr></thead>
            <tbody>
            <?php foreach ($history as $k): ?>
              <?php $state = Format::str($k, 'status', ''); ?>
              <tr>
                <td><?= e(Format::str($k, 'operator', '')) ?></td>
                <td><code><?= e(Format::str($k, 'key_id', '')) ?></code></td>
                <td><span class="badge <?= e($statusClass[$state] ?? '') ?>"><?= e($state) ?></span></td>
                <td><?= e(Format::timestamp($k['created_utc'] ?? null)) ?>, <?= e(Format::str($k, 'created_by', '')) ?></td>
                <td><?php if ($state === 'revoked'): ?>
                    <?= e(Format::timestamp($k['revoked_utc'] ?? null)) ?>, <?= e(Format::str($k, 'revoked_by', '')) ?>
                    <?php if (Format::str($k, 'revoke_reason', '') !== ''): ?><br><span class="muted"><?= e(Format::str($k, 'revoke_reason', '')) ?></span><?php endif; ?>
                  <?php else: ?>
                    <?= e(Format::timestamp($k['retires_utc'] ?? null)) ?>
                  <?php endif; ?></td>
              </tr>
            <?php endforeach; ?>
            </tbody>
          </table>
        </details>
      <?php endif; ?>
    </section>
  <?php endforeach; ?>
</details>
