<?php

declare(strict_types=1);

namespace Vmbackup\Controllers;

use Vmbackup\ApiException;
use Vmbackup\AuditLog;
use Vmbackup\Format;

/**
 * GET  index.php?r=bootcheck -> what a boot check has proved, and for which VMs
 * POST index.php?r=bootcheck -> start one: restore the newest backup and boot it
 *
 * The page exists because the verdict is a fact about a VM's *backups* rather
 * than about a job, and it outlives the job that produced it. The jobs list
 * answers "what has the appliance been doing"; this answers "which of my
 * machines would actually come back".
 *
 * Starting one requires the restore capability, not the backup one: a check
 * rebuilds a VM on a datastore. It is the same permission that already lets
 * somebody overwrite a machine, which is the honest bar.
 */
final class BootcheckController extends Controller
{
    public function index(): void
    {
        if ($this->isPost()) {
            $this->start();
            return;
        }

        $this->show();
    }

    public function show(): void
    {
        $this->requireAuth();

        // Each site runs its own checks and reports the verdicts; they are the
        // site's claims, made on the far side, so they are shown as claims.
        $sites = [];
        try {
            $sites = Format::rows($this->api->get('/sites'), 'sites');
        } catch (ApiException $apiError) {
            $sites = [];
        }

        // Which site the form is pointed at, from the query string. An unknown name
        // falls back to this appliance rather than erroring: the select is a filter,
        // and a stale bookmark should show something sensible.
        $selectedSite = trim((string) ($_GET['site'] ?? ''));
        $siteRow = null;
        foreach ($sites as $site) {
            if (Format::str($site, 'name', '') === $selectedSite) {
                $siteRow = $site;
                break;
            }
        }
        // The manager boot-checks nothing itself, so with no (or an unknown)
        // site the form points at the first site that reports. Its row comes with
        // it: without the row the page named the site, then said it held no VMs and
        // refused boot checks (review, 2026-11-09).
        if ($siteRow === null) {
            $selectedSite = '';
            foreach ($sites as $site) {
                if (Format::toBool($site, 'reported', false) && Format::str($site, 'name', '') !== '') {
                    $selectedSite = Format::str($site, 'name', '');
                    $siteRow = $site;
                    break;
                }
            }
        }

        $this->render('bootcheck', [
            'title' => 'Boot checks',
            'activeRoute' => 'bootcheck',
            'sites' => $sites,
            'selectedSite' => $selectedSite,
            // A remote site is checked by asking its agent, and an agent only
            // accepts what it declares. Offering the button regardless — which is
            // what the Dispatched jobs form does — sends a job the agent will
            // refuse, and the operator finds out from an error message.
            'siteVmNames' => $siteRow !== null ? Format::strings($siteRow, 'vms_held') : [],
            'siteAcceptsCheck' => $siteRow !== null
                && in_array('bootcheck', Format::strings($siteRow, 'job_kinds'), true),
            'canStart' => $this->auth->can('restore.start'),
        ]);
    }

    /** POST: ask a site's agent for a boot check (the manager runs none itself, P27). */
    private function start(): void
    {
        // Booting a backup is restoring it into a throwaway machine: the same
        // capability as a restore, wherever it runs.
        $this->requireCapability('restore.start');
        $this->requirePost();

        $vm = $this->postString('vm');
        $site = $this->postString('site');
        if ($site === '') {
            $this->flash('error', 'Choose the site whose agent should check it: the manager runs no boot checks itself.');
            $this->redirect(url('bootcheck'));

            return;
        }
        $this->askSite($site, $vm);
    }

    /**
     * A site's VM can only be checked by its agent: the bytes are there, not here.
     *
     * Refused before anything is sent when the agent does not declare the kind —
     * the same rule the Agents page shows and the protocol enforces, applied where
     * the request is made rather than discovered from a failed job.
     */
    private function askSite(string $site, string $vm): void
    {
        $back = url('bootcheck', ['site' => $site]);

        if ($vm === '') {
            $this->flash('error', 'Choose the VM to check.');
            $this->redirect($back);

            return;
        }

        $row = null;
        try {
            foreach (Format::rows($this->api->get('/sites'), 'sites') as $candidate) {
                if (Format::str($candidate, 'name', '') === $site) {
                    $row = $candidate;
                    break;
                }
            }
        } catch (ApiException $apiError) {
            $row = null;
        }

        if ($row === null) {
            $this->flash('error', 'No site named "' . $site . '" is configured.');
            $this->redirect(url('bootcheck'));

            return;
        }

        if (!in_array('bootcheck', Format::strings($row, 'job_kinds'), true)) {
            $declared = Format::strings($row, 'job_kinds');
            $this->audit->record(
                $this->auth->user(),
                AuditLog::ACTION_BOOTCHECK_START,
                $site . ' ' . $vm,
                'refused: the agent does not accept boot-check jobs',
                'failure'
            );
            $this->flash(
                'error',
                '"' . $site . '" does not accept boot-check jobs: it declares '
                . ($declared !== [] ? implode(', ', $declared) : 'no job kinds')
                . '. Its own checks run on its own timer and are reported below.'
            );
            $this->redirect($back);

            return;
        }

        try {
            $sent = $this->api->post('/dispatches', [
                'agent' => $site,
                'kind' => 'bootcheck',
                'vm' => $vm,
                'actor' => $this->auth->username(),
            ]);
        } catch (ApiException $apiError) {
            $this->audit->record(
                $this->auth->user(),
                AuditLog::ACTION_BOOTCHECK_START,
                $site . ' ' . $vm,
                'refused: ' . $this->apiMessage($apiError),
                'failure'
            );
            $this->flash(
                'error',
                'The agent did not accept the job: ' . $this->apiMessage($apiError)
            );
            $this->redirect($back);

            return;
        }

        $jobId = Format::str($sent, 'job', '');
        $this->audit->record(
            $this->auth->user(),
            AuditLog::ACTION_BOOTCHECK_START,
            $site . ' ' . $vm,
            'dispatched job ' . $jobId
        );
        $this->flash(
            'success',
            'Asked "' . $site . '" to boot-check "' . $vm . '" (job ' . $jobId . '). It runs on '
            . 'the agent, against its own repository, and the verdict arrives in the site\'s '
            . 'next report.'
        );
        $this->redirect(url('dispatches'));
    }
}
