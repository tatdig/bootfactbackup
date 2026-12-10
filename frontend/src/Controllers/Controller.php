<?php

declare(strict_types=1);

namespace Vmbackup\Controllers;

use Vmbackup\ApiClient;
use Vmbackup\ApiException;
use Vmbackup\AuditLog;
use Vmbackup\Auth;
use Vmbackup\Config;
use Vmbackup\Csrf;
use Vmbackup\Session;
use Vmbackup\UserStore;

/**
 * Base class for every controller.
 *
 * Provides request accessors, the authentication/CSRF gates and the view
 * renderer. No controller talks to the backend except through ApiClient, and
 * none of them opens its own database connection: accounts and the audit log
 * arrive as the already-constructed services below.
 */
abstract class Controller
{
    public function __construct(
        protected Config $config,
        protected ApiClient $api,
        protected Auth $auth,
        protected UserStore $users,
        protected AuditLog $audit
    ) {
    }

    // ------------------------------------------------------------- gates

    /** HTML routes: redirect to the sign-in page when there is no session. */
    protected function requireAuth(): void
    {
        if ($this->auth->check()) {
            return;
        }
        $params = $this->auth->wasExpired() ? ['expired' => '1'] : [];
        $this->redirect(url('login', $params));
    }

    /**
     * Require a capability, on top of being signed in.
     *
     * Renders a 403 rather than redirecting: the operator is authenticated, they
     * simply are not allowed, and silently bouncing them to the dashboard would
     * be confusing.
     */
    protected function requireCapability(string $capability): void
    {
        $this->requireAuth();
        $this->auth->requireCapability($capability);
    }

    /** JSON routes: answer 401 instead of redirecting. */
    protected function requireAuthJson(): void
    {
        if ($this->auth->check()) {
            return;
        }
        $this->json([
            'error' => [
                'code' => 'unauthorized',
                'message' => 'Your session has expired. Reload the page and sign in again.',
            ],
        ], 401);
    }

    /** Reject anything that is not a POST carrying a valid CSRF token. */
    protected function requirePost(): void
    {
        if (!$this->isPost()) {
            $this->fail(405, 'Method not allowed', 'This action must be submitted from a form in the web interface.');
            return;
        }
        if (!Csrf::verify(Csrf::fromRequest())) {
            $this->fail(
                403,
                'Form expired',
                'Your form token is missing or no longer valid. Go back, reload the page and submit the form again.'
            );
        }
    }

    protected function isPost(): bool
    {
        return strtoupper((string) ($_SERVER['REQUEST_METHOD'] ?? 'GET')) === 'POST';
    }

    // --------------------------------------------------------- request data

    protected function queryString(string $key, string $default = ''): string
    {
        return $this->scalarToString($_GET[$key] ?? null, $default, true);
    }

    /** Trimmed POST value. */
    protected function postString(string $key, string $default = ''): string
    {
        return $this->scalarToString($_POST[$key] ?? null, $default, true);
    }

    /** Untrimmed POST value (passwords must not be trimmed). */
    protected function postRaw(string $key, string $default = ''): string
    {
        return $this->scalarToString($_POST[$key] ?? null, $default, false);
    }

    protected function postInt(string $key, int $default = 0): int
    {
        $value = $_POST[$key] ?? null;
        if (is_int($value)) {
            return $value;
        }
        if (is_string($value) && preg_match('/^-?\d+$/', trim($value)) === 1) {
            return (int) trim($value);
        }
        return $default;
    }

    protected function queryInt(string $key, int $default = 0): int
    {
        $value = $_GET[$key] ?? null;
        if (is_int($value)) {
            return $value;
        }
        if (is_string($value) && preg_match('/^-?\d+$/', trim($value)) === 1) {
            return (int) trim($value);
        }
        return $default;
    }

    protected function postBool(string $key): bool
    {
        $value = $_POST[$key] ?? null;
        if (is_bool($value)) {
            return $value;
        }
        if (is_string($value)) {
            $normalised = strtolower(trim($value));
            return $normalised === '1' || $normalised === 'on' || $normalised === 'true' || $normalised === 'yes';
        }
        if (is_int($value)) {
            return $value !== 0;
        }
        return false;
    }

    /**
     * A list of non-empty strings from a checkbox group (name="disks[]").
     *
     * @return array<int, string>
     */
    protected function postList(string $key): array
    {
        $value = $_POST[$key] ?? null;
        if (!is_array($value)) {
            return [];
        }
        $out = [];
        foreach ($value as $item) {
            if (is_string($item)) {
                $item = trim($item);
                if ($item !== '') {
                    $out[] = $item;
                }
            } elseif (is_int($item)) {
                $out[] = (string) $item;
            }
        }
        return array_values(array_unique($out));
    }

    /**
     * A repeated query parameter as a list of non-empty strings.
     *
     * Mirrors postList(), for the GET side of a form that can select several
     * disks.
     *
     * @return array<int, string>
     */
    protected function queryList(string $key): array
    {
        $value = $_GET[$key] ?? null;
        if (!is_array($value)) {
            return [];
        }
        $out = [];
        foreach ($value as $item) {
            if (is_string($item)) {
                $item = trim($item);
                if ($item !== '') {
                    $out[] = $item;
                }
            } elseif (is_int($item)) {
                $out[] = (string) $item;
            }
        }

        return array_values(array_unique($out));
    }

    private function scalarToString(mixed $value, string $default, bool $trim): string
    {
        if (is_string($value)) {
            return $trim ? trim($value) : $value;
        }
        if (is_int($value) || is_float($value)) {
            return (string) $value;
        }
        return $default;
    }

    // ------------------------------------------------------------ responses

    /**
     * Render a page inside the shared layout.
     *
     * @param array<string, mixed> $data
     */
    protected function render(string $view, array $data = []): void
    {
        $data['appName'] = $data['appName'] ?? $this->config->appName;
        $data['user'] = $data['user'] ?? $this->auth->username();
        $data['userRole'] = $data['userRole'] ?? $this->auth->role();
        $data['canManageUsers'] = $data['canManageUsers'] ?? $this->auth->can('users.manage');
        $data['canSupport'] = $data['canSupport'] ?? $this->auth->can('support.bundle');
        $data['canManageStorage'] = $data['canManageStorage'] ?? $this->auth->can('storage.manage');
        $data['canRestore'] = $data['canRestore'] ?? $this->auth->can('restore.start');
        $data['csrf'] = $data['csrf'] ?? Csrf::token();
        $data['flashes'] = $data['flashes'] ?? Session::takeFlashes();
        $data['activeRoute'] = $data['activeRoute'] ?? '';
        $data['title'] = $data['title'] ?? '';

        // Every time on the page is shown in the signed-in person's zone (UTC
        // until they have one). Set before the view runs, which formats them.
        $account = $this->auth->user();
        $zone = isset($account['id']) ? $this->users->timezoneFor((int) $account['id']) : null;
        \Vmbackup\Format::setDisplayZone($zone);
        $data['displayZone'] = \Vmbackup\Format::displayZone();

        $data['content'] = $this->capture($view, $data);
        echo $this->capture('layout', $data);
    }

    /**
     * Render a standalone page (sign-in) that does not use the main layout.
     *
     * @param array<string, mixed> $data
     */
    protected function renderBare(string $view, array $data = []): void
    {
        $data['appName'] = $data['appName'] ?? $this->config->appName;
        $data['csrf'] = $data['csrf'] ?? Csrf::token();
        $data['title'] = $data['title'] ?? '';
        echo $this->capture($view, $data);
    }

    /**
     * Evaluate a template with $data extracted into the local scope.
     *
     * @param array<string, mixed> $data
     */
    private function capture(string $view, array $data): string
    {
        $file = dirname(__DIR__) . '/Views/' . $view . '.php';
        if (!is_file($file)) {
            throw new \RuntimeException('View is unavailable: ' . $view);
        }

        extract($data, EXTR_SKIP);

        ob_start();
        try {
            include $file;
        } catch (\Throwable $error) {
            if (ob_get_level() > 0) {
                ob_end_clean();
            }
            throw $error;
        }
        $rendered = ob_get_clean();
        return is_string($rendered) ? $rendered : '';
    }

    /** 303 See Other so a refreshed page does not repost. */
    protected function redirect(string $to): void
    {
        if (!headers_sent()) {
            header('Location: ' . $to, true, 303);
        }
        exit;
    }

    protected function flash(string $type, string $message): void
    {
        Session::flash($type, $message);
    }

    /** Render the generic error page and stop. */
    protected function fail(int $status, string $heading, string $message): void
    {
        error_page($status, $heading, $message, url('dashboard'), 'Back to dashboard');
    }

    /** @param array<string, mixed> $payload */
    protected function json(array $payload, int $status = 200): void
    {
        json_response($status, $payload);
    }

    /**
     * Operator-facing text for an API failure. Technical detail was already
     * written to the error log by ApiClient; nothing here reveals the token.
     */
    protected function apiMessage(ApiException $error): string
    {
        if ($error->connectionFailed()) {
            return 'The backup backend service is not reachable. Check that vmbackup-api is running, then try again.';
        }

        switch ($error->apiCode()) {
            case ApiException::CODE_TOKEN_MISSING:
                return 'The web frontend cannot read the API token file on the server. '
                    . 'An administrator must fix its ownership and permissions.';
            case ApiException::CODE_BAD_RESPONSE:
                return 'The backup backend returned a response the web interface could not read. '
                    . 'Details were written to the server log.';
            case 'unauthorized':
                return 'The backend rejected the web frontend\'s API token. '
                    . 'An administrator must check that the token file matches the one the backend uses.';
            case 'esxi_error':
                return 'The backend cannot reach vSphere/ESXi right now. '
                    . 'Check the ESXi host address and that the host is reachable.';
            case 'unavailable':
                return 'The backup service is starting up or its configuration is invalid. Try again shortly.';
            case 'internal_error':
                return 'The backend reported an internal error. Details were written to the server log.';
            default:
                $message = trim($error->getMessage());
                return $message === '' ? 'The request failed.' : $message;
        }
    }
}
