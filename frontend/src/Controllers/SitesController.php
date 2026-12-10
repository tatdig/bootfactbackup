<?php

declare(strict_types=1);

namespace Vmbackup\Controllers;

use Vmbackup\ApiException;
use Vmbackup\AuditLog;
use Vmbackup\Format;

/**
 * GET index.php?r=sites -> the remote sites, and the agents that report for them.
 *
 * A site is another estate: it backs up its own hypervisor into its own
 * repository and reports *facts* about it, so everything on this page is the
 * site's own claim with the age of the report it arrived in. The manager/agent
 * split (docs/MANAGER-AGENT.md) added the other half: an identity the appliance
 * can address, a protocol version, and a statement of which jobs the agent will
 * accept — and it turned "configured but silent" and "reporting but not
 * configured" into *states* rather than absences.
 *
 * This is the page the `vmbackup.sites.*` items already describe to Zabbix, which
 * is why it keeps that name: the CLI, the database table, the monitoring keys and
 * the site's own report all say *site*.
 *
 * Read-only on purpose. Admission is the configuration — a site is this
 * appliance's because its name is in config.yaml — so the page shows what the
 * appliance knows and names the file that decides it, rather than offering a
 * button that would imply a second allow-list.
 *
 * Each site's report now carries a `storage` block and a `storage_status`
 * comparison against the last declaration, and the view reads both; nothing is
 * fetched per site here, because the list endpoint already attaches the
 * declaration to every row. Where a site writes is a claim, and the declaration
 * it is compared against is this manager's own record — the view keeps the two
 * apart and sends the operator to the Storage page to act on it.
 */
final class SitesController extends Controller
{
    public function index(): void
    {
        $this->requireAuth();

        $state = null;
        $error = null;
        try {
            $state = $this->api->get('/sites');
        } catch (ApiException $apiError) {
            $error = $this->apiMessage($apiError);
        }

        // The operator desktops' malware findings: best effort, the page stands without them.
        $scans = null;
        try {
            $scans = $this->api->get('/scans/findings');
        } catch (ApiException $apiError) {
            $scans = null;
        }

        // Operators' tunnel keys for the restore desks: administrators only, best effort.
        $deskAccess = null;
        if ($this->auth->can('desks.access')) {
            try {
                $deskAccess = $this->api->get('/desks/access');
            } catch (ApiException $apiError) {
                $deskAccess = ['error' => $this->apiMessage($apiError)];
            }
        }

        $this->render('sites', [
            'title' => 'Agents',
            'activeRoute' => 'sites',
            'state' => is_array($state) ? $state : null,
            'error' => $error,
            'findings' => is_array($scans) ? Format::rows($scans, 'findings') : [],
            'allowed' => is_array($scans) ? Format::rows($scans, 'allowed') : [],
            'canAllow' => $this->auth->can('scans.allow'),
            'canSetWindow' => $this->auth->can('schedules.manage'),
            'canFreeze' => $this->auth->can('sites.lifecycle'),
            'timezones' => \DateTimeZone::listIdentifiers(),
            'deskAccess' => is_array($deskAccess) ? Format::rows($deskAccess, 'desks') : null,
            'deskAccessError' => is_array($deskAccess) ? ($deskAccess['error'] ?? null) : null,
            'deskGraceHours' => is_array($deskAccess) ? (int) ($deskAccess['default_grace_hours'] ?? 168) : 168,
        ]);
    }

    /**
     * POST index.php?r=sites.allow -> allow one flagged file (administrators only).
     *
     * Only a file an operator desktop's check showed to be a genuine Microsoft file,
     * unchanged since signing, can be allowed - the backend refuses anything else
     * by hash and size. Audited either way: an allowance stops the scan from
     * flagging that file anywhere, so "who decided that" must be answerable.
     */
    public function allow(): void
    {
        $this->requireAuth();
        $this->requireCapability('scans.allow');
        $this->requirePost();

        $sha = strtolower($this->postString('sha256'));
        $bytes = $this->postString('bytes');
        $path = $this->postString('path');
        $reason = $this->postString('reason');
        // "This file is ours": an administrator's word for a file that is not
        // Microsoft's. The tick is required in the form; checked here as well.
        $confirmed = $this->postBool('confirmed');
        if ($confirmed && !$this->postBool('confirm_own')) {
            $this->flash('error', 'Tick the confirmation to allow a file as your own; nothing was allowed.');
            $this->redirect(url('sites'));

            return;
        }
        if (preg_match('/\\A[0-9a-f]{64}\\z/', $sha) !== 1 || preg_match('/\\A[1-9]\\d*\\z/', $bytes) !== 1) {
            $this->flash('error', 'That finding could not be identified, so nothing was allowed.');
            $this->redirect(url('sites'));

            return;
        }
        $target = $sha . ($path !== '' ? ' (' . $path . ')' : '');
        try {
            $this->api->post('/scans/allowlist', [
                'sha256' => $sha, 'bytes' => (int) $bytes,
                'reason' => $reason !== '' ? $reason : null, 'actor' => $this->auth->username(),
                'confirmed' => $confirmed,
            ]);
        } catch (ApiException $apiError) {
            $this->audit->record($this->auth->user(), AuditLog::ACTION_SCAN_ALLOW, $target,
                'refused: ' . $this->apiMessage($apiError), 'failure');
            $this->flash('error', 'Not allowed: ' . $this->apiMessage($apiError));
            $this->redirect(url('sites'));

            return;
        }
        $this->audit->record($this->auth->user(), AuditLog::ACTION_SCAN_ALLOW, $target,
            ($confirmed ? 'confirmed as our own; ' : '') . ($reason !== '' ? 'reason: ' . $reason : 'allowed'));
        $this->flash('success', 'Allowed ' . ($path !== '' ? basename(str_replace('\\', '/', $path)) : 'the file')
            . '. The operator desktops get it with their next fetch (within about 15 minutes); a backup '
            . 'whose every finding is allowed turns clean then.');
        $this->redirect(url('sites'));
    }

    /** The weekday fields of the production-hours form, in the API's spelling. */
    private const WEEKDAYS = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'];

    /**
     * POST index.php?r=sites.window -> set or clear a site's time zone and production hours.
     *
     * Whoever may manage schedules may set these: they decide when that site's
     * scheduled backups may start (the project's design notes). The backend validates
     * the zone and every range and says what is wrong; audited either way.
     */
    public function window(): void
    {
        $this->requireAuth();
        $this->requireCapability('schedules.manage');
        $this->requirePost();

        $site = $this->postString('site');
        if (preg_match('/\\A[A-Za-z0-9._-]{1,64}\\z/', $site) !== 1) {
            $this->flash('error', 'That site could not be identified, so nothing was changed.');
            $this->redirect(url('sites'));

            return;
        }
        $clear = $this->postString('action') === 'clear';
        $production = [];
        foreach (self::WEEKDAYS as $day) {
            $production[$day] = $this->postString('production_' . $day);
        }
        $timezone = $this->postString('timezone');
        $summary = $clear ? 'cleared' : $timezone . ' ' . json_encode($production);
        try {
            if ($clear) {
                $this->api->post('/sites/' . rawurlencode($site) . '/window/delete', []);
            } else {
                $this->api->post('/sites/' . rawurlencode($site) . '/window', [
                    'timezone' => $timezone, 'production' => $production, 'actor' => $this->auth->username(),
                ]);
            }
        } catch (ApiException $apiError) {
            $this->audit->record($this->auth->user(), AuditLog::ACTION_SITE_WINDOW, $site,
                'refused: ' . $this->apiMessage($apiError), 'failure');
            $this->flash('error', 'Production hours for ' . $site . ' not saved: ' . $this->apiMessage($apiError));
            $this->redirect(url('sites') . '#window-' . rawurlencode($site));

            return;
        }
        $this->audit->record($this->auth->user(), AuditLog::ACTION_SITE_WINDOW, $site, $summary);
        $this->flash('success', $clear
            ? 'Production hours for ' . $site . ' cleared: its scheduled backups keep the 6-hour grace window only.'
            : 'Production hours for ' . $site . ' saved. From the next scheduled backup on, none starts once '
              . 'production begins at that site.');
        $this->redirect(url('sites') . '#window-' . rawurlencode($site));
    }

    /**
     * POST index.php?r=sites.freeze -> keep a site's setup, stop everything on it (administrators only).
     *
     * Nothing is fetched from a frozen site, sent to it or alarmed about until it is
     * unfrozen. The reason is required and kept with the decision; both are audited.
     */
    public function freeze(): void
    {
        $this->lifecycle('freeze', AuditLog::ACTION_SITE_FREEZE);
    }

    /** POST index.php?r=sites.unfreeze -> watch a frozen site again (administrators only). */
    public function unfreeze(): void
    {
        $this->lifecycle('unfreeze', AuditLog::ACTION_SITE_UNFREEZE);
    }

    /**
     * POST index.php?r=sites.delete -> delete a frozen site's setup (administrators only).
     *
     * Its config.yaml entries, schedules and last report go; its jobs, results and
     * audit stay, and its backups on the NAS are never touched. The name is typed
     * again to confirm.
     */
    public function delete(): void
    {
        $this->lifecycle('delete', AuditLog::ACTION_SITE_DELETE);
    }

    /**
     * POST index.php?r=sites.rename -> follow a VM renamed on the site's hypervisor (TODO P28).
     *
     * Sends the agent a rename job; the schedule and retention move when it reports
     * the backups moved. Needs schedules.manage, since that is what moves.
     */
    public function rename(): void
    {
        $this->requireAuth();
        $this->requireCapability('schedules.manage');
        $this->requirePost();

        $site = $this->postString('site');
        $old = $this->postString('old');
        if (preg_match('/\A[A-Za-z0-9._-]{1,64}\z/', $site) !== 1 || $old === '' || strlen($old) > 255) {
            $this->flash('error', 'That rename could not be identified, so nothing was sent.');
            $this->redirect(url('sites'));

            return;
        }
        try {
            $answer = $this->api->post('/sites/' . rawurlencode($site) . '/renames/follow',
                ['old' => $old, 'actor' => $this->auth->username()]);
        } catch (ApiException $apiError) {
            $this->audit->record($this->auth->user(), AuditLog::ACTION_SITE_RENAME, $site . '/' . $old,
                'refused: ' . $this->apiMessage($apiError), 'failure');
            $this->flash('error', 'Following the rename of ' . $old . ' refused: ' . $this->apiMessage($apiError));
            $this->redirect(url('sites') . '#renames-' . rawurlencode($site));

            return;
        }
        $new = Format::str($answer, 'new', '');
        $this->audit->record($this->auth->user(), AuditLog::ACTION_SITE_RENAME, $site . '/' . $old,
            'to ' . $new . '; job ' . Format::str($answer, 'job', ''));
        $this->flash('success', $site . ' was asked to move ' . $old . "'s backups to " . $new
            . '. The schedule and retention follow when it reports the move (Jobs page).');
        $this->redirect(url('sites') . '#renames-' . rawurlencode($site));
    }

    private function lifecycle(string $verb, string $action): void
    {
        $this->requireAuth();
        $this->requireCapability('sites.lifecycle');
        $this->requirePost();

        $site = $this->postString('site');
        if (preg_match('/\\A[A-Za-z0-9._-]{1,64}\\z/', $site) !== 1) {
            $this->flash('error', 'That site could not be identified, so nothing was changed.');
            $this->redirect(url('sites'));

            return;
        }
        $reason = $this->postString('reason');
        try {
            $body = ['reason' => $reason !== '' ? $reason : null, 'actor' => $this->auth->username()];
            if ($verb === 'delete' || $verb === 'freeze') {
                $body['confirm'] = $this->postString('confirm');
            }
            $answer = $this->api->post('/sites/' . rawurlencode($site) . '/' . $verb, $body);
        } catch (ApiException $apiError) {
            $this->audit->record($this->auth->user(), $action, $site,
                'refused: ' . $this->apiMessage($apiError), 'failure');
            $this->flash('error', ucfirst($verb) . ' of ' . $site . ' refused: ' . $this->apiMessage($apiError));
            $this->redirect(url('sites') . '#lifecycle-' . rawurlencode($site));

            return;
        }
        $decision = is_array($answer['decision'] ?? null) ? $answer['decision'] : [];
        if ($verb === 'delete') {
            $removed = is_array($decision['removed_from_config'] ?? null) ? $decision['removed_from_config'] : [];
            $schedules = is_array($decision['schedules_removed'] ?? null) ? $decision['schedules_removed'] : [];
            $summary = 'removed from config.yaml: ' . ($removed ? implode(', ', $removed) : 'nothing')
                . '; schedules removed: ' . count($schedules)
                . '; jobs cancelled ' . (int) ($decision['jobs_cancelled'] ?? 0) . ', lost ' . (int) ($decision['jobs_lost'] ?? 0)
                . (Format::str($decision, 'breakglass', '') !== '' ? '; break-glass moved to ' . Format::str($decision, 'breakglass', '') : '');
            $this->audit->record($this->auth->user(), $action, $site,
                ($reason !== '' ? 'reason: ' . $reason . '; ' : '') . $summary);
            $this->flash('success', $site . ' is deleted: ' . $summary . '. Its history stays, and its backups '
                . 'on the NAS are untouched.');
            $this->redirect(url('sites') . '#lifecycle-' . rawurlencode($site));

            return;
        }
        $told = is_array($decision['agent'] ?? null) ? $decision['agent'] : [];
        $agentLine = Format::str($told, 'detail', '');
        $this->audit->record($this->auth->user(), $action, $site,
            ($reason !== '' ? 'reason: ' . $reason . '; ' : '') . 'agent: ' . ($agentLine !== '' ? $agentLine : 'not told'));
        $this->flash('success', ($verb === 'freeze'
            ? $site . ' is frozen: its setup is kept, and nothing is fetched from it, sent to it or alarmed '
              . 'about until it is unfrozen.'
            : $site . ' is watched again from the next round (every 15 minutes).')
            . ($agentLine !== '' ? ' Agent: ' . $agentLine . '.' : ''));
        $this->redirect(url('sites') . '#lifecycle-' . rawurlencode($site));
    }

    /** POST index.php?r=sites.unallow -> take an allowance back (administrators only). */
    public function unallow(): void
    {
        $this->requireAuth();
        $this->requireCapability('scans.allow');
        $this->requirePost();

        $sha = strtolower($this->postString('sha256'));
        if (preg_match('/\\A[0-9a-f]{64}\\z/', $sha) !== 1) {
            $this->flash('error', 'That allowance could not be identified, so nothing was changed.');
            $this->redirect(url('sites'));

            return;
        }
        try {
            $this->api->post('/scans/allowlist/' . $sha . '/delete', ['actor' => $this->auth->username()]);
        } catch (ApiException $apiError) {
            $this->audit->record($this->auth->user(), AuditLog::ACTION_SCAN_UNALLOW, $sha,
                'refused: ' . $this->apiMessage($apiError), 'failure');
            $this->flash('error', 'Could not remove the allowance: ' . $this->apiMessage($apiError));
            $this->redirect(url('sites'));

            return;
        }
        $this->audit->record($this->auth->user(), AuditLog::ACTION_SCAN_UNALLOW, $sha, 'removed');
        $this->flash('success', 'Removed the allowance. The desks flag that file again from their next scan.');
        $this->redirect(url('sites'));
    }
}
