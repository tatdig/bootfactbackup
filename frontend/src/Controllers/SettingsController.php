<?php

declare(strict_types=1);

namespace Vmbackup\Controllers;

use Vmbackup\ApiException;
use Vmbackup\AuditLog;
use Vmbackup\Format;
use Vmbackup\Session;

/**
 * GET  index.php?r=settings -> GET /config, plus the appliance's own backup
 * POST index.php?r=settings -> save or forget those settings, or back up now
 *
 * The read-only half is a view of GET /config. The endpoint never returns
 * passwords, the API token or the raw ESXi thumbprint; this page states that
 * explicitly and only renders the keys named in the contract.
 *
 * The second half is the appliance backing up *itself*: its SQLite history, its
 * configuration, its secrets and the web-tier database dump. That is a
 * different kind of backup from a VM's, because losing it loses the record of
 * every VM backup the appliance ever made — so the card shows the last run's
 * outcome in full, including the error when it failed.
 *
 * The destination is a folder inside the repository; the backend refuses to
 * write into it (HTTP 409) when it holds something that is not ours and the
 * operator has not explicitly confirmed. That refusal is a question, not an
 * error, so this page shows what the folder holds and asks for a tick.
 */
final class SettingsController extends Controller
{
    /** One-shot result of POST action=backup, shown by the card it came from. */
    private const SESSION_BACKUP_OUTCOME = '_appliance_backup_outcome';

    /** Handles both GET (view) and POST (mutate) for the "settings" route. */
    public function index(): void
    {
        if ($this->isPost()) {
            $this->dispatch();
            return;
        }

        $this->show();
    }

    /** GET index.php?r=settings -> GET /config plus GET /appliance. */
    public function show(): void
    {
        $this->requireCapability('settings.view');

        // Recording that the configuration was viewed is worth the row: it is
        // the page an intruder would read first.
        $this->audit->record($this->auth->user(), 'settings.view');

        $error = null;
        $settings = null;

        try {
            $payload = $this->api->get('/config');
        } catch (ApiException $apiError) {
            $error = $this->apiMessage($apiError);
            $payload = null;
        }

        if (is_array($payload)) {
            $settings = [
                ['label' => 'Endpoint kind (configured)', 'value' => Format::str($payload, 'endpoint_kind')],
                ['label' => 'Endpoint host', 'value' => Format::str($payload, 'endpoint_host')],
                ['label' => 'Endpoint user', 'value' => Format::str($payload, 'endpoint_user')],
                ['label' => 'Datacenter scope', 'value' => Format::str($payload, 'datacenter')],
                ['label' => 'Repository path', 'value' => Format::str($payload, 'repository')],
                ['label' => 'Staging path', 'value' => Format::str($payload, 'staging')],
                ['label' => 'Verify images (checksum)', 'value' => Format::boolText($payload['verify'] ?? null)],
                ['label' => 'Sparse size', 'value' => Format::str($payload, 'sparse_size')],
                ['label' => 'Disk mode', 'value' => Format::str($payload, 'disk_mode')],
                ['label' => 'NBD mode', 'value' => Format::str($payload, 'nbd_mode')],
                ['label' => 'Retention: keep last', 'value' => self::retentionText($payload['retention_keep_last'] ?? null)],
                ['label' => 'Integrity verification', 'value' => self::scrubText($payload)],
                ['label' => 'Failure notifications', 'value' => self::notifyText($payload)],
                ['label' => 'Backend version', 'value' => Format::str($payload, 'version')],
            ];
        }

        // Best effort on purpose: the configuration above is still worth reading
        // when the appliance backup state cannot be fetched, and vice versa.
        $appliance = null;
        $applianceError = null;
        try {
            $appliance = $this->api->get('/appliance');
        } catch (ApiException $apiError) {
            $applianceError = $this->apiMessage($apiError);
        }

        // Where the appliance backup is kept (the storage target; the Storage page
        // is the agents'): best effort as well.
        $storageState = null;
        $storageError = null;
        try {
            $storageState = $this->api->get('/storage');
        } catch (ApiException $apiError) {
            $storageError = $this->apiMessage($apiError);
        }

        // Who the alert e-mails go to (vmbackup.recipients): best effort as well.
        $recipients = null;
        $recipientsError = null;
        try {
            $recipients = $this->api->get('/notify/recipients');
        } catch (ApiException $apiError) {
            $recipientsError = $this->apiMessage($apiError);
        }

        // The agents' log forwarding (vmbackup.logforward): best effort as well.
        $logging = null;
        $loggingError = null;
        try {
            $logging = $this->api->get('/logging');
        } catch (ApiException $apiError) {
            $loggingError = $this->apiMessage($apiError);
        }

        $backupOutcome = Session::get(self::SESSION_BACKUP_OUTCOME);
        if (!is_array($backupOutcome)) {
            $backupOutcome = null;
        } else {
            Session::remove(self::SESSION_BACKUP_OUTCOME);
        }

        $this->render('settings', [
            'title' => 'Settings',
            'activeRoute' => 'settings',
            'settings' => $settings,
            'error' => $error,
            'appliance' => $appliance,
            'applianceError' => $applianceError,
            'backupOutcome' => $backupOutcome,
            'storageState' => is_array($storageState) ? $storageState : null,
            'storageError' => $storageError,
            'logging' => is_array($logging) ? $logging : null,
            'loggingError' => $loggingError,
            'recipients' => is_array($recipients) ? $recipients : null,
            'recipientsError' => $recipientsError,
        ]);
    }

    /** POST the hidden "action" field onto the matching handler. */
    private function dispatch(): void
    {
        // Writing the appliance's own catalogue — and above all its secrets —
        // is an admin action, the same capability the Storage page's mutations
        // need. Reading the card still only needs settings.view.
        $this->requireCapability('storage.manage');
        $this->requirePost();

        switch ($this->postString('action')) {
            case 'save':
                $this->saveSettings();
                return;
            case 'reset':
                $this->resetSettings();
                return;
            case 'backup':
                $this->backupNow();
                return;
            case 'logging-save':
                $this->saveLogForwarding();
                return;
            case 'logging-reset':
                $this->resetLogForwarding();
                return;
            case 'recipients-save':
                $this->saveRecipients();
                return;
            case 'recipients-reset':
                $this->resetRecipients();
                return;
        }

        $this->fail(
            400,
            'Unknown appliance action',
            'That appliance backup action is not recognised. Reload the settings page and submit the form again.'
        );
    }

    /** POST action=save -> POST /appliance/settings */
    private function saveSettings(): void
    {
        $timeOfDay = $this->postString('time_of_day');
        if (preg_match('/\A(?:[01]\d|2[0-3]):[0-5]\d\z/', $timeOfDay) !== 1) {
            $this->flash(
                'error',
                'The time of day must look like 03:30 (24-hour clock). Nothing was saved; '
                . 'the schedule in force is unchanged.'
            );
            $this->redirect(url('settings'));

            return;
        }

        // The backend requires at least one bundle, so that a run cannot prune
        // the copy it has just written. Catch it here to avoid the round trip.
        $keep = $this->postInt('keep', 0);
        if ($keep < 1) {
            $this->flash(
                'error',
                'Keep at least one appliance bundle, otherwise a run would prune the very '
                . 'copy it just wrote. Nothing was saved; the setting in force is unchanged.'
            );
            $this->redirect(url('settings'));

            return;
        }

        $enabled = $this->postBool('enabled');

        try {
            $result = $this->api->post('/appliance/settings', [
                'enabled' => $enabled,
                'time_of_day' => $timeOfDay,
                'keep' => $keep,
                'actor' => $this->auth->username(),
            ]);
        } catch (ApiException $apiError) {
            // A refusal is recorded as well as shown: a trail that only lists
            // the settings that took effect cannot answer "who tried to turn the
            // appliance's own backup off?".
            $this->audit->record(
                $this->auth->user(),
                AuditLog::ACTION_APPLIANCE_SETTINGS,
                'save',
                'refused: ' . $this->apiMessage($apiError),
                'failure'
            );
            $this->flash('error', 'Could not save the appliance backup settings: ' . $this->apiMessage($apiError));
            $this->redirect(url('settings'));

            return;
        }

        $schedule = Format::str($result, 'schedule', $timeOfDay);
        $source = Format::str($result, 'source', 'database');
        $this->audit->record(
            $this->auth->user(),
            AuditLog::ACTION_APPLIANCE_SETTINGS,
            'save',
            ($enabled ? 'enabled' : 'disabled')
            . ', ' . $schedule
            . ', keep ' . $keep
            . ', source ' . $source
        );
        $this->flash(
            'success',
            ($enabled ? 'The appliance backs itself up ' : 'The appliance backup is off')
            . ($enabled ? $schedule : '')
            . ', keeping ' . $keep . ' bundle(s). Settings from ' . $source . '.'
        );
        $this->redirect(url('settings'));
    }

    /**
     * POST action=logging-save -> POST /logging/settings
     *
     * Each site row says "default", "own" (its own server) or "none"; only the
     * rows that differ from the default are sent. The backend validates every
     * host, port and protocol, and starts the push itself.
     */
    private function saveLogForwarding(): void
    {
        $target = function (string $prefix, string $key = ''): array {
            $read = static function (string $name) use ($key): string {
                $value = $key === '' ? ($_POST[$name] ?? '') : (($_POST[$name] ?? [])[$key] ?? '');
                return is_string($value) ? trim($value) : '';
            };
            $port = $read($prefix . 'port');
            return [
                'host' => $read($prefix . 'host'),
                'port' => preg_match('/\A\d{1,5}\z/', $port) === 1 ? (int) $port : 514,
                'protocol' => $read($prefix . 'protocol') === 'udp' ? 'udp' : 'tcp',
            ];
        };

        $sites = [];
        $modes = $_POST['site_mode'] ?? [];
        if (is_array($modes)) {
            foreach ($modes as $name => $mode) {
                if (!is_string($name) || preg_match('/\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\z/', $name) !== 1) {
                    continue;
                }
                if ($mode === 'none') {
                    $sites[$name] = ['host' => ''];
                } elseif ($mode === 'own') {
                    $sites[$name] = $target('site_', $name);
                }
            }
        }

        $managed = $this->postBool('managed');
        $default = $target('default_');
        $summary = ($managed ? 'managed' : 'not managed')
            . ', default ' . ($default['host'] === '' ? 'none' : $default['host'] . ':' . $default['port'] . ' ' . $default['protocol'])
            . ', ' . count($sites) . ' site(s) of their own';

        try {
            $this->api->post('/logging/settings', [
                'managed' => $managed,
                'default' => $default,
                'sites' => $sites === [] ? new \stdClass() : $sites,
                'actor' => $this->auth->username(),
            ]);
        } catch (ApiException $apiError) {
            $this->audit->record(
                $this->auth->user(),
                AuditLog::ACTION_LOG_FORWARDING,
                'save',
                'refused: ' . $this->apiMessage($apiError),
                'failure'
            );
            $this->flash('error', 'Could not save the log forwarding: ' . $this->apiMessage($apiError)
                . ' Nothing was changed.');
            $this->redirect(url('settings') . '#log-forwarding');

            return;
        }

        $this->audit->record($this->auth->user(), AuditLog::ACTION_LOG_FORWARDING, 'save', $summary);
        $this->flash(
            'success',
            $managed
                ? 'Log forwarding saved (' . $summary . '). The agents are being updated now; '
                  . 'each one\'s state below changes after its next report (within 15 minutes).'
                : 'Log forwarding saved: not managed. The manager pushes nothing; every agent keeps what it has.'
        );
        $this->redirect(url('settings') . '#log-forwarding');
    }

    /**
     * POST action=recipients-save -> POST /notify/recipients
     *
     * Each row is an address and a tick; an emptied address is dropped. The
     * backend validates the whole list and refuses it whole, so nothing
     * half-checked is stored.
     */
    private function saveRecipients(): void
    {
        $addresses = $_POST['rcp_address'] ?? [];
        $private = $_POST['rcp_private'] ?? [];
        $list = [];
        if (is_array($addresses)) {
            foreach ($addresses as $index => $address) {
                $address = is_string($address) ? trim($address) : '';
                if ($address === '') {
                    continue;
                }
                $list[] = [
                    'address' => $address,
                    'private' => is_array($private) && isset($private[$index]) && $private[$index] === '1',
                ];
            }
        }
        $privateCount = count(array_filter($list, static fn (array $row): bool => $row['private']));
        $summary = $privateCount . ' private, ' . (count($list) - $privateCount) . ' public: '
            . implode(', ', array_map(
                static fn (array $row): string => $row['address'] . ($row['private'] ? ' (private)' : ''),
                $list
            ));

        try {
            $this->api->post('/notify/recipients', [
                'recipients' => $list,
                'actor' => $this->auth->username(),
            ]);
        } catch (ApiException $apiError) {
            $this->audit->record(
                $this->auth->user(),
                AuditLog::ACTION_ALERT_RECIPIENTS,
                'save',
                'refused: ' . $this->apiMessage($apiError),
                'failure'
            );
            $this->flash('error', 'Could not save the alert addresses: ' . $this->apiMessage($apiError)
                . ' Nothing was changed.');
            $this->redirect(url('settings') . '#alert-recipients');

            return;
        }

        $this->audit->record($this->auth->user(), AuditLog::ACTION_ALERT_RECIPIENTS, 'save', $summary);
        $this->flash('success', 'Alert addresses saved: ' . $privateCount . ' private, '
            . (count($list) - $privateCount) . ' public. The next alert uses them.');
        $this->redirect(url('settings') . '#alert-recipients');
    }

    /** POST action=recipients-reset -> POST /notify/recipients reset=true */
    private function resetRecipients(): void
    {
        try {
            $this->api->post('/notify/recipients', [
                'reset' => true,
                'actor' => $this->auth->username(),
            ]);
        } catch (ApiException $apiError) {
            $this->audit->record(
                $this->auth->user(),
                AuditLog::ACTION_ALERT_RECIPIENTS,
                'reset',
                'refused: ' . $this->apiMessage($apiError),
                'failure'
            );
            $this->flash('error', 'Could not go back to the addresses in config.yaml: '
                . $this->apiMessage($apiError));
            $this->redirect(url('settings') . '#alert-recipients');

            return;
        }

        $this->audit->record($this->auth->user(), AuditLog::ACTION_ALERT_RECIPIENTS, 'reset',
            'back to config.yaml');
        $this->flash('success', 'Alert addresses follow config.yaml again.');
        $this->redirect(url('settings') . '#alert-recipients');
    }

    /** POST action=logging-reset -> POST /logging/settings reset=true */
    private function resetLogForwarding(): void
    {
        try {
            $this->api->post('/logging/settings', [
                'reset' => true,
                'actor' => $this->auth->username(),
            ]);
        } catch (ApiException $apiError) {
            $this->audit->record(
                $this->auth->user(),
                AuditLog::ACTION_LOG_FORWARDING,
                'reset',
                'refused: ' . $this->apiMessage($apiError),
                'failure'
            );
            $this->flash('error', 'Could not go back to the log forwarding in config.yaml: '
                . $this->apiMessage($apiError));
            $this->redirect(url('settings') . '#log-forwarding');

            return;
        }

        $this->audit->record($this->auth->user(), AuditLog::ACTION_LOG_FORWARDING, 'reset', 'reverted to config.yaml');
        $this->flash('success', 'The page\'s log forwarding choices were forgotten; config.yaml decides again.');
        $this->redirect(url('settings') . '#log-forwarding');
    }

    /** POST action=reset -> POST /appliance/settings reset=true */
    private function resetSettings(): void
    {
        try {
            $result = $this->api->post('/appliance/settings', [
                'reset' => true,
                'actor' => $this->auth->username(),
            ]);
        } catch (ApiException $apiError) {
            $this->audit->record(
                $this->auth->user(),
                AuditLog::ACTION_APPLIANCE_SETTINGS,
                'reset',
                'refused: ' . $this->apiMessage($apiError),
                'failure'
            );
            $this->flash(
                'error',
                'Could not go back to the appliance settings in config.yaml: ' . $this->apiMessage($apiError)
            );
            $this->redirect(url('settings'));

            return;
        }

        $schedule = Format::str($result, 'schedule', '');
        $this->audit->record(
            $this->auth->user(),
            AuditLog::ACTION_APPLIANCE_SETTINGS,
            'reset',
            'reverted to config.yaml' . ($schedule === '' ? '' : ' (' . $schedule . ')')
        );
        $this->flash(
            'success',
            'The page\'s choices were forgotten. The appliance backup follows config.yaml again'
            . ($schedule === '' ? '.' : ' (' . $schedule . ').')
        );
        $this->redirect(url('settings'));
    }

    /**
     * POST action=backup -> POST /appliance/backup
     *
     * `confirm` answers the API's question about a destination that already
     * holds something that is not ours. It stays false unless the operator
     * ticked the checkbox, so the 409 refusal is passed on to them rather than
     * being bypassed here.
     */
    private function backupNow(): void
    {
        $confirm = $this->postBool('confirm');

        try {
            $result = $this->api->post('/appliance/backup', [
                'confirm' => $confirm,
                'actor' => $this->auth->username(),
            ]);
        } catch (ApiException $apiError) {
            $message = $this->apiMessage($apiError);
            $this->audit->record(
                $this->auth->user(),
                AuditLog::ACTION_APPLIANCE_BACKUP,
                null,
                'refused: ' . $message,
                'failure'
            );
            // The refusal is shown by the card itself, where the operator is
            // looking, and it carries a message about the destination.
            Session::set(self::SESSION_BACKUP_OUTCOME, [
                'status' => 'refused',
                'message' => $message,
            ]);
            $this->redirect(url('settings'));

            return;
        }

        $path = Format::str($result, 'path', '');
        $files = Format::toInt($result, 'files', null);
        $bytes = $result['bytes'] ?? null;
        $pruned = Format::strings($result, 'pruned');
        $warnings = Format::strings($result, 'warnings');

        $detail = ($files === null ? 'bundle' : $files . ' file(s)')
            . ', ' . Format::bytes($bytes, '0 B');
        if ($pruned !== []) {
            $detail .= ', pruned ' . count($pruned);
        }
        if ($warnings !== []) {
            $detail .= ', ' . count($warnings) . ' warning(s)';
        }

        $this->audit->record(
            $this->auth->user(),
            AuditLog::ACTION_APPLIANCE_BACKUP,
            $path === '' ? null : $path,
            $detail
        );

        Session::set(self::SESSION_BACKUP_OUTCOME, [
            'status' => 'success',
            'result' => $result,
        ]);
        $this->redirect(url('settings'));
    }

    private static function retentionText(mixed $value): string
    {
        $number = Format::toInt(['value' => $value], 'value', null);
        if ($number === null) {
            return Format::DASH;
        }
        if ($number === 0) {
            return '0 (keep every backup)';
        }
        return $number . ' per VM';
    }

    /**
     * Say plainly whether the repository is being verified on a schedule.
     *
     * "off" is stated rather than shown as a dash, because a blank cell reads as
     * "not configured" for something that is a deliberate choice with a
     * consequence: without it, nothing checks that the backups are readable.
     */
    private static function scrubText(array $payload): string
    {
        if (!($payload['scrub_enabled'] ?? false)) {
            return 'off (nothing checks stored images)';
        }

        return Format::str($payload, 'scrub_schedule');
    }

    /**
     * Say plainly whether anybody would be told if a backup failed.
     *
     * Only the transport *names* cross the API, never the webhook URL or the
     * recipient list: a hook URL is as sensitive as the API token, and this page
     * has no need for either.
     */
    private static function notifyText(array $payload): string
    {
        if (!($payload['notify_enabled'] ?? false)) {
            return 'off (a failure is not reported to anybody)';
        }

        $names = Format::strings($payload, 'notify_transports');
        $detail = $names === [] ? 'enabled' : 'via ' . implode(', ', $names);
        if (($payload['notify_digest'] ?? false)) {
            $detail .= ', plus a daily digest';
        }

        return $detail;
    }
}
