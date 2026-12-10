<?php

declare(strict_types=1);

namespace Vmbackup\Controllers;

use Vmbackup\Auth;
use Vmbackup\AuditLog;
use Vmbackup\UserStore;

/**
 * The signed-in person's own settings.
 *
 *   GET|POST index.php?r=profile
 *   POST     action=password   change their own local password
 *
 * Open to every role. The time zone changes nothing but how this person sees
 * the pages; stored times stay UTC. The password change is for a local account
 * only (a directory account's password belongs to the directory), and asks for
 * the current password: a session left open must not be enough to take the
 * account over.
 */
final class ProfileController extends Controller
{
    public function index(): void
    {
        $this->requireAuth();
        $account = $this->auth->user() ?? [];
        $userId = (int) ($account['id'] ?? 0);

        if ($this->isPost()) {
            $this->requirePost();
            if ($this->postString('action') === 'password') {
                $this->changePassword($account, $userId);
                return;
            }
            $zone = $this->postString('timezone');
            if (!UserStore::isTimezone($zone)) {
                $this->flash('error', 'Choose a time zone from the list.');
                $this->redirect(url('profile'));
                return;
            }
            try {
                $this->users->setTimezone($userId, $zone);
            } catch (\Throwable $error) {
                error_log('vmbackup-web: time zone not saved: ' . $error->getMessage());
                $this->flash('error', 'The time zone could not be saved. The database may need '
                    . 'deploy/setup-database.sh run once to add the column; an administrator can do that.');
                $this->redirect(url('profile'));
                return;
            }
            $this->audit->record($account, AuditLog::ACTION_USER_TIMEZONE,
                (string) ($account['username'] ?? ''), 'timezone=' . $zone . '; set on the Profile page');
            $this->flash('success', 'Times are now shown in ' . $zone . '.');
            $this->redirect(url('profile'));
            return;
        }

        $stored = $userId > 0 ? $this->users->timezoneFor($userId) : null;
        $this->render('profile', [
            'title' => 'Profile',
            'activeRoute' => 'profile',
            'account' => $account,
            'storedZone' => $stored,
            'zones' => \DateTimeZone::listIdentifiers(),
            'now' => gmdate('Y-m-d\TH:i:s\Z'),
            'minPasswordLength' => UsersController::MIN_PASSWORD_LENGTH,
        ]);
    }

    /**
     * Why a new password is refused, in words, or null when it may be set.
     * Checked after the current password is proved.
     */
    public static function newPasswordProblem(string $current, string $new, string $confirm): ?string
    {
        if (strlen($new) < UsersController::MIN_PASSWORD_LENGTH) {
            return 'The new password must be at least ' . UsersController::MIN_PASSWORD_LENGTH
                . ' characters long, so it was not changed.';
        }
        if ($new !== $confirm) {
            return 'The two new passwords do not match, so the password was not changed.';
        }
        if ($new === $current) {
            return 'The new password is the one you have now, so nothing was changed.';
        }

        return null;
    }

    /** @param array<string, mixed> $account */
    private function changePassword(array $account, int $userId): void
    {
        $username = (string) ($account['username'] ?? '');
        $current = $this->postRaw('current_password');
        $new = $this->postRaw('password');
        $confirm = $this->postRaw('password_confirm');

        $status = $this->auth->checkOwnPassword($current);
        if ($status === Auth::OWN_PASSWORD_NOT_LOCAL) {
            $this->flash('error', 'You sign in against the directory, so your password is changed in '
                . 'LDAP/Active Directory, not here.');
            $this->redirect(url('profile'));
            return;
        }
        if ($status === Auth::OWN_PASSWORD_LOCKED) {
            $this->audit->record($account, AuditLog::ACTION_USER_PASSWORD, $username,
                'own change refused: locked after repeated wrong passwords', 'failure');
            $this->flash('error', 'Too many wrong passwords: the account is locked for a while, '
                . 'so the password was not changed. Try again later.');
            $this->redirect(url('profile'));
            return;
        }
        if ($status !== Auth::OWN_PASSWORD_OK) {
            $this->audit->record($account, AuditLog::ACTION_USER_PASSWORD, $username,
                'own change refused: the current password was wrong', 'failure');
            $this->flash('error', 'The current password is not right, so the password was not changed. '
                . 'Wrong passwords here count towards the sign-in lockout.');
            $this->redirect(url('profile'));
            return;
        }

        $problem = self::newPasswordProblem($current, $new, $confirm);
        if ($problem !== null) {
            $this->flash('error', $problem);
            $this->redirect(url('profile'));
            return;
        }

        $hash = password_hash($new, PASSWORD_BCRYPT);
        if (!is_string($hash) || $hash === '') {
            $this->flash('error', 'The password could not be hashed on the server, so nothing was changed.');
            $this->redirect(url('profile'));
            return;
        }

        $this->users->setPassword($userId, $hash);
        $this->auth->keepOnlyThisSession();
        $this->audit->record($account, AuditLog::ACTION_USER_PASSWORD, $username,
            'changed by the account itself on the Profile page; its other sessions signed out');
        $this->flash('success', 'Your password was changed. Any other browser signed in as you was signed out.');
        $this->redirect(url('profile'));
    }
}
