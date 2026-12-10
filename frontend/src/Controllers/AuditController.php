<?php

declare(strict_types=1);

namespace Vmbackup\Controllers;

/**
 * Audit log viewer, read-only.
 *
 *   GET index.php?r=audit[&action=...][&username=...][&outcome=...][&limit=N]
 *
 * The log is append-only by contract: this page offers no edit or delete
 * affordance and never writes to audit_log. The capability gate is audit.view,
 * which every signed-in role holds, so an operator can see what happened to
 * their own jobs.
 */
final class AuditController extends Controller
{
    private const DEFAULT_LIMIT = 100;

    /** Hard cap on rows per page, whatever the query string asks for. */
    private const MAX_LIMIT = 500;

    /** @var array<int, int> limit values offered in the UI */
    private const ALLOWED_LIMITS = [50, 100, 250, 500];

    /**
     * The exact action strings from docs/WEB-AUTH.md. They feed the quick links
     * and the filter datalist; keep them in step with the pages that emit them.
     *
     * @var array<int, string>
     */
    private const KNOWN_ACTIONS = [
        'auth.login',
        'auth.logout',
        'auth.locked',
        'backup.start',
        'backup.cancel',
        'user.create',
        'user.role',
        'user.password',
        'user.active',
        'user.sessions_revoked',
        'user.timezone',
        'settings.view',
        'site.storage.set',
    ];

    /** @var array<int, string> */
    private const OUTCOMES = ['success', 'failure'];

    public function index(): void
    {
        $this->requireAuth();
        $this->auth->requireCapability('audit.view');

        $action = $this->bounded($this->queryString('action'), 64);
        $username = $this->bounded($this->queryString('username'), 190);

        $outcome = $this->queryString('outcome');
        if (!in_array($outcome, self::OUTCOMES, true)) {
            $outcome = '';
        }

        $limit = $this->queryInt('limit', self::DEFAULT_LIMIT);
        if ($limit < 1) {
            $limit = self::DEFAULT_LIMIT;
        }
        if ($limit > self::MAX_LIMIT) {
            $limit = self::MAX_LIMIT;
        }

        $entries = $this->audit->recent(
            $limit,
            $action === '' ? null : $action,
            $username === '' ? null : $username,
            $outcome === '' ? null : $outcome
        );

        $this->render('audit', [
            'title' => 'Audit log',
            'activeRoute' => 'audit',
            'entries' => $this->newestFirst($entries),
            'action' => $action,
            'username' => $username,
            'outcome' => $outcome,
            'limit' => $limit,
            'limits' => self::ALLOWED_LIMITS,
            'actions' => self::KNOWN_ACTIONS,
            'total' => $this->audit->count(),
            'filtered' => $action !== '' || $username !== '' || $outcome !== '',
        ]);
    }

    /** Trim a filter value to the width of the column it is matched against. */
    private function bounded(string $value, int $max): string
    {
        if (strlen($value) <= $max) {
            return $value;
        }
        return substr($value, 0, $max);
    }

    /**
     * The store returns the newest rows first; the explicit sort keeps the
     * page's "newest first" promise independent of the query's ORDER BY.
     * PHP 8.0's sort is stable, so equal timestamps keep their relative order.
     *
     * @param array<int, array<string, mixed>> $entries
     * @return array<int, array<string, mixed>>
     */
    private function newestFirst(array $entries): array
    {
        usort($entries, static function (array $a, array $b): int {
            $left = $a['ts_utc'] ?? null;
            $right = $b['ts_utc'] ?? null;
            $left = is_string($left) ? $left : '';
            $right = is_string($right) ? $right : '';
            return strcmp($right, $left);
        });
        return $entries;
    }
}
