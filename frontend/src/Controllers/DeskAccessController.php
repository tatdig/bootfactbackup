<?php

declare(strict_types=1);

namespace Vmbackup\Controllers;

use Vmbackup\ApiException;
use Vmbackup\AuditLog;
use Vmbackup\DeskLauncher;
use Vmbackup\Format;

/**
 * Operators' tunnel keys for the restore desks (administrators only).
 *
 * POST index.php?r=desks.key.create  -> a key for one operator on one desk
 * POST index.php?r=desks.key.rotate  -> its replacement (the old one works on for a grace period)
 * POST index.php?r=desks.key.revoke  -> taken away now
 *
 * The backend keeps public keys only. When it generates the pair, the private
 * half comes back in that one answer and is shown on the page this request
 * renders - never stored, never put in the session or a flash, and gone once the
 * page is closed. The audit log records the key's id and fingerprint, never a key.
 */
final class DeskAccessController extends Controller
{
    private const NAME = '/\A[A-Za-z0-9._-]{1,64}\z/';

    public function create(): void
    {
        [$desk] = $this->begin();
        $operator = strtolower($this->postString('operator'));
        $public = $this->postString('public_key');
        $target = $desk . '/' . $operator;
        try {
            $answer = $this->api->post('/desks/' . rawurlencode($desk) . '/access/keys', [
                'operator' => $operator, 'public_key' => $public !== '' ? $public : null,
                'actor' => $this->auth->username(),
            ]);
        } catch (ApiException $apiError) {
            $this->refused(AuditLog::ACTION_DESK_KEY_CREATE, $target, 'No key issued', $apiError);

            return;
        }
        $this->issued(AuditLog::ACTION_DESK_KEY_CREATE, $desk, $answer, 'issued');
    }

    public function rotate(): void
    {
        [$desk, $keyId] = $this->begin(true);
        $public = $this->postString('public_key');
        $grace = $this->postString('grace_hours');
        try {
            $answer = $this->api->post('/desks/' . rawurlencode($desk) . '/access/keys/' . rawurlencode($keyId) . '/rotate', [
                'public_key' => $public !== '' ? $public : null,
                'grace_hours' => preg_match('/\A\d{1,4}\z/', $grace) === 1 ? (int) $grace : null,
                'actor' => $this->auth->username(),
            ]);
        } catch (ApiException $apiError) {
            $this->refused(AuditLog::ACTION_DESK_KEY_ROTATE, $desk . '/' . $keyId, 'Not rotated', $apiError);

            return;
        }
        $old = is_array($answer['replaced'] ?? null) ? $answer['replaced'] : [];
        $this->issued(AuditLog::ACTION_DESK_KEY_ROTATE, $desk, $answer,
            'replaces ' . $keyId . ', which works until ' . Format::str($old, 'retires_utc', '?')
            . ' or the new key\'s first use');
    }

    public function revoke(): void
    {
        [$desk, $keyId] = $this->begin(true);
        $reason = $this->postString('reason');
        $target = $desk . '/' . $keyId;
        try {
            $answer = $this->api->post('/desks/' . rawurlencode($desk) . '/access/keys/' . rawurlencode($keyId) . '/revoke', [
                'reason' => $reason !== '' ? $reason : null, 'actor' => $this->auth->username(),
            ]);
        } catch (ApiException $apiError) {
            $this->refused(AuditLog::ACTION_DESK_KEY_REVOKE, $target, 'Not revoked', $apiError);

            return;
        }
        $delivery = is_array($answer['delivery'] ?? null) ? $answer['delivery'] : [];
        $delivered = ($delivery['ok'] ?? false) === true;
        $this->audit->record($this->auth->user(), AuditLog::ACTION_DESK_KEY_REVOKE, $target,
            ($reason !== '' ? 'reason: ' . $reason . '; ' : '')
            . ($delivered ? 'removed from the desk' : 'NOT yet removed from the desk: ' . Format::str($delivery, 'detail', '')));
        if ($delivered) {
            $this->flash('success', 'Revoked ' . $keyId . ': it no longer opens ' . $desk . '.');
        } else {
            $this->flash('error', 'Revoked ' . $keyId . ' here, but ' . $desk . ' could not be reached ('
                . Format::str($delivery, 'detail', 'no answer') . '): the key still works there until the next '
                . 'delivery succeeds (every 15 minutes).');
        }
        $this->redirect(url('sites') . '#desk-access-' . rawurlencode($desk));
    }

    /** @return array{0: string, 1: string} */
    private function begin(bool $withKey = false): array
    {
        $this->requireAuth();
        $this->requireCapability('desks.access');
        $this->requirePost();
        $desk = $this->postString('desk');
        $keyId = $this->postString('key_id');
        if (preg_match(self::NAME, $desk) !== 1 || ($withKey && preg_match(self::NAME, $keyId) !== 1)) {
            $this->flash('error', 'That desk or key could not be identified, so nothing was changed.');
            $this->redirect(url('sites'));
        }

        return [$desk, $keyId];
    }

    private function refused(string $action, string $target, string $what, ApiException $apiError): void
    {
        $this->audit->record($this->auth->user(), $action, $target, 'refused: ' . $this->apiMessage($apiError), 'failure');
        $this->flash('error', $what . ': ' . $this->apiMessage($apiError));
        $this->redirect(url('sites') . '#desk-access');
    }

    /** @param array<string, mixed> $answer */
    private function issued(string $action, string $desk, array $answer, string $summary): void
    {
        $key = is_array($answer['key'] ?? null) ? $answer['key'] : [];
        $delivery = is_array($answer['delivery'] ?? null) ? $answer['delivery'] : [];
        $keyId = Format::str($key, 'key_id', '');
        $this->audit->record($this->auth->user(), $action, $desk . '/' . $keyId,
            $summary . '; ' . Format::str($key, 'origin', '') . ' ' . Format::str($key, 'fingerprint', '')
            . '; ' . (($delivery['ok'] ?? false) === true ? 'on the desk' : 'not yet on the desk: '
                . Format::str($delivery, 'detail', '')));
        $private = is_string($answer['private_key'] ?? null) ? $answer['private_key'] : '';
        $hostKey = Format::str($answer, 'host_key', '');
        $this->render('desk-key', [
            'title' => 'Desk key ' . $keyId,
            'activeRoute' => 'sites',
            'desk' => $desk,
            'key' => $key,
            'delivery' => $delivery,
            'privateKey' => $private,
            'keyFile' => DeskLauncher::keyFileName($desk, $keyId),
            'launcherFile' => DeskLauncher::fileName($desk),
            'launcher' => DeskLauncher::render($desk, Format::str($answer, 'host', ''), $hostKey, $keyId,
                (int) ($answer['launcher_port'] ?? 13389), (int) ($answer['ssh_port'] ?? 22)),
            'hasHostKey' => $hostKey !== '',
        ]);
    }
}
