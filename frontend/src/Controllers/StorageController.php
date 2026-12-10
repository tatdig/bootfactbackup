<?php

declare(strict_types=1);

namespace Vmbackup\Controllers;

use Vmbackup\ApiException;
use Vmbackup\AuditLog;
use Vmbackup\Format;

/**
 * GET  index.php?r=storage -> where each agent writes, and the NAS snapshots
 * POST index.php?r=storage -> declare where an agent should write; or set, clear
 *                             or mount again the share the manager keeps its
 *                             own backup on (the card on Settings, which these
 *                             come back to)
 *
 * The manager backs up no machines (TODO P27): its storage target is only where
 * the appliance backup goes - an NFS location it mounts itself, or a share
 * mounted by hand that it only proves. The backend enforces the difference; this
 * controller only has to ask the right question.
 */
final class StorageController extends Controller
{
    public function index(): void
    {
        if ($this->isPost()) {
            $this->dispatch();
            return;
        }

        $this->show();
    }

    /** GET index.php?r=storage -> the agents' storage and the NAS snapshots. */
    public function show(): void
    {
        $this->requireAuth();

        // Site storage. The registry is the same endpoint the Agents page reads,
        // so the two pages cannot disagree about which sites exist or where each
        // site says it writes.
        $sites = [];
        $sitesError = null;
        try {
            $sites = Format::rows($this->api->get('/sites'), 'sites');
        } catch (ApiException $apiError) {
            $sitesError = $this->apiMessage($apiError);
        }

        // The declaration history is per site, so this is one request per
        // configured site. Each stays best effort on its own: a history that
        // cannot be read must not take the rest of the section away, because the
        // failed move in that history is exactly what the operator came to read.
        $siteStorage = [];
        $siteStorageErrors = [];
        foreach ($sites as $site) {
            if (!Format::toBool($site, 'admitted', true)) {
                continue;
            }
            $name = Format::str($site, 'name', '');
            if ($name === '') {
                continue;
            }
            try {
                $siteStorage[$name] = $this->api->get('/sites/' . $name . '/storage');
            } catch (ApiException $apiError) {
                $siteStorage[$name] = null;
                $siteStorageErrors[$name] = $this->apiMessage($apiError);
            }
        }

        // The NAS snapshots of every backup dataset. Best effort: the page stands without them.
        $nasSnapshots = null;
        try {
            $nasSnapshots = $this->api->get('/nas-snapshots');
        } catch (ApiException $apiError) {
            $nasSnapshots = ['error' => $this->apiMessage($apiError)];
        }

        $this->render('storage', [
            'title' => 'Storage',
            'nasSnapshots' => $nasSnapshots,
            'activeRoute' => 'storage',
            'sites' => $sites,
            'sitesError' => $sitesError,
            'siteStorage' => $siteStorage,
            'siteStorageErrors' => $siteStorageErrors,
            // A link from the Agents page names the site it wants opened, so the
            // form is already pointed at it and the audit table is in reach.
            'selectedSite' => $this->queryString('site'),
        ]);
    }

    private function dispatch(): void
    {
        $this->requireCapability('storage.manage');
        $this->requirePost();

        $action = $this->postString('action');

        if ($action === 'clear') {
            $this->clear();
            return;
        }
        if ($action === 'remount') {
            $this->remount();
            return;
        }
        if ($action === 'declare-site') {
            $this->declareSiteStorage();
            return;
        }

        $this->setTarget();
    }

    /** POST action=set -> POST /storage/target with whichever way was chosen. */
    private function setTarget(): void
    {
        $mode = $this->postString('mode');

        if ($mode === 'nfs') {
            $uri = $this->postString('nfs_uri');
            if ($uri === '') {
                $this->flash('error', 'Give the NFS location as server:/export.');
                $this->redirect(url('settings') . '#backup-target');

                return;
            }
            $body = ['mode' => 'nfs', 'uri' => $uri];
        } elseif ($mode === 'path') {
            $path = $this->postString('path');
            if ($path === '') {
                $this->flash('error', 'Give the path the share is mounted at.');
                $this->redirect(url('settings') . '#backup-target');

                return;
            }
            $body = ['mode' => 'path', 'path' => $path];
        } else {
            $this->flash('error', 'Give an NFS location, or the path of a share you mounted.');
            $this->redirect(url('settings') . '#backup-target');

            return;
        }

        try {
            $result = $this->api->post('/storage/target', $body);
        } catch (ApiException $apiError) {
            // The refusal is recorded as well as shown. An audit trail that only
            // lists the changes that worked cannot answer "who tried to point the
            // backups somewhere they should not go?".
            $this->audit->record(
                $this->auth->user(),
                AuditLog::ACTION_STORAGE_SET,
                $mode,
                'refused: ' . $this->apiMessage($apiError),
                'failure'
            );
            $this->flash('error', 'Could not use that storage: ' . $this->apiMessage($apiError));
            $this->redirect(url('settings') . '#backup-target');

            return;
        }

        $repository = Format::str($result, 'repository', '');
        $this->audit->record(
            $this->auth->user(),
            AuditLog::ACTION_STORAGE_SET,
            Format::str($result, 'source', $mode),
            'repository ' . ($repository === '' ? 'unknown' : $repository)
        );
        $this->flash(
            'success',
            'Backups now go to "' . $repository . '". Backups taken earlier stay where they were.'
        );
        $this->redirect(url('settings') . '#backup-target');
    }

    /**
     * POST action=declare-site -> POST /sites/{name}/storage
     *
     * A site's declaration is not a setting on this appliance: the site holds its
     * own repository and only it can say where that is. So the three fields travel
     * exactly as typed and the API's refusal — a malformed location, an unknown
     * site, a delivery that could not be made — is shown as it came rather than
     * guessed at here, where the mis-guess would look like a successful move.
     */
    private function declareSiteStorage(): void
    {
        $site = $this->postString('site');
        $nas = $this->postString('nas');
        $mount = $this->postString('mount');
        $root = $this->postString('root');
        $startEmpty = $this->postString('start_empty') === '1';

        if ($site === '' || $nas === '' || $mount === '' || $root === '') {
            $this->flash(
                'error',
                'A site, an NFS location, a mount point and a repository root are all required.'
            );
            $this->redirect(url('storage', $site === '' ? [] : ['site' => $site]));

            return;
        }

        try {
            $result = $this->api->post('/sites/' . $site . '/storage', [
                'nas' => $nas,
                'mount' => $mount,
                'root' => $root,
                'start_empty' => $startEmpty,
                'actor' => $this->auth->username(),
            ]);
        } catch (ApiException $apiError) {
            // A refused declaration is recorded as well as shown, for the same
            // reason the appliance's own storage refusals are: the attempt is
            // what the audit exists to answer for, and a failed move must not
            // become invisible simply because it never took effect.
            $this->audit->record(
                $this->auth->user(),
                AuditLog::ACTION_SITE_STORAGE_SET,
                $site,
                'nas ' . $nas . ', mount ' . $mount . ', root ' . $root
                    . ' — refused: ' . $this->apiMessage($apiError),
                'failure'
            );
            $this->flash(
                'error',
                'Could not declare that storage for "' . $site . '": ' . $this->apiMessage($apiError)
            );
            $this->redirect(url('storage', ['site' => $site]));

            return;
        }

        $jobId = Format::str(Format::row($result, 'job'), 'id', '');
        $this->audit->record(
            $this->auth->user(),
            AuditLog::ACTION_SITE_STORAGE_SET,
            $site,
            'nas ' . $nas . ', mount ' . $mount . ', root ' . $root
                . ($startEmpty ? ', start empty if the current repository cannot be read' : '')
                . ', job ' . ($jobId === '' ? 'unknown' : $jobId)
        );
        $this->flash(
            'success',
            'Declared "' . $nas . '" mounted at "' . $mount . '" (root "' . $root . '") for "'
            . $site . '". The site is asked to move its own repository; the declaration stays '
            . 'in the history below until its job answers.'
        );
        $this->redirect(url('storage', ['site' => $site]));
    }

    /** POST action=clear -> POST /storage/target/delete */
    private function clear(): void
    {
        try {
            $result = $this->api->post('/storage/target/delete');
        } catch (ApiException $apiError) {
            $this->audit->record(
                $this->auth->user(),
                AuditLog::ACTION_STORAGE_CLEAR,
                null,
                'refused: ' . $this->apiMessage($apiError),
                'failure'
            );
            $this->flash('error', 'Could not go back to the configured storage: ' . $this->apiMessage($apiError));
            $this->redirect(url('settings') . '#backup-target');

            return;
        }

        $this->audit->record(
            $this->auth->user(),
            AuditLog::ACTION_STORAGE_CLEAR,
            null,
            'repository ' . Format::str($result, 'repository', '')
        );
        $this->flash(
            'success',
            'Back to the storage from the configuration file: "' . Format::str($result, 'repository', '') . '".'
        );
        $this->redirect(url('settings') . '#backup-target');
    }

    /** POST action=remount -> POST /storage/remount */
    private function remount(): void
    {
        try {
            $this->api->post('/storage/remount');
        } catch (ApiException $apiError) {
            $this->audit->record(
                $this->auth->user(),
                AuditLog::ACTION_STORAGE_SET,
                null,
                'remount refused: ' . $this->apiMessage($apiError),
                'failure'
            );
            $this->flash('error', 'Could not mount it: ' . $this->apiMessage($apiError));
            $this->redirect(url('settings') . '#backup-target');

            return;
        }

        $this->audit->record(
            $this->auth->user(),
            AuditLog::ACTION_STORAGE_SET,
            null,
            'remounted'
        );
        $this->flash('success', 'The storage is mounted and ready.');
        $this->redirect(url('settings') . '#backup-target');
    }
}
