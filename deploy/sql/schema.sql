-- vmbackup frontend schema (MariaDB 10.5+ / MySQL 8+)
--
-- The frontend keeps its own state here: operator accounts, directory-backed
-- accounts, PHP sessions and an audit trail. The Python backend's job history
-- stays in SQLite on purpose — it is owned by the daemon that writes it, and
-- giving the web tier a second writer to the same tables would buy nothing.
--
-- Apply with:
--   mysql --defaults-file=/etc/vmbackup/my.cnf vmbackup < deploy/sql/schema.sql

SET NAMES utf8mb4;

-- ---------------------------------------------------------------------------
-- Operators
-- ---------------------------------------------------------------------------
-- Local accounts are the break-glass path: they work when the directory is
-- unreachable. LDAP accounts have no password_hash at all, because the
-- directory remains the only authority for their credentials.
CREATE TABLE IF NOT EXISTS users (
    id             INT UNSIGNED NOT NULL AUTO_INCREMENT,
    username       VARCHAR(190) NOT NULL,
    auth_source    ENUM('local','ldap') NOT NULL DEFAULT 'local',
    password_hash  VARCHAR(255) NULL,
    role           ENUM('admin','operator','viewer') NOT NULL DEFAULT 'viewer',
    -- Where the current role came from, so the UI can say whether it is
    -- locally pinned or merely reflecting directory group membership.
    role_source    ENUM('local','ldap','default') NOT NULL DEFAULT 'default',
    display_name   VARCHAR(190) NULL,
    email          VARCHAR(190) NULL,
    -- The IANA zone this person reads times in (e.g. America/New_York). NULL
    -- until it is first set: detected from the browser at sign-in, changeable
    -- on the Profile page. Stored times stay UTC; this is display only.
    timezone       VARCHAR(64) NULL,
    is_active      TINYINT(1) NOT NULL DEFAULT 1,
    created_utc    DATETIME NOT NULL,
    updated_utc    DATETIME NOT NULL,
    last_login_utc DATETIME NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uq_users_username (username)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Added 2026-10-07. CREATE TABLE IF NOT EXISTS leaves an existing table as it
-- was, so a database made before then gets the column here; a no-op afterwards.
ALTER TABLE users ADD COLUMN IF NOT EXISTS timezone VARCHAR(64) NULL AFTER email;

-- ---------------------------------------------------------------------------
-- Sessions
-- ---------------------------------------------------------------------------
-- Session data lives here rather than in files so that a restart of php-fpm
-- (or a second web node) does not sign everybody out. user_id is denormalised
-- onto the row so an administrator can revoke a user's sessions in one UPDATE.
CREATE TABLE IF NOT EXISTS sessions (
    id            VARCHAR(128) NOT NULL,
    user_id       INT UNSIGNED NULL,
    data          MEDIUMBLOB NOT NULL,
    created_utc   DATETIME NOT NULL,
    last_seen_utc DATETIME NOT NULL,
    ip            VARCHAR(45) NULL,
    user_agent    VARCHAR(255) NULL,
    PRIMARY KEY (id),
    KEY idx_sessions_last_seen (last_seen_utc),
    KEY idx_sessions_user (user_id),
    CONSTRAINT fk_sessions_user FOREIGN KEY (user_id)
        REFERENCES users (id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ---------------------------------------------------------------------------
-- Audit trail
-- ---------------------------------------------------------------------------
-- Every state-changing action and every authentication attempt is recorded.
-- username is duplicated alongside user_id so the trail survives the deletion
-- of an account — the whole point of an audit log is that it cannot be
-- rewritten by later housekeeping.
CREATE TABLE IF NOT EXISTS audit_log (
    id          BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    ts_utc      DATETIME(3) NOT NULL,
    user_id     INT UNSIGNED NULL,
    username    VARCHAR(190) NULL,
    auth_source ENUM('local','ldap','system') NOT NULL DEFAULT 'system',
    action      VARCHAR(64) NOT NULL,
    target      VARCHAR(255) NULL,
    detail      TEXT NULL,
    ip          VARCHAR(45) NULL,
    outcome     ENUM('success','failure') NOT NULL DEFAULT 'success',
    PRIMARY KEY (id),
    KEY idx_audit_ts (ts_utc),
    KEY idx_audit_username (username),
    KEY idx_audit_action (action),
    KEY idx_audit_outcome (outcome),
    CONSTRAINT fk_audit_user FOREIGN KEY (user_id)
        REFERENCES users (id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ---------------------------------------------------------------------------
-- Login attempts
-- ---------------------------------------------------------------------------
-- Kept separate from audit_log because throttling queries it by
-- (username, window) on every sign-in, and because it is pruned aggressively.
CREATE TABLE IF NOT EXISTS login_attempts (
    id       BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    ts_utc   DATETIME NOT NULL,
    username VARCHAR(190) NOT NULL,
    ip       VARCHAR(45) NULL,
    success  TINYINT(1) NOT NULL,
    reason   VARCHAR(64) NULL,
    PRIMARY KEY (id),
    KEY idx_attempts_user_ts (username, ts_utc),
    KEY idx_attempts_ip_ts (ip, ts_utc)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
