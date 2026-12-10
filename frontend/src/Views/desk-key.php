<?php

declare(strict_types=1);

use Vmbackup\Format;

/**
 * The key just issued or rotated, shown once (DeskAccessController). When the
 * manager generated the pair, this page is the only place its private half ever
 * appears: it is not stored, and reloading the page does not bring it back.
 *
 * @var string $desk
 * @var array<string, mixed> $key
 * @var array<string, mixed> $delivery
 * @var string $privateKey
 * @var string $keyFile
 * @var string $launcherFile
 * @var string $launcher
 * @var bool $hasHostKey
 */
$keyId = Format::str($key, 'key_id', '');
$operator = Format::str($key, 'operator', '');
$delivered = ($delivery['ok'] ?? false) === true;
?>
<h1>Key <?= e($keyId) ?> for <?= e($operator) ?> on <?= e($desk) ?></h1>

<?php if ($delivered): ?>
  <div class="banner banner-success">The key is on <?= e($desk) ?> and works now.</div>
<?php else: ?>
  <div class="banner banner-error"><?= e($desk) ?> could not be reached (<?= e(Format::str($delivery, 'detail', 'no answer')) ?>).
    The key is recorded and reaches the desk with the next delivery (every 15 minutes).</div>
<?php endif; ?>

<div class="card">
  <p>Fingerprint <code><?= e(Format::str($key, 'fingerprint', '')) ?></code></p>

  <?php if ($privateKey !== ''): ?>
    <div class="banner banner-warning"><strong>This is the only time the private key is shown.</strong>
      The manager does not keep it. Download it now and give it to <?= e($operator) ?> by hand;
      if it is lost, rotate the key.</div>
    <p>
      <a class="btn" download="<?= e($keyFile) ?>"
         href="data:application/octet-stream;base64,<?= e(base64_encode($privateKey)) ?>">Download the private key (<?= e($keyFile) ?>)</a>
      <a class="btn" download="<?= e($launcherFile) ?>"
         href="data:application/octet-stream;base64,<?= e(base64_encode($launcher)) ?>">Download the launcher (<?= e($launcherFile) ?>)</a>
    </p>
    <h3>On the operator's Windows PC</h3>
    <ol>
      <li>Save the private key and the launcher in the same folder (Downloads is fine). The launcher's
        first run moves the key to <code>%USERPROFILE%\.ssh\<?= e($keyFile) ?></code>.</li>
      <li>Make it readable by that Windows account only (the launcher does this too, every time;
        OpenSSH ignores a key others can read): <code>icacls "$HOME\.ssh\<?= e($keyFile) ?>" /inheritance:r /grant:r "${env:USERNAME}:F"</code></li>
      <li>Optional, recommended: give it a passphrase in PowerShell: <code>ssh-keygen -p -f $HOME\.ssh\<?= e($keyFile) ?></code></li>
      <li>Put the launcher anywhere, for example on the desktop, and double-click it. Remote Desktop opens;
        sign in with the desk account's password.</li>
    </ol>
  <?php else: ?>
    <p>This key's public half was pasted, so its private half stays wherever the operator made it.
      The launcher expects it at <code>%USERPROFILE%\.ssh\<?= e($keyFile) ?></code>; edit <code>KEY</code> in it otherwise.</p>
    <p><a class="btn" download="<?= e($launcherFile) ?>"
          href="data:application/octet-stream;base64,<?= e(base64_encode($launcher)) ?>">Download the launcher (<?= e($launcherFile) ?>)</a></p>
  <?php endif; ?>
  <?php if (!$hasHostKey): ?>
    <p class="muted">The desk has not reported its host key yet, so the launcher refuses to connect.
      Download it again from a rotation once the desk has answered.</p>
  <?php endif; ?>

  <p><a href="<?= e(url('sites')) ?>#desk-access-<?= e(rawurlencode($desk)) ?>">Back to the desk's keys</a></p>
</div>
