<?php

declare(strict_types=1);

namespace Vmbackup\Controllers;

use Vmbackup\Format;

/**
 * Account administration.
 *
 *   GET  index.php?r=users                 list accounts and the create form
 *   POST index.php?r=users                 dispatch on the "action" field:
 *        action=create   create a local account
 *        action=role     pin a role locally
 *        action=password reset a local password
 *        action=active   activate / deactivate an account
 *        action=revoke   destroy every session of an account
 *
 * The route is registered as GET+POST by the front controller; every POST
 * verifies the CSRF token through requirePost(). The capability gate is
 * users.manage, so only an administrator reaches any of this.
 *
 * The class owns no services: Config, ApiClient, Auth, UserStore and AuditLog
 * all arrive through the base controller's constructor (see docs/WEB-AUTH.md).
 */
final class UsersController extends Controller
{
    /** The only role values a form may submit; a posted role is never trusted. */
    private const ROLES = ['admin', 'operator', 'viewer'];

    /** Minimum local password length (the Profile page's own change uses it too). */
    public const MIN_PASSWORD_LENGTH = 12;

    /** 3-190 characters, unicode-free by design so the value is byte-safe. */
    private const USERNAME_PATTERN = '/\A[A-Za-z0-9._@-]{3,190}\z/';

    /** Handles both GET (list) and POST (account action) for the "users" route. */
    public function index(): void
    {
        if ($this->isPost()) {
            $this->dispatch();
            return;
        }
        $this->show();
    }

    /** GET index.php?r=users -> list every account. */
    public function show(): void
    {
        $this->requireAuth();
        $this->auth->requireCapability('users.manage');

        $this->render('users', [
            'title' => 'Users',
            'activeRoute' => 'users',
            'accounts' => $this->users->all(),
            'roles' => self::ROLES,
            'currentUser' => $this->auth->username(),
            'minPasswordLength' => self::MIN_PASSWORD_LENGTH,
        ]);
    }

    /** POST action=create -> a new local account. Never creates an LDAP row. */
    public function create(): void
    {
        $this->requireAuth();
        $this->auth->requireCapability('users.manage');
        $this->requirePost();

        $username = $this->postString('username');
        // Passwords are deliberately not trimmed; a leading or trailing space
        // is part of the secret the operator typed.
        $password = $this->postRaw('password');
        $confirm = $this->postRaw('password_confirm');
        $role = $this->postString('role');
        $displayName = $this->postString('display_name');
        $email = $this->postString('email');

        if (preg_match(self::USERNAME_PATTERN, $username) !== 1) {
            $this->reject(
                'The user name must be 3 to 190 characters long and may contain only '
                . 'letters, digits, dot, underscore, at sign and hyphen.'
            );
            return;
        }
        if (strlen($password) < self::MIN_PASSWORD_LENGTH) {
            $this->reject('The password must be at least ' . self::MIN_PASSWORD_LENGTH . ' characters long.');
            return;
        }
        if ($password !== $confirm) {
            $this->reject('The two passwords do not match, so no account was created.');
            return;
        }
        if (!in_array($role, self::ROLES, true)) {
            $this->reject('Choose one of the allowed roles: admin, operator or viewer.');
            return;
        }
        if ($this->users->findByUsername($username) !== null) {
            $this->reject('An account named "' . $username . '" already exists.');
            return;
        }

        $hash = password_hash($password, PASSWORD_BCRYPT);
        if (!is_string($hash) || $hash === '') {
            $this->reject('The password could not be hashed on the server, so no account was created.');
            return;
        }

        $id = $this->users->createLocal(
            $username,
            $hash,
            $role,
            $displayName === '' ? null : $displayName,
            $email === '' ? null : $email
        );

        $this->audit->record(
            $this->auth->user(),
            'user.create',
            $username,
            'id=' . $id . '; role=' . $role . '; auth_source=local'
        );

        $this->flash('success', 'Local account "' . $username . '" created with the role ' . $role . '.');
        $this->redirect(url('users'));
    }

    /** POST action=role -> pin a role locally for any account. */
    public function role(): void
    {
        $this->requireAuth();
        $this->auth->requireCapability('users.manage');
        $this->requirePost();

        $id = $this->postInt('id');
        $role = $this->postString('role');

        if ($id <= 0) {
            $this->reject('No account was selected for the role change.');
            return;
        }
        if (!in_array($role, self::ROLES, true)) {
            $this->reject('Choose one of the allowed roles: admin, operator or viewer.');
            return;
        }

        $account = $this->users->findById($id);
        if ($account === null) {
            $this->reject('That account no longer exists.');
            return;
        }

        $username = Format::str($account, 'username', '#' . $id);
        $previous = Format::str($account, 'role', '');

        $this->users->setRole($id, $role);

        $this->audit->record(
            $this->auth->user(),
            'user.role',
            $username,
            ($previous === '' ? 'role' : $previous) . ' -> ' . $role . '; role_source=local'
        );

        $this->flash('success', 'The role for "' . $username . '" is now ' . $role . ' and is pinned locally.');
        $this->redirect(url('users'));
    }

    /** POST action=password -> reset a local account's password. */
    public function password(): void
    {
        $this->requireAuth();
        $this->auth->requireCapability('users.manage');
        $this->requirePost();

        $id = $this->postInt('id');
        $password = $this->postRaw('password');
        $confirm = $this->postRaw('password_confirm');

        if ($id <= 0) {
            $this->reject('No account was selected for the password reset.');
            return;
        }

        $account = $this->users->findById($id);
        if ($account === null) {
            $this->reject('That account no longer exists.');
            return;
        }

        $username = Format::str($account, 'username', '#' . $id);
        $source = strtolower(Format::str($account, 'auth_source', 'local'));

        // An LDAP account has password_hash NULL by contract: the directory is
        // the only authority for its credentials.
        if ($source === 'ldap') {
            $this->reject(
                '"' . $username . '" signs in against the directory, so its password cannot be reset here. '
                . 'Change the password in LDAP/Active Directory instead.'
            );
            return;
        }

        if (strlen($password) < self::MIN_PASSWORD_LENGTH) {
            $this->reject('The password must be at least ' . self::MIN_PASSWORD_LENGTH . ' characters long.');
            return;
        }
        if ($password !== $confirm) {
            $this->reject('The two passwords do not match, so the password was not changed.');
            return;
        }

        $hash = password_hash($password, PASSWORD_BCRYPT);
        if (!is_string($hash) || $hash === '') {
            $this->reject('The password could not be hashed on the server, so nothing was changed.');
            return;
        }

        $this->users->setPassword($id, $hash);

        $this->audit->record(
            $this->auth->user(),
            \Vmbackup\AuditLog::ACTION_USER_PASSWORD,
            $username,
            'local password reset by an administrator'
        );

        $this->flash('success', 'The password for "' . $username . '" was reset.');
        $this->redirect(url('users'));
    }

    /** POST action=active -> activate or deactivate an account. */
    public function active(): void
    {
        $this->requireAuth();
        $this->auth->requireCapability('users.manage');
        $this->requirePost();

        $id = $this->postInt('id');
        $active = $this->postBool('active');

        if ($id <= 0) {
            $this->reject('No account was selected for the activation change.');
            return;
        }

        $account = $this->users->findById($id);
        if ($account === null) {
            $this->reject('That account no longer exists.');
            return;
        }

        $username = Format::str($account, 'username', '#' . $id);

        // An administrator must not be able to lock themselves out.
        if (!$active && $username !== '' && strcasecmp($username, $this->auth->username()) === 0) {
            $this->reject('You cannot deactivate your own account, because that would sign you out of the account you administer with.');
            return;
        }

        $this->users->setActive($id, $active);

        $this->audit->record(
            $this->auth->user(),
            'user.active',
            $username,
            $active ? 'activated' : 'deactivated'
        );

        $this->flash(
            $active ? 'success' : 'warning',
            'The account "' . $username . '" is now ' . ($active ? 'active' : 'deactivated') . '.'
        );
        $this->redirect(url('users'));
    }

    /** POST action=revoke -> sign an account out everywhere. */
    public function revoke(): void
    {
        $this->requireAuth();
        $this->auth->requireCapability('users.manage');
        $this->requirePost();

        $id = $this->postInt('id');
        if ($id <= 0) {
            $this->reject('No account was selected for the session revocation.');
            return;
        }

        $account = $this->users->findById($id);
        if ($account === null) {
            $this->reject('That account no longer exists.');
            return;
        }

        $username = Format::str($account, 'username', '#' . $id);
        $isSelf = $username !== '' && strcasecmp($username, $this->auth->username()) === 0;

        $this->audit->record(
            $this->auth->user(),
            'user.sessions_revoked',
            $username,
            'all sessions destroyed'
        );

        $this->users->destroySessions($id);

        // Revoking your own sessions destroys this request's session too, so
        // there is nowhere left to show a flash message but the sign-in page.
        if ($isSelf) {
            $this->redirect(url('login'));
            return;
        }

        $this->flash('success', 'Every session of "' . $username . '" was signed out.');
        $this->redirect(url('users'));
    }

    /** POST the "action" field onto the matching handler. */
    private function dispatch(): void
    {
        $action = $this->postString('action');

        switch ($action) {
            case 'create':
                $this->create();
                return;
            case 'role':
                $this->role();
                return;
            case 'password':
                $this->password();
                return;
            case 'active':
                $this->active();
                return;
            case 'revoke':
                $this->revoke();
                return;
        }

        $this->fail(
            400,
            'Unknown account action',
            'That account action is not recognised. Reload the users page and submit the form again.'
        );
    }

    /** Explain a rejected change and return to the account list. */
    private function reject(string $message): void
    {
        $this->flash('error', $message);
        $this->redirect(url('users'));
    }
}
