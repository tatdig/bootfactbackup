<?php

declare(strict_types=1);

namespace Vmbackup\Controllers;

use Vmbackup\ApiException;
use Vmbackup\Format;

/**
 * GET /  ->  index.php?r=dashboard
 *
 * Calls GET /health, GET /sites, GET /dispatches and GET /protection. Each
 * call fails independently. The VMs listed are the agents' only: the manager is
 * not an agent, so its own vSphere inventory (GET /vms) is not asked for here.
 */
final class DashboardController extends Controller
{
    private const RECENT_JOBS_LIMIT = 10;

    public function index(): void
    {
        $this->requireAuth();

        $health = null;
        $healthError = null;
        try {
            // /health is the one endpoint that does not need the API token.
            $health = $this->api->get('/health', [], false);
        } catch (ApiException $error) {
            $healthError = $this->apiMessage($error);
        }

        // Every agent's VMs are listed alike, from its own report. See
        // _vm_table.php.
        $sites = [];
        $sitesError = null;
        try {
            $sites = Format::rows($this->api->get('/sites'), 'sites');
        } catch (ApiException $error) {
            $sitesError = $this->apiMessage($error);
        }

        // Captures already in flight, so the row offers the job instead of a
        // second one. Best effort: without it the button is simply always shown.
        $activeCaptures = [];
        $recent = [];
        try {
            $dispatches = Format::rows($this->api->get('/dispatches'), 'dispatches');
            // The agents' recent work: the manager runs none of its own.
            $recent = array_slice($dispatches, 0, self::RECENT_JOBS_LIMIT);
            foreach ($dispatches as $row) {
                $state = Format::str($row, 'state', '');
                if (Format::str($row, 'kind', '') === 'capture'
                    && in_array($state, ['queued', 'offered', 'claimed', 'running'], true)) {
                    $activeCaptures[Format::str($row, 'agent', '') . "\0" . Format::str($row, 'vm', '')] = $state;
                }
            }
        } catch (ApiException $error) {
            $activeCaptures = [];
        }

        $configOk = is_array($health) ? Format::toBool($health, 'config_ok', false) : false;
        $healthStatus = is_array($health) ? Format::healthStatus($health['status'] ?? null) : 'unknown';

        // Whether each VM's newest backup restores from disk, and what is wrong at
        // each remote site. Best effort: a failure only hides that card.
        $protection = null;
        $protectionError = null;
        try {
            $protection = $this->api->get('/protection');
        } catch (ApiException $error) {
            $protectionError = $this->apiMessage($error);
        }

        $this->render('dashboard', [
            'title' => 'Dashboard',
            'activeRoute' => 'dashboard',
            'health' => $health,
            'healthError' => $healthError,
            'healthStatus' => $healthStatus,
            'configOk' => $configOk,
            'sites' => $sites,
            'sitesError' => $sitesError,
            'activeCaptures' => $activeCaptures,
            'recent' => $recent,
            'canDispatch' => $this->auth->can('backup.start'),
            'protection' => $protection,
            'protectionError' => $protectionError,
        ]);
    }
}
