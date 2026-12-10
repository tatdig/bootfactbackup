<?php

/**
 * Retention: GET/POST index.php?r=retention (TODO P26).
 *
 * Per site, the default for its VMs; per VM, its own setting, what its agent
 * applies (from the agent's report), how far back it reaches today, and what a
 * setting would mean: about how far back, about how much space. Estimates come
 * from the backend (vmbackup.retention), which runs the agents' own rule.
 *
 * @var array<string, mixed> $page  GET /retention
 * @var string|null $error
 * @var string $editSite
 * @var string $editVm
 */

use Vmbackup\Format;

$sites = Format::rows($page ?? [], 'sites');
$loadError = isset($error) && is_string($error) && $error !== '' ? $error : null;
$editingSite = isset($editSite) && is_string($editSite) ? $editSite : '';
$editingVm = isset($editVm) && is_string($editVm) ? $editVm : '';
$maxPoints = (int) ($page['max_points'] ?? 520);

$describe = static function (?array $policy, string $unit = 'chains'): string {
    if ($policy === null) {
        return '—';
    }
    $keep = (int) ($policy['keep'] ?? 0);
    $text = 'newest ' . $keep . ' ' . ($unit === 'records' ? ($keep === 1 ? 'record' : 'records') : ($keep === 1 ? 'chain' : 'chains'));
    $extra = [];
    if ((int) ($policy['weekly'] ?? 0) > 0) {
        $extra[] = (int) $policy['weekly'] . ' weekly';
    }
    if ((int) ($policy['monthly'] ?? 0) > 0) {
        $extra[] = (int) $policy['monthly'] . ' monthly';
    }
    return $text . ($extra !== [] ? ' + ' . implode(' + ', $extra) . ' fulls' : '');
};

$days = static function (mixed $value): string {
    $number = is_numeric($value) ? (float) $value : -1.0;
    if ($number < 0) {
        return '—';
    }
    if ($number < 1.5) {
        return 'about a day';
    }
    if ($number < 21) {
        return round($number) . ' days';
    }
    if ($number < 75) {
        return round($number / 7) . ' weeks';
    }
    return round($number / 30.4) . ' months';
};

$range = static function (array $estimate) use ($days): string {
    $low = $days($estimate['reach_days_low'] ?? -1);
    $high = $days($estimate['reach_days_high'] ?? -1);
    return $low === $high ? $low : $low . ' to ' . $high;
};

$sourceLabel = ['vm' => 'its own', 'site' => 'site default', 'agent' => 'agent\'s own'];

$numberField = static function (string $name, int $value, int $min, int $max, string $label): string {
    return '<label class="retention-field"><span class="field-label">' . e($label) . '</span>'
        . '<input class="retention-num" type="number" name="' . e($name) . '" min="' . $min . '" max="' . $max
        . '" step="1" value="' . $value . '"></label>';
};
?>
<div class="pagehead">
  <h1>Retention</h1>
  <a class="btn btn-quiet" href="<?= e(url('retention')) ?>">Reload</a>
</div>

<div class="banner banner-info">
  <strong>How many backups each machine keeps on its site's repository.</strong>
  A <em>chain</em> is a full backup and the incrementals after it; keeping 2 chains
  keeps the newest two fulls and every night since the older one. Optionally, older
  fulls are kept on their own, one per week or per month, as restore points further
  back. Retention never removes the newest backup that was proved good, and never
  half a chain. A change applies from the machine's next backup.
  <div class="banner-detail"><strong>Offsite is not affected:</strong>
    <?= e((string) ($page['offsite'] ?? 'the offsite copy keeps the newest chain only')) ?>.</div>
</div>

<?php if ($loadError !== null): ?>
  <div class="banner banner-error banner-prominent">
    <strong>Could not load retention.</strong>
    <div class="banner-detail"><?= e($loadError) ?></div>
  </div>
<?php endif; ?>

<?php foreach ($sites as $site): ?>
  <?php
  $siteName = Format::str($site, 'name', '');
  $supported = !empty($site['supported']);
  $agentDefault = (int) ($site['agent_default'] ?? 2);
  $siteDefault = is_array($site['default'] ?? null) ? $site['default'] : null;
  $vmRows = Format::rows($site, 'vms');
  ?>
  <section class="card">
    <div class="card-head">
      <h2><?= e($siteName) ?></h2>
      <span class="muted">
        <?= e(Format::str($site, 'hypervisor', '')) ?>
        <?php if (!empty($site['held'])): ?> · <span class="badge badge-warning">frozen</span><?php endif; ?>
        · <?= e((string) count($vmRows)) ?> machine(s)
      </span>
    </div>

    <?php if (!$supported): ?>
      <div class="banner banner-warning">
        <strong>This site's agent keeps its own number<?= !empty($site['reported']) ? ' (' . e((string) $agentDefault) . ' chains)' : '' ?>.</strong>
        It does not apply a retention set here yet, so this page does not offer one: it
        would say one thing while the agent did another. Update the agent to set it here.
      </div>
    <?php else: ?>
      <form method="post" action="<?= e(url('retention')) ?>" class="filter-form retention-form">
        <input type="hidden" name="_csrf" value="<?= e($csrf ?? '') ?>">
        <input type="hidden" name="action" value="save">
        <input type="hidden" name="site" value="<?= e($siteName) ?>">
        <input type="hidden" name="vm" value="">
        <span class="field-label"><strong>Default for this site's machines</strong>
          <?php if ($siteDefault === null): ?>
            <span class="muted">— the agent's own: newest <?= e((string) $agentDefault) ?> chains</span>
          <?php endif; ?>
        </span>
        <?php
        $d = $siteDefault ?? ['keep' => $agentDefault, 'weekly' => 0, 'monthly' => 0];
        echo $numberField('keep', (int) $d['keep'], 1, 1000, 'Chains');
        echo $numberField('weekly', (int) $d['weekly'], 0, $maxPoints, 'Weekly fulls');
        echo $numberField('monthly', (int) $d['monthly'], 0, $maxPoints, 'Monthly fulls');
        ?>
        <button type="submit" class="btn btn-primary btn-small">Save default</button>
      </form>
      <?php if ($siteDefault !== null): ?>
        <form method="post" action="<?= e(url('retention')) ?>" class="inline-form">
          <input type="hidden" name="_csrf" value="<?= e($csrf ?? '') ?>">
          <input type="hidden" name="action" value="clear">
          <input type="hidden" name="site" value="<?= e($siteName) ?>">
          <input type="hidden" name="vm" value="">
          <button type="submit" class="btn btn-quiet btn-small">Use the agent's own (<?= e((string) $agentDefault) ?>)</button>
        </form>
      <?php endif; ?>
    <?php endif; ?>

    <?php if ($vmRows === []): ?>
      <p class="muted">This site holds no backups yet.</p>
    <?php else: ?>
      <div class="table-wrap">
        <table class="grid">
          <thead>
            <tr>
              <th>Machine</th>
              <th>Keeps</th>
              <th>On the agent</th>
              <th>History today</th>
              <th>With this setting</th>
              <th>Space</th>
              <th class="actions-col">Actions</th>
            </tr>
          </thead>
          <tbody>
            <?php foreach ($vmRows as $vm): ?>
              <?php
              $vmName = Format::str($vm, 'vm', '');
              $unit = Format::str($vm, 'unit', 'chains');
              $effective = is_array($vm['effective'] ?? null) ? $vm['effective'] : null;
              $own = is_array($vm['own'] ?? null) ? $vm['own'] : null;
              $source = Format::str($vm, 'source', 'agent');
              $estimate = is_array($vm['estimate'] ?? null) ? $vm['estimate'] : [];
              $editingThis = $editingSite === $siteName && $editingVm === $vmName;
              ?>
              <tr>
                <td><?= e($vmName) ?></td>
                <td><?= e($describe($effective, $unit)) ?>
                  <div class="sub muted"><?= e($sourceLabel[$source] ?? $source) ?></div></td>
                <td>
                  <?php if (!empty($vm['in_step'])): ?>
                    <span class="badge badge-ok">in effect</span>
                  <?php elseif ($supported): ?>
                    <span class="badge badge-pending">with the next backup</span>
                  <?php else: ?>
                    <span class="muted">its own</span>
                  <?php endif; ?>
                </td>
                <td><?= e($days($vm['reach_days_now'] ?? -1)) ?>
                  <div class="sub muted"><?= e((string) ($vm['runs'] ?? 0)) ?> run(s), a full every
                    <?= e($days($vm['full_interval_days'] ?? -1)) ?></div></td>
                <td><?= $unit === 'records' ? '<span class="muted">—</span>' : e($range($estimate)) ?></td>
                <td><?= $unit === 'records' ? e(Format::bytes($vm['stored_bytes'] ?? 0)) : 'about ' . e(Format::bytes($estimate['bytes'] ?? 0)) ?>
                  <div class="sub muted">now <?= e(Format::bytes($vm['stored_bytes'] ?? 0)) ?><?php if ((int) ($estimate['extra_fulls'] ?? 0) > 0): ?>,
                    +<?= e((string) $estimate['extra_fulls']) ?> older full(s)<?php endif; ?></div></td>
                <td class="actions-col">
                  <?php if ($supported): ?>
                    <a class="btn btn-quiet btn-small" href="<?= e(url('retention', ['site' => $siteName, 'vm' => $vmName])) ?>#edit">Change</a>
                    <?php if ($own !== null): ?>
                      <form method="post" action="<?= e(url('retention')) ?>" class="inline-form">
                        <input type="hidden" name="_csrf" value="<?= e($csrf ?? '') ?>">
                        <input type="hidden" name="action" value="clear">
                        <input type="hidden" name="site" value="<?= e($siteName) ?>">
                        <input type="hidden" name="vm" value="<?= e($vmName) ?>">
                        <button type="submit" class="btn btn-quiet btn-small">Use site default</button>
                      </form>
                    <?php endif; ?>
                  <?php endif; ?>
                </td>
              </tr>
              <?php if ($editingThis && $supported): ?>
                <tr id="edit">
                  <td colspan="7">
                    <form method="post" action="<?= e(url('retention')) ?>" class="filter-form retention-form">
                      <input type="hidden" name="_csrf" value="<?= e($csrf ?? '') ?>">
                      <input type="hidden" name="action" value="save">
                      <input type="hidden" name="site" value="<?= e($siteName) ?>">
                      <input type="hidden" name="vm" value="<?= e($vmName) ?>">
                      <span class="field-label"><strong><?= e($vmName) ?></strong></span>
                      <?php
                      $p = $own ?? $effective ?? ['keep' => $agentDefault, 'weekly' => 0, 'monthly' => 0];
                      echo $numberField('keep', (int) $p['keep'], 1, 1000, $unit === 'records' ? 'Records' : 'Chains');
                      if ($unit !== 'records') {
                          echo $numberField('weekly', (int) ($p['weekly'] ?? 0), 0, $maxPoints, 'Weekly fulls');
                          echo $numberField('monthly', (int) ($p['monthly'] ?? 0), 0, $maxPoints, 'Monthly fulls');
                      }
                      ?>
                      <button type="submit" class="btn btn-primary btn-small">Save</button>
                      <a class="btn btn-quiet btn-small" href="<?= e(url('retention')) ?>">Cancel</a>
                    </form>
                  </td>
                </tr>
              <?php endif; ?>
            <?php endforeach; ?>
          </tbody>
        </table>
      </div>
    <?php endif; ?>
  </section>
<?php endforeach; ?>
