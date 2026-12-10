<?php

declare(strict_types=1);

namespace Vmbackup;

/**
 * The outcome of a successful credential check.
 *
 * Deliberately says nothing about whether the account is allowed in: providers
 * verify credentials, `Auth` applies policy (active flag, role resolution,
 * provisioning). That split is what lets the audit log distinguish "wrong
 * password" from "account disabled".
 */
final class AuthResult
{
    /** @param array<int, string> $groups */
    public function __construct(
        public string $username,
        public string $source,
        public ?string $role = null,
        public ?string $displayName = null,
        public ?string $email = null,
        public array $groups = []
    ) {
    }
}
