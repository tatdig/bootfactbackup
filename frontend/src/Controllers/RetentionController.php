<?php

declare(strict_types=1);

namespace Vmbackup\Controllers;

use Vmbackup\ApiException;
use Vmbackup\AuditLog;

/**
 * Retention for the agents' VMs (TODO P26).
 *
 *   GET  index.php?r=retention            every site's default and each VM's setting
 *   POST index.php?r=retention            dispatch on the hidden "action"
 *        action=save    POST /retention         (vm empty: the site's default)
 *        action=clear   POST /retention/delete  (a VM: back to the site's default;
 *                                                the site: back to the agent's own)
 *
 * The setting reaches an agent with the VM's next capture; the page says whether
 * the agent already applies it (from its report). An agent that does not declare
 * it is shown read-only with its own number.
 */
final class RetentionController extends Controller
{
    public function index(): void
    {
        if ($this->isPost()) {
            $this->change();
            return;
        }
        $this->requireAuth();

        $page = null;
        $error = null;
        try {
            $page = $this->api->get('/retention');
        } catch (ApiException $apiError) {
            $error = $this->apiMessage($apiError);
        }

        $this->render('retention', [
            'title' => 'Retention',
            'activeRoute' => 'retention',
            'page' => is_array($page) ? $page : [],
            'error' => $error,
            'editSite' => $this->queryString('site'),
            'editVm' => $this->queryString('vm'),
        ]);
    }

    private function change(): void
    {
        $this->requireCapability('schedules.manage');
        $this->requirePost();

        $site = $this->postString('site');
        $vm = $this->postString('vm');
        $what = $vm === '' ? 'the default of ' . $site : '"' . $vm . '"';
        $action = $this->postString('action');

        try {
            if ($action === 'clear') {
                $this->api->post('/retention/delete', ['site' => $site, 'vm' => $vm]);
                $this->audit->record($this->auth->user(), AuditLog::ACTION_RETENTION_SET,
                    $site . '/' . ($vm === '' ? '(site default)' : $vm), 'cleared');
                $this->flash('success', $vm === ''
                    ? $site . ' is back to its agent\'s own number for VMs without their own.'
                    : '"' . $vm . '" follows ' . $site . '\'s default again, from its next backup.');
            } else {
                $keep = $this->postInt('keep', 0);
                $weekly = $this->postInt('weekly', 0);
                $monthly = $this->postInt('monthly', 0);
                if ($keep < 1) {
                    $this->flash('error', 'Keep at least 1 chain: the newest backup and what it needs. Nothing was saved.');
                    $this->redirect(url('retention'));

                    return;
                }
                $this->api->post('/retention', [
                    'site' => $site, 'vm' => $vm, 'keep' => $keep, 'weekly' => max(0, $weekly),
                    'monthly' => max(0, $monthly),
                ]);
                $this->audit->record($this->auth->user(), AuditLog::ACTION_RETENTION_SET,
                    $site . '/' . ($vm === '' ? '(site default)' : $vm),
                    'keep ' . $keep . ' chain(s), ' . max(0, $weekly) . ' weekly, ' . max(0, $monthly) . ' monthly');
                $this->flash('success', 'Retention saved for ' . $what . '. It applies from the next backup.');
            }
        } catch (ApiException $apiError) {
            $this->flash('error', 'Could not change retention for ' . $what . ': ' . $this->apiMessage($apiError));
        }
        $this->redirect(url('retention'));
    }
}
