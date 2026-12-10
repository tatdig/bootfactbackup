<?php

/**
 * Settings, Log forwarding: where each agent's logs go (GET /logging).
 *
 * Two things are shown apart because they are different promises. The audit
 * trail (root's commands, deletes under /mnt) is on every agent, and leaves it
 * through the manager's hourly copy of its journal whether or not the site has a
 * syslog server. Forwarding to a syslog server is the site's choice, set here.
 *
 * @var array<string, mixed>|null $logging
 * @var string|null $loggingError
 * @var bool $canManage
 * @var string $csrfToken
 * @var string $user
 */

$log = is_array($logging ?? null) ? $logging : null;
$logManaged = $log !== null && \Vmbackup\Format::toBool($log, 'managed', false);
$logSource = $log !== null ? \Vmbackup\Format::str($log, 'source', '') : '';
$logDefault = $log !== null ? \Vmbackup\Format::row($log, 'default') : [];
$logSites = $log !== null ? \Vmbackup\Format::row($log, 'sites') : [];
$logAgents = $log !== null ? \Vmbackup\Format::rows($log, 'agents') : [];

$describe = static function (array $target): string {
    $host = \Vmbackup\Format::str($target, 'host', '');
    if ($host === '') {
        return 'no forwarding';
    }
    return $host . ':' . (string) (\Vmbackup\Format::toInt($target, 'port', 514) ?? 514)
        . ' (' . \Vmbackup\Format::str($target, 'protocol', 'tcp') . ')';
};
?>
<section class="card" id="log-forwarding">
  <div class="card-head">
    <h2>Log forwarding</h2>
    <?php if ($log !== null): ?>
      <span class="muted"><?= $logManaged ? 'set by the manager' : 'not managed' ?></span>
    <?php endif; ?>
  </div>
  <p class="muted small">
    Every agent records each command run as root and each delete under <code>/mnt</code>
    into its journal; the manager copies that journal every hour
    (<code>journals.hosts</code>), so the record is off the agent even where there is no
    syslog server. Where the site has one, the agent can also send every line to it as it
    is written. Not every site has a syslog server, so this is a choice: set it here, and
    the manager updates each agent through its signed update channel.
  </p>

  <?php if (is_string($loggingError ?? null) && $loggingError !== ''): ?>
    <div class="banner banner-error banner-prominent">
      <strong>Could not read the agents' logging.</strong>
      <div class="banner-detail"><?= e($loggingError) ?></div>
    </div>
  <?php elseif ($log === null): ?>
    <p class="muted">The backend did not report the agents' logging.</p>
  <?php else: ?>
    <dl class="kv">
      <dt>Forwarding</dt>
      <dd>
        <?php if ($logManaged): ?>
          <span class="badge badge-success">managed</span>
          default <?= e($describe($logDefault)) ?><?php if ($logSites !== []): ?>,
            <?= e((string) count($logSites)) ?> site(s) with their own setting<?php endif; ?>
        <?php else: ?>
          <span class="badge">not managed</span>
          the manager pushes nothing; each agent keeps whatever forwarding it has
        <?php endif; ?>
        <div class="sub muted">
          <?php if ($logSource === 'database'): ?>
            From the settings saved on this page.
          <?php else: ?>
            From <code>config.yaml</code> (<code>log_forwarding:</code>). Saving the form below stores an override.
          <?php endif; ?>
        </div>
      </dd>
    </dl>

    <div class="table-wrap">
      <table class="grid">
        <thead>
          <tr>
            <th>Agent</th>
            <th>Should forward to</th>
            <th>Forwards to</th>
            <th>Logs off the machine</th>
            <th>Journal copied here</th>
            <th>Last push</th>
          </tr>
        </thead>
        <tbody>
          <?php foreach ($logAgents as $agent): ?>
            <?php
            $name = \Vmbackup\Format::str($agent, 'name', '');
            $want = \Vmbackup\Format::row($agent, 'desired');
            $reported = $agent['reported'] ?? null;
            $journal = \Vmbackup\Format::row($agent, 'journal');
            $journalAge = \Vmbackup\Format::toInt($journal, 'age_seconds', -1) ?? -1;
            $push = is_array($agent['push'] ?? null) ? $agent['push'] : null;
            $offsite = $agent['offsite'] ?? null;
            $problem = \Vmbackup\Format::str($agent, 'problem', '');
            ?>
            <tr>
              <td><strong><?= e($name) ?></strong></td>
              <td>
                <?php if (!\Vmbackup\Format::toBool($want, 'managed', false)): ?>
                  <span class="muted">not managed</span>
                <?php else: ?>
                  <?= e($describe(is_array($want['forward'] ?? null) ? $want['forward'] : [])) ?>
                  <?php if (\Vmbackup\Format::str($want, 'source', '') === 'site'): ?>
                    <span class="muted small">(its own)</span>
                  <?php endif; ?>
                <?php endif; ?>
              </td>
              <td>
                <?php if (!is_array($reported)): ?>
                  <span class="muted">not reported</span>
                <?php else: ?>
                  <?= e($describe(is_array($reported['forward'] ?? null) ? $reported['forward'] : [])) ?>
                  <?php if (($reported['connected'] ?? null) === false): ?>
                    <span class="badge badge-failed">not connected</span>
                  <?php elseif (($reported['connected'] ?? null) === true): ?>
                    <span class="badge badge-success">connected</span>
                  <?php endif; ?>
                <?php endif; ?>
              </td>
              <td>
                <?php if ($offsite === true): ?>
                  <span class="badge badge-success">yes</span>
                <?php elseif ($offsite === false): ?>
                  <span class="badge badge-failed">no</span>
                <?php else: ?>
                  <span class="muted">unknown</span>
                <?php endif; ?>
              </td>
              <td>
                <?php if (!\Vmbackup\Format::toBool($journal, 'listed', false)): ?>
                  <span class="muted">not in <code>journals.hosts</code></span>
                <?php elseif ($journalAge < 0): ?>
                  <span class="muted">never</span>
                <?php else: ?>
                  <?= e(\Vmbackup\Format::duration($journalAge)) ?> ago
                <?php endif; ?>
              </td>
              <td>
                <?php if ($push === null): ?>
                  <span class="muted">none</span>
                <?php else: ?>
                  <?= e(\Vmbackup\Format::timestamp($push['utc'] ?? null)) ?>
                  <?= !empty($push['ok']) ? '<span class="badge badge-success">applied</span>'
                                          : '<span class="badge badge-failed">failed</span>' ?>
                <?php endif; ?>
              </td>
            </tr>
            <?php if ($problem !== ''): ?>
              <tr>
                <td></td>
                <td colspan="5" class="small"><span class="badge badge-failed">problem</span> <?= e($problem) ?></td>
              </tr>
            <?php endif; ?>
          <?php endforeach; ?>
        </tbody>
      </table>
    </div>

    <?php if (!$canManage): ?>
      <p class="muted">
        Changing the log forwarding needs the <code>storage.manage</code> permission, which this
        account does not have.
      </p>
    <?php else: ?>
      <form method="post" action="<?= e(url('settings')) ?>">
        <input type="hidden" name="_csrf" value="<?= e($csrfToken) ?>">
        <input type="hidden" name="action" value="logging-save">

        <label class="checkbox">
          <input type="checkbox" name="managed" value="1"<?= $logManaged ? ' checked' : '' ?>>
          <span>The manager sets each agent's log forwarding</span>
        </label>
        <p class="field-hint">
          Off: nothing is pushed and each agent keeps what it has. On: every agent is made to
          match the setting below, and a forwarding file written on an agent by hand is set
          aside (kept under <code>/root/before-bootfact-logging-*</code>) so no line is sent twice.
        </p>

        <fieldset>
          <legend>The site's syslog server (default for every agent)</legend>
          <label class="field">
            <span class="field-label">Server</span>
            <input type="text" name="default_host" value="<?= e(\Vmbackup\Format::str($logDefault, 'host', '')) ?>"
                   placeholder="syslog.example.local" pattern="[A-Za-z0-9.:\-]*">
            <span class="field-hint">A host name or address. Empty: no forwarding, the journal copy only.</span>
          </label>
          <label class="field">
            <span class="field-label">Port</span>
            <input type="number" name="default_port" min="1" max="65535"
                   value="<?= e((string) (\Vmbackup\Format::toInt($logDefault, 'port', 514) ?? 514)) ?>">
          </label>
          <label class="field">
            <span class="field-label">Protocol</span>
            <select name="default_protocol">
              <?php $defaultProtocol = \Vmbackup\Format::str($logDefault, 'protocol', 'tcp'); ?>
              <option value="tcp"<?= $defaultProtocol === 'tcp' ? ' selected' : '' ?>>TCP (queued while the server is down)</option>
              <option value="udp"<?= $defaultProtocol === 'udp' ? ' selected' : '' ?>>UDP (lines lost while it is down)</option>
            </select>
          </label>
        </fieldset>

        <?php if ($logAgents !== []): ?>
          <fieldset>
            <legend>Agents that differ</legend>
            <div class="table-wrap">
              <table class="grid">
                <thead>
                  <tr><th>Agent</th><th>Forwarding</th><th>Server</th><th>Port</th><th>Protocol</th></tr>
                </thead>
                <tbody>
                  <?php foreach ($logAgents as $agent): ?>
                    <?php
                    $name = \Vmbackup\Format::str($agent, 'name', '');
                    $own = array_key_exists($name, $logSites);
                    $ownTarget = $own && is_array($logSites[$name]) ? $logSites[$name] : [];
                    $mode = !$own ? 'default' : (\Vmbackup\Format::str($ownTarget, 'host', '') === '' ? 'none' : 'own');
                    ?>
                    <tr>
                      <td><?= e($name) ?></td>
                      <td>
                        <select name="site_mode[<?= e($name) ?>]">
                          <option value="default"<?= $mode === 'default' ? ' selected' : '' ?>>the default</option>
                          <option value="own"<?= $mode === 'own' ? ' selected' : '' ?>>its own server</option>
                          <option value="none"<?= $mode === 'none' ? ' selected' : '' ?>>none</option>
                        </select>
                      </td>
                      <td><input type="text" name="site_host[<?= e($name) ?>]" pattern="[A-Za-z0-9.:\-]*"
                                 value="<?= e(\Vmbackup\Format::str($ownTarget, 'host', '')) ?>"></td>
                      <td><input type="number" name="site_port[<?= e($name) ?>]" min="1" max="65535"
                                 value="<?= e((string) (\Vmbackup\Format::toInt($ownTarget, 'port', 514) ?? 514)) ?>"></td>
                      <td>
                        <?php $ownProtocol = \Vmbackup\Format::str($ownTarget, 'protocol', 'tcp'); ?>
                        <select name="site_protocol[<?= e($name) ?>]">
                          <option value="tcp"<?= $ownProtocol === 'tcp' ? ' selected' : '' ?>>TCP</option>
                          <option value="udp"<?= $ownProtocol === 'udp' ? ' selected' : '' ?>>UDP</option>
                        </select>
                      </td>
                    </tr>
                  <?php endforeach; ?>
                </tbody>
              </table>
            </div>
          </fieldset>
        <?php endif; ?>

        <p><button type="submit" class="btn btn-primary">Save log forwarding</button></p>
      </form>

      <form method="post" action="<?= e(url('settings')) ?>" class="inline-form">
        <input type="hidden" name="_csrf" value="<?= e($csrfToken) ?>">
        <input type="hidden" name="action" value="logging-reset">
        <button type="submit" class="btn btn-quiet">Use config.yaml</button>
        <span class="field-hint">Forgets the choices made on this page and follows <code>config.yaml</code> again.</span>
      </form>
    <?php endif; ?>
  <?php endif; ?>
</section>
