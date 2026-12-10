<?php

declare(strict_types=1);

namespace Vmbackup\Controllers;

use Vmbackup\ApiException;
use Vmbackup\AuditLog;
use Vmbackup\Format;

/**
 * GET  index.php?r=restore.agent -> pick an agent and a VM, see recent restores
 * POST index.php?r=restore.agent -> check the plan, or start the restore
 *
 * Restore from an agent's repository (vmbackup.vmwarerestore on the agent). The
 * manager cannot see those backups, so both buttons send a `restore` job: "Check
 * plan" with `plan=true`, which writes nothing, and "Restore", which builds a
 * NEW VM. The agent's policy is the real guard — never in place, a fresh name,
 * off the network unless asked, never powered on and connected in one job — and
 * this page repeats it so a refusal is a sentence before anything is sent.
 */
final class AgentRestoreController extends Controller
{
    /** What a restore job may carry: the agent refuses anything else. */
    private const NAME = '/^[A-Za-z0-9][A-Za-z0-9._ -]{0,79}$/';
    // A run name (20261113T070054Z-1f90372a: its suffix is hex) or a UTC time.
    private const RUN = '/^[0-9a-fTZ:+._-]{8,40}$/';

    public function index(): void
    {
        if ($this->isPost()) {
            $this->act();

            return;
        }

        $this->show();
    }

    /**
     * Turn the form into a restore job's parameters, or say why not.
     *
     * Pure, so the rules are tested without a web server: the same checks the
     * agent makes, made first.
     *
     * @param array<string, mixed> $input  the posted fields
     * @param array<int, string> $held     the VMs this agent's report says it holds
     * @param string $hypervisor           the agent's kind: only a libvirt agent starts from a backup
     * @return array{params?: array<string, mixed>, error?: string}
     */
    public static function jobParameters(array $input, array $held, string $hypervisor = ''): array
    {
        $vm = trim((string) ($input['vm'] ?? ''));
        $mode = (string) ($input['mode'] ?? '');
        if ($vm === '' || !in_array($vm, $held, true)) {
            return ['error' => 'Choose a VM this agent holds backups of.'];
        }
        if ($mode !== 'plan' && $mode !== 'restore') {
            return ['error' => 'Choose "Check plan" or "Restore".'];
        }
        $params = [];
        $newVm = trim((string) ($input['new_vm'] ?? ''));
        if ($newVm !== '') {
            if (preg_match(self::NAME, $newVm) !== 1) {
                return ['error' => 'The new VM\'s name may use letters, digits, spaces, dots, dashes and underscores (80 at most).'];
            }
            if (strcasecmp($newVm, $vm) === 0) {
                return ['error' => 'The restored VM may not carry the original\'s name: a restore never replaces the original.'];
            }
            $params['new_vm'] = $newVm;
        }
        foreach (['datastore', 'folder'] as $field) {
            $value = trim((string) ($input[$field] ?? ''));
            if ($value === '') {
                continue;
            }
            if (preg_match(self::NAME, $value) !== 1) {
                return ['error' => 'The ' . $field . ' name has characters it may not use.'];
            }
            $params[$field] = $value;
        }
        $at = trim((string) ($input['at'] ?? ''));
        if ($at !== '') {
            if (preg_match(self::RUN, $at) !== 1) {
                return ['error' => 'The restore point is a run name or a UTC time, such as 20261006T061607Z.'];
            }
            $params['at'] = $at;
        }
        $powerOn = !empty($input['power_on']);
        $network = !empty($input['network']);
        $instant = !empty($input['instant']);
        if ($instant) {
            // Instant recovery (TODO P30): started at once from the backup, then moved
            // to the host's storage while it runs. Connected only if the agent finds it
            // safe (the original not running on the host, its networks there).
            if ($hypervisor !== 'libvirt') {
                return ['error' => 'Starting from the backup is for plain KVM sites only.'];
            }
            $params['instant'] = true;
            if ($network) {
                $params['network'] = true;
            }
            if ($mode === 'plan') {
                $params['plan'] = true;
            } elseif (trim((string) ($input['confirm'] ?? '')) !== $vm) {
                return ['error' => 'Type the VM\'s name, ' . $vm . ', to confirm the start.'];
            }
            $params['vm'] = $vm;

            return ['params' => $params];
        }
        if ($powerOn && $network) {
            return ['error' => 'Powering on and connecting the network in one restore is refused: '
                . 'the restored VM is a twin of a production machine. Restore it off the network, '
                . 'check it, and connect it deliberately.'];
        }
        if ($powerOn) {
            $params['power_on'] = true;
        }
        if ($network) {
            $params['network'] = true;
        }
        if ($mode === 'plan') {
            $params['plan'] = true;
        } elseif (trim((string) ($input['confirm'] ?? '')) !== $vm) {
            return ['error' => 'Type the VM\'s name, ' . $vm . ', to confirm the restore.'];
        }
        $params['vm'] = $vm;

        return ['params' => $params];
    }

    private function show(): void
    {
        $this->requireAuth();

        $agents = [];
        $error = null;
        try {
            foreach (Format::rows($this->api->get('/sites'), 'sites') as $site) {
                if (in_array('restore', Format::strings($site, 'job_kinds'), true)
                    && !empty($site['admitted'])) {
                    $agents[] = $site;
                }
            }
        } catch (ApiException $apiError) {
            $error = $this->apiMessage($apiError);
        }

        $agentName = trim($this->queryString('agent'));
        $chosen = null;
        foreach ($agents as $site) {
            if ($agentName === '' || Format::str($site, 'name', '') === $agentName) {
                $chosen = $site;
                break;
            }
        }
        $records = $chosen !== null ? Format::rows($chosen, 'vm_records') : [];

        $recent = [];
        if ($chosen !== null) {
            try {
                foreach (Format::rows($this->api->get('/dispatches', ['limit' => 200]), 'dispatches') as $row) {
                    if (Format::str($row, 'kind', '') === 'restore'
                        && Format::str($row, 'agent', '') === Format::str($chosen, 'name', '')) {
                        $recent[] = $row;
                    }
                    if (count($recent) >= 15) {
                        break;
                    }
                }
            } catch (ApiException $apiError) {
                $recent = [];
            }
        }

        // The erasure register (TODO 4b): a restore of a backup from before an
        // erasure brings the erased data back, so the page says which requests.
        try {
            $erasures = \Vmbackup\Format::rows($this->api->get('/erasures'), 'requests');
        } catch (ApiException $apiError) {
            $erasures = [];
        }

        $this->render('agent-restore', [
            'title' => 'Restore from an agent',
            'erasures' => $erasures,
            'activeRoute' => 'repository',
            'agents' => $agents,
            'agent' => $chosen,
            'records' => $records,
            'vm' => trim($this->queryString('vm')),
            'recent' => $recent,
            'error' => $error,
        ]);
    }

    private function act(): void
    {
        $this->requirePost();
        $this->requireCapability('restore.start');

        if ($this->postString('action') === 'collect') {
            $this->collect();

            return;
        }
        $agentName = $this->postString('agent');
        $held = [];
        $hypervisor = '';
        try {
            foreach (Format::rows($this->api->get('/sites'), 'sites') as $site) {
                if (Format::str($site, 'name', '') === $agentName
                    && in_array('restore', Format::strings($site, 'job_kinds'), true)) {
                    $held = Format::strings($site, 'vms_held');
                    $hypervisor = Format::hypervisorKind($site['hypervisor'] ?? null);
                }
            }
        } catch (ApiException $apiError) {
            $this->flash('error', 'Could not read the agents: ' . $this->apiMessage($apiError));
            $this->redirect(url('restore.agent'));

            return;
        }
        $back = url('restore.agent', ['agent' => $agentName, 'vm' => $this->postString('vm')]);
        if ($held === []) {
            $this->flash('error', '"' . $agentName . '" does not accept restore jobs.');
            $this->redirect(url('restore.agent'));

            return;
        }

        $result = self::jobParameters($_POST, $held, $hypervisor);
        if (isset($result['error'])) {
            $this->flash('error', $result['error'] . ' Nothing was sent.');
            $this->redirect($back);

            return;
        }
        $params = $result['params'];
        $vm = (string) $params['vm'];
        $what = (!empty($params['instant']) ? 'instant ' : '') . (!empty($params['plan']) ? 'plan' : 'restore');
        $target = $agentName . ' ' . $vm . ' (' . $what . ')';

        try {
            $sent = $this->api->post('/dispatches', [
                'agent' => $agentName,
                'kind' => 'restore',
                'vm' => $vm,
                'params' => $params,
                'actor' => $this->auth->username(),
            ]);
        } catch (ApiException $apiError) {
            $this->audit->record($this->auth->user(), AuditLog::ACTION_AGENT_RESTORE, $target,
                'refused: ' . $this->apiMessage($apiError), 'failure');
            $this->flash('error', 'The agent did not accept the job: ' . $this->apiMessage($apiError));
            $this->redirect($back);

            return;
        }

        $jobId = Format::str($sent, 'job', '');
        $this->audit->record($this->auth->user(), AuditLog::ACTION_AGENT_RESTORE, $target,
            'job ' . $jobId . ' ' . json_encode($params));
        $this->flash('success', !empty($params['plan'])
            ? 'The agent is checking the plan (job ' . $jobId . '); nothing is written. The answer appears below once results are collected.'
            : (!empty($params['instant'])
                ? 'The agent accepted the start (job ' . $jobId . '). The new VM runs from the backup within a minute or two, then moves to the host\'s storage while it runs; the result appears below once results are collected.'
                : 'The agent accepted the restore (job ' . $jobId . '). It builds a new VM; the result appears below once results are collected.'));
        $this->redirect($back);
    }

    /** Read back what the agents have finished, then show this page again. */
    private function collect(): void
    {
        $back = url('restore.agent', ['agent' => $this->postString('agent'), 'vm' => $this->postString('vm')]);
        try {
            $payload = $this->api->post('/dispatches/collect');
        } catch (ApiException $apiError) {
            $this->flash('error', 'Could not collect: ' . $this->apiMessage($apiError));
            $this->redirect($back);

            return;
        }
        $stored = 0;
        foreach (Format::row($payload, 'collected') as $counts) {
            $stored += (int) ((is_array($counts) ? $counts : [])['stored'] ?? 0);
        }
        $this->audit->record($this->auth->user(), AuditLog::ACTION_DISPATCH_COLLECT,
            'from the restore page', $stored . ' result(s)');
        $errors = Format::row($payload, 'errors');
        if ($errors) {
            $this->flash('warning', 'Read from some agents, but not all: ' . implode('; ', array_map(
                static fn ($name, $message) => $name . ': ' . $message,
                array_keys($errors), array_values($errors))));
        } else {
            $this->flash($stored > 0 ? 'success' : 'info',
                $stored > 0 ? 'Collected ' . $stored . ' result(s).' : 'No result yet: the agent is still checking. Collect again in a minute.');
        }
        $this->redirect($back);
    }
}
