<?php

declare(strict_types=1);

namespace Vmbackup\Controllers;

/**
 * Sign-in and sign-out.
 *
 *   GET|POST index.php?r=login
 *   POST     index.php?r=logout
 */
final class AuthController extends Controller
{
    public function login(): void
    {
        if ($this->auth->check()) {
            $this->redirect(url('dashboard'));
            return;
        }

        $expired = $this->queryString('expired') === '1';
        $error = null;
        $username = '';

        if ($this->isPost()) {
            $this->requirePost();

            $username = $this->postString('username');
            $password = $this->postRaw('password');

            // Throttling is per account, not global, so the check needs the
            // name that was submitted. Auth::attempt() checks it again itself —
            // this call only exists to render a helpful message.
            $lockRemaining = $this->auth->lockRemaining($username);
            if ($lockRemaining > 0) {
                $error = 'Too many failed sign-in attempts. Try again in ' . $lockRemaining . ' seconds.';
            } elseif ($username === '' || $password === '') {
                $error = 'Enter both a user name and a password.';
            } elseif ($this->auth->attempt($username, $password)) {
                $this->adoptBrowserTimezone($this->postString('tz'));
                $this->flash('success', 'Signed in as ' . $username . '.');
                $this->redirect(url('dashboard'));
                return;
            } elseif (in_array('ldap', $this->auth->unavailableProviders(), true)) {
                // Not "incorrect": a directory password could not be checked at all.
                $error = 'The directory could not be reached to check the password, so a directory '
                    . 'account cannot sign in now (local accounts can). The web server\'s error log says why.';
            } else {
                $error = 'Incorrect user name or password.';
            }
        }

        $this->renderBare('login', [
            'title' => 'Sign in',
            'error' => $error,
            'expired' => $expired,
            'username' => $username,
        ]);
    }

    /**
     * The first sign-in sets the display zone from the browser (the login
     * form's hidden `tz`, filled by assets/tz.js from the browser's own
     * setting). Only when none is stored yet: after that it is the person's
     * choice on the Profile page, and a sign-in from a laptop in another zone
     * must not change it behind their back. A missing or unknown value leaves
     * it unset, and pages keep showing UTC.
     */
    private function adoptBrowserTimezone(string $zone): void
    {
        $account = $this->auth->user();
        if (!isset($account['id']) || !\Vmbackup\UserStore::isTimezone($zone)) {
            return;
        }
        $userId = (int) $account['id'];
        if ($this->users->timezoneFor($userId) !== null) {
            return;
        }
        try {
            $this->users->setTimezone($userId, $zone);
        } catch (\Throwable $error) {
            // The column may not exist yet (setup-database.sh adds it); signing
            // in matters more than the zone, so say nothing and show UTC.
            return;
        }
        $this->audit->record($account, \Vmbackup\AuditLog::ACTION_USER_TIMEZONE, (string) ($account['username'] ?? ''),
            'timezone=' . $zone . '; detected from the browser at sign-in');
    }

    public function logout(): void
    {
        $this->requirePost();
        $this->auth->logout();
        $this->redirect(url('login'));
    }
}
