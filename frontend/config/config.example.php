<?php

/**
 * vmbackup web frontend - configuration TEMPLATE.
 *
 * This file is a template, not a working configuration. The __UPPER__ values
 * are substituted by deploy/install-web.sh, which installs the result as
 * /etc/vmbackup/web-config.php with the right ownership and mode.
 *
 * If you are installing by hand, copy this file, replace every placeholder, and
 * install it as:
 *
 *     install -o root -g apache -m 0640 web-config.php /etc/vmbackup/web-config.php
 *
 * The group must be the user PHP-FPM runs as (on Rocky Linux: apache), because
 * PHP reads this file and the API token file at runtime.
 *
 * Operator accounts are NOT stored here. They live in MariaDB; the first
 * administrator is created with:
 *
 *     php deploy/create-admin.php --username admin
 *
 * This file is never served by Apache: the document root is frontend/public and
 * this directory lives outside it.
 */

declare(strict_types=1);

return [

    // ----------------------------------------------------------- backend API
    // Loopback only; the backend is never exposed to the network.
    'api_base' => '__API_BASE__',

    // Shared token, read by PHP on every request and sent as X-API-Token.
    'api_token_file' => '__API_TOKEN_FILE__',

    // Seconds before a backend call is abandoned.
    'api_timeout' => 30,

    // -------------------------------------------------------------- database
    // MariaDB holds accounts, PHP sessions and the audit log.
    'database' => [
        'dsn'      => '__DB_DSN__',
        'user'     => '__DB_USER__',
        // The password itself is never stored in this file.
        'password_file' => '__DB_PASSWORD_FILE__',
        'timeout'  => 5,
    ],

    // --------------------------------------------------------------- sign-in
    'auth' => [
        // Providers are tried in order. Keep "local" first so that a directory
        // outage cannot lock every administrator out: local accounts work even
        // when the directory is unreachable.
        'providers' => ['local'],

        // Role given to a directory user whom no group matches. Never make this
        // "admin" — a misconfigured group mapping would then hand out admin.
        'default_role' => 'viewer',

        // Failed sign-ins before an account is temporarily locked.
        'max_attempts' => 5,
        'lockout_seconds' => 300,

        'session_name' => 'vmbackup_session',
        // Sign the user out after this many seconds without a request.
        'idle_timeout' => 1800,

        // ------------------------------------------------ Active Directory
        // Set 'providers' to ['local', 'ldap'] to enable.
        'ldap' => [
            'enabled' => false,

            // One or more servers; the first that answers wins.
            'hosts' => ['ldaps://dc01.example.local', 'ldaps://dc02.example.local'],
            'port' => 636,
            // ldaps | starttls | none. "none" sends passwords in clear text and
            // is refused unless allow_plaintext is set explicitly.
            'encryption' => 'ldaps',
            // Verify the directory's certificate. Point ca_file at your CA.
            // Active Directory normally uses an internal CA that is not in a
            // Linux trust store, and sends only its leaf certificate, so the
            // chain cannot be built from the handshake. Pinning the leaf in
            // ca_file does NOT work (it is not self-signed). Install the CA, or
            // accept tls_verify=false, which encrypts but does not authenticate
            // the server.
            'tls_verify' => true,
            'ca_file' => '',

            // Service account used to search the directory. Leave bind_dn empty
            // to have the authenticator bind as the user instead and read their
            // own groups — required for Active Directory, which refuses
            // anonymous searches. A service account is preferable when one is
            // available: it lets the directory administrator limit what this
            // application may read.
            'bind_dn' => '',
            'bind_password_file' => '',

            'base_dn' => 'DC=example,DC=local',
            // Active Directory uses sAMAccountName; OpenLDAP usually uses uid.
            // {username} is escaped before substitution.
            'user_filter' => '(&(objectClass=user)(sAMAccountName={username}))',

            // Where to look for groups. Empty means base_dn.
            'group_base_dn' => '',
            // Attribute on the user holding their groups. Active Directory
            // populates memberOf; OpenLDAP only does with the memberOf overlay,
            // in which case the membership search below is used instead.
            'group_attribute' => 'memberOf',
            // Which objects count as groups. The default matches Active
            // Directory's `group` plus OpenLDAP's groupOfNames,
            // groupOfUniqueNames and posixGroup. Narrow it only if your
            // directory has other group-like objects you do not want counted.
            'group_filter' => '(|(objectClass=group)(objectClass=groupOfNames)(objectClass=groupOfUniqueNames)(objectClass=posixGroup))',
            // Follow nested group membership (recursively for OpenLDAP, via the
            // AD "in chain" matching rule for Active Directory).
            'nested_groups' => true,

            'display_name_attribute' => 'displayName',
            'email_attribute' => 'mail',

            // Directory group => application role. Keys may be a full DN, an OU
            // path suffix, or just the CN - a CN only for a group inside
            // group_base_dn (else base_dn); a full DN is the precise choice,
            // above all for admin. When several groups match, the HIGHEST role
            // wins, so adding someone to a viewers group cannot demote an
            // administrator.
            'group_role_map' => [
                'CN=VMBackup-Admins,OU=Groups,DC=example,DC=local' => 'admin',
                'VMBackup-Operators' => 'operator',
                'VMBackup-Viewers'   => 'viewer',
            ],
        ],
    ],

    // ------------------------------------------------------------------- app
    'app' => [
        'name' => 'Bootfact Backup',

        // '' when Apache serves frontend/public as the document root.
        // '/vmbackup' when the app is served from an Alias under a sub-path.
        'base_path' => '',
    ],

    // ------------------------------------------------------------- support
    // The "Get support" page (top bar, every signed-in user). Empty means the
    // project's own; set one to send people somewhere of yours instead (https://).
    'support' => [
        'issues_url' => '',     // reporting a problem or asking for a feature ('' = the project's issues on GitHub)
        'email' => '',          // where a sealed support bundle is e-mailed ('' = support@bootfact.org)
        'feedback_email' => '', // the feedback form's address ('' = feedback@bootfact.org)
        'dropbox_url' => '',    // or uploaded, if there is ever an upload page
        'docs_url' => '',       // the guides and the knowledge base ('' = www.bootfact.org/kb/)
    ],
];
