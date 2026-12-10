<?php

declare(strict_types=1);

namespace Vmbackup\Controllers;

use Vmbackup\ApiException;
use Vmbackup\AuditLog;
use Vmbackup\Format;

/**
 * GET  index.php?r=dispatches -> what has been handed to agents, and what came back
 * POST index.php?r=dispatches -> send one job, collect results, or re-offer undelivered ones
 *
 * The manager's half of the job channel. A dispatched job is not a local job: it
 * is an instruction that left this machine, so its states include the ones that
 * describe *this* side's knowledge rather than the far side's work — `queued`
 * means "not delivered yet", and `lost`/`expired` mean "we no longer know",
 * which is deliberately not a failure. The result belongs to the agent, and the
 * page says whose evidence it is.
 *
 * Sending is gated on the backup capability: a job is how work starts, and the
 * kinds this manager can send do not include restore.
 */
final class DispatchController extends Controller
{
    /** What a job kind is called in what the page says back. */
    private const KIND_NAMES = [
        'capture' => 'backup',
        'verify' => 'verification',
        'bootcheck' => 'boot check',
        'prune' => 'clean-up',
    ];

    public function index(): void
    {
        if ($this->isPost()) {
            $this->act();

            return;
        }

        $this->show();
    }

    private function show(): void
    {
        $this->requireAuth();

        $dispatches = [];
        $agents = [];
        $error = null;
        try {
            $payload = $this->api->get('/dispatches');
            $dispatches = Format::rows($payload, 'dispatches');
        } catch (ApiException $apiError) {
            $error = $this->apiMessage($apiError);
        }

        // Best effort: the agent list feeds the form, and an unreachable endpoint
        // must not take the form away.
        try {
            $agents = Format::rows($this->api->get('/sites'), 'sites');
        } catch (ApiException $apiError) {
            $agents = [];
        }

        // The job list follows what the *chosen* agent declares it will accept.
        // Offering all four kinds to an agent that declares one is an offer to
        // fail: the job is delivered, refused by the agent's own validation, and
        // the operator learns the rule from an error. The choice is in the query
        // string rather than in script so that changing the agent re-renders the
        // list, and the form works with no JavaScript at all.
        $sending = [];
        foreach ($agents as $agent) {
            if (Format::str($agent, 'name', '') === $this->queryString('agent')) {
                $sending = $agent;
                break;
            }
        }
        if ($sending === [] && $agents !== []) {
            // Nothing chosen: the first agent, so the form is usable on arrival.
            $sending = $agents[0];
        }
        $accepted = $sending !== [] ? Format::strings($sending, 'job_kinds') : [];

        $this->render('dispatches', [
            'title' => 'Jobs',
            'activeRoute' => 'dispatches',
            'dispatches' => $dispatches,
            'agents' => $agents,
            'sending' => $sending,
            'acceptedKinds' => $accepted,
            'error' => $error,
            'canDispatch' => $this->auth->can('backup.start'),
        ]);
    }

    /** One POST, three verbs: the button that was pressed decides which. */
    private function act(): void
    {
        $this->requireCapability('backup.start');
        $this->requirePost();

        match ($this->postString('action')) {
            'send' => $this->send(),
            'collect' => $this->collect(),
            'retry' => $this->retry(),
            default => $this->redirect(url('dispatches')),
        };
    }

    private function send(): void
    {
        $agent = $this->postString('agent');
        $kind = $this->postString('kind');
        $vm = $this->postString('vm');
        if ($agent === '' || $kind === '' || $vm === '') {
            $this->flash('error', 'An agent, a kind and a VM are all required.');
            $this->redirect(url('dispatches'));

            return;
        }

        // The same rule the form renders, enforced where the request is made: the
        // form says what an agent accepts, and this refuses anything else rather
        // than trusting a hand-made request to have read it.
        $declared = null;
        try {
            foreach (Format::rows($this->api->get('/sites'), 'sites') as $candidate) {
                if (Format::str($candidate, 'name', '') === $agent) {
                    $declared = Format::strings($candidate, 'job_kinds');
                    break;
                }
            }
        } catch (ApiException $apiError) {
            $declared = null;
        }
        if ($declared !== null && !in_array($kind, $declared, true)) {
            $this->audit->record(
                $this->auth->user(),
                AuditLog::ACTION_DISPATCH_SEND,
                $agent . ' ' . $kind . ' ' . $vm,
                'refused: the agent does not accept this kind',
                'failure'
            );
            $this->flash(
                'error',
                '"' . $agent . '" does not accept a "' . $kind . '" job: it declares '
                . ($declared !== [] ? implode(', ', $declared) : 'no job kinds')
                . '. Nothing was sent.'
            );
            $this->redirect(url('dispatches', ['agent' => $agent]));

            return;
        }

        // Back up with "Reset change tracking" ticked: a full that first resets the
        // VM's changed-block tracking (vSphere; the agent refuses it elsewhere, and
        // while the VM has snapshots).
        $reset = $kind === 'capture' && $this->postBool('cbt_reset');
        $request = [
            'agent' => $agent,
            'kind' => $kind,
            'vm' => $vm,
            'actor' => $this->auth->username(),
        ];
        if ($reset) {
            $request['params'] = ['backup_type' => 'full', 'cbt_reset' => true];
        }
        $what = $agent . ' ' . $kind . ' ' . $vm . ($reset ? ' (full, reset change tracking)' : '');

        try {
            $sent = $this->api->post('/dispatches', $request);
        } catch (ApiException $apiError) {
            $this->audit->record(
                $this->auth->user(),
                AuditLog::ACTION_DISPATCH_SEND,
                $what,
                'refused: ' . $this->apiMessage($apiError),
                'failure'
            );
            $this->flash(
                'error',
                'The agent did not accept the job: ' . $this->apiMessage($apiError)
            );
            $this->redirect(url('dispatches'));

            return;
        }

        $jobId = Format::str($sent, 'job', '');
        $this->audit->record(
            $this->auth->user(),
            AuditLog::ACTION_DISPATCH_SEND,
            $what,
            'job ' . $jobId
        );
        // A 202 means the agent answered with an acceptance, so this is a fact
        // rather than a hope — which is the whole reason the transport is
        // synchronous.
        $this->flash(
            'success',
            'The agent accepted the ' . (self::KIND_NAMES[$kind] ?? $kind . ' job') . ' of ' . $vm
            . ($reset ? ': a full backup that first resets its change tracking' : '')
            . '. Follow it below; Collect results brings in its outcome.'
        );
        $this->redirect(url('dispatches'));
    }

    private function collect(): void
    {
        try {
            $payload = $this->api->post('/dispatches/collect');
        } catch (ApiException $apiError) {
            $this->flash('error', 'Could not collect: ' . $this->apiMessage($apiError));
            $this->redirect(url('dispatches'));

            return;
        }

        $collected = Format::row($payload, 'collected');
        $errors = Format::row($payload, 'errors');
        $stored = 0;
        $progress = 0;
        $parts = [];
        foreach ($collected as $name => $counts) {
            $row = is_array($counts) ? $counts : [];
            $stored += (int) ($row['stored'] ?? 0);
            $progress += (int) ($row['progress'] ?? 0);
            if ((int) ($row['stored'] ?? 0) > 0 || (int) ($row['progress'] ?? 0) > 0) {
                $parts[] = $name . ': ' . (int) ($row['stored'] ?? 0) . ' result(s)';
            }
        }
        $this->audit->record(
            $this->auth->user(),
            AuditLog::ACTION_DISPATCH_COLLECT,
            implode(', ', array_keys($collected)) ?: 'no agents',
            $stored . ' result(s), ' . $progress . ' progress note(s)'
        );

        if ($errors) {
            $this->flash(
                'warning',
                'Read from some agents, but not all: '
                . implode('; ', array_map(
                    static fn ($name, $message) => $name . ': ' . $message,
                    array_keys($errors),
                    array_values($errors)
                ))
            );
        } elseif ($parts) {
            $this->flash('success', 'Collected — ' . implode(', ', $parts) . '.');
        } else {
            $this->flash('info', 'No new results.');
        }
        $this->redirect(url('dispatches'));
    }

    private function retry(): void
    {
        try {
            $payload = $this->api->post('/dispatches/retry');
        } catch (ApiException $apiError) {
            $this->flash('error', 'Could not re-offer: ' . $this->apiMessage($apiError));
            $this->redirect(url('dispatches'));

            return;
        }

        $rows = Format::rows($payload, 'retried');
        $delivered = 0;
        foreach ($rows as $row) {
            if (!empty($row['delivered'])) {
                $delivered++;
            }
        }
        $this->audit->record(
            $this->auth->user(),
            AuditLog::ACTION_DISPATCH_RETRY,
            'undelivered jobs',
            count($rows) . ' attempted, ' . $delivered . ' delivered'
        );

        if (!$rows) {
            $this->flash('info', 'Nothing to re-offer: every job either arrived or has used its attempts.');
        } elseif ($delivered === count($rows)) {
            $this->flash('success', 'Re-offered ' . $delivered . ' job(s); all were accepted.');
        } else {
            $this->flash(
                'warning',
                'Re-offered ' . count($rows) . ' job(s), ' . $delivered . ' accepted. The rest stay '
                . 'queued with their last error rather than being retried out of sight.'
            );
        }
        $this->redirect(url('dispatches'));
    }
}
