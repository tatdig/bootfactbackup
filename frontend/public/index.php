<?php

/**
 * vmbackup web frontend - single front controller.
 *
 * Only this directory (public/) is exposed by Apache. Everything the browser
 * asks for is routed through here with a query string:
 *
 *     index.php?r=dashboard
 *     index.php?r=vm&name=example-vm
 *     index.php?r=job&id=<job id>
 *
 * No mod_rewrite and no PATH_INFO are required. All backend calls happen in
 * PHP with curl; the API token never reaches the browser.
 */

declare(strict_types=1);

use Vmbackup\ApiClient;
use Vmbackup\ApiException;
use Vmbackup\AuditLog;
use Vmbackup\Auth;
use Vmbackup\Config;
use Vmbackup\ConfigException;
use Vmbackup\Database;
use Vmbackup\DbSessionHandler;
use Vmbackup\LdapAuthenticator;
use Vmbackup\LocalAuthenticator;
use Vmbackup\Router;
use Vmbackup\Session;
use Vmbackup\UserStore;
use Vmbackup\Controllers\AuditController;
use Vmbackup\Controllers\ProfileController;
use Vmbackup\Controllers\AuthController;
use Vmbackup\Controllers\DashboardController;
use Vmbackup\Controllers\DispatchController;
use Vmbackup\Controllers\SitesController;
use Vmbackup\Controllers\DeskAccessController;
use Vmbackup\Controllers\BootcheckController;
use Vmbackup\Controllers\RepositoryController;
use Vmbackup\Controllers\AgentRestoreController;
use Vmbackup\Controllers\RetentionController;
use Vmbackup\Controllers\ErasuresController;
use Vmbackup\Controllers\SupportController;
use Vmbackup\Controllers\HelpController;
use Vmbackup\Controllers\SchedulesController;
use Vmbackup\Controllers\SettingsController;
use Vmbackup\Controllers\StorageController;
use Vmbackup\Controllers\UsersController;

// Never show a PHP error, warning, stack trace or file path to the browser.
ini_set('display_errors', '0');
ini_set('log_errors', '1');
error_reporting(E_ALL);

// Buffer everything so an error page can replace a half-written response.
ob_start();

// --------------------------------------------------------------------- helpers

/**
 * The sub-path the application is served under ('' at the document root).
 * Passing a value sets it; calling with no argument reads it.
 */
function app_base_path(?string $set = null): string
{
    static $base = '';
    if ($set !== null) {
        $trimmed = trim($set);
        $base = $trimmed === '' ? '' : '/' . trim($trimmed, '/');
    }
    return $base;
}

/** Escape any value for HTML text or an HTML attribute. */
function e(mixed $value): string
{
    if ($value === null) {
        return '';
    }
    if (is_string($value)) {
        return htmlspecialchars($value, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8');
    }
    if (is_int($value) || is_float($value)) {
        return htmlspecialchars((string) $value, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8');
    }
    if (is_bool($value)) {
        return $value ? 'true' : 'false';
    }
    return '';
}

/**
 * Build an application URL. This is the only place that knows how routing is
 * encoded, so switching to pretty URLs later is a one-function change.
 *
 * The result is a raw URL: escape it with e() when it goes into HTML.
 *
 * @param array<string, scalar> $params
 */
function url(string $route, array $params = []): string
{
    $query = array_merge(['r' => $route], $params);
    return app_base_path() . '/index.php?' . http_build_query($query, '', '&');
}

/** URL for a file inside public/, e.g. asset('assets/app.css'). */
function asset(string $path): string
{
    $clean = ltrim($path, '/');
    $url = app_base_path() . '/' . $clean;

    // Cache-bust on the file's modification time. The URL used to be fixed, so
    // after a deploy the browser kept serving the stylesheet it already had and
    // the page rendered with the previous CSS — which looks like a bug in the
    // page rather than in the cache. A changed file now gets a new URL and is
    // fetched fresh, while an unchanged one still caches normally.
    $file = __DIR__ . '/' . $clean;
    $mtime = @filemtime($file);
    if ($mtime !== false) {
        $url .= '?v=' . $mtime;
    }

    return $url;
}

/** @param array<string, mixed> $payload */
function json_response(int $status, array $payload): void
{
    while (ob_get_level() > 0) {
        ob_end_clean();
    }
    if (!headers_sent()) {
        http_response_code($status);
        header('Content-Type: application/json; charset=utf-8');
        header('Cache-Control: no-store');
    }
    $encoded = json_encode($payload, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE);
    if (is_string($encoded)) {
        echo $encoded;
    } else {
        echo '{"error":{"code":"internal_error","message":"The response could not be encoded."}}';
    }
    exit;
}

/**
 * Render the standalone error page and stop. $message must be operator-facing
 * text: never a stack trace, a filesystem path or a secret.
 */
function error_page(
    int $status,
    string $heading,
    string $message,
    ?string $backUrl = null,
    string $backLabel = 'Back'
): void {
    while (ob_get_level() > 0) {
        ob_end_clean();
    }
    if (!headers_sent()) {
        http_response_code($status);
        header('Content-Type: text/html; charset=utf-8');
        header('Cache-Control: no-store');
    }
    $pageStatus = $status;
    $pageHeading = $heading;
    $pageMessage = $message;
    $pageBackUrl = $backUrl;
    $pageBackLabel = $backLabel;
    include __DIR__ . '/../src/Views/error.php';
    exit;
}

// ------------------------------------------------------------------- autoloader

spl_autoload_register(static function (string $class): void {
    $prefix = 'Vmbackup\\';
    $length = strlen($prefix);
    if (strncmp($class, $prefix, $length) !== 0) {
        return;
    }
    $relative = substr($class, $length);
    if (!is_string($relative) || $relative === '') {
        return;
    }
    // ConfigException is declared in Config.php.
    if ($relative === 'ConfigException') {
        $relative = 'Config';
    }
    // DatabaseException is declared in Database.php.
    if ($relative === 'DatabaseException') {
        $relative = 'Database';
    }
    $file = dirname(__DIR__) . '/src/' . str_replace('\\', '/', $relative) . '.php';
    if (is_file($file)) {
        require $file;
    }
});

if (!headers_sent()) {
    header('Content-Type: text/html; charset=utf-8');
    header('X-Content-Type-Options: nosniff');
    header('X-Frame-Options: DENY');
    header('Referrer-Policy: same-origin');
    header('Cache-Control: no-store');
}

// ------------------------------------------------------------------ configuration

$configPath = getenv('VMBACKUP_WEB_CONFIG');
if (!is_string($configPath) || trim($configPath) === '') {
    $configPath = Config::DEFAULT_PATH;
}

try {
    $config = Config::load($configPath);
} catch (ConfigException $configError) {
    error_log('vmbackup-web: configuration error: ' . $configError->getMessage() . ' [file: ' . $configPath . ']');
    error_page(
        500,
        'Configuration problem',
        $configError->getMessage() . ' The web interface will not start until an administrator fixes this.'
    );
} catch (\Throwable $configError) {
    error_log('vmbackup-web: configuration file could not be loaded: ' . $configError->getMessage() . ' [file: ' . $configPath . ']');
    error_page(
        500,
        'Configuration problem',
        'The web configuration file could not be loaded. An administrator must check it; details were written to the server log.'
    );
}

app_base_path($config->appBasePath);

// -------------------------------------------------------------------- services

$database = new Database($config);
$userStore = new UserStore($database);
$auditLog = new AuditLog($database);
$sessionHandler = new DbSessionHandler($database);

// ----------------------------------------------------------------------- session

try {
    Session::start($config, $sessionHandler);
} catch (\Throwable $sessionError) {
    error_log('vmbackup-web: session could not be started: ' . $sessionError->getMessage());
    error_page(
        500,
        'Session unavailable',
        'The web server could not start a session. Sessions are stored in the database, so '
        . 'this usually means the database is unreachable or its credentials are wrong. '
        . 'An administrator should check MariaDB and the web configuration.'
    );
}

// -------------------------------------------------------------------------- auth

$providers = [];
foreach ($config->authProviders as $providerName) {
    if ($providerName === 'local') {
        $providers[] = new LocalAuthenticator($userStore);
    } elseif ($providerName === 'ldap') {
        $providers[] = new LdapAuthenticator($config->ldap);
    }
}

$auth = new Auth($config, $database, $userStore, $auditLog, $sessionHandler, $providers);
$api = new ApiClient($config);

// ------------------------------------------------------------------------ routes

$router = new Router(static function (string $class) use ($config, $api, $auth, $userStore, $auditLog): object {
    return new $class($config, $api, $auth, $userStore, $auditLog);
});

$router->add('dashboard', DashboardController::class, 'index', ['GET']);
$router->add('repository', RepositoryController::class, 'index', ['GET']);
$router->add('bootcheck', BootcheckController::class, 'index', ['GET', 'POST']);
$router->add('restore.agent', AgentRestoreController::class, 'index', ['GET', 'POST']);
$router->add('settings', SettingsController::class, 'index', ['GET', 'POST']);
$router->add('users', UsersController::class, 'index', ['GET', 'POST']);
$router->add('storage', StorageController::class, 'index', ['GET', 'POST']);
$router->add('schedules', SchedulesController::class, 'index', ['GET', 'POST']);
$router->add('retention', RetentionController::class, 'index', ['GET', 'POST']);
$router->add('erasures', ErasuresController::class, 'index', ['GET', 'POST']);
$router->add('support', SupportController::class, 'index', ['GET', 'POST']);
$router->add('help', HelpController::class, 'index', ['GET', 'POST']);
$router->add('audit', AuditController::class, 'index', ['GET']);
$router->add('profile', ProfileController::class, 'index', ['GET', 'POST']);
// The remote half of the estate: the sites and their agents, and the work
// handed to them.
$router->add('sites', SitesController::class, 'index', ['GET']);
$router->add('sites.allow', SitesController::class, 'allow', ['POST']);
$router->add('sites.unallow', SitesController::class, 'unallow', ['POST']);
$router->add('sites.window', SitesController::class, 'window', ['POST']);
$router->add('sites.freeze', SitesController::class, 'freeze', ['POST']);
$router->add('sites.unfreeze', SitesController::class, 'unfreeze', ['POST']);
$router->add('sites.delete', SitesController::class, 'delete', ['POST']);
$router->add('sites.rename', SitesController::class, 'rename', ['POST']);
$router->add('desks.key.create', DeskAccessController::class, 'create', ['POST']);
$router->add('desks.key.rotate', DeskAccessController::class, 'rotate', ['POST']);
$router->add('desks.key.revoke', DeskAccessController::class, 'revoke', ['POST']);
$router->add('dispatches', DispatchController::class, 'index', ['GET', 'POST']);
$router->add('login', AuthController::class, 'login', ['GET', 'POST']);
$router->add('logout', AuthController::class, 'logout', ['POST']);

$requestMethod = strtoupper((string) ($_SERVER['REQUEST_METHOD'] ?? 'GET'));

$route = $_GET['r'] ?? Router::DEFAULT_ROUTE;
if (!is_string($route)) {
    $route = Router::DEFAULT_ROUTE;
}
$route = trim($route);
if (preg_match('/^[a-z][a-z0-9_.]{0,63}$/', $route) !== 1) {
    $route = '';
}

// ---------------------------------------------------------------------- dispatch

try {
    if ($route === '' || !$router->has($route)) {
        error_page(
            404,
            'Page not found',
            'That page does not exist in this application.',
            url('dashboard'),
            'Back to dashboard'
        );
    }

    if (!$router->allows($route, $requestMethod)) {
        error_page(
            405,
            'Method not allowed',
            'That action cannot be reached with this kind of request.',
            url('dashboard'),
            'Back to dashboard'
        );
    }

    // Every route except the sign-in page needs an authenticated session.
    if ($route !== 'login' && !$auth->check()) {
        if ($router->isJson($route)) {
            json_response(401, [
                'error' => [
                    'code' => 'unauthorized',
                    'message' => 'Your session has expired. Reload the page and sign in again.',
                ],
            ]);
        }
        $loginParams = $auth->wasExpired() ? ['expired' => '1'] : [];
        header('Location: ' . url('login', $loginParams), true, 303);
        exit;
    }

    $router->dispatch($route);
} catch (ApiException $apiError) {
    error_log('vmbackup-web: unhandled API failure: ' . $apiError->apiCode() . ' ' . $apiError->getMessage());
    if ($apiError->connectionFailed()) {
        error_page(
            503,
            'Backend unavailable',
            'The backup backend service is not reachable. Check that vmbackup-api is running, then try again.',
            url('dashboard'),
            'Back to dashboard'
        );
    }
    error_page(
        502,
        'Backend error',
        'The backup backend could not complete that request. Details were written to the server log.',
        url('dashboard'),
        'Back to dashboard'
    );
} catch (\Throwable $fatal) {
    error_log(sprintf(
        'vmbackup-web: unhandled error: %s in %s:%d',
        $fatal->getMessage(),
        $fatal->getFile(),
        $fatal->getLine()
    ));
    error_page(
        500,
        'Something went wrong',
        'The request could not be completed. Details were written to the server log.',
        url('dashboard'),
        'Back to dashboard'
    );
}

if (ob_get_level() > 0) {
    ob_end_flush();
}
