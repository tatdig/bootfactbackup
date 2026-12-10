<?php

declare(strict_types=1);

namespace Vmbackup;

/**
 * Maps directory group membership onto an application role.
 *
 * Pure and dependency-free so it can be tested exhaustively — this is the piece
 * that decides what an AD user is allowed to do, so it is worth being able to
 * reason about without a directory in the room.
 *
 * Matching rules, in order, for each configured key:
 *   1. the group string equals the key (case-insensitive)
 *   2. the group's CN equals the key, for a group inside the scope given (the
 *      directory's group_base_dn, else its base_dn): a bare CN names a group
 *      by a name anyone allowed to create a group elsewhere - another OU, a
 *      trusted domain - could give theirs, so it is not trusted outside it.
 *      A full DN as the key is the precise choice.
 *   3. the group string ends with the key (so a full OU path can be configured
 *      as `OU=Groups,DC=example,DC=local`, or just the CN)
 *
 * When several groups match, the **highest** role wins. Adding somebody to a
 * viewers group must never demote an administrator, because directory groups
 * are often nested and inherited in ways the person editing them did not
 * intend.
 */
final class RoleResolver
{
    private const RANK = ['viewer' => 1, 'operator' => 2, 'admin' => 3];

    /** @var array<string, string> normalised key => role, sorted longest-key first */
    private array $map = [];

    /**
     * @param array<string, string> $groupRoleMap
     * @param string $scope the DN a group matched by its CN alone must be inside ('' = anywhere)
     */
    public function __construct(
        array $groupRoleMap,
        private string $defaultRole = 'viewer',
        private string $scope = ''
    ) {
        $this->scope = trim($this->scope);
        if (!isset(self::RANK[$this->defaultRole])) {
            $this->defaultRole = 'viewer';
        }

        foreach ($groupRoleMap as $group => $role) {
            if (!is_string($group) || !is_string($role)) {
                continue;
            }
            $group = trim($group);
            $role = strtolower(trim($role));
            if ($group === '' || !isset(self::RANK[$role])) {
                continue;
            }
            $this->map[$group] = $role;
        }

        // Longest key first so a specific DN is preferred over a bare CN.
        uksort($this->map, static function (string $a, string $b): int {
            return strlen($b) <=> strlen($a);
        });
    }

    /**
     * @param array<int, string> $groups
     * @return array{role: string, matched: string|null}
     */
    public function resolve(array $groups): array
    {
        $best = null;
        $matched = null;

        foreach ($groups as $group) {
            if (!is_string($group) || trim($group) === '') {
                continue;
            }
            foreach ($this->map as $key => $role) {
                if (!$this->matches($group, $key)) {
                    continue;
                }
                if ($best === null || self::RANK[$role] > self::RANK[$best]) {
                    $best = $role;
                    $matched = $key;
                }
                // Nothing outranks admin, so stop early.
                if ($best === 'admin') {
                    return ['role' => 'admin', 'matched' => $matched];
                }
            }
        }

        if ($best === null) {
            return ['role' => $this->defaultRole, 'matched' => null];
        }

        return ['role' => $best, 'matched' => $matched];
    }

    public function defaultRole(): string
    {
        return $this->defaultRole;
    }

    /** @return array<string, string> */
    public function map(): array
    {
        return $this->map;
    }

    private function matches(string $group, string $key): bool
    {
        $group = trim($group);
        if (strcasecmp($group, $key) === 0) {
            return true;
        }

        $cn = self::commonName($group);
        if ($cn !== null && strcasecmp($cn, $key) === 0 && $this->inScope($group)) {
            return true;
        }

        // `group` = "CN=VMBackup-Admins,OU=Groups,DC=x,DC=local",
        // `key`   = "OU=Groups,DC=x,DC=local"
        if (strlen($group) > strlen($key)) {
            $suffix = substr($group, -strlen($key));
            if (strcasecmp($suffix, $key) === 0 && substr($group, -strlen($key) - 1, 1) === ',') {
                return true;
            }
        }

        return false;
    }

    private function inScope(string $dn): bool
    {
        if ($this->scope === '') {
            return true;
        }
        $tail = ',' . $this->scope;

        return strlen($dn) > strlen($tail) && strcasecmp(substr($dn, -strlen($tail)), $tail) === 0;
    }

    private static function commonName(string $dn): ?string
    {
        foreach (explode(',', $dn) as $part) {
            $part = trim($part);
            if (stripos($part, 'CN=') === 0) {
                $value = trim(substr($part, 3));
                // Unescape the RFC 4514 escaping LDAP uses inside a DN.
                $value = str_replace(['\\,', '\\=', '\\\\'], [',', '=', '\\'], $value);

                return $value === '' ? null : $value;
            }
        }

        return null;
    }
}
