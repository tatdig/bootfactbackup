<?php

declare(strict_types=1);

namespace Vmbackup\Controllers;

use Vmbackup\ApiException;
use Vmbackup\Format;

/**
 * GET index.php?r=repository
 *
 * Each site's report of the backups it holds, and the record of backups removed
 * on purpose. The manager holds no VM backups of its own any more (TODO P27), so
 * the per-VM view of its repository, its filter and its delete form are gone.
 */
final class RepositoryController extends Controller
{
    public function index(): void
    {
        $this->requireAuth();

        $sites = [];
        $error = null;
        try {
            $sites = Format::rows($this->api->get('/sites'), 'sites');
        } catch (ApiException $apiError) {
            $error = $this->apiMessage($apiError);
        }

        // Best effort: the page is still useful if the removal log cannot be read.
        $removals = [];
        try {
            $removals = Format::rows($this->api->get('/removals', ['limit' => 25]), 'removals');
        } catch (ApiException $apiError) {
            $removals = [];
        }

        $this->render('repository', [
            'title' => 'Repository',
            'activeRoute' => 'repository',
            'sites' => $sites,
            'error' => $error,
            'removals' => $removals,
        ]);
    }
}
