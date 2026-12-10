<?php

declare(strict_types=1);

namespace Vmbackup\Controllers;

use Vmbackup\ApiException;
use Vmbackup\AuditLog;
use Vmbackup\Format;

/**
 * The erasure register (TODO 4b).
 *
 *   GET  index.php?r=erasures   every request, and when its data is gone from each copy
 *   POST index.php?r=erasures   action=add    -> POST /erasures
 *                               action=delete -> POST /erasures/{id}/delete
 *
 * Reading needs only a sign-in; recording or removing a request is an
 * administrator's (storage.manage), and both are in the audit log. The register
 * holds no personal data: a reference (the requester's own case number), the
 * machines and the date.
 */
final class ErasuresController extends Controller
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
            $page = $this->api->get('/erasures');
        } catch (ApiException $apiError) {
            $error = $this->apiMessage($apiError);
        }
        // The machines a request can name: what each admitted site holds or schedules.
        $machines = [];
        try {
            foreach (Format::rows($this->api->get('/sites'), 'sites') as $site) {
                $name = Format::str($site, 'name', '');
                if ($name === '' || empty($site['admitted'])) {
                    continue;
                }
                $vms = [];
                foreach (Format::rows($site, 'vm_records') as $record) {
                    $vms[] = Format::str($record, 'name', '');
                }
                $schedules = is_array($site['schedules'] ?? null) ? $site['schedules'] : [];
                foreach (Format::rows($schedules, 'vms') as $late) {
                    $vms[] = Format::str($late, 'name', '');
                }
                $vms = array_values(array_unique(array_filter($vms, static fn (string $vm): bool => $vm !== '')));
                sort($vms, SORT_NATURAL | SORT_FLAG_CASE);
                $machines[$name] = $vms;
            }
        } catch (ApiException $apiError) {
            $machines = [];
        }
        ksort($machines, SORT_NATURAL | SORT_FLAG_CASE);

        $this->render('erasures', [
            'title' => 'Erasures',
            'activeRoute' => 'erasures',
            'page' => is_array($page) ? $page : [],
            'machines' => $machines,
            'error' => $error,
            'canManage' => $this->auth->can('storage.manage'),
        ]);
    }

    private function change(): void
    {
        $this->requireCapability('storage.manage');
        $this->requirePost();

        if ($this->postString('action') === 'delete') {
            $id = $this->postInt('id', 0);
            $reference = $this->postString('reference');
            try {
                $this->api->post('/erasures/' . $id . '/delete', []);
            } catch (ApiException $apiError) {
                $this->audit->record($this->auth->user(), AuditLog::ACTION_ERASURE, 'delete ' . $reference,
                    'refused: ' . $this->apiMessage($apiError), 'failure');
                $this->flash('error', 'Could not remove the request: ' . $this->apiMessage($apiError));
                $this->redirect(url('erasures'));

                return;
            }
            $this->audit->record($this->auth->user(), AuditLog::ACTION_ERASURE, 'delete ' . $reference, 'removed');
            $this->flash('success', 'Request ' . $reference . ' removed from the register.');
            $this->redirect(url('erasures'));

            return;
        }

        $machines = [];
        $picked = $_POST['machines'] ?? [];
        if (is_array($picked)) {
            foreach ($picked as $value) {
                $parts = is_string($value) ? explode('::', $value, 2) : [];
                if (count($parts) === 2 && $parts[0] !== '' && $parts[1] !== '') {
                    $machines[] = ['site' => $parts[0], 'vm' => $parts[1]];
                }
            }
        }
        $otherSite = $this->postString('other_site');
        $otherVm = trim($this->postString('other_vm'));
        if ($otherSite !== '' && $otherVm !== '') {
            $machines[] = ['site' => $otherSite, 'vm' => $otherVm];
        }
        $reference = trim($this->postString('reference'));
        $request = [
            'reference' => $reference,
            'erased' => trim($this->postString('erased')),
            'machines' => $machines,
            'note' => trim($this->postString('note')),
            'actor' => $this->auth->username(),
        ];
        $summary = $reference . ', erased ' . $request['erased'] . ', '
            . implode(', ', array_map(static fn (array $m): string => $m['site'] . '/' . $m['vm'], $machines));

        try {
            $this->api->post('/erasures', $request);
        } catch (ApiException $apiError) {
            $this->audit->record($this->auth->user(), AuditLog::ACTION_ERASURE, 'add ' . $reference,
                'refused: ' . $this->apiMessage($apiError), 'failure');
            $this->flash('error', 'The request was not recorded: ' . $this->apiMessage($apiError));
            $this->redirect(url('erasures'));

            return;
        }
        $this->audit->record($this->auth->user(), AuditLog::ACTION_ERASURE, 'add ' . $reference, $summary);
        $this->flash('success', 'Request ' . $reference . ' recorded. Its dates are below.');
        $this->redirect(url('erasures'));
    }
}
