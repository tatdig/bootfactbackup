<?php

declare(strict_types=1);

namespace Vmbackup;

/**
 * Server-side client for the vmbackup REST API (docs/API.md).
 *
 * The token is read from the token file at most once per request and is only
 * ever sent in the X-API-Token request header, never to the browser.
 */
final class ApiClient
{
    private const USER_AGENT = 'vmbackup-web/1.0';
    private const DEFAULT_LOG_LIMIT = 262144;

    private ?string $token = null;

    public function __construct(private Config $config)
    {
    }

    /**
     * @param array<string, scalar> $query
     * @return array<mixed>
     */
    public function get(string $path, array $query = [], bool $authenticated = true): array
    {
        return $this->request('GET', $path, $query, null, $authenticated);
    }

    /**
     * @param array<mixed>|null $body null sends no request body at all.
     * @return array<mixed>
     */
    public function post(string $path, ?array $body = null, bool $authenticated = true, ?int $timeout = null): array
    {
        return $this->request('POST', $path, [], $body, $authenticated, $timeout);
    }

    /**
     * @param array<string, scalar> $query
     * @param array<mixed>|null $body
     * @return array<mixed>
     */
    private function request(
        string $method,
        string $path,
        array $query,
        ?array $body,
        bool $authenticated,
        ?int $timeout = null
    ): array {
        // A longer wait for the few calls that do real work while the page waits
        // (a support bundle's Prepare reads days of logs); everything else keeps
        // the configured one.
        $timeout = $timeout !== null && $timeout > $this->config->apiTimeout ? $timeout : $this->config->apiTimeout;
        if (!function_exists('curl_init')) {
            error_log('vmbackup-web: the PHP curl extension is not available');
            throw new ApiException(
                'The web server cannot make outbound HTTP requests (PHP curl is missing). '
                . 'An administrator must enable the curl extension.',
                'internal_error',
                0,
                false
            );
        }

        $url = rtrim($this->config->apiBase, '/') . '/' . ltrim($path, '/');
        if ($query !== []) {
            $url .= '?' . http_build_query($query, '', '&');
        }

        $headers = ['Accept: application/json'];
        if ($authenticated) {
            $headers[] = 'X-API-Token: ' . $this->readToken();
        }

        $handle = curl_init();
        if ($handle === false) {
            throw ApiException::badResponse('The web server could not initialise the HTTP client.');
        }

        $options = [
            CURLOPT_URL => $url,
            CURLOPT_RETURNTRANSFER => true,
            CURLOPT_TIMEOUT => $timeout,
            CURLOPT_CONNECTTIMEOUT => $this->config->apiTimeout < 10 ? $this->config->apiTimeout : 10,
            CURLOPT_FOLLOWLOCATION => false,
            CURLOPT_CUSTOMREQUEST => $method,
            CURLOPT_HTTPHEADER => $headers,
            CURLOPT_USERAGENT => self::USER_AGENT,
        ];

        if ($body !== null) {
            // An empty array must serialise as {} rather than [], because the
            // API expects a JSON object body.
            $payload = $body === [] ? new \stdClass() : $body;
            $encoded = json_encode($payload, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE);
            if (!is_string($encoded)) {
                throw ApiException::badResponse('The request could not be encoded.');
            }
            $headers[] = 'Content-Type: application/json; charset=utf-8';
            $options[CURLOPT_POSTFIELDS] = $encoded;
            $options[CURLOPT_HTTPHEADER] = $headers;
        }

        curl_setopt_array($handle, $options);

        $raw = curl_exec($handle);
        $errno = curl_errno($handle);
        $error = curl_error($handle);
        $status = (int) curl_getinfo($handle, CURLINFO_RESPONSE_CODE);
        curl_close($handle);

        if (!is_string($raw) || $errno !== 0) {
            // Detail goes to the log only; the operator sees the friendly text.
            error_log(sprintf(
                'vmbackup-web: %s %s failed: curl errno=%d error=%s',
                $method,
                $url,
                $errno,
                $error
            ));
            throw ApiException::backendUnavailable();
        }

        $decoded = json_decode($raw, true);

        if ($status >= 200 && $status < 300) {
            if (!is_array($decoded)) {
                error_log(sprintf(
                    'vmbackup-web: %s %s returned non-JSON body (HTTP %d, %d bytes)',
                    $method,
                    $url,
                    $status,
                    strlen($raw)
                ));
                throw ApiException::badResponse();
            }
            return $decoded;
        }

        throw $this->errorFromResponse($method, $url, $status, $decoded);
    }

    /** @param mixed $decoded */
    private function errorFromResponse(string $method, string $url, int $status, mixed $decoded): ApiException
    {
        $code = 'internal_error';
        $message = '';
        if (is_array($decoded) && isset($decoded['error']) && is_array($decoded['error'])) {
            $envelope = $decoded['error'];
            if (isset($envelope['code']) && is_string($envelope['code']) && trim($envelope['code']) !== '') {
                $code = trim($envelope['code']);
            }
            if (isset($envelope['message']) && is_string($envelope['message']) && trim($envelope['message']) !== '') {
                $message = trim($envelope['message']);
            }
        }

        error_log(sprintf(
            'vmbackup-web: %s %s -> HTTP %d code=%s message=%s',
            $method,
            $url,
            $status,
            $code,
            $message === '' ? '(none)' : $message
        ));

        if ($message === '') {
            $message = 'The backup backend reported an error (HTTP ' . $status . ').';
        }

        return new ApiException($message, $code, $status, false);
    }

    /**
     * Read the shared token once per request. Never logs or returns the value.
     */
    private function readToken(): string
    {
        if ($this->token !== null) {
            return $this->token;
        }

        $file = $this->config->apiTokenFile;
        if (!@is_file($file)) {
            error_log('vmbackup-web: API token file is missing');
            throw ApiException::tokenMissing();
        }
        if (!@is_readable($file)) {
            error_log('vmbackup-web: API token file is not readable by the web server user');
            throw ApiException::tokenMissing();
        }

        $contents = @file_get_contents($file);
        if (!is_string($contents)) {
            error_log('vmbackup-web: API token file could not be read');
            throw ApiException::tokenMissing();
        }

        $token = trim($contents);
        if ($token === '') {
            error_log('vmbackup-web: API token file is empty');
            throw ApiException::tokenMissing();
        }

        $this->token = $token;
        return $this->token;
    }

    public static function defaultLogLimit(): int
    {
        return self::DEFAULT_LOG_LIMIT;
    }
}
