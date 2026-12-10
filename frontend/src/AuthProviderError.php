<?php

declare(strict_types=1);

namespace Vmbackup;

/**
 * Raised when an authentication provider cannot reach a decision — the
 * directory is down, TLS failed, the configuration is unusable.
 *
 * Distinct from a wrong password on purpose: `Auth` records the two very
 * differently, and a broken provider must not be reported to the operator as
 * "invalid credentials".
 */
final class AuthProviderError extends \RuntimeException
{
}
