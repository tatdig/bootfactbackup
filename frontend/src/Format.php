<?php

declare(strict_types=1);

namespace Vmbackup;

/**
 * Presentation helpers. Everything here returns plain (unescaped) text; views
 * are responsible for running values through e() before echoing them.
 *
 * The class is deliberately defensive: every accessor tolerates a missing key,
 * a null or a value of the wrong JSON type, because the API contract allows
 * nulls in most optional fields.
 */
final class Format
{
    public const DASH = "\u{2014}"; // em dash, used for "no value"

    /**
     * Human readable byte count. Accepts int/float/numeric-string/null.
     */
    public static function bytes(mixed $value, string $empty = self::DASH): string
    {
        $number = self::toNumber($value);
        if ($number === null) {
            return $empty;
        }
        $negative = $number < 0;
        $number = abs($number);

        $units = ['B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB', 'EiB'];
        $index = 0;
        $last = count($units) - 1;
        while ($number >= 1024.0 && $index < $last) {
            $number /= 1024.0;
            $index++;
        }

        if ($index === 0) {
            $text = number_format($number, 0, '.', ',') . ' B';
        } else {
            $text = self::trimNumber($number, 2) . ' ' . $units[$index];
        }

        return $negative ? '-' . $text : $text;
    }

    /** "1.00 GiB / 50.00 GiB", or a single value when the total is unknown. */
    public static function bytesPair(mixed $done, mixed $total, string $empty = self::DASH): string
    {
        $doneNumber = self::toNumber($done);
        $totalNumber = self::toNumber($total);

        if ($doneNumber === null && $totalNumber === null) {
            return $empty;
        }
        if ($totalNumber === null || $totalNumber <= 0.0) {
            return self::bytes($done, $empty);
        }
        return self::bytes($doneNumber, $empty) . ' / ' . self::bytes($totalNumber, $empty);
    }

    /** "42.5%" or the dash placeholder when percent is null. */
    public static function percent(mixed $value, string $empty = self::DASH): string
    {
        $number = self::toNumber($value);
        if ($number === null) {
            return $empty;
        }
        return self::trimNumber($number, 1) . '%';
    }

    /** Safe value for a CSS width. Always a bare decimal number 0..100. */
    public static function percentWidth(mixed $value): string
    {
        $number = self::toNumber($value);
        if ($number === null) {
            return '0';
        }
        if ($number < 0.0) {
            $number = 0.0;
        }
        if ($number > 100.0) {
            $number = 100.0;
        }
        return number_format($number, 1, '.', '');
    }

    /** The zone times are shown in for this request; UTC until a page sets it. */
    private static ?\DateTimeZone $displayZone = null;

    /**
     * Show times in this zone for the rest of the request (the signed-in
     * person's choice). Stored and sent times stay UTC; only display changes.
     */
    public static function setDisplayZone(?string $zone): void
    {
        if ($zone === null || $zone === '') {
            self::$displayZone = null;
            return;
        }
        try {
            self::$displayZone = new \DateTimeZone($zone);
        } catch (\Exception $e) {
            self::$displayZone = null;
        }
    }

    /** The zone name times are shown in, e.g. "America/New_York" or "UTC". */
    public static function displayZone(): string
    {
        return self::$displayZone === null ? 'UTC' : self::$displayZone->getName();
    }

    /**
     * RFC 3339 -> "2025-09-12 11:14:07 EDT" in the display zone (UTC by
     * default, "2025-09-12 15:14:07 UTC"). A zone without an abbreviation
     * shows its offset ("+03"). Returns the input if unparsable.
     */
    public static function timestamp(mixed $value, string $empty = self::DASH): string
    {
        if (!is_string($value) || trim($value) === '') {
            return $empty;
        }
        $text = trim($value);
        try {
            $moment = new \DateTimeImmutable($text, new \DateTimeZone('UTC'));
        } catch (\Exception $e) {
            return $text;
        }
        $zone = self::$displayZone ?? new \DateTimeZone('UTC');
        $local = $moment->setTimezone($zone);
        $label = $zone->getName() === 'UTC' ? 'UTC' : $local->format('T');
        return $local->format('Y-m-d H:i:s') . ' ' . $label;
    }

    /** "3m ago" style short relative time; falls back to an absolute timestamp. */
    public static function relative(mixed $value, string $empty = self::DASH): string
    {
        $stamp = self::toTimestamp($value);
        if ($stamp === null) {
            return $empty;
        }
        $delta = time() - $stamp;
        if ($delta < 0) {
            return self::timestamp($value, $empty);
        }
        if ($delta < 60) {
            return $delta . 's ago';
        }
        if ($delta < 3600) {
            return intdiv($delta, 60) . 'm ago';
        }
        if ($delta < 86400) {
            return intdiv($delta, 3600) . 'h ago';
        }
        if ($delta < 2592000) {
            return intdiv($delta, 86400) . 'd ago';
        }
        return self::timestamp($value, $empty);
    }

    /** Duration between two RFC 3339 stamps. A missing end means "still running". */
    public static function durationBetween(mixed $start, mixed $end, string $empty = self::DASH): string
    {
        $startStamp = self::toTimestamp($start);
        if ($startStamp === null) {
            return $empty;
        }
        $endStamp = self::toTimestamp($end);
        if ($endStamp === null) {
            $elapsed = time() - $startStamp;
            if ($elapsed < 0) {
                $elapsed = 0;
            }
            return self::duration($elapsed) . ' so far';
        }
        $seconds = $endStamp - $startStamp;
        if ($seconds < 0) {
            $seconds = 0;
        }
        return self::duration($seconds);
    }

    public static function duration(int $seconds): string
    {
        if ($seconds < 0) {
            $seconds = 0;
        }
        $hours = intdiv($seconds, 3600);
        $minutes = intdiv($seconds % 3600, 60);
        $secs = $seconds % 60;
        if ($hours > 0) {
            return sprintf('%dh %02dm %02ds', $hours, $minutes, $secs);
        }
        if ($minutes > 0) {
            return sprintf('%dm %02ds', $minutes, $secs);
        }
        return sprintf('%ds', $secs);
    }

    /** Truncated digest with an ellipsis; views put the full value in title=. */
    public static function shortSha(mixed $value, int $length = 16): string
    {
        if (!is_string($value) || trim($value) === '') {
            return self::DASH;
        }
        $text = trim($value);
        if (strlen($text) <= $length) {
            return $text;
        }
        return substr($text, 0, $length) . "\u{2026}";
    }

    public static function shortId(mixed $value, int $length = 8): string
    {
        return self::shortSha($value, $length);
    }

    /** @param array<mixed> $row */
    public static function str(array $row, string $key, string $fallback = self::DASH): string
    {
        $value = $row[$key] ?? null;
        if (is_string($value)) {
            return trim($value) === '' ? $fallback : $value;
        }
        if (is_int($value) || is_float($value)) {
            return (string) $value;
        }
        if (is_bool($value)) {
            return $value ? 'true' : 'false';
        }
        return $fallback;
    }

    /** @param array<mixed> $row */
    public static function toInt(array $row, string $key, ?int $fallback = null): ?int
    {
        $value = $row[$key] ?? null;
        if (is_int($value)) {
            return $value;
        }
        if (is_float($value)) {
            return (int) $value;
        }
        if (is_string($value) && preg_match('/^-?\d+$/', trim($value)) === 1) {
            return (int) trim($value);
        }
        return $fallback;
    }

    /** @param array<mixed> $row */
    public static function toBool(array $row, string $key, bool $fallback = false): bool
    {
        $value = $row[$key] ?? null;
        if (is_bool($value)) {
            return $value;
        }
        if (is_int($value)) {
            return $value !== 0;
        }
        if (is_string($value)) {
            $normalised = strtolower(trim($value));
            if ($normalised === 'true' || $normalised === '1' || $normalised === 'yes' || $normalised === 'on') {
                return true;
            }
            if ($normalised === 'false' || $normalised === '0' || $normalised === 'no' || $normalised === 'off') {
                return false;
            }
        }
        return $fallback;
    }

    public static function boolText(mixed $value): string
    {
        if (is_bool($value)) {
            return $value ? 'Yes' : 'No';
        }
        if (is_int($value)) {
            return $value !== 0 ? 'Yes' : 'No';
        }
        if (is_string($value)) {
            $normalised = strtolower(trim($value));
            if ($normalised === 'true' || $normalised === '1' || $normalised === 'yes' || $normalised === 'on') {
                return 'Yes';
            }
            if ($normalised === 'false' || $normalised === '0' || $normalised === 'no' || $normalised === 'off') {
                return 'No';
            }
        }
        return self::DASH;
    }

    /**
     * A list of objects from a decoded JSON envelope, guaranteed to contain
     * only arrays so views can index each element without further checks.
     *
     * @param array<mixed> $row
     * @return array<int, array<mixed>>
     */
    public static function rows(array $row, string $key): array
    {
        $value = $row[$key] ?? null;
        if (!is_array($value)) {
            return [];
        }
        $out = [];
        foreach ($value as $item) {
            if (is_array($item)) {
                $out[] = $item;
            }
        }
        return $out;
    }

    /**
     * A list of scalar strings from a decoded JSON envelope.
     *
     * rows() keeps only array items, so using it on a list of strings yields an
     * empty list with no error — which is how a "missing images" warning and a
     * restore's disk selection both managed to render as nothing at all.
     *
     * @param array<mixed> $row
     * @return array<int, string>
     */
    public static function strings(array $row, string $key): array
    {
        $value = $row[$key] ?? null;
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
            } elseif (is_int($item) || is_float($item)) {
                $out[] = (string) $item;
            }
        }

        return $out;
    }

    /**
     * A single object from a decoded JSON envelope, or [] when it is absent.
     *
     * Views can then read their keys without a null check at every use.
     *
     * @param array<mixed> $row
     * @return array<mixed>
     */
    public static function row(array $row, string $key): array
    {
        $value = $row[$key] ?? null;
        return is_array($value) ? $value : [];
    }

    // ---------------------------------------------------------------- status

    public static function isTerminalJob(mixed $status): bool
    {
        return $status === 'success' || $status === 'failed' || $status === 'cancelled';
    }

    public static function jobStatus(mixed $status): string
    {
        return match (self::statusKey($status)) {
            'queued' => 'Queued',
            // A schedule's capture handed to its agent; the agent's result
            // replaces it with success or failed.
            'dispatched' => 'Sent to agent',
            'running' => 'Running',
            'success' => 'Success',
            'failed' => 'Failed',
            'cancelled' => 'Cancelled',
            default => 'Unknown',
        };
    }

    public static function jobStatusClass(mixed $status): string
    {
        $key = self::statusKey($status);
        return 'badge badge-' . ($key === 'dispatched' ? 'queued' : $key);
    }

    public static function diskStatus(mixed $status): string
    {
        return match (self::statusKey($status)) {
            'pending' => 'Pending',
            'running' => 'Running',
            'success' => 'Success',
            'failed' => 'Failed',
            'skipped' => 'Skipped',
            default => 'Unknown',
        };
    }

    public static function diskStatusClass(mixed $status): string
    {
        return 'badge badge-' . self::statusKey($status);
    }

    private static function statusKey(mixed $status): string
    {
        if (!is_string($status)) {
            return 'unknown';
        }
        $key = strtolower(trim($status));
        $allowed = [
            'queued', 'dispatched', 'running', 'success', 'failed', 'cancelled',
            'pending', 'skipped', 'poweredon', 'poweredoff', 'suspended',
            'ok', 'degraded',
        ];
        return in_array($key, $allowed, true) ? $key : 'unknown';
    }

    /**
     * The hypervisor an agent declares, as one of the kinds the UI knows.
     *
     * Agents report it lower-case ("vmware", "hyperv", "kvm", "libvirt", "docker", "windows"); anything
     * else — absent, or a kind this build has no picture for — is "unknown", so
     * an icon and its label always agree on what they do not know.
     */
    public static function hypervisorKind(mixed $hypervisor): string
    {
        $kind = is_string($hypervisor) ? strtolower(trim($hypervisor)) : '';

        return in_array($kind, ['vmware', 'hyperv', 'kvm', 'libvirt', 'docker', 'windows'], true) ? $kind : 'unknown';
    }

    /**
     * What a hypervisor is called on screen: the product people know it by. A
     * kvm agent drives a Proxmox node, so it says Proxmox (KVM); a libvirt agent
     * drives a plain KVM host through libvirt, so it says KVM (libvirt).
     */
    public static function hypervisorLabel(mixed $hypervisor): string
    {
        return match (self::hypervisorKind($hypervisor)) {
            'vmware' => 'vSphere',
            'hyperv' => 'Hyper-V',
            'kvm' => 'Proxmox (KVM)',
            'libvirt' => 'KVM (libvirt)',
            'docker' => 'Docker',
            // A windows agent backs up physical computers (the project's design notes).
            'windows' => 'Windows computers',
            default => is_string($hypervisor) && trim($hypervisor) !== ''
                ? trim($hypervisor) : 'Unknown hypervisor',
        };
    }

    public static function healthStatus(mixed $status): string
    {
        if (!is_string($status)) {
            return 'unknown';
        }
        $key = strtolower(trim($status));
        return $key === 'ok' || $key === 'degraded' ? $key : 'unknown';
    }

    public static function healthClass(mixed $status): string
    {
        return 'badge badge-' . self::healthStatus($status);
    }

    // --------------------------------------------------------------- private

    private static function toNumber(mixed $value): ?float
    {
        if (is_int($value) || is_float($value)) {
            return (float) $value;
        }
        if (is_string($value) && is_numeric(trim($value))) {
            return (float) trim($value);
        }
        return null;
    }

    private static function toTimestamp(mixed $value): ?int
    {
        if (!is_string($value) || trim($value) === '') {
            return null;
        }
        try {
            $moment = new \DateTimeImmutable(trim($value), new \DateTimeZone('UTC'));
        } catch (\Exception $e) {
            return null;
        }
        return $moment->getTimestamp();
    }

    private static function trimNumber(float $number, int $decimals): string
    {
        if ($decimals < 1) {
            return number_format($number, 0, '.', '');
        }
        $text = number_format($number, $decimals, '.', '');
        if (strpos($text, '.') !== false) {
            $text = rtrim($text, '0');
            $text = rtrim($text, '.');
        }
        return $text === '' ? '0' : $text;
    }
}
