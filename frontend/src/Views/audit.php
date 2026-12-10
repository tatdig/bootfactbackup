<?php

/**
 * Audit log: GET index.php?r=audit[&action=...][&username=...][&outcome=...][&limit=N].
 *
 * Read-only by design. The trail is append-only, so this page deliberately has
 * no edit or delete affordance anywhere. The filter form is a GET, so it needs
 * no CSRF token; every value it displays goes through e().
 *
 * @var array<int, array<string, mixed>> $entries newest first
 * @var string $action
 * @var string $username
 * @var string $outcome
 * @var int $limit
 * @var array<int, int> $limits
 * @var array<int, string> $actions
 * @var int $total
 * @var bool $filtered
 */

$entryList = isset($entries) && is_array($entries) ? $entries : [];
$filterAction = isset($action) && is_string($action) ? $action : '';
$filterUsername = isset($username) && is_string($username) ? $username : '';
$filterOutcome = isset($outcome) && is_string($outcome) ? $outcome : '';
$pageLimit = isset($limit) ? (int) $limit : 100;
$limitList = isset($limits) && is_array($limits) ? $limits : [50, 100, 250, 500];
$actionList = isset($actions) && is_array($actions) ? $actions : [];
$totalCount = isset($total) ? (int) $total : 0;
$isFiltered = !empty($filtered);

/** Multi-byte-safe truncation; the full value stays in the title attribute. */
$truncate = static function (string $text, int $limit): string {
    if (function_exists('mb_strlen') && function_exists('mb_substr')) {
        if (mb_strlen($text, 'UTF-8') <= $limit) {
            return $text;
        }
        return mb_substr($text, 0, $limit, 'UTF-8') . "\u{2026}";
    }
    if (strlen($text) <= $limit) {
        return $text;
    }
    return substr($text, 0, $limit) . "\u{2026}";
};

$outcomeClass = static function (string $outcome): string {
    return match (strtolower($outcome)) {
        'success' => 'badge badge-success',
        'failure' => 'badge badge-failed',
        default => 'badge badge-unknown',
    };
};

$outcomeLabel = static function (string $outcome): string {
    return match (strtolower($outcome)) {
        'success' => 'Success',
        'failure' => 'Failure',
        default => $outcome === '' ? 'Unknown' : $outcome,
    };
};

$sourceLabel = static function (string $source): string {
    return match (strtolower($source)) {
        'local' => 'Local',
        'ldap' => 'LDAP',
        'system' => 'System',
        default => $source === '' ? \Vmbackup\Format::DASH : $source,
    };
};
?>
<div class="pagehead">
  <h1>Audit log</h1>
  <a class="btn btn-quiet" href="<?= e(url('audit')) ?>">Reload</a>
</div>

<div class="banner banner-info">
  <strong>The audit trail is append-only.</strong>
  Every authentication attempt and every state-changing action is recorded here and can
  never be edited or deleted from this interface.
</div>

<section class="card">
  <h2>Filter</h2>
  <!-- GET form: the route is carried as a hidden field because a GET form
       replaces the query string of its action URL. No CSRF token is needed. -->
  <form method="get" action="<?= e(app_base_path() . '/index.php') ?>" class="filter-form">
    <input type="hidden" name="r" value="audit">
    <label class="field">
      <span class="field-label">Action</span>
      <input type="text" name="action" value="<?= e($filterAction) ?>" list="audit-actions" placeholder="all actions">
      <?php if ($actionList !== []): ?>
        <datalist id="audit-actions">
          <?php foreach ($actionList as $knownAction): ?>
            <option value="<?= e((string) $knownAction) ?>"></option>
          <?php endforeach; ?>
        </datalist>
      <?php endif; ?>
    </label>
    <label class="field">
      <span class="field-label">User name</span>
      <input type="text" name="username" value="<?= e($filterUsername) ?>" maxlength="190" placeholder="all users">
    </label>
    <label class="field">
      <span class="field-label">Outcome</span>
      <select name="outcome">
        <option value="">Any outcome</option>
        <option value="success"<?= $filterOutcome === 'success' ? ' selected' : '' ?>>Success</option>
        <option value="failure"<?= $filterOutcome === 'failure' ? ' selected' : '' ?>>Failure</option>
      </select>
    </label>
    <label class="field">
      <span class="field-label">Limit</span>
      <select name="limit">
        <?php foreach ($limitList as $limitOption): ?>
          <option value="<?= e((string) $limitOption) ?>"<?= ((int) $limitOption === $pageLimit) ? ' selected' : '' ?>><?= e((string) $limitOption) ?></option>
        <?php endforeach; ?>
      </select>
    </label>
    <button type="submit" class="btn btn-primary">Apply</button>
    <?php if ($isFiltered): ?>
      <a class="btn btn-quiet" href="<?= e(url('audit')) ?>">Clear filters</a>
    <?php endif; ?>
  </form>

  <?php if ($actionList !== []): ?>
    <p class="muted small">
      Common actions:
      <?php foreach ($actionList as $index => $knownAction): ?>
        <?= $index > 0 ? ' &middot; ' : ' ' ?><a href="<?= e(url('audit', ['action' => (string) $knownAction])) ?>"><?= e((string) $knownAction) ?></a>
      <?php endforeach; ?>
    </p>
  <?php endif; ?>
</section>

<section class="card">
  <div class="card-head">
    <h2>Entries</h2>
    <span class="muted">
      <?= e((string) count($entryList)) ?> shown &middot;
      <?= e((string) $totalCount) ?> recorded in total
    </span>
  </div>

  <?php if ($entryList === []): ?>
    <?php if ($isFiltered): ?>
      <p class="muted">No audit entries match these filters. Clear them to see the whole trail.</p>
    <?php else: ?>
      <p class="muted">No audit entries are recorded yet.</p>
    <?php endif; ?>
  <?php else: ?>
    <div class="table-wrap">
      <table class="grid">
        <thead>
          <tr>
            <th>When</th>
            <th>User name</th>
            <th>Auth source</th>
            <th>Action</th>
            <th>Target</th>
            <th>Outcome</th>
            <th>Detail</th>
          </tr>
        </thead>
        <tbody>
          <?php foreach ($entryList as $entry): ?>
            <?php
            if (!is_array($entry)) {
                continue;
            }
            $rowOutcome = strtolower(\Vmbackup\Format::str($entry, 'outcome', 'success'));
            $rowUsername = \Vmbackup\Format::str($entry, 'username', '');
            $rowSource = \Vmbackup\Format::str($entry, 'auth_source', 'system');
            $rowAction = \Vmbackup\Format::str($entry, 'action', '');
            $rowTarget = \Vmbackup\Format::str($entry, 'target', '');
            $rowDetailRaw = $entry['detail'] ?? null;
            $rowDetail = is_string($rowDetailRaw) ? trim($rowDetailRaw) : '';
            ?>
            <tr>
              <td>
                <?= e(\Vmbackup\Format::timestamp($entry['ts_utc'] ?? null)) ?>
                <div class="sub muted"><?= e(\Vmbackup\Format::relative($entry['ts_utc'] ?? null)) ?></div>
              </td>
              <td>
                <?php if ($rowUsername === ''): ?>
                  <span class="muted"><?= e(\Vmbackup\Format::DASH) ?></span>
                <?php else: ?>
                  <a href="<?= e(url('audit', ['username' => $rowUsername])) ?>"><?= e($rowUsername) ?></a>
                <?php endif; ?>
              </td>
              <td><?= e($sourceLabel($rowSource)) ?></td>
              <td>
                <?php if ($rowAction === ''): ?>
                  <span class="muted"><?= e(\Vmbackup\Format::DASH) ?></span>
                <?php else: ?>
                  <a href="<?= e(url('audit', ['action' => $rowAction])) ?>"><code><?= e($rowAction) ?></code></a>
                <?php endif; ?>
              </td>
              <td><?= e($rowTarget === '' ? \Vmbackup\Format::DASH : $rowTarget) ?></td>
              <td>
                <span class="<?= e($outcomeClass($rowOutcome)) ?>"><?= e($outcomeLabel($rowOutcome)) ?></span>
              </td>
              <td>
                <?php if ($rowDetail === ''): ?>
                  <span class="muted"><?= e(\Vmbackup\Format::DASH) ?></span>
                <?php else: ?>
                  <span title="<?= e($rowDetail) ?>"><?= e($truncate($rowDetail, 160)) ?></span>
                <?php endif; ?>
              </td>
            </tr>
          <?php endforeach; ?>
        </tbody>
      </table>
    </div>
    <p class="muted small">
      Detail is truncated in the table; hover a row's detail to read the full value. Entries are
      ordered newest first and capped at the selected limit.
    </p>
  <?php endif; ?>
</section>
