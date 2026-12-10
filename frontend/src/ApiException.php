<?php

declare(strict_types=1);

namespace Vmbackup;

/**
 * Any failure while talking to the vmbackup REST API.
 *
 * The message is safe to show to an operator: it never contains the API token
 * or a raw curl error. Technical detail is written to the PHP error log by
 * ApiClient instead.
 */
final class ApiException extends \RuntimeException
{
    /** The backend could not be reached at all (connection refused, timeout, DNS). */
    public const CODE_BACKEND_UNAVAILABLE = 'backend_unavailable';
    /** The token file is missing, unreadable or empty. */
    public const CODE_TOKEN_MISSING = 'token_missing';
    /** The backend answered something we could not understand. */
    public const CODE_BAD_RESPONSE = 'bad_response';

    public function __construct(
        string $message,
        private string $apiCode = 'internal_error',
        private int $httpStatus = 0,
        private bool $connectionFailed = false,
        ?\Throwable $previous = null
    ) {
        parent::__construct($message, 0, $previous);
    }

    public static function backendUnavailable(string $friendly = ''): self
    {
        $message = $friendly !== ''
            ? $friendly
            : 'The backup backend service is not reachable.';
        return new self($message, self::CODE_BACKEND_UNAVAILABLE, 0, true);
    }

    public static function tokenMissing(string $friendly = ''): self
    {
        $message = $friendly !== ''
            ? $friendly
            : 'The web frontend could not read the API token file on the server.';
        return new self($message, self::CODE_TOKEN_MISSING, 0, false);
    }

    public static function badResponse(string $friendly = ''): self
    {
        $message = $friendly !== ''
            ? $friendly
            : 'The backup backend returned an unexpected response.';
        return new self($message, self::CODE_BAD_RESPONSE, 0, false);
    }

    /** API error code from the {"error": {...}} envelope, or a local code. */
    public function apiCode(): string
    {
        return $this->apiCode;
    }

    /** HTTP status returned by the backend, or 0 for local/transport failures. */
    public function httpStatus(): int
    {
        return $this->httpStatus;
    }

    /** True when the backend was never reached (e.g. connection refused). */
    public function connectionFailed(): bool
    {
        return $this->connectionFailed;
    }

    public function isEsxiError(): bool
    {
        return $this->apiCode === 'esxi_error';
    }

    public function isNotFound(): bool
    {
        return $this->apiCode === 'not_found' || $this->httpStatus === 404;
    }

    public function isConflict(): bool
    {
        return $this->apiCode === 'conflict' || $this->httpStatus === 409;
    }

    public function isUnauthorized(): bool
    {
        return $this->apiCode === 'unauthorized' || $this->httpStatus === 401;
    }

    public function isTokenMissing(): bool
    {
        return $this->apiCode === self::CODE_TOKEN_MISSING;
    }
}
