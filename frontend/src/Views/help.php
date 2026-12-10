<?php

/**
 * Get support (KB-051): community support, best effort. What to try first, where to
 * ask, how a support bundle is sent, and the exact version to quote.
 *
 * @var array<string, mixed>|null $health   GET /health, or null when the backend is down
 * @var array<string, mixed>|null $release  GET /release (commit, built_utc, install, signed), or null
 * @var string $issuesUrl                   '' until the project's public pages exist
 * @var string $supportEmail               where a sealed bundle is e-mailed (support@bootfact.org unless set)
 * @var string $dropboxUrl
 * @var string $docsUrl
 * @var bool $canBundle                     may make a support bundle (administrators)
 * @var array{subject: string, body: string, mailto: string}|null $feedback  the e-mail composed
 * @var string|null $feedbackError
 * @var array{kind: string, message: string, public: bool} $feedbackDraft
 * @var array<string, string> $feedbackKinds
 * @var string $feedbackEmail                where feedback is addressed
 * @var string $csrf
 */

use Vmbackup\Format;

$healthRow = is_array($health ?? null) ? $health : [];
$code = is_array($healthRow['code'] ?? null) ? $healthRow['code'] : [];
$version = Format::str($healthRow, 'version', 'unknown');
$commit = substr(Format::str($code, 'commit', ''), 0, 12);
$published = ($issuesUrl ?? '') !== '';
// Each button opens its issue form (.forgejo/issue_template/): a bug report or a
// feature request, so every issue arrives in one shape.
$newIssue = static fn (string $form): string =>
    rtrim((string) $issuesUrl, '/') . '/new?template=' . rawurlencode('.forgejo/issue_template/' . $form);
?>
<section class="card">
  <div class="card-head"><h2>Get support</h2></div>
  <p>
    Bootfact Backup's support is <strong>community support, on a best-effort basis</strong>:
    there is no support contract and no guaranteed response time. We read everything and
    answer as soon as we can, usually within a few days.
  </p>
</section>

<section class="card">
  <h2>1. Try these first</h2>
  <ul>
    <li><strong>A failed backup or restore says why</strong>: open it on
      <a href="<?= e(url('dispatches')) ?>">Jobs</a> and read its detail.</li>
    <li><strong>The dashboard</strong> lists what needs attention, site by site:
      <a href="<?= e(url('dashboard')) ?>">Dashboard</a>.</li>
    <li><strong>Emergencies</strong> (restore a VM, a site gone silent, storage full, this manager
      lost): the runbook, <code>docs/RUNBOOK.md</code> on this manager.</li>
    <?php if (($docsUrl ?? '') !== ''): ?>
      <li><strong>The guides and common questions</strong>:
        <a href="<?= e($docsUrl) ?>" rel="noopener noreferrer" target="_blank"><?= e($docsUrl) ?></a>.</li>
    <?php else: ?>
      <li><strong>The guides</strong>: <code>docs/</code> on this manager (ADMIN-GUIDE.md, OPERATOR-GUIDE.md).</li>
    <?php endif; ?>
  </ul>
</section>

<section class="card">
  <h2>2. Ask us</h2>
  <?php if ($published): ?>
    <p>
      <a class="btn btn-primary" href="<?= e($newIssue('bug-report.yaml')) ?>" rel="noopener noreferrer" target="_blank">Report a problem</a>
      <a class="btn" href="<?= e($newIssue('feature-request.yaml')) ?>" rel="noopener noreferrer" target="_blank">Request a feature</a>
      <a class="muted small" href="<?= e($issuesUrl) ?>" rel="noopener noreferrer" target="_blank">see what others asked</a>
    </p>
    <p class="muted small">
      Issues are public: describe what you saw and what you expected, with the version below.
      Never paste passwords, addresses or logs there; if we need to look at your setup we will
      ask for a support bundle.
    </p>
  <?php else: ?>
    <p class="muted">
      The project's public pages are not published yet. Ask the person who runs this
      installation of Bootfact Backup.
    </p>
  <?php endif; ?>
</section>

<section class="card">
  <h2>3. If we need to see your setup</h2>
  <?php if (!empty($canBundle)): ?>
    <p>
      Make a <strong>support bundle</strong>: this manager's checks, configuration and logs, and each
      site's report and logs, with secrets removed and names replaced. You read it before it goes,
      and it is sealed so that only Bootfact support can open it.
    </p>
    <p><a class="btn" href="<?= e(url('support')) ?>">Make a support bundle</a></p>
    <p class="muted small">
      Only Bootfact support sees a bundle, for your case and nothing else, and it is deleted 90 days
      after your case is closed - unless you offer it as learning material when you prepare it.
    </p>
    <?php if (($supportEmail ?? '') !== ''): ?>
      <p class="muted small">
        E-mail the sealed file to <a href="mailto:<?= e($supportEmail) ?>"><?= e($supportEmail) ?></a>
        with your issue's number in the subject - <strong>never attach the bundle to the issue itself</strong>.
        Keep the names key; don't send it.
      </p>
    <?php elseif (($dropboxUrl ?? '') !== ''): ?>
      <p class="muted small">
        Send the sealed file through <a href="<?= e($dropboxUrl) ?>" rel="noopener noreferrer" target="_blank">the drop box</a>
        and put the case number it gives you in your issue - <strong>never the bundle itself</strong>.
      </p>
    <?php endif; ?>
  <?php else: ?>
    <p class="muted">
      An administrator of this manager can make a support bundle (the <em>Support</em> page) if we
      need to look at your setup. Ask them.
    </p>
  <?php endif; ?>
</section>

<?php
$fbDraft = is_array($feedbackDraft ?? null) ? $feedbackDraft : ['kind' => 'feedback', 'message' => '', 'public' => false];
$fbKinds = is_array($feedbackKinds ?? null) ? $feedbackKinds : [];
$fbEmail = (string) ($feedbackEmail ?? '');
?>
<section class="card" id="feedback">
  <h2>Send us feedback</h2>
  <p class="muted small">
    What is wrong, what you would like, what you think - or what works for you. This
    page writes the e-mail with the version filled in, and you send it from your own
    mail program to <a href="mailto:<?= e($fbEmail) ?>"><?= e($fbEmail) ?></a>: the
    manager sends nothing itself, and you see exactly what goes.
  </p>

  <?php if (is_array($feedback ?? null)): ?>
    <div class="banner banner-success" id="feedback-ready">
      <strong>Your e-mail is ready.</strong>
      <?php if ($feedback['mailto'] !== ''): ?>
        <p><a class="btn btn-primary" href="<?= e($feedback['mailto']) ?>">Open it in my mail program</a></p>
      <?php endif; ?>
      <p class="small">
        Or, with webmail: copy the text below into a new message to
        <strong><?= e($fbEmail) ?></strong>, subject <strong><?= e($feedback['subject']) ?></strong>.
      </p>
      <textarea class="feedback-text" rows="10" readonly><?= e($feedback['body']) ?></textarea>
    </div>
  <?php endif; ?>

  <?php if (($feedbackError ?? null) !== null): ?>
    <div class="banner banner-error"><?= e((string) $feedbackError) ?></div>
  <?php endif; ?>

  <form method="post" action="<?= e(url('help')) ?>#feedback">
    <input type="hidden" name="_csrf" value="<?= e($csrf) ?>">
    <fieldset class="field">
      <legend class="field-label">What is it?</legend>
      <?php foreach ($fbKinds as $value => $label): ?>
        <label class="radio">
          <input type="radio" name="kind" value="<?= e($value) ?>"<?= $fbDraft['kind'] === $value ? ' checked' : '' ?>>
          <?= e($label) ?>
        </label>
      <?php endforeach; ?>
    </fieldset>
    <label class="field">
      <span class="field-label">Your feedback</span>
      <textarea name="message" rows="7" maxlength="5000" required><?= e((string) $fbDraft['message']) ?></textarea>
      <span class="muted small">
        Never paste passwords, keys, addresses or logs. If we need to see your setup, we
        will ask for a support bundle (above).
      </span>
    </label>
    <label class="checkbox">
      <input type="checkbox" name="public" value="1"<?= !empty($fbDraft['public']) ? ' checked' : '' ?>>
      You may use this feedback publicly - quoted on the project's pages or in release
      notes - without my name, organisation, addresses or anything else that identifies
      me or my systems.
    </label>
    <p><button type="submit" class="btn btn-primary">Write the e-mail</button></p>
  </form>
</section>

<?php
$releaseRow = is_array($release ?? null) ? $release : [];
$builtUtc = Format::str($releaseRow, 'built_utc', Format::str($code, 'built_utc', ''));
$install = Format::str($releaseRow, 'install', '');
$signed = $releaseRow['signed'] ?? null;
?>
<section class="card" id="release">
  <h2>This release</h2>
  <dl class="kv">
    <dt>Bootfact Backup</dt><dd><?= e($version) ?></dd>
    <dt>Manager code</dt><dd><code><?= e($commit !== '' ? $commit : 'unknown') ?></code></dd>
    <?php if ($builtUtc !== ''): ?>
      <dt>Built</dt><dd><?= e(Format::timestamp($builtUtc)) ?></dd>
    <?php endif; ?>
    <?php if ($signed === true): ?>
      <dt>Signed</dt><dd>yes: it takes an update only if it is signed with the same release key</dd>
    <?php elseif ($signed === false): ?>
      <dt>Signed</dt><dd>no: no release key is pinned (installed from a development build or a checkout), so updates are not checked against one</dd>
    <?php endif; ?>
  </dl>
  <?php if ($healthRow === []): ?>
    <p class="muted small">The manager's backend did not answer, so its version is unknown: say so in your report.</p>
  <?php endif; ?>
  <p class="muted small">
    Quote the code in a report. This manager does not check for new releases itself:
    compare the code with the release on https://www.bootfact.org/releases.
  </p>

  <?php if ($install !== ''): ?>
    <h3>Updating it</h3>
    <?php if ($install === 'kvm'): ?>
      <p>On the KVM host, as root, with the new release's bundle beside the old one:</p>
      <pre><code>./bootfact-kvm-install.sh --update --bundle bootfact-&lt;new version&gt;.tgz --plan
./bootfact-kvm-install.sh --update --bundle bootfact-&lt;new version&gt;.tgz</code></pre>
      <p class="muted small">
        <code>--plan</code> checks the bundle and says what would change, changing nothing. The update
        then does the manager, the agent and the desk. The guide: <code>docs/kvm/INSTALL.md</code>, section 7.
      </p>
    <?php elseif ($install === 'container'): ?>
      <p>On the Docker host, with the new release unpacked in <code>/root/bootfact-new</code>:</p>
      <pre><code>sudo /opt/bootfact-docker/bootfact/deploy/container/upgrade.sh /root/bootfact-new --check
sudo /opt/bootfact-docker/bootfact/deploy/container/upgrade.sh /root/bootfact-new</code></pre>
      <p class="muted small">
        <code>--check</code> says what would change, changing nothing. Then update the agents. The guide:
        <code>docs/DOCKER.md</code>, section 5.
      </p>
    <?php elseif ($signed === false): ?>
      <p>On this manager, as root, with the new release unpacked in <code>/root/bootfact-new</code>:</p>
      <pre><code>/root/bootfact-new/deploy/upgrade-manager.sh --check
/root/bootfact-new/deploy/upgrade-manager.sh</code></pre>
      <p class="muted small">
        With no release key pinned, nothing checks the new release's signature: install a signed release
        to have every later one checked. <code>--check</code> says what would change, changing nothing.
        The guide: <code>docs/ADMIN-GUIDE.md</code>.
      </p>
    <?php else: ?>
      <p>On this manager, as root, with the new release unpacked in <code>/root/bootfact-new</code>:</p>
      <pre><code>/opt/vmbackup/release-check/verify-release.sh /root/bootfact-new --upgrade --check
/opt/vmbackup/release-check/verify-release.sh /root/bootfact-new --upgrade</code></pre>
      <p class="muted small">
        The installed release checks the new one against the pinned release keys first, then runs its
        upgrade, which updates the agents too. <code>--check</code> says what would change, changing
        nothing. The guide: <code>docs/ADMIN-GUIDE.md</code>.
      </p>
    <?php endif; ?>
  <?php endif; ?>
</section>
