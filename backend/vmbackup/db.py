"""SQLite persistence for job history.

A single connection guarded by a re-entrant lock is used rather than a pool.
The workload is tiny — one worker writing progress and a handful of reads from
the API — and SQLite in WAL mode handles that comfortably. Keeping one
connection also means the schema is created exactly once, in one place.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import threading
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

from .errors import ConfigError
from .util import utcnow_iso

TERMINAL_STATUSES = ("success", "failed", "cancelled")

#: A job in one of these states is still occupying its VM: either the worker is
#: copying it, or it is waiting its turn. Both must block a second backup of the
#: same machine — a queued job would otherwise run immediately after the first
#: and take a second snapshot for no reason.
ACTIVE_STATUSES = ("queued", "running")

#: The image was pruned by `backup.retention_keep_last`. Expected, and the only
#: removal that happens without a person deciding it.
REMOVAL_RETENTION = "retention"

#: A person deleted it, from the UI or the CLI.
REMOVAL_OPERATOR = "operator"

#: Where the chosen storage target lives in the `settings` table. It is runtime
#: state rather than configuration: the operator picks a share, the appliance
#: mounts it, and a reboot must bring it back without a config edit.
STORAGE_TARGET_KEY = "storage.target"

JOB_COLUMNS = (
    "id",
    "vm",
    "moid",
    "status",
    "created_utc",
    "started_utc",
    "finished_utc",
    "snapshot_name",
    "verify",
    "percent",
    "bytes_done",
    "bytes_total",
    "error",
    "backup_type",
    "trigger",
    "vm_config_status",
    "vm_config_dir",
    "vm_config_bytes",
    "vm_config_error",
    "guest_agent_status",
    "guest_agent_detail",
    "kind",
)

DISK_COLUMNS = (
    "job_id",
    "disk_key",
    "label",
    "source_vmdk",
    "image",
    "size_bytes",
    # The column is named for the hash it was introduced with. It holds whatever
    # algorithm `hash_kind` names, so the API exposes it as `digest`.
    "sha256",
    "status",
    "error",
    "disk_order",
    "backup_type",
    "parent_image",
    "change_id",
    "changed_bytes",
    "extents_file",
    "hash_kind",
    "removed_utc",
    "removed_reason",
    "removed_by",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id            TEXT PRIMARY KEY,
    vm            TEXT NOT NULL,
    moid          TEXT,
    status        TEXT NOT NULL,
    created_utc   TEXT NOT NULL,
    started_utc   TEXT,
    finished_utc  TEXT,
    snapshot_name TEXT,
    verify        INTEGER NOT NULL DEFAULT 1,
    percent       REAL NOT NULL DEFAULT 0,
    bytes_done    INTEGER NOT NULL DEFAULT 0,
    bytes_total   INTEGER NOT NULL DEFAULT 0,
    error         TEXT,
    -- 'full' or 'incremental' at the job level; individual disks can differ if
    -- an incremental had to fall back.
    backup_type   TEXT NOT NULL DEFAULT 'full',
    -- 'manual' or 'schedule'
    trigger       TEXT NOT NULL DEFAULT 'manual',
    -- Whether the VM's own definition (.vmx/.nvram/descriptors) was captured.
    -- 'success', 'partial', 'failed', 'skipped', or NULL on older rows.
    vm_config_status TEXT,
    vm_config_dir    TEXT,
    vm_config_bytes  INTEGER,
    vm_config_error  TEXT,
    -- What the guest's agent was doing when this image was captured:
    -- 'answering', 'silent' (the guest was up and nothing answered, so no boot
    -- check can ever pass) or 'unasked' (the guest was not running). NULL on
    -- rows written before this was recorded, which is not a claim about the
    -- image. See vmbackup/guestagent.py.
    guest_agent_status TEXT,
    guest_agent_detail TEXT,
    -- 'backup' or 'restore'. Both are jobs: same queue, same log, same history.
    kind             TEXT NOT NULL DEFAULT 'backup'
);

CREATE TABLE IF NOT EXISTS job_disks (
    job_id     TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    disk_key   TEXT NOT NULL,
    label      TEXT,
    source_vmdk TEXT,
    image      TEXT,
    size_bytes INTEGER,
    sha256     TEXT,
    status     TEXT NOT NULL DEFAULT 'pending',
    error      TEXT,
    disk_order INTEGER NOT NULL DEFAULT 0,
    -- Chain bookkeeping: a full starts a chain, an incremental points at the
    -- image it must be applied on top of.
    backup_type   TEXT NOT NULL DEFAULT 'full',
    parent_image  TEXT,
    -- vSphere changeId of the disk state captured by this image. The "from"
    -- point for the next incremental. Survives deletion of its snapshot.
    change_id     TEXT,
    changed_bytes INTEGER,
    extents_file  TEXT,
    hash_kind     TEXT,
    -- Why this image is no longer on disk, and who decided. NULL means it was
    -- never deliberately removed, which is the only case where a missing file
    -- is a fault rather than an expected consequence.
    removed_utc   TEXT,
    -- 'retention' or 'operator'. Absent with removed_utc set would mean a
    -- removal nobody can account for, so both are written together.
    removed_reason TEXT,
    removed_by    TEXT,
    PRIMARY KEY (job_id, disk_key)
);

-- One schedule per VM. See docs/BACKUP-MODES.md.
CREATE TABLE IF NOT EXISTS schedules (
    vm             TEXT PRIMARY KEY,
    enabled        INTEGER NOT NULL DEFAULT 1,
    time_of_day    TEXT NOT NULL DEFAULT '02:00',
    days           TEXT NOT NULL DEFAULT 'mon,tue,wed,thu,fri,sat,sun',
    full_on        TEXT NOT NULL DEFAULT 'sun',
    full_every_days INTEGER NOT NULL DEFAULT 0,
    timezone       TEXT NOT NULL DEFAULT '',
    disks          TEXT NOT NULL DEFAULT '',
    verify         INTEGER NOT NULL DEFAULT 1,
    -- The agent that captures this VM, or '' for this appliance. A schedule
    -- with an agent fires a `capture` job to it instead of a local backup.
    agent          TEXT NOT NULL DEFAULT '',
    -- Whether its site's nightly offsite job copies this VM; 1 unless an
    -- operator unticked it on the Schedules page.
    offsite        INTEGER NOT NULL DEFAULT 1,
    last_run_utc   TEXT,
    last_job_id    TEXT,
    last_status    TEXT,
    last_full_utc  TEXT,
    created_utc    TEXT NOT NULL,
    updated_utc    TEXT NOT NULL
);

-- The parameters of a restore job. A backup job's inputs are its VM and disks,
-- which the engine can re-derive from the live endpoint; a restore's are not,
-- so they have to be stored rather than held in memory as pending requests.
CREATE TABLE IF NOT EXISTS restore_jobs (
    job_id        TEXT PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
    output_dir    TEXT NOT NULL,
    -- A job id or an RFC 3339 timestamp; NULL means "the newest backup".
    at_point      TEXT,
    disks         TEXT,
    verify        INTEGER NOT NULL DEFAULT 1,
    with_config   INTEGER NOT NULL DEFAULT 1,
    datastore     TEXT,
    datastore_dir TEXT,
    attach        INTEGER NOT NULL DEFAULT 0,
    upload        INTEGER NOT NULL DEFAULT 0,
    no_native     INTEGER NOT NULL DEFAULT 0,
    -- Register a *new* VM from the captured definition under this name.
    new_vm        TEXT,
    new_vm_folder TEXT,
    new_vm_resource_pool TEXT,
    power_on      INTEGER NOT NULL DEFAULT 0,
    -- How the images reached the datastore ('vddk' or 'upload'), and the
    -- JSON summary of what happened, so the UI can report the outcome without
    -- re-reading the log file.
    method        TEXT,
    result        TEXT
);

-- One row per integrity scrub of the stored repository (docs/VERIFICATION.md).
-- Kept as history rather than a single mutable row: the question an operator
-- actually asks is "has it been clean every night this week?", and a scrub that
-- has just started failing is only visible against a run of passes.
--
-- A row is written when the scrub *starts*, with status 'running'. That is what
-- makes a scrub killed by a reboot visible: the row is still 'running' with no
-- finish time, and the next start marks it failed rather than pretending the
-- repository was never due.
CREATE TABLE IF NOT EXISTS scrubs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    status         TEXT NOT NULL,
    started_utc    TEXT NOT NULL,
    finished_utc   TEXT,
    seconds        REAL,
    checked        INTEGER NOT NULL DEFAULT 0,
    problems       INTEGER NOT NULL DEFAULT 0,
    -- JSON. counts is {status: how many}; problem_images is a bounded list of
    -- the failures, because "3 images are wrong" is not actionable without
    -- knowing which three.
    counts         TEXT,
    problem_images TEXT,
    -- Whether the run covered every image or only the newest N.
    limited        INTEGER NOT NULL DEFAULT 0,
    -- 'schedule' for the timer, 'cli' for `vmbackup verify`, 'api' otherwise.
    actor          TEXT NOT NULL DEFAULT 'schedule',
    error          TEXT
);

-- The notification outbox (docs/NOTIFICATIONS.md). One row per (event, subject,
-- transport), because the transports fail independently: a broken webhook must
-- not cause the mail to be sent twice, and vice versa.
--
-- Persisted rather than kept in memory so a restart does not lose an alert that
-- has already been decided on, and so "did the appliance tell anybody?" is a
-- question with an answer that survives the process.
CREATE TABLE IF NOT EXISTS notifications (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    -- 'job_failed', 'job_cancelled', 'scrub_problems', 'digest', 'test'.
    event            TEXT NOT NULL,
    -- The job id, scrub id, or date. With `event` and `transport` it makes the
    -- row unique, which is what stops a poll that runs every minute from
    -- re-sending the same failure.
    subject_id       TEXT,
    vm               TEXT,
    transport        TEXT NOT NULL,
    subject          TEXT NOT NULL,
    body             TEXT NOT NULL,
    created_utc      TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'pending',
    attempts         INTEGER NOT NULL DEFAULT 0,
    -- Set on failure; the row is not retried before this instant.
    next_attempt_utc TEXT,
    last_error       TEXT,
    sent_utc         TEXT
);

-- Appliance bookkeeping that does not deserve a table of its own. First user:
-- the point from which job outcomes are notified, so enabling notifications does
-- not replay every failure in the history.
-- The erasure register (TODO 4b, 2026-10-22): a request to erase a person's data,
-- the machines that held it and when it was erased on the live systems. No
-- personal data: `reference` is the requester's own case number. Kept so a
-- restore of a backup from before the erasure can say so, and so "when is it gone
-- from every backup" has an answer (vmbackup.erasures).
CREATE TABLE IF NOT EXISTS erasures (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    reference   TEXT NOT NULL,
    -- JSON list of {"site": ..., "vm": ...}
    machines    TEXT NOT NULL,
    erased_utc  TEXT NOT NULL,
    note        TEXT NOT NULL DEFAULT '',
    created_by  TEXT NOT NULL DEFAULT '',
    created_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key         TEXT PRIMARY KEY,
    value       TEXT,
    updated_utc TEXT NOT NULL
);

-- Per-VM retention overrides. `backup.retention_keep_last` is one number for the
-- whole appliance, and one number cannot suit both a domain controller that has
-- to keep a month of history and a test box that needs two runs. A row here
-- replaces the configured value for that one VM. No row means "inherit", so the
-- global setting still governs every VM nobody has said anything about; 0 means
-- "keep everything for this VM", which is how the domain controller is exempted
-- while everything else is trimmed.
CREATE TABLE IF NOT EXISTS retention_overrides (
    vm          TEXT PRIMARY KEY,
    keep_last   INTEGER NOT NULL,
    updated_utc TEXT NOT NULL
);

-- Retention for the agents' VMs, from the Retention page (TODO P26). `vm` ''
-- is the site's default; a VM's row replaces it for that VM. No row at all: the
-- agent's own default. Sent with every capture to an agent that declares
-- capabilities.retention; `retention_overrides` above is the manager's own path.
CREATE TABLE IF NOT EXISTS site_retention (
    site        TEXT NOT NULL,
    vm          TEXT NOT NULL DEFAULT '',
    keep        INTEGER NOT NULL,
    weekly      INTEGER NOT NULL DEFAULT 0,
    monthly     INTEGER NOT NULL DEFAULT 0,
    updated_utc TEXT NOT NULL,
    PRIMARY KEY (site, vm)
);

-- Folders the orphan scan moved out of the way. The move is a rename inside a
-- datastore, and the datastore browser does not report a folder once it is empty
-- (measured: the live probe vanished from SearchDatastoreSubFolders), so this
-- table *is* the list of what is quarantined. It also carries the who and when
-- that a destructive action needs to be answerable for.
CREATE TABLE IF NOT EXISTS quarantine (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    datastore       TEXT NOT NULL,
    source_folder   TEXT NOT NULL,
    quarantine_path TEXT NOT NULL,
    moved_utc       TEXT NOT NULL,
    moved_by        TEXT,
    -- Apparent bytes and file count as the datastore reported them before the
    -- move, so the page can size a quarantine without re-walking it.
    bytes           INTEGER NOT NULL DEFAULT 0,
    files           INTEGER NOT NULL DEFAULT 0,
    purged_utc      TEXT,
    purged_by       TEXT
);

-- A temporary snapshot this appliance took and did not manage to remove.
--
-- One row per VM, and it is *current state*, not a log: the row exists while a
-- leftover is believed to be there, and goes when a scan or a later run finds it
-- gone. What a failed run leaves behind is invisible until the next run refuses,
-- which can be a day later — this is what makes it visible in the meantime.
CREATE TABLE IF NOT EXISTS orphan_snapshots (
    vm             TEXT PRIMARY KEY,
    snapshot       TEXT NOT NULL,
    first_seen_utc TEXT NOT NULL,
    last_seen_utc  TEXT NOT NULL,
    -- How it was noticed: 'teardown' (a run could not remove its own snapshot),
    -- 'refused' (a run would not start because one was there) or 'scan' (a live
    -- walk of the inventory).
    source         TEXT NOT NULL,
    detail         TEXT
);

-- One row per boot verification: the newest backup of a VM restored into a
-- throwaway VM, powered on with no network, and watched for evidence that
-- something inside came up.
--
-- The verdict is three-valued on purpose. `passed` means the guest answered,
-- `failed` means it did not when it should have, and `inconclusive` means nothing
-- inside could be asked — a guest with no VMware Tools looks identical to a guest
-- that did not boot, and calling that either way would be a lie.
CREATE TABLE IF NOT EXISTS bootchecks (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    vm            TEXT NOT NULL,
    at_job        TEXT,
    started_utc   TEXT NOT NULL,
    finished_utc  TEXT,
    status        TEXT NOT NULL,
    --: The words a human reads, e.g. "tools running, guest running, up 41s".
    evidence      TEXT,
    --: The VM left behind on purpose, for the console, when the check failed.
    kept_vm       TEXT,
    datastore     TEXT,
    seconds       REAL,
    actor         TEXT NOT NULL DEFAULT 'cli',
    error         TEXT,
    --: The job that ran it, when there was one. A check started from the web
    --: interface has a log and a progress page; a check started from the CLI does
    --: not, and NULL is the honest answer for that.
    job_id        TEXT,
    --: The throwaway VM this check registered. Recorded when the check starts,
    --: because a check killed between registering and cleaning up leaves that VM
    --: behind — and without its name nothing could ever find it.
    throwaway     TEXT,
    --: When a look established that an interrupted check left no VM behind.
    leftovers_cleared_utc TEXT
);

CREATE INDEX IF NOT EXISTS idx_bootchecks_vm
    ON bootchecks(vm, started_utc DESC);

-- One row per attempt to write the appliance's own bundle. The scrubs table is
-- the precedent: a run is recorded when it *starts*, so one killed by a restart
-- is visible as still-running and the next start marks it failed rather than
-- pretending the schedule was never due.
-- A remote site: another estate, or another city, that backs up its own
-- hypervisor into its own repository and reports *facts* to this appliance. The
-- bytes never travel, so everything here is what that site said about itself,
-- with the time it said it. The whole report is kept as JSON as well, so a new
-- figure does not need a schema change and the appliance shows the site's own
-- numbers rather than recomputing something it cannot see.
CREATE TABLE IF NOT EXISTS sites (
    name            TEXT PRIMARY KEY,
    last_report_utc TEXT NOT NULL,
    agent_version   TEXT,
    hypervisor      TEXT,
    vms             INTEGER NOT NULL DEFAULT 0,
    runs            INTEGER NOT NULL DEFAULT 0,
    stored_bytes    INTEGER NOT NULL DEFAULT 0,
    free_bytes      INTEGER NOT NULL DEFAULT 0,
    total_bytes     INTEGER NOT NULL DEFAULT 0,
    last_error      TEXT,
    payload         TEXT,
    -- The registry half (docs/MANAGER-AGENT.md). `last_report_utc` above is
    -- already the heartbeat: a report arrives on a schedule the manager can hold
    -- the site to, so a second liveness channel would only be a second thing to
    -- keep in step. What is added is the identity the agent claims, the protocol
    -- version it speaks and the capabilities it declares — each stored as it said
    -- it, so a newer agent's block is kept even where this manager cannot read
    -- all of it.
    first_seen_utc   TEXT,
    protocol_version INTEGER,
    identity         TEXT,
    capabilities     TEXT
);

-- Work handed to a remote agent (docs/MANAGER-AGENT.md). Deliberately its own
-- table rather than columns on `jobs`: that table's guarantees are built around
-- a single local worker and one job per VM, and the invariants of a local queue
-- are not the invariants of work that another machine owns. `payload` is the
-- document as sent, so what was asked is a record rather than a reconstruction.
CREATE TABLE IF NOT EXISTS dispatches (
    id            TEXT PRIMARY KEY,
    agent         TEXT NOT NULL,
    kind          TEXT NOT NULL,
    vm            TEXT NOT NULL,
    created_utc   TEXT NOT NULL,
    delivered_utc TEXT,
    attempts      INTEGER NOT NULL DEFAULT 0,
    -- queued, offered, then whatever the agent's result said. `lost` and
    -- `expired` are deliberately not failures: they describe what this manager
    -- knows, not what happened on the far side.
    state         TEXT NOT NULL,
    result_status TEXT,
    evidence      TEXT,
    detail        TEXT,
    finished_utc  TEXT,
    error         TEXT,
    payload       TEXT,
    -- What a running job last said about itself. A separate set of columns from
    -- the result on purpose: progress is overwritten as often as the agent cares
    -- to speak, while the result is written once and then immutable.
    progress         TEXT,
    progress_percent INTEGER,
    progress_utc     TEXT,
    -- The result's metrics as JSON (vmbackup.outcome reads what a capture
    -- skipped and what it only noted); NULL for results recorded before P4.
    metrics          TEXT
);

-- What the operator declared a site's storage should be (docs/MANAGER-AGENT.md).
-- One row per declaration, so the history *is* the audit: the newest row is what
-- was asked for and every earlier row is what was asked before. Kept apart from
-- `sites`, which holds what an agent *reported*: "declared" and "in effect" are
-- two different claims, and showing them side by side is the whole point.
-- A site's production hours (docs/BACKUP-WINDOWS.md): the operator's statement of
-- when the site is busy, in its own time zone. `production` is JSON, one range
-- per weekday ({"mon": "07:00-19:00", "sat": "", ...}); the backup window is the rest.
CREATE TABLE IF NOT EXISTS site_windows (
    site         TEXT PRIMARY KEY,
    timezone     TEXT NOT NULL,
    production   TEXT NOT NULL,
    updated_utc  TEXT NOT NULL,
    updated_by   TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS site_storage (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    site         TEXT NOT NULL,
    nas          TEXT NOT NULL,
    mount        TEXT NOT NULL,
    root         TEXT NOT NULL,
    declared_utc TEXT NOT NULL,
    declared_by  TEXT NOT NULL DEFAULT '',
    -- The dispatched job that carries the intent, so a result can be attached to
    -- the declaration that asked for it rather than to whichever one is newest.
    job_id       TEXT,
    -- declared, then confirmed or failed once the agent has answered.
    state        TEXT NOT NULL,
    detail       TEXT,
    finished_utc TEXT
);

CREATE INDEX IF NOT EXISTS idx_site_storage_site
    ON site_storage (site, declared_utc DESC, id DESC);

CREATE TABLE IF NOT EXISTS appliance_backups (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    due_utc      TEXT,
    started_utc  TEXT NOT NULL,
    finished_utc TEXT,
    status       TEXT NOT NULL,
    path         TEXT,
    bytes        INTEGER NOT NULL DEFAULT 0,
    files        INTEGER NOT NULL DEFAULT 0,
    actor        TEXT NOT NULL DEFAULT 'schedule',
    error        TEXT
);

CREATE INDEX IF NOT EXISTS idx_appliance_backups_started
    ON appliance_backups(started_utc DESC);

-- Files an administrator allowed after a restore desk's check showed them genuine
-- Microsoft files (ClamAV's generic rules misfire on them). Sent to the desks with
-- each fetch; they become a hash allow-list there - that exact file, nothing else.
-- A row is never deleted: removing an allowance stamps it, so who allowed what,
-- and who took it back, stays answerable.
CREATE TABLE IF NOT EXISTS scan_allowlist (
    sha256      TEXT PRIMARY KEY,
    bytes       INTEGER NOT NULL,
    name        TEXT NOT NULL,
    signature   TEXT,
    signer      TEXT,
    site        TEXT,
    vm          TEXT,
    path        TEXT,
    allowed_utc TEXT NOT NULL,
    allowed_by  TEXT NOT NULL,
    reason      TEXT,
    removed_utc TEXT,
    removed_by  TEXT
);

-- Operators' tunnel keys for the restore desks (vmbackup-desk-access): public
-- halves only; a private key the manager generates is handed out once and never
-- kept. A row is never deleted: revoking or retiring stamps it, so who could reach
-- which desk, and when, stays answerable. A key is sent to its desk while it is
-- neither revoked nor past retires_utc (set when it is rotated: a grace period,
-- cut short by its replacement's first use).
-- An administrator's word on a site's lifecycle (vmbackup.lifecycle): frozen,
-- active again, or retired (deleted). One row per decision, so the history is
-- the audit; the newest row for a site is in force. A site with no row is active.
CREATE TABLE IF NOT EXISTS site_lifecycle (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    site        TEXT NOT NULL,
    state       TEXT NOT NULL,
    reason      TEXT NOT NULL DEFAULT '',
    decided_by  TEXT NOT NULL,
    decided_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS desk_keys (
    desk          TEXT NOT NULL,
    key_id        TEXT NOT NULL,
    operator      TEXT NOT NULL,
    public_key    TEXT NOT NULL,
    fingerprint   TEXT NOT NULL,
    origin        TEXT NOT NULL,
    created_utc   TEXT NOT NULL,
    created_by    TEXT NOT NULL,
    replaces      TEXT,
    retires_utc   TEXT,
    revoked_utc   TEXT,
    revoked_by    TEXT,
    revoke_reason TEXT,
    last_used_utc TEXT,
    PRIMARY KEY (desk, key_id)
);
CREATE INDEX IF NOT EXISTS idx_jobs_created ON jobs(created_utc DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_vm      ON jobs(vm);
CREATE INDEX IF NOT EXISTS idx_jobs_status  ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_disks_job    ON job_disks(job_id, disk_order);
CREATE INDEX IF NOT EXISTS idx_disks_image  ON job_disks(image);
CREATE INDEX IF NOT EXISTS idx_scrubs_started ON scrubs(started_utc DESC);
CREATE INDEX IF NOT EXISTS idx_notify_ready   ON notifications(status, next_attempt_utc);
-- One notification per event per subject per transport. The WHERE clause is what
-- allows the digest and test rows, which have no subject, to coexist.
CREATE UNIQUE INDEX IF NOT EXISTS idx_notify_dedup
    ON notifications(event, transport, subject_id) WHERE subject_id IS NOT NULL;
"""

#: Indexes that depend on a migrated column, so they can only be created after
#: `_apply_migrations` has run. Putting them in SCHEMA would break every
#: existing database: the script is executed as one unit, and the missing
#: column aborts it before the migration can add it.
POST_MIGRATION_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_jobs_kind ON jobs(kind)",
)

#: Columns added after the first release. Existing databases are upgraded in
#: place, because the appliance will already have job history worth keeping.
MIGRATIONS = (
    ("schedules", "agent", "TEXT NOT NULL DEFAULT ''"),
    ("schedules", "offsite", "INTEGER NOT NULL DEFAULT 1"),
    ("jobs", "backup_type", "TEXT NOT NULL DEFAULT 'full'"),
    ("jobs", "trigger", "TEXT NOT NULL DEFAULT 'manual'"),
    ("job_disks", "backup_type", "TEXT NOT NULL DEFAULT 'full'"),
    ("job_disks", "parent_image", "TEXT"),
    ("job_disks", "change_id", "TEXT"),
    ("job_disks", "changed_bytes", "INTEGER"),
    ("job_disks", "extents_file", "TEXT"),
    # Which algorithm produced sha256. NULL on rows written before the
    # extent-aware digest existed, which means the sequential whole-file digest.
    ("job_disks", "hash_kind", "TEXT"),
    # The VM definition captured alongside the disks. Without it a backup can
    # only rebuild a *similar* VM, because the firmware, disk controller and NIC
    # model are choices the guest was installed against.
    ("jobs", "vm_config_status", "TEXT"),
    ("jobs", "vm_config_dir", "TEXT"),
    ("jobs", "vm_config_bytes", "INTEGER"),
    ("jobs", "vm_config_error", "TEXT"),
    # What the guest's agent was doing at capture. Without it a boot check has
    # to spend a restore to learn that nothing inside can answer, and will learn
    # it again every time.
    ("jobs", "guest_agent_status", "TEXT"),
    ("jobs", "guest_agent_detail", "TEXT"),
    # 'backup' or 'restore'. Rows written before restores became jobs are all
    # backups, which is exactly what the default says.
    ("jobs", "kind", "TEXT NOT NULL DEFAULT 'backup'"),
    # Removal provenance. Without these, a backup that retention pruned and one
    # that vanished are both simply "gone", which is the difference between
    # normal operation and something to investigate.
    ("job_disks", "removed_utc", "TEXT"),
    ("job_disks", "removed_reason", "TEXT"),
    ("job_disks", "removed_by", "TEXT"),
    # Space the image actually occupied, measured just before it was deleted.
    # The only moment it can be known. NULL on rows removed before this existed,
    # which the UI shows as a dash rather than as zero.
    ("job_disks", "removed_bytes", "INTEGER"),
    # When a scan last established that an interrupted restore left no VM behind
    #. Without it, every failed new-VM restore would be a permanent
    # suspicion: the job row never changes again, and nothing else can tell
    # "already checked, nothing there" from "nobody has looked".
    ("restore_jobs", "leftovers_cleared_utc", "TEXT"),
    # The new-VM options. A restore's parameters are persisted because the
    # worker rebuilds the request from the database, so a field that is not
    # stored here is silently dropped for every restore started through the API.
    ("restore_jobs", "new_vm", "TEXT"),
    ("restore_jobs", "new_vm_folder", "TEXT"),
    ("restore_jobs", "new_vm_resource_pool", "TEXT"),
    ("restore_jobs", "power_on", "INTEGER NOT NULL DEFAULT 0"),
    # The job a boot check belongs to, so the page can link to its log.
    ("bootchecks", "job_id", "TEXT"),
    # The throwaway a check registered, so a check that died can be cleaned up
    # after, and the mark that says somebody has already looked.
    ("bootchecks", "throwaway", "TEXT"),
    ("bootchecks", "leftovers_cleared_utc", "TEXT"),
    # The registry (docs/MANAGER-AGENT.md). An existing database has sites rows
    # from before agents had an identity, and those are the honest answer for
    # them: `first_seen_utc` is NULL because nobody recorded it, and the identity
    # is NULL because the report that arrived did not carry one — which reads as
    # "undeclared", not as "declared empty".
    ("sites", "first_seen_utc", "TEXT"),
    ("sites", "protocol_version", "INTEGER"),
    ("sites", "identity", "TEXT"),
    ("sites", "capabilities", "TEXT"),
    # Progress (docs/MANAGER-AGENT.md). NULL on every dispatch recorded before
    # agents could report progress, which reads as "it never said" rather than as
    # a job that reported nothing at any point.
    ("dispatches", "progress", "TEXT"),
    ("dispatches", "progress_percent", "INTEGER"),
    ("dispatches", "progress_utc", "TEXT"),
    # The result's metrics, so a success that skipped something is not
    # shown as plain success (vmbackup.outcome).
    ("dispatches", "metrics", "TEXT"),
    # How a scan allowance was granted (2026-10-23): "microsoft" (a desk verified
    # the file as genuine Microsoft, unchanged since signing) or "confirmed" (an
    # administrator confirmed a flagged file as the site's own, on purpose: a
    # scanner or tool they use). Rows from before were all Microsoft's.
    ("scan_allowlist", "kind", "TEXT NOT NULL DEFAULT 'microsoft'"),
)


def _has_history_schema(path: Path) -> bool:
    """Whether a file is a vmbackup history database.

    Read-only and best-effort: this is a guard rail, so failing to tell must not
    itself stop the appliance from starting.
    """
    try:
        if path.stat().st_size == 0:
            return False
    except OSError:
        return False

    try:
        probe = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
    except sqlite3.Error:
        return False

    try:
        row = probe.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'jobs'"
        ).fetchone()
        return row is not None
    except sqlite3.Error:
        # Not a SQLite database at all, or one we cannot read.
        return False
    finally:
        probe.close()


def _looks_like_a_database(path: Path) -> bool:
    """Whether the file could be *some* SQLite database, ours or not."""
    try:
        with open(path, "rb") as handle:
            return handle.read(16) == b"SQLite format 3\x00"
    except OSError:
        return False


class Database:
    def __init__(self, path: str, *, create: bool = True) -> None:
        """Open the history database.

        Deliberately strict about *where*. The installer creates the state
        directory and the daemon only ever opens the file inside it, because
        the alternative is worse than it sounds: creating the directory and the
        file on demand meant a typo in ``api.database`` produced an appliance
        that started cleanly, reported healthy, and had no history at all. That
        happened — ``/var/lib/vmwarebkp`` against ``/var/lib/vmbackup`` — and the
        empty database it created looked entirely legitimate.
        """
        resolved = Path(path).expanduser()
        parent = resolved.parent

        if not parent.is_dir():
            raise ConfigError(
                f"The directory for the history database does not exist: {parent}. "
                "Refusing to create it: a missing directory almost always means the "
                "configured path is wrong, and creating it would give you an "
                "appliance with an empty history that looks perfectly healthy. "
                "Create it (the installer does, mode 0750) or correct "
                "api.database."
            )

        existed = resolved.exists()

        if existed and _looks_like_a_database(resolved) and not _has_history_schema(
            resolved
        ):
            raise ConfigError(
                f"{resolved} is a SQLite database but not a vmbackup history "
                "database. Refusing to add the schema to somebody else's file; "
                "check api.database."
            )

        if not existed and create:
            # Another history database sitting right here means the *filename*
            # is wrong rather than the directory.
            siblings = [
                candidate
                for candidate in sorted(parent.glob("*.db"))
                if candidate != resolved and _has_history_schema(candidate)
            ]
            if siblings:
                raise ConfigError(
                    f"Refusing to create a new history database at {resolved}: "
                    f"{siblings[0]} in the same directory is already a vmbackup "
                    "history database. This is what a mistyped filename looks "
                    "like. Point api.database at the existing file, or remove it "
                    "if you really do mean to start over."
                )

        if not create and not existed:
            raise ConfigError(
                f"No history database at {resolved}. It was expected to exist."
            )

        self.path = str(resolved)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            self.path, check_same_thread=False, timeout=15.0
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=15000")
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._conn.commit()
            self._apply_migrations()
            for statement in POST_MIGRATION_INDEXES:
                try:
                    self._conn.execute(statement)
                except sqlite3.Error as exc:
                    print(f"vmbackup: could not create an index: {exc}", flush=True)
            self._conn.commit()

        if not existed:
            print(
                f"vmbackup: created a new history database at {self.path}. "
                "It is empty: if this is not a first run, the configured path is "
                "wrong.",
                file=sys.stderr,
                flush=True,
            )

    def _apply_migrations(self) -> None:
        """Add columns introduced after the first release.

        SQLite has no `ADD COLUMN IF NOT EXISTS`, so each one is checked
        against `PRAGMA table_info` first. Existing rows pick up the declared
        default, which is what makes an upgrade in place safe.
        """
        for table, column, declaration in MIGRATIONS:
            try:
                existing = {
                    row["name"]
                    for row in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
                }
            except sqlite3.Error:
                continue

            if not existing or column in existing:
                continue

            try:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
            except sqlite3.Error as exc:
                # Never let an upgrade failure stop the daemon from starting:
                # the old columns still work, the new feature degrades.
                print(f"vmbackup: could not add {table}.{column}: {exc}", flush=True)

        self._conn.commit()

    def snapshot(self, path: str) -> Dict[str, Any]:
        """Write a consistent copy of the history database (E3's defect).

        The database runs in WAL mode, so commits made since the last checkpoint
        live in the ``-wal`` file: copying the ``.db`` alone yields a file that is
        *valid and stale*, which is the worst kind of wrong — it opens cleanly
        and is missing today's jobs, schedules and notifications. Measured while
        building the E4 proof, where a copy taken for isolation turned out not to
        hold rows that had just been written.

        ``sqlite3.Connection.backup()`` is the supported way to copy a live
        database: it takes the locks it needs as it goes and cannot observe a
        half-committed state. Nothing here needs the writer to stop.

        The target is replaced wholesale, so the caller decides whether that is
        allowed (the CLI asks for ``--force``); SQLite cannot open a file that is
        not a database, so an existing one has to go first.
        """
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            target.unlink()
        except FileNotFoundError:
            pass
        destination = sqlite3.connect(str(target))
        try:
            with self._lock:
                self._conn.backup(destination)
            destination.commit()
        finally:
            destination.close()
        # The history is not a secret store, but it is history: same treatment as
        # the appliance's own bundle gives it.
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
        return {"path": str(target), "bytes": target.stat().st_size}

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- jobs --------------------------------------------------------------

    def create_job(
        self,
        *,
        job_id: str,
        vm: str,
        moid: Optional[str],
        status: str,
        verify: bool,
        bytes_total: int = 0,
        backup_type: str = "full",
        trigger: str = "manual",
        kind: str = "backup",
    ) -> Dict[str, Any]:
        created = utcnow_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO jobs
                    (id, vm, moid, status, created_utc, verify, bytes_total,
                     backup_type, trigger, kind)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    vm,
                    moid,
                    status,
                    created,
                    1 if verify else 0,
                    int(bytes_total),
                    backup_type if backup_type in ("full", "incremental") else "full",
                    trigger if trigger in ("manual", "schedule") else "manual",
                    kind if kind in ("backup", "restore", "bootcheck") else "backup",
                ),
            )
            self._conn.commit()
        job = self.get_job(job_id)
        assert job is not None
        return job

    def update_job(self, job_id: str, **fields: Any) -> None:
        allowed = {key: value for key, value in fields.items() if key in JOB_COLUMNS}
        if not allowed:
            return
        assignments = ", ".join(f"{key} = ?" for key in allowed)
        values = list(allowed.values())
        values.append(job_id)
        with self._lock:
            self._conn.execute(f"UPDATE jobs SET {assignments} WHERE id = ?", values)
            self._conn.commit()

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                return None
            disks = self._conn.execute(
                "SELECT * FROM job_disks WHERE job_id = ? ORDER BY disk_order, disk_key",
                (job_id,),
            ).fetchall()
            restore = None
            if _column(row, "kind") == "restore":
                restore = self._conn.execute(
                    "SELECT * FROM restore_jobs WHERE job_id = ?", (job_id,)
                ).fetchone()

        return _job_dict(row, disks, restore)

    def list_jobs(
        self,
        *,
        limit: int = 50,
        status: Optional[str] = None,
        vm: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        clauses = []
        params: List[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if vm:
            clauses.append("vm = ?")
            params.append(vm)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))

        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM jobs {where} ORDER BY created_utc DESC, rowid DESC LIMIT ?",
                params,
            ).fetchall()
            return [self._with_disks(row) for row in rows]

    def list_backups(
        self,
        *,
        vm: Optional[str] = None,
        limit: Optional[int] = 100,
    ) -> List[Dict[str, Any]]:
        """Jobs that produced at least one stored image, newest first.

        A job that failed before writing anything is *not* a backup and must not
        appear in the repository listing; a partially successful job is, because
        some of its images really are on disk.

        ``limit=None`` returns the whole retained history. The repository page
        sizes itself on it: the newest backup of a VM is the headline, but what
        that backup depends on, and what the VM still costs on disk, is a
        question about every image retained for it.
        """
        # A restore also writes job_disks rows, pointing at the image it rebuilt
        # in the staging area. Those are not backups and must not be listed,
        # totalled, or resolved as the base of a later incremental.
        clauses = [
            "jobs.kind = 'backup'",
            # "Has an image" is not the same as "has an image on disk". A row
            # whose image retention pruned still has the path recorded, so
            # without this the repository lists backups nobody can restore.
            "EXISTS (SELECT 1 FROM job_disks d WHERE d.job_id = jobs.id "
            "AND d.image IS NOT NULL AND d.removed_utc IS NULL)",
        ]
        params: List[Any] = []
        if vm:
            clauses.append("jobs.vm = ?")
            params.append(vm)

        # A negative LIMIT is SQLite's "no upper bound", which keeps this one
        # statement rather than two that could drift apart. (NULL is not
        # accepted there, it is a datatype mismatch.)
        params.append(-1 if limit is None else int(limit))

        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM jobs
                WHERE {' AND '.join(clauses)}
                ORDER BY created_utc DESC, rowid DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return [self._with_disks(row, only_with_image=True) for row in rows]

    def image_history(self) -> List[Dict[str, Any]]:
        """Every stored image this appliance has recorded, oldest run first.

        Deliberately unfiltered by VM: growth is a question about the repository
        as a whole, not about one machine. Each row carries the run's timestamp,
        the image path, and — when the image has left — when it went and how many
        bytes that freed, which is the only measurement of its cost that survives
        the file.

        Rows removed *without* a recorded size still come back, carrying zero,
        rather than being dropped: an under-count that is visible is better than
        history that quietly disagrees with the repository.
        """
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT j.created_utc, j.vm, d.image, d.removed_utc, d.removed_bytes
                  FROM job_disks d
                  JOIN jobs j ON j.id = d.job_id
                 WHERE j.kind = 'backup'
                   AND d.image IS NOT NULL
                 ORDER BY j.created_utc, d.disk_key
                """
            ).fetchall()

        return [dict(row) for row in rows]

    def latest_backups(self, *, vm: Optional[str] = None) -> List[Dict[str, Any]]:
        """One backup per VM: its newest that still has an image on disk.

        Picked in SQL rather than by taking the head of ``list_backups``, because
        the repository page shows one entry per VM and reads the whole history to
        fill in what each backup depends on: a VM whose last backup is a year old
        must still appear, which a "newest N rows" query cannot promise. Ties on
        `created_utc` break by rowid, exactly as ``list_backups`` orders.
        """
        clauses = ["jobs.kind = 'backup'"]
        params: List[Any] = []
        if vm:
            clauses.append("jobs.vm = ?")
            params.append(vm)

        has_image = (
            "EXISTS (SELECT 1 FROM job_disks d WHERE d.job_id = {alias}.id "
            "AND d.image IS NOT NULL AND d.removed_utc IS NULL)"
        )
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM jobs
                 WHERE {' AND '.join(clauses)}
                   AND id IN (
                     SELECT (
                       SELECT j2.id FROM jobs j2
                        WHERE j2.kind = 'backup'
                          AND j2.vm = names.vm
                          AND {has_image.format(alias='j2')}
                        ORDER BY j2.created_utc DESC, j2.rowid DESC
                        LIMIT 1
                     )
                       FROM (SELECT DISTINCT vm FROM jobs
                              WHERE kind = 'backup'
                                AND {has_image.format(alias='jobs')}) AS names
                   )
                 ORDER BY jobs.vm
                """,
                params,
            ).fetchall()
            return [self._with_disks(row, only_with_image=True) for row in rows]

    def _with_disks(self, row: sqlite3.Row, *, only_with_image: bool = False) -> Dict[str, Any]:
        clause = "AND image IS NOT NULL" if only_with_image else ""
        with self._lock:
            disks = self._conn.execute(
                f"""
                SELECT * FROM job_disks
                WHERE job_id = ? {clause}
                ORDER BY disk_order, disk_key
                """,
                (row["id"],),
            ).fetchall()
        return _job_dict(row, disks)

    # -- disks -------------------------------------------------------------

    def upsert_disk(
        self,
        job_id: str,
        *,
        disk_key: str,
        label: str = "",
        source_vmdk: str = "",
        image: Optional[str] = None,
        size_bytes: Optional[int] = None,
        sha256: Optional[str] = None,
        status: str = "pending",
        error: Optional[str] = None,
        disk_order: int = 0,
        backup_type: str = "full",
        parent_image: Optional[str] = None,
        change_id: Optional[str] = None,
        changed_bytes: Optional[int] = None,
        extents_file: Optional[str] = None,
        hash_kind: Optional[str] = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO job_disks
                    (job_id, disk_key, label, source_vmdk, image, size_bytes,
                     sha256, status, error, disk_order, backup_type,
                     parent_image, change_id, changed_bytes, extents_file,
                     hash_kind)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id, disk_key) DO UPDATE SET
                    label         = excluded.label,
                    source_vmdk   = excluded.source_vmdk,
                    image         = excluded.image,
                    size_bytes    = excluded.size_bytes,
                    sha256        = excluded.sha256,
                    status        = excluded.status,
                    error         = excluded.error,
                    disk_order    = excluded.disk_order,
                    backup_type   = excluded.backup_type,
                    -- Only overwrite chain metadata when the caller supplies
                    -- it, so a later progress update cannot erase a parent link.
                    parent_image  = COALESCE(excluded.parent_image, job_disks.parent_image),
                    change_id     = COALESCE(excluded.change_id, job_disks.change_id),
                    changed_bytes = COALESCE(excluded.changed_bytes, job_disks.changed_bytes),
                    extents_file  = COALESCE(excluded.extents_file, job_disks.extents_file),
                    hash_kind     = COALESCE(excluded.hash_kind, job_disks.hash_kind)
                """,
                (
                    job_id,
                    disk_key,
                    label,
                    source_vmdk,
                    image,
                    size_bytes,
                    sha256,
                    status,
                    error,
                    disk_order,
                    backup_type if backup_type in ("full", "incremental") else "full",
                    parent_image,
                    change_id,
                    changed_bytes,
                    extents_file,
                    hash_kind,
                ),
            )
            self._conn.commit()

    def update_disk(self, job_id: str, disk_key: str, **fields: Any) -> None:
        allowed = {key: value for key, value in fields.items() if key in DISK_COLUMNS}
        if not allowed:
            return
        assignments = ", ".join(f"{key} = ?" for key in allowed)
        values = list(allowed.values())
        values.extend([job_id, disk_key])
        with self._lock:
            self._conn.execute(
                f"UPDATE job_disks SET {assignments} WHERE job_id = ? AND disk_key = ?",
                values,
            )
            self._conn.commit()

    # -- backup chains -----------------------------------------------------

    def successful_images_for_vm(self, vm: str) -> Dict[str, Dict[str, Any]]:
        """Newest successfully stored image per disk key for this VM.

        This is what an incremental is based on: its `change_id` is the point
        the changed-block query is taken from, and its `image` is the file the
        delta must later be applied on top of.
        """
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT d.disk_key, d.image, d.change_id, d.backup_type,
                       d.size_bytes, d.sha256, j.id AS job_id, j.created_utc
                  FROM job_disks d
                  JOIN jobs j ON j.id = d.job_id
                 WHERE j.vm = ?
                   AND j.kind = 'backup'
                   AND d.status = 'success'
                   AND d.image IS NOT NULL
                   -- Never base a delta on an image that is no longer there.
                   AND d.removed_utc IS NULL
                 ORDER BY j.created_utc DESC, j.rowid DESC
                """,
                (vm,),
            ).fetchall()

        newest: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            # Rows arrive newest first, so the first hit per disk wins.
            newest.setdefault(row["disk_key"], dict(row))

        return newest

    def incremental_bases_for_vm(self, vm: str) -> Dict[str, Dict[str, Any]]:
        """:meth:`successful_images_for_vm`, with each base's chain checked on disk.

        A base whose chain is broken in the catalog, or any of whose files is
        gone, carries ``unusable`` (a sentence saying why), and the engine does a
        full instead of a delta nobody could restore. Checking the catalog alone
        is not enough: measured 2026-10-01, the catalog was restored from a
        snapshot that predated the deletion of the images it listed, and two
        incrementals were written on parents that no longer existed.
        """
        bases = self.successful_images_for_vm(vm)
        for base in bases.values():
            image = str(base.get("image") or "")
            chain = self.chain_for_image(image) if image else []
            if not chain:
                base["unusable"] = (
                    f"the chain behind {Path(image).name or 'the previous image'} is "
                    "broken in the catalog"
                )
                continue
            missing = [str(link["image"]) for link in chain
                       if not Path(str(link["image"])).is_file()]
            if missing:
                names = ", ".join(Path(m).name for m in missing[:3])
                more = f" and {len(missing) - 3} more" if len(missing) > 3 else ""
                base["unusable"] = (
                    f"{len(missing)} image(s) of the previous chain are missing on disk "
                    f"({names}{more})"
                )
        return bases

    def restorability(self, vm: str) -> Dict[str, Any]:
        """Can this VM be restored from what is on disk, and from when?

        Walks the VM's held backups newest first. A backup is restorable when, for
        every disk, the chain behind its image is intact in the catalog and every
        file of it exists. The newest one answers "is the VM protected?"; the
        first restorable one answers "what could I get back?".

        ``restorable`` is ``None`` when the question does not apply: the VM was
        never backed up, or its newest backup was handed to a site. It is
        ``False`` when backups were made but none can be restored — measured
        2026-10-01, when a catalog restored from snapshot listed images that had
        been deleted and two VMs showed "success" with nothing restorable behind it.
        """
        with self._lock:
            jobs = self._conn.execute(
                """
                SELECT j.id, j.created_utc FROM jobs j
                 WHERE j.vm = ? AND j.kind = 'backup' AND j.status = 'success'
                   AND EXISTS (SELECT 1 FROM job_disks d WHERE d.job_id = j.id
                                AND d.image IS NOT NULL AND d.removed_utc IS NULL)
                 ORDER BY j.created_utc DESC, j.rowid DESC
                """,
                (vm,),
            ).fetchall()
            ever = self._conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE vm = ? AND kind = 'backup' AND status = 'success'",
                (vm,),
            ).fetchone()[0]
            transferred = self._conn.execute(
                """
                SELECT 1 FROM job_disks d JOIN jobs j ON j.id = d.job_id
                 WHERE j.vm = ? AND j.kind = 'backup' AND d.removed_reason = 'transfer'
                 LIMIT 1
                """,
                (vm,),
            ).fetchone()

        result: Dict[str, Any] = {
            "restorable": None, "problem": "", "newest_job_id": None,
            "newest_utc": None, "restorable_job_id": None, "restorable_point_utc": None,
        }
        if not jobs:
            if ever and not transferred:
                result["restorable"] = False
                result["problem"] = "no backup is held: every stored image has been removed"
            return result

        result["newest_job_id"] = str(jobs[0]["id"])
        result["newest_utc"] = jobs[0]["created_utc"]
        for index, job in enumerate(jobs):
            problem = self._backup_restore_problem(str(job["id"]))
            if index == 0:
                result["problem"] = problem
            if not problem:
                result["restorable_job_id"] = str(job["id"])
                result["restorable_point_utc"] = job["created_utc"]
                break
        result["restorable"] = not result["problem"]
        return result

    def _backup_restore_problem(self, job_id: str) -> str:
        """"" when every disk of this backup restores from disk, else why not."""
        with self._lock:
            disks = self._conn.execute(
                """
                SELECT disk_key, image, removed_utc FROM job_disks
                 WHERE job_id = ? AND image IS NOT NULL
                """,
                (job_id,),
            ).fetchall()
        for disk in disks:
            if disk["removed_utc"]:
                return f"disk {disk['disk_key']}: its image has been removed"
            chain = self.chain_for_image(str(disk["image"]))
            if not chain:
                return f"disk {disk['disk_key']}: the chain behind it is broken in the catalog"
            missing = [str(link["image"]) for link in chain
                       if not Path(str(link["image"])).is_file()]
            if missing:
                return (f"disk {disk['disk_key']}: {len(missing)} image(s) of its chain are "
                        f"missing on disk ({Path(missing[0]).name})")
        return ""

    def chain_for_image(self, image: str) -> List[Dict[str, Any]]:
        """The full-to-delta chain ending at ``image``, oldest first.

        Walks the `parent_image` links backwards. Returns an empty list if the
        image is unknown or the chain is broken, which a caller must treat as
        "not restorable" rather than guessing.
        """
        with self._lock:
            row = self._conn.execute(
                """
                SELECT d.*, j.vm, j.id AS job_id, j.created_utc
                  FROM job_disks d
                  JOIN jobs j ON j.id = d.job_id
                 WHERE d.image = ?
                   AND j.kind = 'backup'
                   AND d.removed_utc IS NULL
                 LIMIT 1
                """,
                (image,),
            ).fetchone()

        if row is None:
            return []

        chain: List[Dict[str, Any]] = []
        seen = set()
        current = dict(row)

        while current is not None:
            image_path = current.get("image")
            if not image_path or image_path in seen:
                return []
            seen.add(image_path)
            chain.append(current)

            parent = current.get("parent_image")
            if not parent:
                break
            if (current.get("backup_type") or "full") == "full":
                # A full must not claim a parent; treat that as a broken chain.
                return []

            with self._lock:
                parent_row = self._conn.execute(
                    """
                    SELECT d.*, j.vm, j.id AS job_id, j.created_utc
                      FROM job_disks d
                      JOIN jobs j ON j.id = d.job_id
                     WHERE d.image = ?
                       AND j.kind = 'backup'
                       AND d.removed_utc IS NULL
                     LIMIT 1
                    """,
                    (parent,),
                ).fetchone()

            current = dict(parent_row) if parent_row is not None else None

        chain.reverse()

        # A usable chain has to start at a full.
        if not chain or (chain[0].get("backup_type") or "full") != "full":
            return []

        return chain

    # -- schedules ---------------------------------------------------------

    def get_schedule(self, vm: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM schedules WHERE vm = ? LIMIT 1", (vm,)
            ).fetchone()

        return dict(row) if row is not None else None

    def list_images_for_rehash(
        self, vm: Optional[str] = None, *, include_removed: bool = False
    ) -> List[Dict[str, Any]]:
        """Every stored image with its recorded digest.

        Includes rows whose ``hash_kind`` is NULL, which are images hashed with
        the sequential whole-file digest before the extent-aware one existed.

        Removed images are excluded by default — there is nothing left to hash.
        ``include_removed`` exists for verification, which reports them as
        removed rather than as missing.
        """
        sql = """
            SELECT d.job_id, d.disk_key, d.image, d.sha256, d.hash_kind, j.vm,
                   j.created_utc, d.removed_utc, d.removed_reason, d.removed_by
              FROM job_disks d
              JOIN jobs j ON j.id = d.job_id
             WHERE d.image IS NOT NULL
               AND j.kind = 'backup'
        """
        params: List[Any] = []
        if not include_removed:
            sql += " AND d.removed_utc IS NULL"
        if vm:
            sql += " AND j.vm = ?"
            params.append(vm)
        sql += " ORDER BY j.created_utc, d.disk_order"

        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()

        return [dict(row) for row in rows]

    def list_schedules(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM schedules ORDER BY vm"
            ).fetchall()

        return [dict(row) for row in rows]

    def upsert_schedule(self, vm: str, fields: Dict[str, Any]) -> Dict[str, Any]:
        now = utcnow_iso()
        existing = self.get_schedule(vm)

        values = {
            "vm": vm,
            "enabled": 1 if fields.get("enabled", True) else 0,
            "time_of_day": fields.get("time_of_day", "02:00"),
            "days": fields.get("days", "mon,tue,wed,thu,fri,sat,sun"),
            "full_on": fields.get("full_on", "sun"),
            "full_every_days": int(fields.get("full_every_days", 0) or 0),
            "timezone": fields.get("timezone", "") or "",
            "disks": fields.get("disks", "") or "",
            "verify": 1 if fields.get("verify", True) else 0,
            "agent": str(fields.get("agent", "") or "").strip(),
            "offsite": 1 if fields.get("offsite", True) else 0,
            "updated_utc": now,
        }

        with self._lock:
            if existing is None:
                # A caller that knows when the schedule really began — an import,
                # or a test reconstructing history — may say so. Monitoring
                # anchors "is this VM late?" to this instant, so it must be the
                # moment the schedule started and not the moment a row was
                # written. Left alone it is simply now.
                values["created_utc"] = fields.get("created_utc") or now
                columns = ", ".join(values)
                placeholders = ", ".join("?" for _ in values)
                self._conn.execute(
                    f"INSERT INTO schedules ({columns}) VALUES ({placeholders})",
                    list(values.values()),
                )
            else:
                assignments = ", ".join(f"{key} = ?" for key in values if key != "vm")
                params = [value for key, value in values.items() if key != "vm"]
                params.append(vm)
                self._conn.execute(
                    f"UPDATE schedules SET {assignments} WHERE vm = ?", params
                )
            self._conn.commit()

        schedule = self.get_schedule(vm)
        assert schedule is not None
        return schedule

    def delete_schedule(self, vm: str) -> bool:
        with self._lock:
            cursor = self._conn.execute("DELETE FROM schedules WHERE vm = ?", (vm,))
            self._conn.commit()

        return (cursor.rowcount or 0) > 0

    def record_schedule_run(
        self,
        vm: str,
        *,
        job_id: str,
        when: str,
        status: str,
        is_full: bool,
    ) -> None:
        """Remember that a schedule fired.

        `last_full_utc` is only advanced by a full, so the `full_every_days`
        cadence counts from the last full rather than the last run.
        """
        with self._lock:
            if is_full:
                self._conn.execute(
                    """
                    UPDATE schedules
                       SET last_run_utc = ?, last_job_id = ?, last_status = ?,
                           last_full_utc = ?, updated_utc = ?
                     WHERE vm = ?
                    """,
                    (when, job_id, status, when, utcnow_iso(), vm),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE schedules
                       SET last_run_utc = ?, last_job_id = ?, last_status = ?,
                           updated_utc = ?
                     WHERE vm = ?
                    """,
                    (when, job_id, status, utcnow_iso(), vm),
                )
            self._conn.commit()

    def settle_scheduled_capture(self, job_id: str, status: str, *, full_utc: str = "") -> int:
        """Record how a schedule's dispatched capture ended, from the agent's result.

        Matched on the job id the schedule recorded when it fired, so a capture
        sent by hand never rewrites a schedule's status, and a late result for an
        older run cannot overwrite a newer one. ``full_utc``, when the run reports
        itself a full, advances ``last_full_utc`` (never moves it back).
        """
        with self._lock:
            if full_utc:
                cursor = self._conn.execute(
                    "UPDATE schedules SET last_status = ?, updated_utc = ?, "
                    "last_full_utc = CASE WHEN last_full_utc IS NULL OR last_full_utc < ? "
                    "THEN ? ELSE last_full_utc END WHERE last_job_id = ?",
                    (status, utcnow_iso(), full_utc, full_utc, job_id),
                )
            else:
                cursor = self._conn.execute(
                    "UPDATE schedules SET last_status = ?, updated_utc = ? WHERE last_job_id = ?",
                    (status, utcnow_iso(), job_id),
                )
            self._conn.commit()
        return cursor.rowcount or 0

    def active_capture(self, agent: str, vm: str, *, since_utc: str = ""
                       ) -> Optional[Dict[str, Any]]:
        """A capture of this VM already handed to this agent and not yet settled.

        ``since_utc`` bounds how far back an unsettled one still counts: a job
        that was never delivered stays `queued` once its retries are spent, and
        without a bound it would stop the schedule from ever firing again.
        """
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM dispatches
                 WHERE agent = ? AND vm = ? AND kind = 'capture'
                   AND state IN ('queued', 'offered', 'claimed', 'running')
                   AND created_utc >= ?
                 ORDER BY created_utc DESC LIMIT 1
                """,
                (agent, vm, since_utc),
            ).fetchone()
        return dict(row) if row is not None else None

    def open_captures(self, agent: str, since_utc: str) -> int:
        """How many captures handed to this agent since ``since_utc`` are not yet
        settled: what a restore desk's scan waits for (vmbackup.scanwindow)."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) FROM dispatches
                 WHERE agent = ? AND kind = 'capture'
                   AND state IN ('queued', 'offered', 'claimed', 'running')
                   AND created_utc >= ?
                """,
                (agent, since_utc),
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def latest_capture_success(self, agent: str, vm: str) -> Optional[Dict[str, Any]]:
        """The newest capture of this VM that this agent reported as a success."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM dispatches
                 WHERE agent = ? AND vm = ? AND kind = 'capture' AND state = 'success'
                   AND finished_utc IS NOT NULL
                 ORDER BY finished_utc DESC LIMIT 1
                """,
                (agent, vm),
            ).fetchone()
        return dict(row) if row is not None else None

    def get_site_window(self, site: str) -> Optional[Dict[str, Any]]:
        """A site's production hours as stored, ``production`` decoded; None when not set."""
        with self._lock:
            row = self._conn.execute("SELECT * FROM site_windows WHERE site = ?", (site,)).fetchone()
        if row is None:
            return None
        stored = dict(row)
        try:
            stored["production"] = json.loads(stored.get("production") or "{}")
        except ValueError:
            stored["production"] = {}
        return stored

    def set_site_window(self, site: str, *, timezone_name: str, production: Dict[str, str],
                        updated_by: str = "") -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO site_windows (site, timezone, production, updated_utc, updated_by)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(site) DO UPDATE SET timezone = excluded.timezone,
                    production = excluded.production, updated_utc = excluded.updated_utc,
                    updated_by = excluded.updated_by
                """,
                (site, timezone_name, json.dumps(production, sort_keys=True), utcnow_iso(), updated_by),
            )
            self._conn.commit()

    def delete_site(self, name: str) -> bool:
        """Forget a deleted site's last report (its history stays in dispatches)."""
        with self._lock:
            cursor = self._conn.execute("DELETE FROM sites WHERE name = ?", (name,))
            self._conn.commit()
        return (cursor.rowcount or 0) > 0

    def lose_dispatch(self, job_id: str, *, detail: str, finished_utc: str) -> None:
        """Close a job the agent held when its site was deleted: ``lost`` - what
        happened on the far side is not known, and it is not counted as a failure."""
        with self._lock:
            self._conn.execute(
                """
                UPDATE dispatches
                   SET state = 'lost', detail = ?, finished_utc = ?
                 WHERE id = ? AND state IN ('offered', 'claimed', 'running')
                """,
                (detail, finished_utc, job_id),
            )
            self._conn.commit()

    def delete_site_window(self, site: str) -> bool:
        with self._lock:
            cursor = self._conn.execute("DELETE FROM site_windows WHERE site = ?", (site,))
            self._conn.commit()
        return (cursor.rowcount or 0) > 0

    def recent_dispatch(self, agent: str, kind: str, *, since_utc: str) -> Optional[Dict[str, Any]]:
        """The newest job of this kind sent to this agent since ``since_utc``, or None."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM dispatches WHERE agent = ? AND kind = ? AND created_utc >= ? "
                "ORDER BY created_utc DESC LIMIT 1",
                (agent, kind, since_utc),
            ).fetchone()
        return dict(row) if row is not None else None

    def recent_captures(self, agent: str, vm: str, *, limit: int = 10) -> List[Dict[str, Any]]:
        """This VM's newest successful captures on this agent, newest first."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM dispatches
                 WHERE agent = ? AND vm = ? AND kind = 'capture' AND state = 'success'
                   AND finished_utc IS NOT NULL
                 ORDER BY finished_utc DESC LIMIT ?
                """,
                (agent, vm, int(limit)),
            ).fetchall()
        return [dict(row) for row in rows]

    def latest_capture_successes(self, agent: str) -> Dict[str, Dict[str, Any]]:
        """The newest successful capture of each VM this agent reported, by VM name."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM dispatches
                 WHERE agent = ? AND kind = 'capture' AND state = 'success'
                   AND finished_utc IS NOT NULL
                 ORDER BY finished_utc
                """,
                (agent,),
            ).fetchall()
        return {str(row["vm"]): dict(row) for row in rows}

    def update_schedule_status(self, vm: str, status: str) -> None:
        """Record how a scheduled run ended, without moving last_run_utc."""
        with self._lock:
            self._conn.execute(
                "UPDATE schedules SET last_status = ?, updated_utc = ? WHERE vm = ?",
                (status, utcnow_iso(), vm),
            )
            self._conn.commit()

    def touch_schedule_run(self, vm: str, *, when: str) -> None:
        """Mark a schedule as fired without a job (used to skip a duplicate)."""
        with self._lock:
            self._conn.execute(
                "UPDATE schedules SET last_run_utc = ?, updated_utc = ? WHERE vm = ?",
                (when, utcnow_iso(), vm),
            )
            self._conn.commit()

    # -- integrity scrubs --------------------------------------------------

    def start_scrub(
        self,
        *,
        actor: str = "schedule",
        limited: int = 0,
        when: Optional[str] = None,
    ) -> int:
        """Open a scrub record with status 'running' and return its id.

        Written before any hashing starts, so a scrub that is killed leaves
        evidence rather than vanishing.
        """
        started = when or utcnow_iso()
        with self._lock:
            cursor = self._conn.execute(
                """
                INSERT INTO scrubs (status, started_utc, limited, actor)
                VALUES ('running', ?, ?, ?)
                """,
                (started, int(limited or 0), actor or "schedule"),
            )
            self._conn.commit()

        return int(cursor.lastrowid or 0)

    def finish_scrub(
        self,
        scrub_id: int,
        *,
        status: str,
        checked: int = 0,
        problems: int = 0,
        counts: Optional[Dict[str, int]] = None,
        problem_images: Optional[List[Dict[str, Any]]] = None,
        seconds: Optional[float] = None,
        error: Optional[str] = None,
        when: Optional[str] = None,
    ) -> None:
        """Close a scrub record with its outcome."""
        with self._lock:
            self._conn.execute(
                """
                UPDATE scrubs
                   SET status = ?, finished_utc = ?, seconds = ?, checked = ?,
                       problems = ?, counts = ?, problem_images = ?, error = ?
                 WHERE id = ?
                """,
                (
                    status,
                    when or utcnow_iso(),
                    seconds,
                    int(checked or 0),
                    int(problems or 0),
                    json.dumps(counts or {}),
                    json.dumps(problem_images or []),
                    error,
                    scrub_id,
                ),
            )
            self._conn.commit()

    def fail_orphan_scrubs(self, reason: str, *, when: Optional[str] = None) -> int:
        """Mark scrubs left 'running' by a previous process as failed.

        Called at startup. Without this a reboot mid-scrub leaves a row that
        looks like a scrub still in progress forever, and the staleness alarm
        never fires because "it is running".
        """
        finished = when or utcnow_iso()
        with self._lock:
            cursor = self._conn.execute(
                """
                UPDATE scrubs
                   SET status = 'failed', finished_utc = ?, error = ?
                 WHERE status = 'running'
                """,
                (finished, reason),
            )
            self._conn.commit()

        return cursor.rowcount or 0

    def count_stored_images(self) -> int:
        """How many images are actually there to verify.

        Used to decide whether a scrub is *owed*. An appliance with no backups
        yet has nothing to verify, so a missed scrub is not a fault and must not
        raise a staleness alarm on a fresh install. Removed images are excluded:
        there is no file left to check.
        """
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS n
                  FROM job_disks d
                  JOIN jobs j ON j.id = d.job_id
                 WHERE d.image IS NOT NULL
                   AND j.kind = 'backup'
                   AND d.removed_utc IS NULL
                """
            ).fetchone()

        return int(row["n"] or 0) if row is not None else 0

    def latest_scrub(self, *, limited: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """The most recent scrub record, running or finished.

        ``limited`` restricts the search to runs that covered a particular
        number of images (0 meaning the whole repository). The scheduler uses it
        to ask "has a sweep of the *required* size run?", so that a quick
        `verify --limit 5 --record` cannot satisfy a schedule that is supposed to
        check everything — a partial check quietly counting as a full one is the
        same "looks verified but is not" failure this feature exists to prevent.
        """
        sql = "SELECT * FROM scrubs"
        params: List[Any] = []
        if limited is not None:
            sql += " WHERE limited = ?"
            params.append(int(limited))
        sql += " ORDER BY started_utc DESC, id DESC LIMIT 1"

        with self._lock:
            row = self._conn.execute(sql, params).fetchone()

        return _scrub_dict(row) if row is not None else None

    def recent_scrubs(self, limit: int = 20) -> List[Dict[str, Any]]:
        """Recent scrub records, newest first."""
        count = max(1, int(limit or 1))
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM scrubs ORDER BY started_utc DESC, id DESC LIMIT ?",
                (count,),
            ).fetchall()

        return [_scrub_dict(row) for row in rows]

    # -- settings ----------------------------------------------------------

    def get_setting(self, key: str) -> Optional[str]:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            ).fetchone()

        return row["value"] if row is not None else None

    def set_setting(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO settings (key, value, updated_utc) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_utc = excluded.updated_utc
                """,
                (key, value, utcnow_iso()),
            )
            self._conn.commit()

    def delete_setting(self, key: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM settings WHERE key = ?", (key,))
            self._conn.commit()

    # -- the appliance's own backup -----------------------------------------

    def start_appliance_backup(
        self, *, due_utc: Optional[str] = None, actor: str = "schedule"
    ) -> int:
        with self._lock:
            cursor = self._conn.execute(
                """
                INSERT INTO appliance_backups (due_utc, started_utc, status, actor)
                VALUES (?, ?, 'running', ?)
                """,
                (due_utc, utcnow_iso(), actor),
            )
            self._conn.commit()
            return int(cursor.lastrowid)

    def finish_appliance_backup(
        self,
        entry_id: int,
        *,
        status: str,
        path: Optional[str] = None,
        bytes: int = 0,
        files: int = 0,
        error: Optional[str] = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE appliance_backups
                   SET finished_utc = ?, status = ?, path = ?, bytes = ?, files = ?,
                       error = ?
                 WHERE id = ?
                """,
                (utcnow_iso(), status, path, int(bytes), int(files), error, int(entry_id)),
            )
            self._conn.commit()

    def recent_appliance_backups(self, limit: int = 30) -> List[Dict[str, Any]]:
        """The newest runs of the manager's own backup, failed ones too."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM appliance_backups ORDER BY started_utc DESC, id DESC LIMIT ?",
                (max(1, int(limit or 1)),),
            ).fetchall()
        return [dict(row) for row in rows]

    def latest_appliance_backup(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM appliance_backups ORDER BY started_utc DESC, id DESC LIMIT 1"
            ).fetchone()
        return dict(row) if row is not None else None

    def record_site_report(self, name: str, report: Dict[str, Any]) -> None:
        """Store a site's latest report, replacing whatever it said last time.

        One row per site, latest wins: a site's report is a snapshot of a
        repository this appliance cannot see, so a history of them would be a
        history of claims. The freshness that matters is the timestamp, and the
        caller reports it.

        Two things are deliberately *not* latest-wins. ``first_seen_utc`` keeps
        the first report's stamp, because "when did this agent turn up" is
        precisely the fact that a later report overwrites. And an identity or
        capabilities block that this report does not carry does not erase the one
        an earlier report brought: an agent that stops declaring what it accepts
        has said nothing new, and clearing the record would turn silence into
        "declared nothing".
        """
        repository = report.get("repository") or {}
        identity = report.get("identity")
        capabilities = report.get("capabilities")
        protocol = identity.get("protocol") if isinstance(identity, dict) else None
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO sites (name, last_report_utc, agent_version, hypervisor,
                                   vms, runs, stored_bytes, free_bytes, total_bytes,
                                   last_error, payload, first_seen_utc,
                                   protocol_version, identity, capabilities)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    last_report_utc = excluded.last_report_utc,
                    agent_version   = excluded.agent_version,
                    hypervisor      = excluded.hypervisor,
                    vms             = excluded.vms,
                    runs            = excluded.runs,
                    stored_bytes    = excluded.stored_bytes,
                    free_bytes      = excluded.free_bytes,
                    total_bytes     = excluded.total_bytes,
                    last_error      = excluded.last_error,
                    payload         = excluded.payload,
                    first_seen_utc  = COALESCE(sites.first_seen_utc,
                                               excluded.first_seen_utc),
                    protocol_version = COALESCE(excluded.protocol_version,
                                                sites.protocol_version),
                    identity        = COALESCE(excluded.identity, sites.identity),
                    capabilities    = COALESCE(excluded.capabilities,
                                               sites.capabilities)
                """,
                (
                    name,
                    str(report.get("generated_utc") or utcnow_iso()),
                    str(report.get("agent_version") or ""),
                    str(report.get("hypervisor") or ""),
                    int(report.get("vms") or 0),
                    int(report.get("runs") or 0),
                    int(repository.get("stored_bytes") or 0),
                    int(repository.get("free_bytes") or 0),
                    int(repository.get("total_bytes") or 0),
                    str(report.get("last_error") or "") or None,
                    json.dumps(report, sort_keys=True),
                    str(report.get("generated_utc") or utcnow_iso()),
                    protocol if isinstance(protocol, int) else None,
                    json.dumps(identity, sort_keys=True) if isinstance(identity, dict) else None,
                    json.dumps(capabilities, sort_keys=True) if isinstance(capabilities, dict) else None,
                ),
            )
            self._conn.commit()

    def record_dispatch(self, *, job_id: str, agent: str, kind: str, vm: str,
                        created_utc: str, payload: str) -> None:
        """The job as sent, recorded before it is sent.

        A crash between recording and delivering leaves a row saying a job may
        exist — the safe direction to be wrong in, because the agent's ledger
        makes a re-delivery a no-op and an unrecorded job is one nobody can
        chase.
        """
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO dispatches (id, agent, kind, vm, created_utc, state, payload)
                VALUES (?, ?, ?, ?, ?, 'queued', ?)
                ON CONFLICT(id) DO NOTHING
                """,
                (job_id, agent, kind, vm, created_utc, payload),
            )
            self._conn.commit()

    def mark_delivered(self, job_id: str, when: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE dispatches
                   SET state = 'offered', delivered_utc = ?, attempts = attempts + 1,
                       error = NULL
                 WHERE id = ?
                """,
                (when, job_id),
            )
            self._conn.commit()

    def record_dispatch_error(self, job_id: str, error: str) -> None:
        """A delivery that did not happen. The state stays `queued`: nothing is
        known to have gone wrong on the agent, only here."""
        with self._lock:
            self._conn.execute(
                "UPDATE dispatches SET attempts = attempts + 1, error = ? WHERE id = ?",
                (error, job_id),
            )
            self._conn.commit()

    def record_progress(self, job_id: str, *, state: str, detail: str,
                        percent: int, at_utc: str) -> bool:
        """A running job saying where it is. Returns whether it was recorded.

        The guard lives in the statement rather than in the caller: a job that has
        already settled does not go back to running because a late progress note
        arrived after its result, and the one place that cannot be forgotten is
        the write itself. The manager stores progress as *the agent's claim*, so
        the text is kept as sent.
        """
        with self._lock:
            cursor = self._conn.execute(
                """
                UPDATE dispatches
                   SET state = ?, progress = ?, progress_percent = ?, progress_utc = ?
                 WHERE id = ? AND state NOT IN ('success', 'failed', 'cancelled')
                """,
                (state or "running", detail, int(percent), at_utc, job_id),
            )
            self._conn.commit()
            return cursor.rowcount > 0

    def record_result(self, job_id: str, *, status: str, evidence: str,
                      detail: str, finished_utc: str, metrics: str = "") -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE dispatches
                   SET state = ?, result_status = ?, evidence = ?, detail = ?,
                       finished_utc = ?, error = NULL, metrics = ?
                 WHERE id = ?
                """,
                (status, status, evidence, detail, finished_utc, metrics or None, job_id),
            )
            self._conn.commit()

    def set_dispatch_metrics(self, job_id: str, metrics: str) -> None:
        """Fill in a settled result's metrics where none were kept (results before P4)."""
        with self._lock:
            self._conn.execute(
                "UPDATE dispatches SET metrics = ? WHERE id = ? AND metrics IS NULL",
                (metrics, job_id),
            )
            self._conn.commit()

    def cancel_dispatch(self, job_id: str, *, detail: str, finished_utc: str) -> None:
        """Close a dispatch that must not be sent any more.

        Distinct from a result and from a failure: nothing happened on the far
        side, so this is not a failure of the work either. `cancelled` is the
        terminal state that means exactly "needs no further action", and the
        guard on `queued` means it can never cancel something already in flight.
        """
        with self._lock:
            self._conn.execute(
                """
                UPDATE dispatches
                   SET state = 'cancelled', detail = ?, finished_utc = ?, error = NULL
                 WHERE id = ? AND state = 'queued'
                """,
                (detail, finished_utc, job_id),
            )
            self._conn.commit()

    def expire_dispatch(self, job_id: str, *, detail: str, finished_utc: str) -> None:
        """Close a job that was never delivered and whose deadline has passed: the
        agent would refuse it now, so it is ``expired``, as the agent itself
        settles one it receives too late. Only a job still ``queued``."""
        with self._lock:
            self._conn.execute(
                """
                UPDATE dispatches
                   SET state = 'expired', detail = ?, finished_utc = ?
                 WHERE id = ? AND state = 'queued'
                """,
                (detail, finished_utc, job_id),
            )
            self._conn.commit()

    def failed_dispatches_needing_notification(self, *, since_utc: str, kinds: List[str],
                                               limit: int = 100) -> List[Dict[str, Any]]:
        """Jobs sent to agents that ended ``failed`` since ``since_utc`` and have not
        been announced: no notification row names them yet (the same test as
        :meth:`jobs_needing_notification`, so a restart cannot announce one twice)."""
        if not kinds:
            return []
        placeholders = ", ".join("?" for _ in kinds)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT d.* FROM dispatches d
                 WHERE d.state = 'failed' AND d.kind IN ({placeholders})
                   AND d.finished_utc IS NOT NULL AND d.finished_utc >= ?
                   AND NOT EXISTS (SELECT 1 FROM notifications n WHERE n.subject_id = d.id)
                 ORDER BY d.finished_utc LIMIT ?
                """, (*kinds, since_utc, max(1, int(limit)))).fetchall()
        return [dict(row) for row in rows]

    def dispatches_since(self, agent: str, kind: str, *, since_utc: str) -> List[Dict[str, Any]]:
        """Every job of ``kind`` sent to ``agent`` at or after ``since_utc``."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM dispatches WHERE agent = ? AND kind = ? AND created_utc >= ? ORDER BY created_utc",
                (agent, kind, since_utc)).fetchall()
        return [dict(row) for row in rows]

    def unsettled_dispatches(self, *, kind: str, created_before: str, limit: int = 100) -> List[Dict[str, Any]]:
        """Jobs of ``kind`` sent before ``created_before`` that have not ended (not
        success, failed, expired or cancelled): what may be stuck."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM dispatches
                 WHERE kind = ? AND created_utc <= ?
                   AND state NOT IN ('success', 'failed', 'expired', 'cancelled')
                 ORDER BY created_utc LIMIT ?
                """, (kind, created_before, max(1, int(limit)))).fetchall()
        return [dict(row) for row in rows]

    def get_dispatch(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM dispatches WHERE id = ?", (job_id,)
            ).fetchone()
        return dict(row) if row is not None else None

    def list_dispatches(self, *, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM dispatches ORDER BY created_utc DESC, rowid DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [dict(row) for row in rows]

    def latest_dispatch(self, agent: str, kind: str) -> Optional[Dict[str, Any]]:
        """The newest job of this kind sent to this agent, or None.

        Two jobs made in the same second tie on ``created_utc``; the later insert
        (``rowid``) wins, not the random job id (a test failed one run in a few on
        that tie, 2026-10-22)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM dispatches WHERE agent = ? AND kind = ? "
                "ORDER BY created_utc DESC, rowid DESC LIMIT 1", (agent, kind)).fetchone()
        return dict(row) if row else None

    def latest_dispatch_in(self, agent: str, kind: str, state: str) -> Optional[Dict[str, Any]]:
        """The newest job of this kind sent to this agent that ended in ``state``, or None."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM dispatches WHERE agent = ? AND kind = ? AND state = ? "
                "ORDER BY created_utc DESC, rowid DESC LIMIT 1", (agent, kind, state)).fetchone()
        return dict(row) if row else None

    def count_own_captures(self, agent: str, since_utc: str) -> int:
        """Captures this agent started from its own schedule copy (TODO P29) since a moment."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM dispatches WHERE agent = ? AND kind = 'capture' "
                "AND id LIKE 'own-%' AND created_utc >= ?", (agent, since_utc)).fetchone()
        return int(row[0]) if row else 0

    def record_own_capture(self, agent: str, vm: str, *, job_id: str, slot_utc: str,
                           status: str, full_utc: str, payload: str) -> bool:
        """A capture the agent started from its own schedule copy (TODO P29): kept
        as a job of that agent's, and its schedule told - unless the schedule has
        moved on to a later slot since. Returns whether the schedule was told."""
        stamp = utcnow_iso()
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO dispatches (id, agent, kind, vm, created_utc, state, payload) "
                "VALUES (?, ?, 'capture', ?, ?, 'queued', ?)", (job_id, agent, vm, slot_utc, payload))
            cursor = self._conn.execute(
                "UPDATE schedules SET last_run_utc = ?, last_job_id = ?, last_status = ?, updated_utc = ?, "
                "last_full_utc = CASE WHEN ? != '' AND (last_full_utc IS NULL OR last_full_utc < ?) "
                "THEN ? ELSE last_full_utc END "
                "WHERE vm = ? AND agent = ? AND (last_run_utc IS NULL OR last_run_utc <= ?)",
                (slot_utc, job_id, status, stamp, full_utc, full_utc, full_utc, vm, agent, slot_utc))
            self._conn.commit()
        return cursor.rowcount > 0

    def agents_with_jobs_in(self, states: Sequence[str]) -> List[str]:
        """The agents holding a job in one of ``states`` (vmbackup-collect.timer:
        who has work in flight, so who is worth asking for results every minute)."""
        wanted = [str(s) for s in states]
        if not wanted:
            return []
        with self._lock:
            rows = self._conn.execute(
                f"SELECT DISTINCT agent FROM dispatches WHERE state IN ({','.join('?' * len(wanted))}) "
                "ORDER BY agent", wanted,
            ).fetchall()
        return [str(row[0]) for row in rows]

    def dispatch_agents(self) -> List[str]:
        """The agents this manager has ever sent a job to.

        Used to decide who to ask for results: an agent that has never been given
        work has no channel to have, so asking it every fifteen minutes would be a
        warning about nothing.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT agent FROM dispatches ORDER BY agent"
            ).fetchall()
        return [str(row[0]) for row in rows]

    def record_storage_declaration(self, *, site: str, nas: str, mount: str, root: str,
                                   declared_utc: str, declared_by: str = "",
                                   job_id: str = "", state: str = "declared",
                                   detail: str = "") -> int:
        """Record what an operator asked a site's storage to be.

        Recorded *before* the job is delivered, for the same reason a dispatch is:
        a declaration nobody can see is indistinguishable from one that was never
        made, and the UI has to be able to show "asked for, not yet confirmed".
        """
        with self._lock:
            cursor = self._conn.execute(
                """
                INSERT INTO site_storage
                    (site, nas, mount, root, declared_utc, declared_by, job_id,
                     state, detail)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (site, nas, mount, root, declared_utc, declared_by, job_id,
                 state, detail),
            )
            self._conn.commit()
            return int(cursor.lastrowid or 0)

    def latest_storage_declaration(self, site: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM site_storage WHERE site = ?
                 ORDER BY declared_utc DESC, id DESC LIMIT 1
                """,
                (site,),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_storage_declarations(self, site: str = "", *,
                                  limit: int = 50) -> List[Dict[str, Any]]:
        """The declaration history: newest first, for one site or for all.

        This is the audit the operator reads. It is the same rows the current
        declaration comes from, deliberately: a separate audit log would be a
        second thing to keep in step with the thing it is supposed to describe.
        """
        bound = max(1, int(limit))
        with self._lock:
            if site:
                rows = self._conn.execute(
                    """
                    SELECT * FROM site_storage WHERE site = ?
                     ORDER BY declared_utc DESC, id DESC LIMIT ?
                    """,
                    (site, bound),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM site_storage ORDER BY declared_utc DESC, id DESC LIMIT ?",
                    (bound,),
                ).fetchall()
        return [dict(row) for row in rows]

    def settle_storage_declaration(self, job_id: str, *, state: str, detail: str,
                                   finished_utc: str) -> bool:
        """Attach a storage job's outcome to the declaration that asked for it.

        Guarded on the declaration still being unsettled, so collecting the same
        result twice cannot rewrite a settled declaration — the same rule the
        dispatch ledger uses, for the same reason.
        """
        with self._lock:
            cursor = self._conn.execute(
                """
                UPDATE site_storage
                   SET state = ?, detail = ?, finished_utc = ?
                 WHERE job_id = ? AND state = 'declared'
                """,
                (state, detail, finished_utc, job_id),
            )
            self._conn.commit()
            return cursor.rowcount > 0

    def list_sites(self) -> List[Dict[str, Any]]:
        """Every site that has ever reported, newest report first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM sites ORDER BY last_report_utc DESC, name"
            ).fetchall()
        return [dict(row) for row in rows]

    # -- the erasure register (vmbackup.erasures) --------------------------

    def add_erasure(self, *, reference: str, machines: str, erased_utc: str, note: str,
                    created_by: str, created_utc: str) -> int:
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO erasures (reference, machines, erased_utc, note, created_by, created_utc) "
                "VALUES (?, ?, ?, ?, ?, ?)", (reference, machines, erased_utc, note, created_by, created_utc))
            self._conn.commit()
            return int(cursor.lastrowid)

    def list_erasures(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM erasures ORDER BY erased_utc DESC, id DESC").fetchall()
        return [dict(row) for row in rows]

    def delete_erasure(self, erasure_id: int) -> bool:
        with self._lock:
            cursor = self._conn.execute("DELETE FROM erasures WHERE id = ?", (int(erasure_id),))
            self._conn.commit()
            return cursor.rowcount > 0

    def get_site(self, name: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sites WHERE name = ?", (name,)
            ).fetchone()
        return dict(row) if row is not None else None

    def fail_orphan_appliance_backups(self, reason: str) -> int:
        """Close out runs that were still going when the process died."""
        with self._lock:
            cursor = self._conn.execute(
                """
                UPDATE appliance_backups
                   SET status = 'failed', finished_utc = ?, error = ?
                 WHERE status = 'running'
                """,
                (utcnow_iso(), reason),
            )
            self._conn.commit()
            return int(cursor.rowcount or 0)

    # -- quarantined datastore folders --------------------------------------
    #
    # The record is the list: once a folder has been renamed into quarantine the
    # datastore browser may not report it at all (an empty folder disappears from
    # SearchDatastoreSubFolders), so anything that needs to show, age or purge a
    # quarantine reads here rather than walking the datastore.

    def record_quarantine(
        self,
        *,
        datastore: str,
        source_folder: str,
        quarantine_path: str,
        moved_by: Optional[str] = None,
        bytes: int = 0,
        files: int = 0,
    ) -> int:
        with self._lock:
            cursor = self._conn.execute(
                """
                INSERT INTO quarantine
                    (datastore, source_folder, quarantine_path, moved_utc,
                     moved_by, bytes, files)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    datastore,
                    source_folder,
                    quarantine_path,
                    utcnow_iso(),
                    moved_by,
                    int(bytes),
                    int(files),
                ),
            )
            self._conn.commit()
            return int(cursor.lastrowid)

    def list_quarantine(self, *, include_purged: bool = False) -> List[Dict[str, Any]]:
        clause = "" if include_purged else "WHERE purged_utc IS NULL"
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM quarantine {clause} ORDER BY moved_utc DESC"
            ).fetchall()
        return [dict(row) for row in rows]

    def get_quarantine(self, entry_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM quarantine WHERE id = ?", (int(entry_id),)
            ).fetchone()
        return dict(row) if row is not None else None

    def mark_quarantine_purged(self, entry_id: int, *, purged_by: Optional[str] = None) -> bool:
        """Record the purge. False when the id is unknown or already purged."""
        with self._lock:
            cursor = self._conn.execute(
                """
                UPDATE quarantine SET purged_utc = ?, purged_by = ?
                WHERE id = ? AND purged_utc IS NULL
                """,
                (utcnow_iso(), purged_by, int(entry_id)),
            )
            self._conn.commit()
            return cursor.rowcount > 0

    # -- the storage target -------------------------------------------------

    def storage_target(self) -> Optional[Dict[str, Any]]:
        """The chosen storage target as stored, or None for the configured one."""
        raw = self.get_setting(STORAGE_TARGET_KEY)
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            # A record we cannot read is worse than none: it would make every
            # backup report "not mounted" with no way to see why. Fall back to
            # the configured repository instead.
            return None
        return data if isinstance(data, dict) else None

    def set_storage_target(self, target: Dict[str, Any]) -> None:
        self.set_setting(
            STORAGE_TARGET_KEY, json.dumps(target, sort_keys=True)
        )

    def clear_storage_target(self) -> None:
        self.delete_setting(STORAGE_TARGET_KEY)

    def count_images_outside(self, prefix: str) -> int:
        """Recorded, un-removed **backup** images not under ``prefix``.

        Used to say how much history a storage change left behind, rather than
        letting it surface later as suddenly-missing backups. Restore rows are
        excluded: a restore records the image it rebuilt in its own staging
        directory, and that is not part of the repository, so counting it would
        make every appliance look as though it had history somewhere else.
        """
        needle = (prefix or "").rstrip("/") + "/"
        escaped = (
            needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        )
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM job_disks "
                "JOIN jobs ON jobs.id = job_disks.job_id "
                "WHERE jobs.kind = 'backup' AND job_disks.removed_utc IS NULL "
                "AND job_disks.image IS NOT NULL "
                "AND job_disks.image NOT LIKE ? ESCAPE '\\'",
                (escaped + "%",),
            ).fetchone()

        return int(row["n"]) if row is not None else 0

    def active_snapshot_names(self) -> List[str]:
        """Snapshot names belonging to jobs that are queued or running.

        A live scan cannot tell a leftover from the snapshot a *running* backup
        is using, and reporting the second would be a false alarm on a healthy
        system. The job row knows the name it took; this is how the scan asks.
        """
        marks = ",".join("?" for _ in ACTIVE_STATUSES)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT snapshot_name FROM jobs
                 WHERE status IN ({marks}) AND snapshot_name IS NOT NULL
                """,
                ACTIVE_STATUSES,
            ).fetchall()
        return [str(row["snapshot_name"]) for row in rows if row["snapshot_name"]]

    def count_active_jobs(self) -> int:
        """Jobs queued or running right now."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM jobs WHERE status IN ('queued', 'running')"
            ).fetchone()

        return int(row["n"]) if row is not None else 0

    def repository_paths(self) -> List[Dict[str, Any]]:
        """Every path a *backup* row records inside the repository.

        Four columns hold one: the image, the parent image an incremental derives
        from, the extents list an incremental is built from, and the captured
        definition's directory. Re-pointing some and not others would leave the
        chain resolving through a mixture of old and new locations, which is
        worse than not re-pointing at all.

        Removed rows are excluded: their files are gone on purpose, so there is
        nothing at the other end to find and nothing worth re-pointing.
        """
        targets = (
            ("image", "image"),
            ("parent_image", "parent"),
            ("extents_file", "extents"),
        )
        with self._lock:
            disks = self._conn.execute(
                """
                SELECT d.job_id, d.disk_key, j.vm, d.size_bytes,
                       d.image, d.parent_image, d.extents_file
                  FROM job_disks d
                  JOIN jobs j ON j.id = d.job_id
                 WHERE j.kind = 'backup'
                   AND d.removed_utc IS NULL
                   AND (d.image IS NOT NULL
                        OR d.parent_image IS NOT NULL
                        OR d.extents_file IS NOT NULL)
                """
            ).fetchall()
            configs = self._conn.execute(
                """
                SELECT id AS job_id, vm, vm_config_dir AS path
                  FROM jobs
                 WHERE kind = 'backup'
                   AND vm_config_dir IS NOT NULL
                   AND vm_config_dir <> ''
                """
            ).fetchall()

        found: List[Dict[str, Any]] = []
        for row in disks:
            for column, kind in targets:
                path = row[column]
                if not path:
                    continue
                found.append(
                    {
                        "kind": kind,
                        "job_id": row["job_id"],
                        "disk_key": str(row["disk_key"] or ""),
                        "vm": str(row["vm"] or ""),
                        "path": str(path),
                        # Only an image has a known apparent size worth checking:
                        # a parent is another image's row, and an extents file is
                        # a text list whose length means nothing.
                        "size_bytes": int(row["size_bytes"])
                        if kind == "image" and row["size_bytes"]
                        else None,
                    }
                )
        for row in configs:
            found.append(
                {
                    "kind": "vm_config",
                    "job_id": row["job_id"],
                    "disk_key": "",
                    "vm": str(row["vm"] or ""),
                    "path": str(row["path"]),
                    "size_bytes": None,
                }
            )

        return found

    def repoint_repository_paths(self, replacements: Dict[str, str]) -> Dict[str, int]:
        """Rewrite recorded paths in one transaction.

        ``replacements`` maps a path as recorded to the path it now has. Every
        column that can hold one moves together, so a chain never resolves
        through a mixture of old and new locations.
        """
        counts = {"image": 0, "parent_image": 0, "extents_file": 0, "vm_config_dir": 0}
        if not replacements:
            return counts

        with self._lock:
            for column in counts:
                table = "jobs" if column == "vm_config_dir" else "job_disks"
                for old, new in replacements.items():
                    cursor = self._conn.execute(
                        f"UPDATE {table} SET {column} = ? WHERE {column} = ?",
                        (new, old),
                    )
                    counts[column] += cursor.rowcount
            self._conn.commit()

        return counts

    # -- the malware-scan allow-list ----------------------------------------

    def list_scan_allowlist(self, *, include_removed: bool = False) -> List[Dict[str, Any]]:
        """Allowed files, newest first; removed ones only when asked for."""
        query = "SELECT * FROM scan_allowlist"
        if not include_removed:
            query += " WHERE removed_utc IS NULL"
        with self._lock:
            rows = self._conn.execute(query + " ORDER BY allowed_utc DESC").fetchall()
        return [dict(row) for row in rows]

    def allow_scan_file(self, entry: Dict[str, Any], *, by: str) -> Dict[str, Any]:
        """Allow one file (by SHA-256 and size). Allowing it again after a removal
        starts a new allowance under the new name."""
        sha = str(entry.get("sha256") or "").lower()
        size = int(entry.get("bytes") or 0)
        if not re.fullmatch(r"[0-9a-f]{64}", sha) or size <= 0:
            raise ConfigError("An allowed file needs its SHA-256 and its size")
        kind = str(entry.get("kind") or "microsoft")
        if kind not in ("microsoft", "confirmed"):
            raise ConfigError("An allowance is 'microsoft' (verified by a desk) or 'confirmed' (by an administrator)")
        values = (sha, size, str(entry.get("name") or ""), entry.get("signature"), entry.get("signer"),
                  entry.get("site"), entry.get("vm"), entry.get("path"), utcnow_iso(), by, entry.get("reason"), kind)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO scan_allowlist (sha256, bytes, name, signature, signer, site, vm, path,
                                            allowed_utc, allowed_by, reason, kind)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sha256) DO UPDATE SET
                    bytes = excluded.bytes, name = excluded.name, signature = excluded.signature,
                    signer = excluded.signer, site = excluded.site, vm = excluded.vm, path = excluded.path,
                    allowed_utc = excluded.allowed_utc, allowed_by = excluded.allowed_by,
                    reason = excluded.reason, kind = excluded.kind, removed_utc = NULL, removed_by = NULL
                """,
                values,
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM scan_allowlist WHERE sha256 = ?", (sha,)).fetchone()
        return dict(row)

    def remove_scan_allowance(self, sha256: str, *, by: str) -> bool:
        """Take an allowance back (the row stays, stamped). False when none is active."""
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE scan_allowlist SET removed_utc = ?, removed_by = ? "
                "WHERE sha256 = ? AND removed_utc IS NULL",
                (utcnow_iso(), by, str(sha256).lower()),
            )
            self._conn.commit()
        return cursor.rowcount > 0

    # -- operators' tunnel keys for the restore desks ------------------------

    def list_desk_keys(self, desk: Optional[str] = None) -> List[Dict[str, Any]]:
        """Every key ever issued (for one desk, or all), oldest first."""
        query, args = "SELECT * FROM desk_keys", ()
        if desk is not None:
            query, args = query + " WHERE desk = ?", (desk,)
        with self._lock:
            rows = self._conn.execute(query + " ORDER BY desk, created_utc, key_id", args).fetchall()
        return [dict(row) for row in rows]

    def add_desk_key(self, row: Dict[str, Any]) -> Dict[str, Any]:
        """Record a new key; ``row`` carries every column but the stamps set later."""
        columns = ("desk", "key_id", "operator", "public_key", "fingerprint", "origin",
                   "created_utc", "created_by", "replaces")
        with self._lock:
            self._conn.execute(
                f"INSERT INTO desk_keys ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
                tuple(row.get(c) for c in columns),
            )
            self._conn.commit()
            found = self._conn.execute("SELECT * FROM desk_keys WHERE desk = ? AND key_id = ?",
                                       (row["desk"], row["key_id"])).fetchone()
        return dict(found)

    def update_desk_key(self, desk: str, key_id: str, **fields: Any) -> None:
        allowed = {"retires_utc", "revoked_utc", "revoked_by", "revoke_reason", "last_used_utc"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"not a desk key stamp: {sorted(unknown)}")
        if not fields:
            return
        with self._lock:
            self._conn.execute(
                f"UPDATE desk_keys SET {', '.join(f'{k} = ?' for k in fields)} WHERE desk = ? AND key_id = ?",
                (*fields.values(), desk, key_id),
            )
            self._conn.commit()

    # -- site lifecycle (frozen, active, retired) ---------------------------

    def record_site_lifecycle(self, site: str, state: str, *, by: str, reason: str = "",
                              utc: str) -> Dict[str, Any]:
        """Record an administrator's decision about a site; the newest one is in force."""
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO site_lifecycle (site, state, reason, decided_by, decided_utc) VALUES (?, ?, ?, ?, ?)",
                (site, state, reason, by, utc),
            )
            self._conn.commit()
            found = self._conn.execute("SELECT * FROM site_lifecycle WHERE id = ?", (cursor.lastrowid,)).fetchone()
        return dict(found)

    def site_lifecycles(self) -> Dict[str, Dict[str, Any]]:
        """The decision in force for each site that has one, by site name."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM site_lifecycle WHERE id IN (SELECT MAX(id) FROM site_lifecycle GROUP BY site)"
            ).fetchall()
        return {str(row["site"]): dict(row) for row in rows}

    def site_lifecycle_history(self, site: str) -> List[Dict[str, Any]]:
        """Every decision about one site, newest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM site_lifecycle WHERE site = ? ORDER BY id DESC", (site,)
            ).fetchall()
        return [dict(row) for row in rows]

    # -- per-VM retention --------------------------------------------------

    def site_retention(self, site: Optional[str] = None) -> List[Dict[str, Any]]:
        """Retention rows for the agents' VMs: ``vm`` '' is the site default."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT site, vm, keep, weekly, monthly, updated_utc FROM site_retention"
                + (" WHERE site = ?" if site else "") + " ORDER BY site, vm",
                (site,) if site else (),
            ).fetchall()
        return [dict(row) for row in rows]

    def set_site_retention(self, site: str, vm: str, *, keep: int, weekly: int = 0,
                           monthly: int = 0) -> None:
        from .chains import parse_policy  # noqa: PLC0415

        if parse_policy({"keep": keep, "weekly": weekly, "monthly": monthly}) is None:
            raise ConfigError("Retention keeps 1 or more chains, and 0 to 520 weekly and monthly fulls")
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO site_retention (site, vm, keep, weekly, monthly, updated_utc)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(site, vm) DO UPDATE SET
                    keep = excluded.keep, weekly = excluded.weekly,
                    monthly = excluded.monthly, updated_utc = excluded.updated_utc
                """,
                (site, vm or "", int(keep), int(weekly), int(monthly), utcnow_iso()),
            )
            self._conn.commit()

    def clear_site_retention(self, site: str, vm: str) -> bool:
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM site_retention WHERE site = ? AND vm = ?", (site, vm or ""))
            self._conn.commit()
        return cursor.rowcount > 0

    def follow_rename(self, site: str, old: str, new: str) -> Dict[str, bool]:
        """A VM of ``site`` renamed ``old`` -> ``new`` (TODO P28): its schedule, with
        its offsite choice and its last run and full, and its retention row now
        answer to the new name. Called once the agent has moved the runs. A row
        the new name already has is left alone and the old one kept, never merged.
        """
        moved = {"schedule": False, "retention": False}
        stamp = utcnow_iso()
        with self._lock:
            taken = self._conn.execute("SELECT 1 FROM schedules WHERE vm = ?", (new,)).fetchone()
            if not taken:
                cursor = self._conn.execute(
                    "UPDATE schedules SET vm = ?, updated_utc = ? WHERE vm = ? AND agent = ?",
                    (new, stamp, old, site))
                moved["schedule"] = cursor.rowcount > 0
            taken = self._conn.execute(
                "SELECT 1 FROM site_retention WHERE site = ? AND vm = ?", (site, new)).fetchone()
            if old and not taken:
                cursor = self._conn.execute(
                    "UPDATE site_retention SET vm = ?, updated_utc = ? WHERE site = ? AND vm = ?",
                    (new, stamp, site, old))
                moved["retention"] = cursor.rowcount > 0
            self._conn.commit()
        return moved

    def effective_retention(self, site: str, vm: str) -> Optional[Dict[str, Any]]:
        """The VM's row, else the site's default row, else ``None`` (the agent's own)."""
        rows = {row["vm"]: row for row in self.site_retention(site)}
        row = rows.get(vm) or rows.get("")
        if row is None:
            return None
        return {"keep": int(row["keep"]), "weekly": int(row["weekly"]), "monthly": int(row["monthly"]),
                "source": "vm" if vm in rows else "site"}

    def list_retention_overrides(self) -> Dict[str, int]:
        """Every VM with an override, by name. VMs that inherit are absent."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT vm, keep_last FROM retention_overrides ORDER BY vm"
            ).fetchall()

        return {str(row["vm"]): int(row["keep_last"]) for row in rows}

    def retention_override(self, vm: str) -> Optional[int]:
        """The chains to keep for ``vm``, or None to use the configured default."""
        with self._lock:
            row = self._conn.execute(
                "SELECT keep_last FROM retention_overrides WHERE vm = ?", (vm,)
            ).fetchone()

        return int(row["keep_last"]) if row is not None else None

    def set_retention_override(self, vm: str, keep_last: int) -> int:
        """Store a VM's override. 0 is legitimate: keep everything for it."""
        value = int(keep_last)
        if value < 0:
            raise ConfigError("A retention override cannot be negative")
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO retention_overrides (vm, keep_last, updated_utc)
                VALUES (?, ?, ?)
                ON CONFLICT(vm) DO UPDATE SET
                    keep_last = excluded.keep_last,
                    updated_utc = excluded.updated_utc
                """,
                (vm, value, utcnow_iso()),
            )
            self._conn.commit()

        return value

    def clear_retention_override(self, vm: str) -> bool:
        """Drop a VM's override, returning it to the configured default."""
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM retention_overrides WHERE vm = ?", (vm,)
            )
            self._conn.commit()

        return cursor.rowcount > 0

    # -- the notification outbox -------------------------------------------

    def jobs_needing_notification(
        self,
        *,
        since_utc: Optional[str],
        statuses: List[str],
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """Jobs that ended badly and have not been announced yet.

        The absence of a notification row for the job is the test, rather than a
        flag on the job: it means the answer survives a restart, and a scan that
        runs every minute cannot announce the same failure twice.
        """
        if not statuses:
            return []

        placeholders = ", ".join("?" for _ in statuses)
        sql = f"""
            SELECT j.* FROM jobs j
             WHERE j.status IN ({placeholders})
               AND j.finished_utc IS NOT NULL
               AND NOT EXISTS (
                     SELECT 1 FROM notifications n WHERE n.subject_id = j.id
                   )
        """
        params: List[Any] = list(statuses)
        if since_utc:
            sql += " AND j.finished_utc >= ?"
            params.append(since_utc)
        sql += " ORDER BY j.finished_utc LIMIT ?"
        params.append(max(1, int(limit)))

        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()

        jobs = []
        for row in rows:
            # The whole disk row: _job_dict builds the API shape and reads most
            # of it, so selecting a "just what we need" subset here breaks the
            # moment that shape grows a field.
            disks = self._conn.execute(
                "SELECT * FROM job_disks WHERE job_id = ? ORDER BY disk_order",
                (row["id"],),
            ).fetchall()
            jobs.append(_job_dict(row, disks, None))

        return jobs

    def latest_notification_for_subject(
        self, event: str, subject_id: Optional[str]
    ) -> Optional[Dict[str, Any]]:
        """The newest row for an (event, subject), whatever its status."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM notifications
                 WHERE event = ? AND subject_id IS ?
                 ORDER BY id DESC LIMIT 1
                """,
                (event, subject_id),
            ).fetchone()

        return dict(row) if row is not None else None

    def enqueue_notification(
        self,
        *,
        event: str,
        transport: str,
        subject: str,
        body: str,
        subject_id: Optional[str] = None,
        vm: str = "",
        status: str = "pending",
        error: Optional[str] = None,
        when: Optional[str] = None,
    ) -> Optional[int]:
        """Queue one delivery. Returns the id, or None if it was already queued.

        The unique index does the deduplication, so a scanner that runs every
        minute cannot send the same failure every minute. ``INSERT OR IGNORE``
        rather than a read-then-write, because the read would race with itself.
        """
        created = when or utcnow_iso()
        with self._lock:
            cursor = self._conn.execute(
                """
                INSERT OR IGNORE INTO notifications
                    (event, subject_id, vm, transport, subject, body,
                     created_utc, status, last_error)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event,
                    subject_id,
                    vm or None,
                    transport,
                    subject,
                    body,
                    created,
                    status,
                    error,
                ),
            )
            self._conn.commit()

        return int(cursor.lastrowid) if cursor.rowcount else None

    def ready_notifications(
        self, *, now: Optional[str] = None, limit: int = 20
    ) -> List[Dict[str, Any]]:
        """Pending rows whose retry delay has elapsed, oldest first."""
        moment = now or utcnow_iso()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM notifications
                 WHERE status = 'pending'
                   AND (next_attempt_utc IS NULL OR next_attempt_utc <= ?)
                 ORDER BY created_utc, id
                 LIMIT ?
                """,
                (moment, max(1, int(limit))),
            ).fetchall()

        return [dict(row) for row in rows]

    def mark_notification_sent(self, notification_id: int, *, when: Optional[str] = None) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE notifications
                   SET status = 'sent', sent_utc = ?, last_error = NULL
                 WHERE id = ?
                """,
                (when or utcnow_iso(), notification_id),
            )
            self._conn.commit()

    def mark_notification_failed(
        self,
        notification_id: int,
        *,
        error: str,
        next_attempt_utc: Optional[str],
        final: bool,
    ) -> None:
        """Record a failed delivery, and whether another attempt is coming."""
        with self._lock:
            self._conn.execute(
                """
                UPDATE notifications
                   SET status = ?, attempts = attempts + 1, last_error = ?,
                       next_attempt_utc = ?
                 WHERE id = ?
                """,
                (
                    "failed" if final else "pending",
                    error[:2000],
                    None if final else next_attempt_utc,
                    notification_id,
                ),
            )
            self._conn.commit()

    def notification_stats(self) -> Dict[str, Any]:
        """Counts and the most recent outcome, for /monitor and `doctor`."""
        with self._lock:
            counts = {
                row["status"]: int(row["n"])
                for row in self._conn.execute(
                    "SELECT status, COUNT(*) AS n FROM notifications GROUP BY status"
                ).fetchall()
            }
            sent = self._conn.execute(
                "SELECT MAX(sent_utc) AS last FROM notifications WHERE status = 'sent'"
            ).fetchone()
            failed = self._conn.execute(
                """
                SELECT last_error, created_utc FROM notifications
                 WHERE last_error IS NOT NULL
                 ORDER BY id DESC LIMIT 1
                """
            ).fetchone()

        return {
            "pending": counts.get("pending", 0),
            "sent": counts.get("sent", 0),
            "failed": counts.get("failed", 0),
            "last_sent_utc": sent["last"] if sent is not None else None,
            "last_error": failed["last_error"] if failed is not None else None,
            "last_error_utc": failed["created_utc"] if failed is not None else None,
        }

    def recent_notifications(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM notifications ORDER BY id DESC LIMIT ?",
                (max(1, int(limit or 1)),),
            ).fetchall()

        return [dict(row) for row in rows]

    def latest_notification(
        self, event: str, *, transport: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """The newest row for an event, for "has the digest gone out today?"."""
        sql = "SELECT * FROM notifications WHERE event = ?"
        params: List[Any] = [event]
        if transport is not None:
            sql += " AND transport = ?"
            params.append(transport)
        sql += " ORDER BY id DESC LIMIT 1"

        with self._lock:
            row = self._conn.execute(sql, params).fetchone()

        return dict(row) if row is not None else None

    def prune_notifications(self, *, days: int = 30, when: Optional[str] = None) -> int:
        """Drop old delivered rows. Failures are kept: they are the evidence."""
        import datetime as _datetime

        moment = when or utcnow_iso()
        try:
            cutoff = (
                _datetime.datetime.fromisoformat(moment.replace("Z", "+00:00"))
                - _datetime.timedelta(days=max(1, int(days)))
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            return 0

        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM notifications WHERE status = 'sent' AND sent_utc < ?",
                (cutoff,),
            )
            self._conn.commit()

        return cursor.rowcount or 0

    # -- history helpers ---------------------------------------------------

    # -- restore jobs ------------------------------------------------------

    def save_restore_request(self, job_id: str, request: Dict[str, Any]) -> None:
        """Record what a restore job was asked to do.

        A backup job can be re-derived from the live endpoint if the daemon
        restarts; a restore cannot. Without this a queued restore would come back
        from a restart with no idea what it was for.
        """
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO restore_jobs
                    (job_id, output_dir, at_point, disks, verify, with_config,
                     datastore, datastore_dir, attach, upload, no_native,
                     new_vm, new_vm_folder, new_vm_resource_pool, power_on)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    output_dir=excluded.output_dir,
                    at_point=excluded.at_point,
                    disks=excluded.disks,
                    verify=excluded.verify,
                    with_config=excluded.with_config,
                    datastore=excluded.datastore,
                    datastore_dir=excluded.datastore_dir,
                    attach=excluded.attach,
                    upload=excluded.upload,
                    no_native=excluded.no_native,
                    new_vm=excluded.new_vm,
                    new_vm_folder=excluded.new_vm_folder,
                    new_vm_resource_pool=excluded.new_vm_resource_pool,
                    power_on=excluded.power_on
                """,
                (
                    job_id,
                    request.get("output_dir") or "",
                    request.get("at"),
                    json.dumps(request.get("disks") or []),
                    1 if request.get("verify", True) else 0,
                    1 if request.get("with_config", True) else 0,
                    request.get("datastore"),
                    request.get("datastore_dir"),
                    1 if request.get("attach") else 0,
                    1 if request.get("upload") else 0,
                    1 if request.get("no_native") else 0,
                    request.get("new_vm"),
                    request.get("new_vm_folder"),
                    request.get("new_vm_resource_pool"),
                    1 if request.get("power_on") else 0,
                ),
            )
            self._conn.commit()

    def get_restore_request(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM restore_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
        return _restore_dict(row) if row is not None else None

    def update_restore_result(
        self,
        job_id: str,
        *,
        method: Optional[str] = None,
        result: Optional[Dict[str, Any]] = None,
    ) -> None:
        assignments = []
        values: List[Any] = []
        if method is not None:
            assignments.append("method = ?")
            values.append(method)
        if result is not None:
            assignments.append("result = ?")
            values.append(json.dumps(result))
        if not assignments:
            return
        values.append(job_id)
        with self._lock:
            self._conn.execute(
                f"UPDATE restore_jobs SET {', '.join(assignments)} WHERE job_id = ?",
                values,
            )
            self._conn.commit()

    def restore_leftovers(self) -> List[Dict[str, Any]]:
        """Interrupted restores that may have left a VM registered.

        A restore that registers a new VM does so under a ``-restoring`` name and
        renames it only when its disks are complete. If the process dies in
        between — a power cut, an OOM kill, `kill -9`, and this appliance has
        been power-cycled twice — the VM stays, powered off and unfinished, and
        nothing ever reports it.

        These are *suspicions*, not findings: whether a VM is really there takes a
        vSphere lookup, and until one is done the honest answer is "this job may
        have left something". A scan that establishes otherwise clears the row
        with :meth:`mark_leftovers_cleared`, so this never becomes a permanent
        alarm about a restore that cleaned up after itself.
        """
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT r.job_id, r.new_vm, r.new_vm_folder, r.datastore,
                       r.datastore_dir, r.method, r.leftovers_cleared_utc,
                       j.vm, j.status, j.started_utc, j.finished_utc, j.error
                  FROM restore_jobs r
                  JOIN jobs j ON j.id = r.job_id
                 WHERE r.new_vm IS NOT NULL
                   AND r.new_vm != ''
                   AND j.status IN ('failed', 'cancelled')
                   AND r.leftovers_cleared_utc IS NULL
                 ORDER BY j.created_utc DESC, j.rowid DESC
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def bootcheck_leftovers(self) -> List[Dict[str, Any]]:
        """Interrupted boot checks that may have left their throwaway behind.

        A check registers the throwaway before it writes anything, so a check
        killed in between leaves that VM registered, powered off and incomplete.
        The name is recorded when the check starts for exactly this reason.
        """
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, vm, at_job, datastore, throwaway, kept_vm, status,
                       started_utc, finished_utc, error, actor, job_id
                  FROM bootchecks
                 WHERE throwaway IS NOT NULL
                   AND throwaway != ''
                   AND status IN ('failed', 'cancelled')
                   AND leftovers_cleared_utc IS NULL
                 ORDER BY started_utc DESC
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def mark_bootcheck_leftovers_cleared(
        self, check_id: int, *, when: Optional[str] = None
    ) -> None:
        """Record that this check's throwaway was looked for and none was found."""
        with self._lock:
            self._conn.execute(
                "UPDATE bootchecks SET leftovers_cleared_utc = ? WHERE id = ?",
                (when or utcnow_iso(), int(check_id)),
            )
            self._conn.commit()

    def mark_leftovers_cleared(self, job_id: str, *, when: Optional[str] = None) -> None:
        """Record that this job's leftovers were looked for and none were found."""
        with self._lock:
            self._conn.execute(
                "UPDATE restore_jobs SET leftovers_cleared_utc = ? WHERE job_id = ?",
                (when or utcnow_iso(), job_id),
            )
            self._conn.commit()

    def active_job_for_vm(self, vm: str) -> Optional[Dict[str, Any]]:
        """The queued or running job for this VM, if there is one.

        Returns the newest such job. Used to refuse a second concurrent backup
        of the same machine.
        """
        with self._lock:
            row = self._conn.execute(
                """
                SELECT id, vm, moid, status, created_utc, started_utc, snapshot_name
                  FROM jobs
                 WHERE vm = ? AND status IN ('queued', 'running')
                 ORDER BY created_utc DESC, rowid DESC
                 LIMIT 1
                """,
                (vm,),
            ).fetchone()

        return dict(row) if row is not None else None

    def active_jobs_map(self) -> Dict[str, Dict[str, Any]]:
        """VM name -> its active job, for annotating a VM listing."""
        marks = ",".join("?" for _ in ACTIVE_STATUSES)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT id, vm, status, started_utc, created_utc
                  FROM jobs
                 WHERE status IN ({marks})
                 ORDER BY created_utc ASC, rowid ASC
                """,
                ACTIVE_STATUSES,
            ).fetchall()

        # Oldest first, so the newest assignment for a VM wins.
        active: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            active[row["vm"]] = {
                "id": row["id"],
                "status": row["status"],
                "started_utc": row["started_utc"],
                "created_utc": row["created_utc"],
            }

        return active

    def last_backup_map(self) -> Dict[str, tuple]:
        """VM name -> (last finished timestamp, status) for the newest job."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT j.vm AS vm,
                       COALESCE(j.finished_utc, j.created_utc) AS ts,
                       j.status AS status
                FROM jobs j
                WHERE j.id = (
                    SELECT id FROM jobs
                    WHERE vm = j.vm AND kind = 'backup'
                    ORDER BY created_utc DESC, rowid DESC
                    LIMIT 1
                )
                """
            ).fetchall()

        return {row["vm"]: (row["ts"], row["status"]) for row in rows}

    def backup_health(self) -> Dict[str, Dict[str, Any]]:
        """Per-VM backup state, for monitoring.

        Two questions a monitoring system has to be able to ask, and they are
        not the same: *when did this VM last get backed up* (any outcome, good
        or bad) and *when did one last succeed*. A VM whose last three backups
        failed has a recent timestamp and no usable backup, and only the second
        question catches that.

        "Last succeeded" means a success whose images are **still on disk**. A
        successful job whose every image has since been deleted is not a backup,
        and counting it told an operator their VM was protected when it was not
        — for w11, ten deleted backups left monitoring reporting a success from
        the previous evening while the repository held nothing at all.

        The latest *attempt* is deliberately left unfiltered, so a run that failed
        (and therefore wrote no image) is still reported as the last run and
        ``last_failed`` keeps working.
        """
        # The availability rule, applied to both the row and the correlated
        # "newest" pick. `{alias}` is the jobs table in whatever scope it lands in.
        survives = (
            "AND EXISTS (SELECT 1 FROM job_disks d WHERE d.job_id = {alias}.id "
            "AND d.image IS NOT NULL AND d.removed_utc IS NULL)"
        )

        def newest(extra: str, *, surviving: bool = False) -> Dict[str, Dict[str, Any]]:
            outer = survives.format(alias="j") if surviving else ""
            inner = survives.format(alias="jobs") if surviving else ""
            with self._lock:
                rows = self._conn.execute(
                    f"""
                    SELECT j.vm AS vm, j.id AS job_id, j.status AS status,
                           j.backup_type AS backup_type,
                           j.created_utc AS created_utc,
                           j.finished_utc AS finished_utc,
                           j.vm_config_status AS vm_config_status,
                           j.guest_agent_status AS guest_agent_status,
                           j.error AS error
                      FROM jobs j
                     WHERE j.kind = 'backup' {extra} {outer}
                       AND j.id = (
                           SELECT id FROM jobs
                            WHERE vm = j.vm AND kind = 'backup' {extra} {inner}
                            ORDER BY created_utc DESC, rowid DESC LIMIT 1
                       )
                    """
                ).fetchall()
            return {row["vm"]: dict(row) for row in rows}

        # A run whose images were *transferred* to a site is neither "here" nor
        # lost: the bytes exist, under another owner, and the appliance's history
        # has to be able to say so. This is the newest such run per VM, with the
        # owner recorded in `removed_by` — the reason and the holder together are
        # what turn "the file is gone" into "ACME-VMWARE holds it".
        transferred_clause = (
            "AND EXISTS (SELECT 1 FROM job_disks d WHERE d.job_id = {alias}.id "
            "AND d.image IS NOT NULL) "
            "AND NOT EXISTS (SELECT 1 FROM job_disks d WHERE d.job_id = {alias}.id "
            "AND d.image IS NOT NULL "
            "AND (d.removed_utc IS NULL OR d.removed_reason IS NULL "
            "     OR d.removed_reason <> 'transfer'))"
        )

        def transferred() -> Dict[str, Dict[str, Any]]:
            outer = transferred_clause.format(alias="j")
            inner = transferred_clause.format(alias="jobs")
            with self._lock:
                rows = self._conn.execute(
                    f"""
                    SELECT j.vm AS vm, j.id AS job_id, j.status AS status,
                           j.backup_type AS backup_type,
                           j.created_utc AS created_utc,
                           j.finished_utc AS finished_utc,
                           j.vm_config_status AS vm_config_status,
                           j.error AS error,
                           (SELECT d.removed_by FROM job_disks d
                             WHERE d.job_id = j.id AND d.image IS NOT NULL
                             LIMIT 1) AS transferred_to,
                           (SELECT d.removed_utc FROM job_disks d
                             WHERE d.job_id = j.id AND d.image IS NOT NULL
                             LIMIT 1) AS transferred_utc
                      FROM jobs j
                     WHERE j.kind = 'backup' AND j.status = 'success' {outer}
                       AND j.id = (
                           SELECT id FROM jobs
                            WHERE vm = j.vm AND kind = 'backup' AND status = 'success'
                              {inner}
                            ORDER BY created_utc DESC, rowid DESC LIMIT 1
                       )
                    """
                ).fetchall()
            return {row["vm"]: dict(row) for row in rows}

        latest = newest("")
        latest_ok = newest("AND status = 'success'", surviving=True)
        latest_transferred = transferred()

        # A VM that has a schedule but has never been backed up must still be
        # visible, or the most dangerous state of all — monitored, expected to
        # be protected, and never actually protected — is the one nobody sees.
        with self._lock:
            scheduled = [
                row["vm"] for row in self._conn.execute(
                    "SELECT vm FROM schedules WHERE enabled = 1"
                ).fetchall()
            ]

        for vm in scheduled:
            latest.setdefault(vm, {"vm": vm, "job_id": None, "status": None})

        return {
            vm: {
                "last": latest[vm],
                "last_success": latest_ok.get(vm),
                # Present only when every image of the newest success went to a
                # site: the appliance no longer holds the bytes, and its own
                # account of the VM should not read as "never backed up".
                "transferred": latest_transferred.get(vm),
            }
            for vm in latest
        }

    def mark_images_removed(
        self,
        *,
        reason: str,
        job_id: Optional[str] = None,
        images: Optional[List[str]] = None,
        directory: str = "",
        freed_bytes: Optional[Dict[str, int]] = None,
        actor: str = "",
        when: Optional[str] = None,
    ) -> int:
        """Record that images are no longer on disk, and why.

        Called *after* the files are gone, by whichever path removed them. A
        row with no removal record whose file is missing is the interesting
        case: an expected prune and an unexplained disappearance look identical
        without this, and only one of them is worth waking somebody for.

        Only rows not already marked are touched, so the first explanation wins
        and a later sweep cannot rewrite history.

        ``freed_bytes`` maps an image path to the space it occupied on disk, as
        measured just before deletion. It is kept because the only moment that
        number can be known is *before* the file goes, and "how much did we get
        back?" is the question a removal history exists to answer — whereas the
        image's own ``size_bytes`` is the size of the guest's disk and is not
        that answer.

        ``directory`` names the run directory that was deleted, and every image
        under it is marked. That is the identity retention should use: what it
        deleted is a *directory*, and the paths written inside a run's manifest
        are not authoritative. Measured on this estate, two manifests still name
        ``/backup-local/repository/...`` from before the repository was adopted
        onto its NFS target, so matching on them recorded **0 of 1** deletions and
        left an image pruned on purpose looking exactly like one that vanished.
        The prefix is compared with ``substr`` rather than ``LIKE`` because VM
        names contain ``_``, which is a wildcard: a LIKE would match a sibling
        directory that merely shares the first few characters.
        """
        if job_id is None and not images and not directory:
            return 0

        if job_id is not None:
            clause, params = "job_id = ?", [job_id]
        elif directory:
            prefix = directory.rstrip("/") + "/"
            clause, params = "substr(image, 1, ?) = ?", [len(prefix), prefix]
        else:
            placeholders = ", ".join("?" for _ in images or [])
            clause, params = f"image IN ({placeholders})", list(images or [])

        stamp = when or utcnow_iso()
        with self._lock:
            cursor = self._conn.execute(
                f"""
                UPDATE job_disks
                   SET removed_utc = ?, removed_reason = ?, removed_by = ?
                 WHERE {clause}
                   AND image IS NOT NULL
                   AND removed_utc IS NULL
                """,
                (stamp, reason, actor, *params),
            )
            marked = cursor.rowcount or 0

            # Recorded separately because it is keyed by image path rather than
            # by the same clause, and because a caller that did not measure the
            # files (delete_files=False) must leave the column alone rather than
            # write a zero.
            for image, freed in (freed_bytes or {}).items():
                self._conn.execute(
                    """
                    UPDATE job_disks SET removed_bytes = ?
                     WHERE image = ? AND removed_utc = ?
                    """,
                    (int(freed), image, stamp),
                )

            self._conn.commit()

        return marked

    def start_bootcheck(
        self,
        *,
        vm: str,
        at_job: Optional[str],
        datastore: Optional[str],
        actor: str,
        job_id: Optional[str] = None,
        throwaway: Optional[str] = None,
    ) -> int:
        """Open a boot check. Recorded when it starts, like a scrub, so one that
        never finished is visible as still-running rather than as never having
        happened — and with the throwaway's name, so a check killed after it
        registered that VM can be found and removed."""
        with self._lock:
            cursor = self._conn.execute(
                """
                INSERT INTO bootchecks
                    (vm, at_job, started_utc, status, datastore, actor, job_id,
                     throwaway)
                VALUES (?, ?, ?, 'running', ?, ?, ?, ?)
                """,
                (vm, at_job, utcnow_iso(), datastore, actor or "cli", job_id, throwaway),
            )
            self._conn.commit()
        return int(cursor.lastrowid)

    def finish_bootcheck(
        self,
        check_id: int,
        *,
        status: str,
        evidence: str = "",
        kept_vm: Optional[str] = None,
        seconds: Optional[float] = None,
        error: Optional[str] = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE bootchecks
                   SET finished_utc = ?, status = ?, evidence = ?, kept_vm = ?,
                       seconds = ?, error = ?
                 WHERE id = ?
                """,
                (
                    utcnow_iso(),
                    status,
                    evidence or None,
                    kept_vm,
                    seconds,
                    error,
                    int(check_id),
                ),
            )
            self._conn.commit()

    def fail_orphan_bootchecks(self, reason: str = "") -> int:
        """Settle checks left running by a restart. Returns how many there were.

        Called at startup: a check recorded as running when the process died did
        not pass, and leaving it running would make the last-verdict line
        unreadable.

        It is recorded as **cancelled, not failed**. A run that was interrupted
        before it reached a verdict proved nothing, and `failed` is a claim about
        the machine — the word a doctor line and a HIGH alarm carry. Recording a
        power cut there would report "this backup does not boot" about a machine
        nobody finished asking about. The reason text says what happened.

        The reason is a parameter rather than a literal in the SQL, which is how
        the first version of this shipped — a string split across two source lines
        becomes two adjacent SQL literals, which is a syntax error, and nothing
        had ever executed the statement to find out.
        """
        with self._lock:
            cursor = self._conn.execute(
                """
                UPDATE bootchecks
                   SET status = 'cancelled', finished_utc = ?, error = COALESCE(error, ?)
                 WHERE status = 'running'
                """,
                (
                    utcnow_iso(),
                    reason
                    or "the appliance restarted while this boot check was running",
                ),
            )
            self._conn.commit()
        return int(cursor.rowcount)

    def latest_bootchecks(self) -> List[Dict[str, Any]]:
        """The newest check per VM, with the started_utc of the first one.

        Newest per VM rather than a flat list because the question a page or a
        trigger asks is "did the last check of this VM pass?", and a history
        answers that only if somebody reads all of it.
        """
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT b.*
                  FROM bootchecks b
                  JOIN (
                        SELECT vm, MAX(id) AS newest
                          FROM bootchecks
                         GROUP BY vm
                       ) latest
                    ON latest.newest = b.id
                 ORDER BY b.vm
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def list_bootchecks(self, *, vm: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        clauses = []
        params: List[Any] = []
        if vm:
            clauses.append("vm = ?")
            params.append(vm)
        params.append(int(limit))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM bootchecks {where} ORDER BY id DESC LIMIT ?",
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    def boot_proved_jobs(self, vm: str) -> List[str]:
        """The backup jobs of ``vm`` a boot check has passed (G3: retention keeps
        the newest of them). A run's directory ends with its job's first 8 chars."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT at_job FROM bootchecks WHERE vm = ? AND status = 'passed' "
                "AND at_job IS NOT NULL AND at_job != ''",
                (vm,),
            ).fetchall()
        return [str(row[0]) for row in rows]

    def no_known_good_vms(self) -> List[str]:
        """VMs this appliance still holds backups of (a successful backup with a
        disk retention has not removed), none of which a boot check passed.

        Not a VM whose schedule names an agent: that agent captures it now, its
        report answers for its proof, and what is held here is what was left from
        before the move (mail01, 2026-10-14) - not a gap to alarm on."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT DISTINCT j.vm FROM jobs j
                 WHERE j.kind = 'backup' AND j.status = 'success'
                   AND EXISTS (SELECT 1 FROM job_disks d
                                WHERE d.job_id = j.id AND d.removed_utc IS NULL)
                   AND j.vm NOT IN (SELECT s.vm FROM schedules s WHERE s.agent != '')
                   AND j.vm NOT IN (
                       SELECT h.vm FROM jobs h JOIN bootchecks b ON b.at_job = h.id
                        WHERE h.kind = 'backup' AND h.status = 'success' AND b.status = 'passed'
                          AND EXISTS (SELECT 1 FROM job_disks e
                                       WHERE e.job_id = h.id AND e.removed_utc IS NULL))
                 ORDER BY j.vm
                """
            ).fetchall()
        return [str(row[0]) for row in rows]

    def record_orphan_snapshot(
        self,
        vm: str,
        snapshot: str,
        *,
        source: str,
        detail: Optional[str] = None,
        when: Optional[str] = None,
    ) -> None:
        """Note that this VM has a leftover backup snapshot.

        ``first_seen_utc`` is kept from the first report and only
        ``last_seen_utc`` moves, because the age of the problem is the thing that
        decides how loudly to shout about it — a snapshot noticed a minute ago is
        a run that may still be finishing, and one noticed a day ago is why
        tonight's backup will fail.
        """
        if not vm or not snapshot:
            return
        moment = when or utcnow_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO orphan_snapshots
                    (vm, snapshot, first_seen_utc, last_seen_utc, source, detail)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(vm) DO UPDATE SET
                    snapshot = excluded.snapshot,
                    last_seen_utc = excluded.last_seen_utc,
                    source = excluded.source,
                    detail = excluded.detail
                """,
                (vm, snapshot, moment, moment, source, detail),
            )
            self._conn.commit()

    def clear_orphan_snapshot(self, vm: str) -> bool:
        """Forget a VM's leftover, because it is gone. True when one was there."""
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM orphan_snapshots WHERE vm = ?", (vm,)
            )
            self._conn.commit()
        return bool(cursor.rowcount)

    def list_orphan_snapshots(self) -> List[Dict[str, Any]]:
        """Every VM currently believed to have a leftover, oldest first."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT vm, snapshot, first_seen_utc, last_seen_utc, source, detail
                  FROM orphan_snapshots
                 ORDER BY first_seen_utc
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def reconcile_orphan_snapshots(
        self, checked: Iterable[str], found: Dict[str, str]
    ) -> List[str]:
        """Record a scan's findings and forget the VMs it proved are clean.

        ``checked`` is what the scan could actually see: a VM it could not
        enumerate is left alone rather than treated as clean, because "we could
        not look" and "we looked and it is fine" are different answers and only
        one of them should clear an alarm. Returns the VMs forgotten.
        """
        checked_set = {name for name in checked if name}
        found_set = {name: snapshot for name, snapshot in found.items() if name}

        for vm, snapshot in found_set.items():
            self.record_orphan_snapshot(vm, snapshot, source="scan")

        forgotten: List[str] = []
        for row in self.list_orphan_snapshots():
            vm = str(row["vm"])
            # Only a scan's own findings may be cleared by a scan. A leftover a
            # failed teardown reported is left for a run or a removal to resolve,
            # unless this scan proved it gone.
            if vm in found_set or vm not in checked_set:
                continue
            if self.clear_orphan_snapshot(vm):
                forgotten.append(vm)
        return forgotten

    def recent_removals(self, limit: int = 50) -> List[Dict[str, Any]]:
        """Images that were deliberately removed, newest first.

        The counterpart to :meth:`mark_images_removed`. A removal is recorded so
        that a planned prune and a disappearance can be told apart; this is how
        anybody actually *sees* that record, rather than reading the database.
        """
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT d.job_id, d.disk_key, d.image, d.size_bytes,
                       d.removed_bytes, d.removed_utc, d.removed_reason,
                       d.removed_by, j.vm, j.created_utc, j.backup_type
                  FROM job_disks d
                  JOIN jobs j ON j.id = d.job_id
                 WHERE d.removed_utc IS NOT NULL
                 ORDER BY d.removed_utc DESC, j.created_utc DESC, d.disk_key
                 LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
        return [dict(row) for row in rows]

    def live_backup_images(self) -> List[Dict[str, Any]]:
        """Every live image of a successful backup, with its content digest.

        For grouping by content: two rows of the same VM and disk with the same
        digest hold the same bytes.
        """
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT j.vm, j.id AS job_id, j.created_utc, d.disk_key, d.image,
                       d.sha256, d.backup_type, d.size_bytes
                  FROM job_disks d
                  JOIN jobs j ON j.id = d.job_id
                 WHERE j.kind = 'backup'
                   AND d.status = 'success'
                   AND d.image IS NOT NULL
                   AND d.sha256 IS NOT NULL
                   AND d.removed_utc IS NULL
                 ORDER BY j.vm, d.disk_key, j.created_utc
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def failed_run_images(self) -> List[Dict[str, Any]]:
        """Images still in the repository from a backup run that failed.

        A run that dies part-way has already published whatever it finished, and
        nothing has ever reported the space that holds.
        """
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT j.id AS job_id, j.vm, j.status, j.finished_utc, j.error,
                       d.disk_key, d.image
                  FROM jobs j
                  JOIN job_disks d ON d.job_id = j.id
                 WHERE j.kind = 'backup'
                   AND j.status IN ('failed', 'cancelled')
                   AND d.image IS NOT NULL
                   AND d.removed_utc IS NULL
                 ORDER BY j.created_utc DESC, d.disk_order
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def images_depending_on(self, images: List[str]) -> List[Dict[str, Any]]:
        """Images that claim one of ``images`` as their parent.

        Deleting a parent leaves every delta built on it unrestorable, so this is
        what stops an operator from breaking a chain by tidying up.

        Only rows with an image of their own count. A *failed* job records the
        parent it was going to build on without ever writing a delta, so counting
        it reported a dependency that does not exist — and reported it as
        "w11 disk 2000" a second time, which reads like a forked chain and sends
        the operator looking for a problem that is not there. Left unfiltered it
        can also block a delete permanently, when the only row pointing at a
        parent belongs to a job that failed before writing anything.
        """
        if not images:
            return []
        placeholders = ", ".join("?" for _ in images)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT d.job_id, d.disk_key, d.image, d.parent_image, j.vm,
                       j.status, j.created_utc
                  FROM job_disks d
                  JOIN jobs j ON j.id = d.job_id
                 WHERE d.parent_image IN ({placeholders})
                   AND d.image IS NOT NULL
                   AND d.removed_utc IS NULL
                 ORDER BY j.created_utc
                """,
                list(images),
            ).fetchall()
        return [dict(row) for row in rows]

    def images_removed_for_job(self, job_id: str) -> List[Dict[str, Any]]:
        """The removal records for one job's images."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT disk_key, image, removed_utc, removed_reason, removed_by
                  FROM job_disks
                 WHERE job_id = ? AND removed_utc IS NOT NULL
                 ORDER BY disk_order, disk_key
                """,
                (job_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def queue_depth(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM jobs WHERE status = 'queued'"
            ).fetchone()
        return int(row["n"]) if row else 0

    def mark_interrupted_jobs(self, reason: str) -> int:
        """Fail jobs left non-terminal by a crash or restart.

        These cannot be resumed safely: the temporary snapshot may still exist on
        the ESXi host, and blindly retrying would stack another one on top of it.
        """
        now = utcnow_iso()
        with self._lock:
            cursor = self._conn.execute(
                """
                UPDATE jobs
                SET status = 'failed',
                    finished_utc = ?,
                    error = ?
                WHERE status IN ('queued', 'running')
                """,
                (now, reason),
            )
            self._conn.commit()
            changed = cursor.rowcount or 0

            if changed:
                self._conn.execute(
                    """
                    UPDATE job_disks
                    SET status = 'failed',
                        error = ?
                    WHERE status IN ('pending', 'running')
                    """,
                    (reason,),
                )
                self._conn.commit()

        return changed


def _restore_dict(row: sqlite3.Row) -> Dict[str, Any]:
    """The restore parameters of a job, as the API reports them."""
    try:
        disks = json.loads(row["disks"] or "[]")
    except (TypeError, ValueError):
        disks = []
    try:
        result = json.loads(row["result"]) if row["result"] else None
    except (TypeError, ValueError):
        result = None

    return {
        "output_dir": row["output_dir"],
        "at": row["at_point"],
        "disks": disks,
        "verify": bool(row["verify"]),
        "with_config": bool(row["with_config"]),
        "datastore": row["datastore"],
        "datastore_dir": row["datastore_dir"],
        "attach": bool(row["attach"]),
        "upload": bool(row["upload"]),
        "no_native": bool(row["no_native"]),
        "new_vm": _column(row, "new_vm"),
        "new_vm_folder": _column(row, "new_vm_folder"),
        "new_vm_resource_pool": _column(row, "new_vm_resource_pool"),
        "leftovers_cleared_utc": _column(row, "leftovers_cleared_utc"),
        "power_on": bool(_column(row, "power_on") or 0),
        "method": _column(row, "method"),
        "result": result,
    }


def _scrub_dict(row: sqlite3.Row) -> Dict[str, Any]:
    """A scrubs row, with its two JSON columns decoded.

    A malformed JSON column decodes to empty rather than raising: a scrub record
    is diagnostic, and losing the detail is better than making /monitor unusable.
    """
    try:
        counts = json.loads(row["counts"]) if row["counts"] else {}
    except (TypeError, ValueError):
        counts = {}
    try:
        problems = json.loads(row["problem_images"]) if row["problem_images"] else []
    except (TypeError, ValueError):
        problems = []

    return {
        "id": row["id"],
        "status": row["status"],
        "started_utc": row["started_utc"],
        "finished_utc": row["finished_utc"],
        "seconds": row["seconds"],
        "checked": int(row["checked"] or 0),
        "problems": int(row["problems"] or 0),
        "counts": counts if isinstance(counts, dict) else {},
        "problem_images": problems if isinstance(problems, list) else [],
        "limited": int(row["limited"] or 0),
        "actor": row["actor"],
        "error": row["error"],
    }


def _job_dict(row: sqlite3.Row, disk_rows, restore_row=None) -> Dict[str, Any]:
    """Convert a jobs row plus its disk rows into the API's Job shape."""
    disks = [
        {
            "key": disk["disk_key"],
            "label": disk["label"] or "",
            "source_vmdk": disk["source_vmdk"] or "",
            "image": disk["image"],
            "size_bytes": disk["size_bytes"],
            "digest": disk["sha256"],
            "status": disk["status"],
            "error": disk["error"],
            "backup_type": _column(disk, "backup_type") or "full",
            "parent_image": _column(disk, "parent_image"),
            "change_id": _column(disk, "change_id"),
            "changed_bytes": _column(disk, "changed_bytes"),
            "hash_kind": _column(disk, "hash_kind"),
            # Why this image is not on disk, or None when it still is. The UI
            # and the API both need to tell "pruned as planned" from "gone".
            "removed_utc": _column(disk, "removed_utc"),
            "removed_reason": _column(disk, "removed_reason"),
            "removed_by": _column(disk, "removed_by"),
        }
        for disk in disk_rows
    ]

    bytes_total = int(row["bytes_total"] or 0)
    bytes_done = int(row["bytes_done"] or 0)
    percent = row["percent"]
    if percent is None:
        percent = 0.0

    return {
        "id": row["id"],
        "vm": row["vm"],
        "moid": row["moid"],
        "status": row["status"],
        "created_utc": row["created_utc"],
        "started_utc": row["started_utc"],
        "finished_utc": row["finished_utc"],
        "snapshot_name": row["snapshot_name"],
        "verify": bool(row["verify"]),
        "percent": round(float(percent), 2),
        "bytes_done": bytes_done,
        "bytes_total": bytes_total,
        "error": row["error"],
        "kind": _column(row, "kind") or "backup",
        "backup_type": _column(row, "backup_type") or "full",
        "trigger": _column(row, "trigger") or "manual",
        # Whether the VM's own definition travelled with these disks.
        "vm_config_status": _column(row, "vm_config_status"),
        "vm_config_dir": _column(row, "vm_config_dir"),
        "vm_config_bytes": _column(row, "vm_config_bytes"),
        "vm_config_error": _column(row, "vm_config_error"),
        "guest_agent_status": _column(row, "guest_agent_status"),
        "guest_agent_detail": _column(row, "guest_agent_detail"),
        # Present only for a restore job; None for a backup.
        "restore": _restore_dict(restore_row) if restore_row is not None else None,
        "disks": disks,
    }


def _column(row: sqlite3.Row, name: str):
    """Read a column that may not exist on a database mid-upgrade."""
    try:
        return row[name]
    except (IndexError, KeyError):
        return None


def backup_summary(job: Dict[str, Any]) -> Dict[str, Any]:
    """Project a Job dict into the API's Backup shape."""
    total_bytes = sum(
        int(disk["size_bytes"] or 0)
        for disk in job["disks"]
        if disk.get("size_bytes")
    )

    return {
        "job_id": job["id"],
        "vm": job["vm"],
        "moid": job["moid"],
        "created_utc": job["created_utc"],
        "finished_utc": job["finished_utc"],
        "status": job["status"],
        "backup_type": job.get("backup_type") or "full",
        "trigger": job.get("trigger") or "manual",
        # Whether the VM's own definition (.vmx/.nvram/descriptors) was captured
        # with these disks. Without it only the disks can be rebuilt.
        "vm_config_status": job.get("vm_config_status"),
        "vm_config_dir": job.get("vm_config_dir"),
        "vm_config_bytes": job.get("vm_config_bytes"),
        "vm_config_error": job.get("vm_config_error"),
        # What the guest's agent was doing when this image was captured. A
        # 'silent' image cannot be proved to boot by a check that asks inside it.
        "guest_agent_status": job.get("guest_agent_status"),
        "guest_agent_detail": job.get("guest_agent_detail"),
        "total_bytes": total_bytes,
        "disk_count": len(job["disks"]),
        "disks": [
            {
                "key": disk["key"],
                "label": disk["label"],
                "image": disk["image"],
                "size_bytes": disk["size_bytes"],
                # Already mapped by _job_dict, so this is the exposed name, not
                # the column name.
                "digest": disk["digest"],
                "status": disk["status"],
                # Chain fields, so the repository can show what a delta was
                # built on and how much it actually contains.
                "backup_type": disk.get("backup_type") or "full",
                "parent_image": disk.get("parent_image"),
                "changed_bytes": disk.get("changed_bytes"),
                "hash_kind": disk.get("hash_kind"),
            }
            for disk in job["disks"]
        ],
    }
