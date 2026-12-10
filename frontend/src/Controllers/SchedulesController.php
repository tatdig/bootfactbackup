<?php

declare(strict_types=1);

namespace Vmbackup\Controllers;

use Vmbackup\ApiException;
use Vmbackup\Format;

/**
 * Schedule administration.
 *
 *   GET  index.php?r=schedules[&edit=<vm>]   list schedules + add/edit form
 *   POST index.php?r=schedules               dispatch on the hidden "action"
 *        action=save     upsert the schedule for the posted VM
 *        action=delete   remove the schedule for the posted VM
 *
 * ApiClient has no put()/delete(), and none is needed: the backend accepts
 * POST on /schedules/{vm} as the upsert and POST on /schedules/{vm}/delete as
 * the removal. The schedule shape and the field semantics are normative in
 * the project's design notes; next_run_utc is computed by the backend so this page
 * never reimplements the due rules.
 */
final class SchedulesController extends Controller
{
    /** Weekday tokens in the exact form the project's design notes defines them. */
    private const WEEKDAYS = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'];

    /** Handles both GET (list) and POST (mutate) for the "schedules" route. */
    public function index(): void
    {
        if ($this->isPost()) {
            $this->dispatch();
            return;
        }
        $this->show();
    }

    /** GET index.php?r=schedules -> GET /schedules plus the VM list for the form. */
    public function show(): void
    {
        $this->requireAuth();

        $schedules = [];
        $error = null;
        try {
            $payload = $this->api->get('/schedules');
            $schedules = Format::rows($payload, 'schedules');
        } catch (ApiException $apiError) {
            $error = $this->apiMessage($apiError);
        }

        // The manager's own vSphere list is not offered: every schedule names its
        // agent, and each agent's list comes from its report.
        $vms = [];
        $vmsError = null;

        // The agents a schedule can be given to: configured, and declaring that
        // they take a capture. Best effort, like the VM list.
        // And the schedules agents keep themselves (a Hyper-V agent's host push),
        // listed beside this manager's so every schedule is in one place.
        $agents = [];
        $agentSchedules = [];
        try {
            foreach (Format::rows($this->api->get('/sites'), 'sites') as $site) {
                if (empty($site['admitted'])) {
                    continue;
                }
                if (in_array('capture', Format::strings($site, 'job_kinds'), true)) {
                    $agents[] = $site;
                }
                foreach (Format::rows($site, 'vm_schedules') as $entry) {
                    $agentSchedules[] = $entry + ['agent' => Format::str($site, 'name', '')];
                }
            }
        } catch (ApiException $apiError) {
            $agents = [];
            $agentSchedules = [];
        }

        // "edit" opens an existing schedule; "vm" only preselects a VM (used to
        // reach the disk checkboxes for a schedule that does not exist yet).
        $editVm = $this->queryString('edit');
        if ($editVm === '') {
            $editVm = $this->queryString('vm');
        }

        $editing = null;
        $disks = [];
        if ($editVm !== '') {
            foreach ($schedules as $schedule) {
                if (Format::str($schedule, 'vm', '') === $editVm) {
                    $editing = $schedule;
                    break;
                }
            }
            foreach ($vms as $vm) {
                if (Format::str($vm, 'name', '') === $editVm) {
                    $disks = Format::rows($vm, 'disks');
                    break;
                }
            }
        }

        $this->render('schedules', [
            'title' => 'Schedules',
            'activeRoute' => 'schedules',
            'schedules' => $schedules,
            'error' => $error,
            'vms' => $vms,
            'vmsError' => $vmsError,
            'weekdays' => self::WEEKDAYS,
            'editVm' => $editVm,
            'editing' => $editing,
            'disks' => $disks,
            'agents' => $agents,
            'agentSchedules' => $agentSchedules,
        ]);
    }

    /** POST action=save -> POST /schedules/{vm} (the contract's upsert). */
    private function save(): void
    {
        // Schedules drive backups, so a schedule change needs the same
        // capability as starting one. There is no schedules.manage capability
        // in Auth::CAPABILITIES.
        $this->requireCapability('schedules.manage');
        $this->requirePost();

        $vm = $this->postString('vm');
        if ($vm === '') {
            $this->flash('error', 'Choose a virtual machine before saving a schedule.');
            $this->redirect(url('schedules'));

            return;
        }

        $timeOfDay = $this->postString('time_of_day');
        if (preg_match('/\A(?:[01]\d|2[0-3]):[0-5]\d\z/', $timeOfDay) !== 1) {
            $this->flash('error', 'The time of day must look like 02:00 (24-hour clock). Nothing was saved.');
            $this->redirect(url('schedules', ['edit' => $vm]));

            return;
        }

        $days = $this->weekdaysFrom($this->postList('days'));
        if ($days === []) {
            $this->flash(
                'error',
                'Select at least one day for the schedule to run on, otherwise it would never fire. Nothing was saved.'
            );
            $this->redirect(url('schedules', ['edit' => $vm]));

            return;
        }

        $fullOn = $this->weekdaysFrom($this->postList('full_on'));

        $fullEveryDays = $this->postInt('full_every_days', 0);
        if ($fullEveryDays < 0) {
            $fullEveryDays = 0;
        }

        // Exact body from the project's design notes. An empty "disks" list means
        // every disk; an empty "timezone" means the server's local time.
        $body = [
            'enabled' => $this->postBool('enabled'),
            'time_of_day' => $timeOfDay,
            'days' => $days,
            'full_on' => $fullOn,
            'full_every_days' => $fullEveryDays,
            'timezone' => $this->postString('timezone'),
            'disks' => array_values($this->postList('disks')),
            'verify' => $this->postBool('verify'),
            // '' keeps the schedule on this appliance; an agent's name hands it
            // to that agent, which the backend checks can take a capture.
            'agent' => $this->postString('agent'),
            // Whether the site's nightly offsite job copies this VM.
            'offsite' => $this->postBool('offsite'),
        ];

        try {
            $this->api->post('/schedules/' . rawurlencode($vm), $body);
        } catch (ApiException $apiError) {
            $this->flash(
                'error',
                'Could not save the schedule for "' . $vm . '": ' . $this->apiMessage($apiError)
            );
            $this->redirect(url('schedules', ['edit' => $vm]));

            return;
        }

        $this->flash('success', 'Schedule saved for "' . $vm . '".');
        $this->redirect(url('schedules'));
    }

    /** POST action=delete -> POST /schedules/{vm}/delete */
    private function destroy(): void
    {
        $this->requireCapability('schedules.manage');
        $this->requirePost();

        $vm = $this->postString('vm');
        if ($vm === '') {
            $this->fail(
                400,
                'No schedule selected',
                'Open the schedules page and use the Delete button next to a schedule.'
            );

            return;
        }

        try {
            // No body, exactly like POST /jobs/{id}/cancel.
            $this->api->post('/schedules/' . rawurlencode($vm) . '/delete', null);
        } catch (ApiException $apiError) {
            if ($apiError->isNotFound()) {
                $this->flash('warning', 'No schedule exists for "' . $vm . '" any more.');
            } else {
                $this->flash(
                    'error',
                    'Could not delete the schedule for "' . $vm . '": ' . $this->apiMessage($apiError)
                );
            }
            $this->redirect(url('schedules'));

            return;
        }

        $this->flash('success', 'Schedule deleted for "' . $vm . '".');
        $this->redirect(url('schedules'));
    }

    /** POST the hidden "action" field onto the matching handler. */
    private function dispatch(): void
    {
        $action = $this->postString('action');

        switch ($action) {
            case 'save':
                $this->save();
                return;
            case 'delete':
                $this->destroy();
                return;
        }

        $this->fail(
            400,
            'Unknown schedule action',
            'That schedule action is not recognised. Reload the schedules page and submit the form again.'
        );
    }

    /**
     * Keep only known weekday tokens, in the contract's mon..sun order, so the
     * body is stable whatever order the checkboxes happened to arrive in.
     *
     * @param array<int, string> $values
     * @return array<int, string>
     */
    private function weekdaysFrom(array $values): array
    {
        $wanted = [];
        foreach ($values as $value) {
            $token = strtolower(trim($value));
            if (in_array($token, self::WEEKDAYS, true)) {
                $wanted[$token] = true;
            }
        }

        $out = [];
        foreach (self::WEEKDAYS as $weekday) {
            if (isset($wanted[$weekday])) {
                $out[] = $weekday;
            }
        }

        return $out;
    }
}
