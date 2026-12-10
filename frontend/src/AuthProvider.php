<?php

declare(strict_types=1);

namespace Vmbackup;

/**
 * A credential source: the local password table, or a directory.
 */
interface AuthProvider
{
    /** @return string 'local' or 'ldap' */
    public function name(): string;

    /**
     * Check a username and password.
     *
     * Returns null when the credentials are simply wrong, or when the account is
     * unknown to this provider. Throws AuthProviderError when the provider
     * cannot make a determination at all — a directory that is unreachable is
     * not the same as a wrong password, and the caller must be able to tell the
     * difference so it can fall through to another provider and audit honestly.
     */
    public function authenticate(string $username, string $password): ?AuthResult;
}
