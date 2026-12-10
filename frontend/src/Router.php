<?php

declare(strict_types=1);

namespace Vmbackup;

/**
 * Tiny route table.
 *
 * Routing uses a clean query string (?r=name) so it works on a plain Apache +
 * PHP-FPM host with no mod_rewrite. Every URL in the application is produced by
 * the url() helper in the front controller, so switching to pretty URLs later
 * is a change in exactly one place.
 */
final class Router
{
    public const DEFAULT_ROUTE = 'dashboard';

    /** @var array<string, array{class: string, action: string, methods: array<int, string>, json: bool}> */
    private array $routes = [];

    private \Closure $factory;

    /**
     * @param \Closure(string): object $factory builds a controller for a class name
     */
    public function __construct(\Closure $factory)
    {
        $this->factory = $factory;
    }

    /**
     * @param array<int, string> $methods allowed HTTP methods
     */
    public function add(string $name, string $controllerClass, string $action, array $methods, bool $json = false): void
    {
        $normalised = [];
        foreach ($methods as $method) {
            if (!is_string($method)) {
                continue;
            }
            $upper = strtoupper($method);
            if ($upper === 'HEAD') {
                $upper = 'GET';
            }
            $normalised[$upper] = true;
        }
        if ($normalised === []) {
            $normalised['GET'] = true;
        }

        $this->routes[$name] = [
            'class' => $controllerClass,
            'action' => $action,
            'methods' => array_keys($normalised),
            'json' => $json,
        ];
    }

    public function has(string $name): bool
    {
        return isset($this->routes[$name]);
    }

    public function allows(string $name, string $method): bool
    {
        if (!isset($this->routes[$name])) {
            return false;
        }
        $upper = strtoupper($method);
        if ($upper === 'HEAD') {
            $upper = 'GET';
        }
        return in_array($upper, $this->routes[$name]['methods'], true);
    }

    /** True when the route answers with JSON instead of an HTML page. */
    public function isJson(string $name): bool
    {
        return isset($this->routes[$name]) && $this->routes[$name]['json'] === true;
    }

    public function dispatch(string $name): void
    {
        if (!isset($this->routes[$name])) {
            throw new \RuntimeException('Unknown route.');
        }

        $route = $this->routes[$name];
        $factory = $this->factory;
        $controller = $factory($route['class']);

        if (!is_object($controller) || !method_exists($controller, $route['action'])) {
            throw new \RuntimeException('Route handler is unavailable.');
        }

        $action = $route['action'];
        $controller->{$action}();
    }
}
