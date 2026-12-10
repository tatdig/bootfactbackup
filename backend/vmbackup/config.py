"""Configuration loading and validation.

The config file is the single source of truth for both the engine and the API.
It is parsed once at start-up into immutable-ish dataclasses so that no other
module has to know the YAML shape or worry about missing keys.

Validation is deliberately strict and happens up front: a backup daemon that
starts successfully and then discovers halfway through a run that a path was
misspelled is far worse than one that refuses to start.
"""

from __future__ import annotations

import re
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import yaml

from .errors import ConfigError

DEFAULT_CONFIG_PATH = "/etc/vmbackup/config.yaml"
CONFIG_ENV_VAR = "VMBACKUP_CONFIG"

VALID_READERS = ("vddk", "hotadd")
VALID_NBD_MODES = ("userspace", "kernel")
VALID_DISK_MODES = ("all", "first")
VALID_ENDPOINT_KINDS = ("auto", "vcenter", "esxi")

#: A single NFS mount option, as `storage.nfs_options` may spell it.
_NFS_OPTION = re.compile(r"\A[A-Za-z0-9_]+(=[A-Za-z0-9_.:-]+)?\Z")


#: What a site name may contain. Deliberately narrow: the name keys a stored
#: report, appears in ``/sites/{name}/report`` and is written into ``sites`` rows,
#: so spaces, slashes and quotes must not get in from a config file.
_SITE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def _section(raw: Dict[str, Any], key: str, *, required: bool = True) -> Dict[str, Any]:
    value = raw.get(key)
    if value is None:
        if required:
            raise ConfigError(f"Missing required config section: '{key}'")
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"Config section '{key}' must be a mapping, got {type(value).__name__}")
    return value


def _req_str(data: Dict[str, Any], key: str, where: str) -> str:
    value = data.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        raise ConfigError(f"Missing required key '{where}.{key}'")
    if not isinstance(value, str):
        raise ConfigError(f"'{where}.{key}' must be a string")
    return value.strip()


def _opt_str(data: Dict[str, Any], key: str, default: str, where: str) -> str:
    value = data.get(key, default)
    if value is None:
        return default
    if not isinstance(value, str):
        raise ConfigError(f"'{where}.{key}' must be a string")
    return value.strip()


def _opt_bool(data: Dict[str, Any], key: str, default: bool, where: str) -> bool:
    value = data.get(key, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in ("true", "yes", "on", "1"):
        return True
    if isinstance(value, str) and value.lower() in ("false", "no", "off", "0"):
        return False
    raise ConfigError(f"'{where}.{key}' must be a boolean")


def _opt_int(data: Dict[str, Any], key: str, default: int, where: str) -> int:
    value = data.get(key, default)
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ConfigError(f"'{where}.{key}' must be an integer") from None


def _opt_str_tuple(
    data: Dict[str, Any], key: str, default: Tuple[str, ...], where: str
) -> Tuple[str, ...]:
    """A list of names, accepted as a YAML list or as a comma-separated string.

    Both spellings are in use in the field, and refusing one of them would be a
    configuration error an operator has to discover by reading source.
    """
    value = data.get(key)
    if value is None:
        return default
    if isinstance(value, str):
        value = [part.strip() for part in value.split(",")]
    if not isinstance(value, (list, tuple)) or not all(
        isinstance(item, str) for item in value
    ):
        raise ConfigError(f"'{where}.{key}' must be a list of strings")
    return tuple(item.strip() for item in value if item.strip())


def _choice(data: Dict[str, Any], key: str, default: str, allowed: tuple, where: str) -> str:
    value = _opt_str(data, key, default, where).lower()
    if value not in allowed:
        raise ConfigError(
            f"'{where}.{key}' must be one of {', '.join(allowed)}; got '{value}'"
        )
    return value


def read_secret(path: str, *, what: str) -> str:
    """Read a single-line secret from a file, refusing empty or unreadable files."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(f"{what} file not found: {path}") from None
    except PermissionError:
        raise ConfigError(f"{what} file is not readable (check ownership/mode): {path}") from None
    except OSError as exc:
        raise ConfigError(f"{what} file could not be read: {path}: {exc}") from None

    secret = text.strip()
    if not secret:
        raise ConfigError(f"{what} file is empty: {path}")
    return secret


@dataclass(frozen=True)
class ApiConfig:
    host: str
    port: int
    token_file: str
    database: str
    log_dir: str
    #: Optional read-only token for monitoring. Deliberately separate from
    #: ``token_file``: the main token can start and cancel jobs and begin
    #: restores, and a monitoring system must never hold that.
    monitor_token_file: str = ""
    #: Optional token a remote **site** reports with. Separate again, and for a
    #: sharper reason: a site runner sits on somebody else's host, holds that
    #: host's credentials, and only ever needs to say what it has backed up. The
    #: main token would let a compromised site delete every backup here.
    site_token_file: str = ""


@dataclass(frozen=True)
class SiteConfig:
    """One remote site this appliance may *fetch* a report from.

    A site pushes facts and never pulls anything, which is the design. But this
    appliance's API listens on loopback deliberately, so a site 300 miles away
    cannot reach it; the site writes its report to a file instead and the
    appliance reads that file over the SSH access it already has. That needs the
    site's address, an account and a key, which is what this holds.

    ``user`` is deliberately not optional: the account is one that can read the
    report and nothing else, and the key installed there should be restricted to
    the one command (see ``the project's design notes``).
    """

    name: str
    host: str
    user: str
    id_file: str
    #: Where the site writes the report. The same path its intake uses.
    report_path: str = "/var/lib/vmbackup/report.json"
    #: The key this manager dispatches jobs with. Separate from ``id_file`` on
    #: purpose: that one is pinned to `cat`ing the report, and widening it to
    #: include writing jobs would mean a single credential that can both read and
    #: write. Two keys, two forced commands, and either can be revoked alone.
    dispatch_id_file: str = "/etc/vmbackup/dispatch.key"
    #: Where this manager drops job documents for the agent to claim, and where
    #: the agent leaves the results. Both are ordinary directories on the agent,
    #: written through the two forced commands its account is allowed to run —
    #: the manager never gets a shell there, and never needs one.
    jobs_path: str = "/var/lib/vmbackup/jobs"
    results_path: str = "/var/lib/vmbackup/results"
    port: int = 22
    #: Per-attempt bound. A site that does not answer costs this, not a hang.
    timeout_seconds: int = 30


@dataclass(frozen=True)
class DeskConfig:
    """A site's restore desk, whose malware-scan verdicts this manager fetches.

    Read the way a site's report is: over SSH with a key the desk pins to one
    ``cat`` of its summary. ``mounts`` names, for each repository the desk mounts
    (``/mnt/repo/<mount>``), the agent whose repository it is, so a verdict lands
    on the right site.
    """

    name: str
    host: str
    user: str
    mounts: Dict[str, str]
    id_file: str = "/etc/vmbackup/site-fetch.key"
    report_path: str = "/var/lib/vmbackup-scan/summary.json"
    port: int = 22
    timeout_seconds: int = 30
    #: The manager's desk-access key (root on the desk, pinned to
    #: ``vmbackup-desk-access exchange``): set once the desk's tunnel keys are set
    #: up, and only then are operators' keys managed for it.
    access_id_file: Optional[str] = None
    access_user: str = "root"
    #: The local port the operator's launcher forwards to this desk's RDP. One per
    #: desk: Windows keeps saved passwords and trusted certificates by address, so
    #: two desks on the same 127.0.0.1 port would be taken for one machine.
    launcher_port: int = 13389
    #: Where an operator's PC reaches the desk's SSH for the tunnel, when that is
    #: not where the manager reaches it: a desk in a container is on the Compose
    #: network for the manager and on a port of its Docker host for operators.
    operator_host: str = ""
    operator_port: int = 22
    #: The account a desk VM takes signed updates on (the agents' channel;
    #: deploy/update-agents.sh). Unset: not updated that way (a desk in a container
    #: is updated with its image).
    update_user: str = ""
    #: A remote desk (add-desk.sh --remote): the Docker site whose host it runs on.
    #: update-agents.sh sends it its update over that host's update channel.
    update_site: str = ""


@dataclass(frozen=True)
class VSphereConfig:
    """The vSphere endpoint: either a vCenter server or a standalone ESXi host.

    Everything downstream treats the two the same way; only the Managed Object
    Reference format and the *meaning* of a VM name differ, and both are handled
    in :mod:`vmbackup.vsphere`.
    """

    host: str
    port: int
    user: str
    password_file: str
    thumbprint: str
    verify_ssl: bool
    #: "auto" (detect from the server), "vcenter" or "esxi".
    #: Asserting the expected type turns a misconfiguration — for example
    #: pointing at a single host when the operator meant the vCenter — into a
    #: clear failure instead of a backup that silently sees only part of the
    #: inventory.
    kind: str
    #: Optional datacenter name used to scope VM lookup when names collide.
    datacenter: str

    @property
    def configured(self) -> bool:
        """False on a manager with no ``vsphere`` section (other sites only)."""
        return bool(self.host)


@dataclass(frozen=True)
class StorageConfig:
    staging: str
    #: Where backups go when no storage target is chosen from the interface.
    repository: str
    #: Where the appliance mounts the targets it manages itself (the datastore
    #: and NFS modes). One root for all of them, so the mounts it owns can be
    #: found and taken down again.
    mount_root: str = "/mnt/vmbackup"
    #: Extra NFS mount options, appended to the appliance's own (`rw,nolock`).
    #: In config, not in a request: mount options can weaken or break the
    #: filesystem, so they are validated and only root can change them.
    nfs_options: str = ""


@dataclass(frozen=True)
class NbdConfig:
    mode: str
    port: int
    device: str
    startup_timeout: int
    vddk_libdir: str
    #: Optional VDDK transport restriction, e.g. ``file`` or ``file:nbd``.
    #: Empty means "let the plugin choose".
    vddk_transports: str
    #: Pass --verbose to nbdkit. Off by default because the VDDK plugin emits
    #: thousands of debug lines per minute.
    verbose: bool
    #: How a vSphere disk is read for a capture (TODO P25): ``hotadd`` (the
    #: snapshot's disk attached to this agent's own VM by the API and served by
    #: nbdkit's file plugin), or ``vddk`` (nbdkit's VDDK plugin, only where an
    #: operator installed VDDK: it is not part of Bootfact since 2026-10-27).
    reader: str = "hotadd"
    #: How a vSphere disk is written for a boot check or a restore: ``hotadd``
    #: (the new disk attached to this agent's own VM) or ``vddk`` (a writable
    #: VDDK export; TODO P25).
    writer: str = "hotadd"


@dataclass(frozen=True)
class BackupConfig:
    verify: bool
    sparse_size: str
    disk_mode: str
    cancel_grace_seconds: int
    cleanup_failed_staging: bool
    retention_keep_last: int
    #: Never let free space on the staging filesystem fall below this many
    #: bytes. 0 disables the guard, which is dangerous: filling the filesystem
    #: that holds staging can take down the whole host.
    min_free_bytes: int
    #: Whether this manager backs VMs up itself. Off since 2026-10-14: every VM
    #: is captured by an agent (the manager does no agent work), so the
    #: scheduler, the API and the CLI refuse a local backup. On again only as a
    #: deliberate edit, e.g. while an agent cannot be had. Restores and boot
    #: checks of what the manager still holds are not affected. The vmware
    #: agent's own engine never reads it.
    local_backups: bool = False


#: What the scheduler, the API and the CLI say when asked for a local backup.
LOCAL_BACKUPS_OFF = (
    "this manager does not back up or restore VMs itself (TODO P27, 2026-10-21): "
    "each site's agent does - give the VM's schedule an agent, or send the job "
    "to one (Jobs, Restore, or 'vmbackup dispatch')"
)


@dataclass(frozen=True)
class JournalsConfig:
    """The machines whose rotated journal files the manager keeps (vmbackup.journals)."""

    enabled: bool = False
    dir: str = "/var/lib/vmbackup/journals"
    keep_days: int = 90
    #: The manager's journal key: each machine pins it to vmbackup-journal-share
    #: (list and cat archived journal files, through the systemd-journal group).
    key: str = "/etc/vmbackup/journals.key"
    #: name -> user@host; the list is the allow-list.
    hosts: Dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class LogTarget:
    """Where one site's agent forwards its logs; ``host`` empty means no forwarding."""

    host: str = ""
    port: int = 514
    protocol: str = "tcp"


@dataclass(frozen=True)
class LogForwardingConfig:
    """Whether the manager sets each agent's log forwarding, and to where (vmbackup.logforward).

    ``managed`` false (no ``log_forwarding:`` section) leaves every agent as it
    is: the manager pushes nothing. The Settings page can override all of it
    (stored in the database); this is the file's half.
    """

    managed: bool = False
    default: LogTarget = field(default_factory=LogTarget)
    #: site name -> its own target (host "" turns forwarding off for that site).
    sites: Dict[str, LogTarget] = field(default_factory=dict)


@dataclass(frozen=True)
class NasHost:
    """One NAS whose snapshots the manager watches (G2a, vmbackup.nassnaps)."""

    #: https://address of its web interface; its REST API is under /api/v2.0.
    url: str
    #: A root-only file holding an API key of a read-only user on that NAS.
    key_file: str
    #: SHA-256 of its TLS certificate: pinned, so the key is never sent elsewhere.
    #: Empty when ``ca_file`` is set instead.
    fingerprint: str
    #: The datasets that hold backups, e.g. tank/vmbackup-vmware.
    datasets: Tuple[str, ...] = ()
    #: Instead of a fingerprint: a PEM file of the CA that issues its certificate
    #: (an ACME-renewed one changes every renewal). Only that CA is trusted, and the
    #: certificate must name the url's host.
    ca_file: str = ""


@dataclass(frozen=True)
class NasSnapshotsConfig:
    """Snapshots on every backup dataset, and an alarm when one is missing or old."""

    #: A dataset whose newest snapshot is older than this is a problem.
    max_age_hours: int = 26
    hosts: Dict[str, NasHost] = field(default_factory=dict)


@dataclass(frozen=True)
class VmEntry:
    moid: Optional[str] = None
    label: Optional[str] = None


@dataclass(frozen=True)
class SchedulerConfig:
    """Automatic execution of per-VM schedules."""

    enabled: bool
    #: How often the scheduler looks for due work.
    poll_seconds: int
    #: How late a missed run may still fire. Bounded so that a daemon which was
    #: down for a week does not surprise an operator by starting backups at an
    #: arbitrary moment.
    grace_seconds: int
    #: How soon an agent's capture that found its machine unreachable (a laptop
    #: asleep at the scheduled time) is tried again, inside the grace window.
    retry_seconds: int = 30 * 60
    #: A passed boot check of an unchanged image is renewed once it is this many
    #: days old, one VM per site per day, outside production hours (TODO P2,
    #: vmbackup.renewal). 0 turns renewal off.
    bootcheck_renew_days: int = 30


@dataclass(frozen=True)
class ScrubConfig:
    """Scheduled integrity verification of the stored repository.

    This is running :func:`vmbackup.verify.verify_repository`
    on a timer so that "is the repository still good?" stops depending on
    somebody remembering to ask. Verification is read-only, which is why two of
    the defaults differ from :class:`SchedulerConfig`.
    """

    enabled: bool
    time_of_day: str
    days: str
    timezone: str
    #: Verify only the newest N images. 0 means every stored image, which is the
    #: honest answer but gets slower as the repository grows.
    limit: int
    #: How late a missed scrub may still fire. Unlike a backup, a late scrub is
    #: harmless -- it only reads -- so the default is 0, meaning "no bound: run
    #: it as soon as the appliance is back". A backup is bounded because firing
    #: a week-old backup at an arbitrary moment is worse than skipping it.
    grace_seconds: int
    poll_seconds: int


@dataclass(frozen=True)
class BootcheckConfig:
    """Boot verification: restore the newest backup, boot it, ask the guest.

    Integrity verification proves the bytes are the bytes. It cannot say the
    machine comes up, which is what a restore is *for* — so this restores the
    newest chain into a throwaway VM on a scratch datastore, powers it on with
    its network adapters disconnected, and waits for the guest to answer.

    Off by default in the sense that nothing runs it on a timer: a job that boots
    virtual machines should be asked for, not scheduled on an appliance before
    anybody has watched it work.
    """

    #: Where the throwaway VM's disks go. Empty means the check must be told.
    datastore: str
    #: The inventory folder the throwaway VMs are registered in, so they are
    #: findable in one place and cannot be mistaken for real machines.
    folder: str
    #: How long to wait for evidence from inside the guest before giving up. The
    #: verdict for "powered on and nothing answered" is its own answer, not a
    #: failure, so this is a patience setting rather than a threshold.
    timeout_seconds: int
    #: Keep the throwaway VM when the check does not pass, so the console and the
    #: .vmx are there to look at. A passing check's disks are tens of gigabytes.
    keep_on_failure: bool


@dataclass(frozen=True)
class MariadbConfig:
    """The web tier's database, when its dump travels with the catalogue.

    E3 covers the *audit trail*, and the audit trail lives here, not in SQLite:
    accounts, roles and every recorded action are in MariaDB. ``sessions`` is
    excluded by default because it is ephemeral and a backup is a poor place to
    keep live session tokens.
    """

    enabled: bool
    host: str
    port: int
    name: str
    user: str
    password_file: str
    exclude_tables: Tuple[str, ...]


@dataclass(frozen=True)
class ApplianceBackupConfig:
    """The appliance backing up its own configuration and history.

    Off by default, and deliberately: this writes a bundle into the repository,
    and an appliance should not start doing that because a version was upgraded.
    What it protects is the thing the images cannot tell you — which schedules
    existed, what ran, and who did what.
    """

    enabled: bool
    #: Bundles to retain per appliance. Two is the floor an operator asked for;
    #: at ~200 KB the honest reason to raise it is history depth, not space.
    keep: int
    #: When it runs. Default 03:30, after the nightly backups and around the same
    #: hour as the integrity scrub, so the appliance writes its own catalogue once
    #: the images are settled.
    time_of_day: str
    days: str
    timezone: str
    #: How late a missed slot may still fire. The bundle is small and read-mostly,
    #: so catching up is harmless; 0 means no bound.
    grace_seconds: int
    poll_seconds: int
    #: The bundle holds the vCenter password, the database password and the API
    #: token, because a configuration backup nobody can use is useless. That
    #: makes the destination a credential archive, and saying so is part of the
    #: feature.
    include_secrets: bool
    mariadb: MariadbConfig
    #: The PEM certificate the secrets (and the web tier's dump) are encrypted
    #: to. Its private key is kept off the appliance and off
    #: the NAS. Without it nothing sensitive is written to the bundle at all:
    #: the share is readable by more than this appliance, so a secret is never
    #: put there in the clear.
    secrets_recipient: str = "/etc/vmbackup/secrets-recipient.crt"


@dataclass(frozen=True)
class VmSettings:
    allow_unlisted_vms: bool = True
    entries: Dict[str, VmEntry] = field(default_factory=dict)


@dataclass(frozen=True)
class SmtpConfig:
    """Outbound mail. Off unless explicitly enabled."""

    enabled: bool
    host: str
    port: int
    user: str
    #: Optional file holding the SMTP password, root-owned mode 0600. The
    #: password is never written in config.yaml, matching every other secret.
    password_file: str
    sender: str
    recipients: Tuple[str, ...]
    #: STARTTLS on a submission port (587). Ignored when implicit_tls is set.
    starttls: bool
    #: Implicit TLS (smtps, usually 465).
    implicit_tls: bool
    #: Verify the server's certificate. Turning this off is a real weakening and
    #: is documented as one; a self-signed internal relay is the usual reason.
    verify_ssl: bool
    timeout_seconds: int
    #: Public addresses (``to_short``): each gets a short message - the kind of
    #: problem and the site, never a machine, host, path or error - while
    #: ``recipients`` (``to``) are private and get the full text (vmbackup.recipients).
    recipients_short: Tuple[str, ...] = ()


@dataclass(frozen=True)
class WebhookConfig:
    """A JSON POST to an HTTP endpoint. Off unless explicitly enabled."""

    enabled: bool
    #: The URL, which may itself be a secret (a Slack/Teams hook token). Prefer
    #: ``url_file`` so it stays out of config.yaml.
    url: str
    url_file: str
    #: Extra headers, e.g. Authorization. Inline because config.yaml is 0640
    #: root:root; use url_file for anything that must not be in the config.
    headers: Dict[str, str]
    #: Verify the endpoint's TLS certificate. Turning this off is a real
    #: weakening; the usual reason is an internal endpoint with a self-signed
    #: certificate.
    verify_ssl: bool
    timeout_seconds: int


@dataclass(frozen=True)
class DigestConfig:
    """The daily "what is the state of protection?" message."""

    enabled: bool
    time_of_day: str
    days: str
    timezone: str
    #: Only send when something is wrong. Off by default on purpose: a digest
    #: that always arrives is a heartbeat, and its *absence* is then also an
    #: alarm. See docs/NOTIFICATIONS.md.
    only_when_problems: bool


@dataclass(frozen=True)
class ProofConfig:
    """The weekly proof report: per machine, its last backup, whether it boots,
    its malware scan and its last known-good backup - for a reader who does not
    watch the monitoring. Off until switched on."""

    enabled: bool = False
    #: The day(s) it goes out, and when.
    days: str = "mon"
    time_of_day: str = "08:00"
    timezone: str = ""
    #: Who gets it; empty: the notification recipients (notify.smtp.to). A
    #: manager or a client can be given this report without the alerts.
    recipients: Tuple[str, ...] = ()


@dataclass(frozen=True)
class NotifyConfig:
    """Telling somebody when something breaks.

    Every event is off until a transport is enabled, so a misconfigured section
    cannot silently swallow an alert: with nothing enabled the appliance reports
    ``notifications.enabled: false`` on /monitor rather than looking quiet.
    """

    enabled: bool
    poll_seconds: int
    on_failure: bool
    on_cancel: bool
    on_scrub_problems: bool
    max_attempts: int
    retry_seconds: int
    smtp: SmtpConfig
    webhook: WebhookConfig
    digest: DigestConfig
    #: A remote site went stale, reported an error or a share problem, failed
    #: a boot check, or has VMs overdue (see health.site_problems).
    on_site_problems: bool = True
    #: A scheduled VM whose newest backup cannot be restored from disk.
    on_unrestorable: bool = True
    #: Report snapshots older than this many days on any VM, whoever took them
    #: (digest and /monitor). 0 switches the scan off.
    old_snapshot_days: int = 7
    #: Snapshot names never reported: Content Library template bases.
    old_snapshot_ignore: Tuple[str, ...] = ("vm-template-snapshot",)
    #: Also send one alert per old snapshot, not only the digest line.
    on_old_snapshots: bool = True
    #: The weekly proof report.
    proof: ProofConfig = ProofConfig()
    #: A site's repository is a problem when it is fuller than this share, or has
    #: less than ``site_repository_free_min_gib`` free (health.repository_problem).
    #: The defaults are the manager's own repository's Zabbix macros; 0 turns either
    #: check off.
    site_repository_used_max_percent: int = 90
    site_repository_free_min_gib: int = 20

    def transports(self) -> list:
        """The enabled transport names, in a stable order.

        Used for the monitoring payload, the log line at startup and the
        per-transport outbox rows. A single definition stops the three from
        disagreeing about whether a webhook is configured.
        """
        names = []
        if self.smtp.enabled:
            names.append("smtp")
        if self.webhook.enabled:
            names.append("webhook")
        return names

    def usable(self) -> bool:
        """Whether any transport is actually switched on."""
        return self.enabled and bool(self.transports())

    def smtp_password(self) -> str:
        if not self.smtp.password_file:
            return ""
        return read_secret(self.smtp.password_file, what="SMTP password")

    def webhook_url(self) -> str:
        """The webhook URL, from the file when one is configured.

        A file wins over an inline ``url`` so that a token-bearing URL can be
        kept out of config.yaml entirely.
        """
        if self.webhook.url_file:
            return read_secret(self.webhook.url_file, what="webhook URL")
        return self.webhook.url


@dataclass(frozen=True)
class Config:
    api: ApiConfig
    vsphere: VSphereConfig
    storage: StorageConfig
    backup: BackupConfig
    nbd: NbdConfig
    scheduler: SchedulerConfig
    scrub: ScrubConfig
    bootcheck: BootcheckConfig
    appliance_backup: ApplianceBackupConfig
    notify: NotifyConfig
    vms: VmSettings
    path: str
    #: Remote sites whose reports this appliance fetches, by name. Empty is the
    #: normal case: a site that can reach the appliance pushes, and nothing is
    #: configured here.
    sites: Dict[str, SiteConfig] = field(default_factory=dict)
    #: The sites' restore desks, whose malware-scan verdicts are fetched.
    desks: Dict[str, DeskConfig] = field(default_factory=dict)
    #: Three months of the agents' and desks' journals, kept here (vmbackup.journals).
    journals: "JournalsConfig" = field(default_factory=lambda: JournalsConfig())
    #: The NAS snapshots watched; none configured, nothing watched.
    nas_snapshots: "NasSnapshotsConfig" = field(default_factory=lambda: NasSnapshotsConfig())
    #: The agents' log forwarding, when the manager sets it (vmbackup.logforward).
    log_forwarding: "LogForwardingConfig" = field(default_factory=lambda: LogForwardingConfig())

    @property
    def version(self) -> str:
        from . import __version__

        return __version__

    def sanitized(self) -> Dict[str, Any]:
        """A view safe to hand to the frontend.

        Never include the token, the vSphere password, the password file path or
        the raw thumbprint. See ``GET /config`` in docs/API.md.

        ``endpoint_kind`` is what the operator *configured*; the type actually
        detected on the wire is reported separately by ``GET /health``.
        """
        return {
            "endpoint_kind": self.vsphere.kind,
            "endpoint_host": self.vsphere.host,
            "endpoint_port": self.vsphere.port,
            "endpoint_user": self.vsphere.user,
            "datacenter": self.vsphere.datacenter or None,
            "repository": self.storage.repository,
            "staging": self.storage.staging,
            "verify": self.backup.verify,
            "sparse_size": self.backup.sparse_size,
            "disk_mode": self.backup.disk_mode,
            "nbd_mode": self.nbd.mode,
            "retention_keep_last": self.backup.retention_keep_last,
            "local_backups": self.backup.local_backups,
            "scrub_enabled": self.scrub.enabled,
            # Same wording as the log, `doctor` and /monitor. Imported locally
            # because scrub.py imports this module.
            "scrub_schedule": _scrub_description(self.scrub),
            # Whether the appliance keeps a copy of its own history, how many
            # it retains, and whether that bundle contains credentials — the last
            # one because it decides how carefully the destination must be
            # protected, so the settings page has to be able to say it.
            "appliance_backup_enabled": self.appliance_backup.enabled,
            "appliance_backup_keep": self.appliance_backup.keep,
            "appliance_backup_secrets": self.appliance_backup.include_secrets,
            # Whether the appliance can reach anybody. Which transports, not
            # where they point: an SMTP host, a recipient list and especially a
            # webhook URL are all things an attacker with UI access would like,
            # and the settings page only needs to say that alerting is on.
            "notify_enabled": self.notify.enabled,
            "notify_transports": self.notify.transports(),
            "notify_digest": self.notify.digest.enabled,
            "version": self.version,
        }

    def api_token(self) -> str:
        return read_secret(self.api.token_file, what="API token")

    def vsphere_password(self) -> str:
        return read_secret(self.vsphere.password_file, what="vSphere password")


def resolve_config_path(explicit: Optional[str] = None) -> str:
    if explicit:
        return explicit
    return os.environ.get(CONFIG_ENV_VAR) or DEFAULT_CONFIG_PATH


def load_config(path: Optional[str] = None) -> Config:
    """Parse and validate the config file.

    Raises :class:`ConfigError` with a human-readable reason. Callers are
    expected to let that propagate: refusing to start is the correct behaviour.
    """
    resolved = resolve_config_path(path)

    try:
        raw_text = Path(resolved).read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(f"Config file not found: {resolved}") from None
    except PermissionError:
        raise ConfigError(f"Config file is not readable: {resolved}") from None
    except OSError as exc:
        raise ConfigError(f"Config file could not be read: {resolved}: {exc}") from None

    try:
        raw = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"Config file is not valid YAML: {resolved}: {exc}") from None

    if raw is None:
        raise ConfigError(f"Config file is empty: {resolved}")
    if not isinstance(raw, dict):
        raise ConfigError(f"Config file must contain a mapping at the top level: {resolved}")

    api_raw = _section(raw, "api", required=False)
    vsphere_raw = _vsphere_section(raw)
    storage_raw = _section(raw, "storage")
    backup_raw = _section(raw, "backup", required=False)
    nbd_raw = _section(raw, "nbd", required=False)
    scheduler_raw = _section(raw, "scheduler", required=False)
    bootcheck_raw = _section(raw, "bootcheck", required=False)
    scrub_raw = _section(raw, "scrub", required=False)
    vms_raw = _section(raw, "vms", required=False)

    # The whole `api` section is optional: every value has a sensible default,
    # so a config written before this section existed keeps working untouched.
    api = ApiConfig(
        host=_opt_str(api_raw, "host", "127.0.0.1", "api"),
        port=_opt_int(api_raw, "port", 8088, "api"),
        token_file=_opt_str(api_raw, "token_file", "/etc/vmbackup/api.token", "api"),
        database=_opt_str(api_raw, "database", "/var/lib/vmbackup/vmbackup.db", "api"),
        log_dir=_opt_str(api_raw, "log_dir", "/var/log/vmbackup", "api"),
        monitor_token_file=_opt_str(
            # Its own directory on purpose: the agent that reads it runs as a
            # different account, and ${CONFIG_DIR} is 0710 owned by the web tier,
            # so a token inside it cannot be traversed to. See docs/MONITORING.md.
            api_raw, "monitor_token_file", "/etc/vmbackup-monitor/token", "api"
        ),
        # Sites report *to* this appliance, which reads the token as root, so it
        # can live beside the API token rather than in a directory of its own.
        site_token_file=_opt_str(
            api_raw, "site_token_file", "/etc/vmbackup/sites.token", "api"
        ),
    )

    configured = bool(vsphere_raw)
    vsphere = VSphereConfig(
        host=_req_str(vsphere_raw, "host", "vsphere") if configured else "",
        port=_opt_int(vsphere_raw, "port", 443, "vsphere"),
        user=_req_str(vsphere_raw, "user", "vsphere") if configured else "",
        password_file=_req_str(vsphere_raw, "password_file", "vsphere") if configured else "",
        thumbprint=_opt_str(vsphere_raw, "thumbprint", "", "vsphere"),
        verify_ssl=_opt_bool(vsphere_raw, "verify_ssl", False, "vsphere"),
        kind=_choice(vsphere_raw, "kind", "auto", VALID_ENDPOINT_KINDS, "vsphere"),
        datacenter=_opt_str(vsphere_raw, "datacenter", "", "vsphere"),
    )

    storage = StorageConfig(
        staging=_req_str(storage_raw, "staging", "storage"),
        repository=_req_str(storage_raw, "repository", "storage"),
        mount_root=_opt_str(storage_raw, "mount_root", "/mnt/vmbackup", "storage"),
        nfs_options=_opt_str(storage_raw, "nfs_options", "", "storage"),
    )

    backup = BackupConfig(
        verify=_opt_bool(backup_raw, "verify", True, "backup"),
        sparse_size=_opt_str(backup_raw, "sparse_size", "4k", "backup"),
        disk_mode=_choice(backup_raw, "disk_mode", "all", VALID_DISK_MODES, "backup"),
        cancel_grace_seconds=_opt_int(backup_raw, "cancel_grace_seconds", 10, "backup"),
        cleanup_failed_staging=_opt_bool(backup_raw, "cleanup_failed_staging", True, "backup"),
        retention_keep_last=_opt_int(backup_raw, "retention_keep_last", 0, "backup"),
        min_free_bytes=_opt_int(
            backup_raw, "min_free_bytes", 5 * 1024 * 1024 * 1024, "backup"
        ),
        # The manager no longer backs up or restores VMs itself, whatever an
        # old config says; read, so an old file still loads, and never honoured.
        local_backups=bool(_opt_bool(backup_raw, "local_backups", False, "backup")) and False,
    )

    nbd = NbdConfig(
        mode=_choice(nbd_raw, "mode", "userspace", VALID_NBD_MODES, "nbd"),
        port=_opt_int(nbd_raw, "port", 10809, "nbd"),
        device=_opt_str(nbd_raw, "device", "/dev/nbd0", "nbd"),
        startup_timeout=_opt_int(nbd_raw, "startup_timeout", 20, "nbd"),
        # No VDDK by default (TODO P25, P27): a path only where an operator put one.
        vddk_libdir=_opt_str(nbd_raw, "vddk_libdir", "", "nbd"),
        vddk_transports=_opt_str(nbd_raw, "vddk_transports", "", "nbd"),
        verbose=_opt_bool(nbd_raw, "verbose", False, "nbd"),
        reader=_choice(nbd_raw, "reader", "hotadd", VALID_READERS, "nbd"),
        writer=_choice(nbd_raw, "writer", "hotadd", VALID_READERS, "nbd"),
    )

    scheduler = SchedulerConfig(
        enabled=_opt_bool(scheduler_raw, "enabled", True, "scheduler"),
        poll_seconds=_opt_int(scheduler_raw, "poll_seconds", 30, "scheduler"),
        grace_seconds=_opt_int(scheduler_raw, "grace_seconds", 6 * 3600, "scheduler"),
        retry_seconds=_opt_int(scheduler_raw, "retry_seconds", 30 * 60, "scheduler"),
        bootcheck_renew_days=_opt_int(scheduler_raw, "bootcheck_renew_days", 30, "scheduler"),
    )

    vms = _parse_vms(vms_raw)

    bootcheck = BootcheckConfig(
        datastore=_opt_str(bootcheck_raw, "datastore", "", "bootcheck"),
        folder=_opt_str(bootcheck_raw, "folder", "vmbackup-bootcheck", "bootcheck"),
        timeout_seconds=_opt_int(
            bootcheck_raw, "timeout_seconds", 600, "bootcheck"
        ),
        keep_on_failure=_opt_bool(
            bootcheck_raw, "keep_on_failure", True, "bootcheck"
        ),
    )
    scrub = ScrubConfig(
        # Off by default in the shipped config: a full hash of the repository is
        # real I/O, and an appliance should not start doing it because a version
        # was upgraded. The installer's sample enables it explicitly.
        enabled=_opt_bool(scrub_raw, "enabled", False, "scrub"),
        time_of_day=_opt_str(scrub_raw, "time_of_day", "03:00", "scrub"),
        days=_opt_str(scrub_raw, "days", "sun", "scrub"),
        timezone=_opt_str(scrub_raw, "timezone", "", "scrub"),
        limit=_opt_int(scrub_raw, "limit", 0, "scrub"),
        grace_seconds=_opt_int(scrub_raw, "grace_seconds", 0, "scrub"),
        poll_seconds=_opt_int(scrub_raw, "poll_seconds", 300, "scrub"),
    )

    notify = _parse_notify(raw)

    sites = _parse_sites(_section(raw, "sites", required=False))
    desks = _parse_desks(_section(raw, "desks", required=False))
    journals_raw = _section(raw, "journals", required=False)
    hosts_raw = journals_raw.get("hosts") or {}
    if not isinstance(hosts_raw, dict) or not all(
            isinstance(v, str) and re.match(r"^[A-Za-z0-9._-]+@[A-Za-z0-9.:-]+$", v) for v in hosts_raw.values()):
        raise ConfigError("'journals.hosts' must map names to user@host")
    journals = JournalsConfig(
        enabled=_opt_bool(journals_raw, "enabled", False, "journals"),
        dir=_opt_str(journals_raw, "dir", "/var/lib/vmbackup/journals", "journals"),
        keep_days=max(1, _opt_int(journals_raw, "keep_days", 90, "journals")),
        key=_opt_str(journals_raw, "key", "/etc/vmbackup/journals.key", "journals"),
        hosts={str(k): str(v) for k, v in hosts_raw.items()},
    )

    log_forwarding = _parse_log_forwarding(_section(raw, "log_forwarding", required=False))

    nas_raw = _section(raw, "nas_snapshots", required=False)
    nas_hosts: Dict[str, NasHost] = {}
    for label, entry in (nas_raw.get("hosts") or {}).items():
        where = f"nas_snapshots.hosts.{label}"
        if not isinstance(entry, dict):
            raise ConfigError(f"'{where}' must be a mapping")
        url = _opt_str(entry, "url", "", where).rstrip("/")
        if not re.match(r"^https://[A-Za-z0-9.:\[\]-]+$", url):
            raise ConfigError(f"'{where}.url' must be https://<address> (the key is never sent in clear)")
        fingerprint = _opt_str(entry, "fingerprint", "", where)
        ca_file = _opt_str(entry, "ca_file", "", where)
        if bool(fingerprint) == bool(ca_file):
            raise ConfigError(f"'{where}' needs one of 'fingerprint' (its certificate pinned) or 'ca_file' "
                              "(the CA that issues it), not both: the key is sent only to a server so proved")
        if ca_file and not os.path.isabs(ca_file):
            raise ConfigError(f"'{where}.ca_file' must be an absolute path")
        datasets = entry.get("datasets") or []
        if not isinstance(datasets, list) or not datasets or not all(
                isinstance(d, str) and re.match(r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$", d) for d in datasets):
            raise ConfigError(f"'{where}.datasets' must list pool/dataset names")
        nas_hosts[str(label)] = NasHost(
            url=url, key_file=_opt_str(entry, "key_file", f"/etc/vmbackup/nas/{label}.key", where),
            fingerprint=fingerprint, datasets=tuple(datasets), ca_file=ca_file)
    nas_snapshots = NasSnapshotsConfig(
        max_age_hours=max(1, _opt_int(nas_raw, "max_age_hours", 26, "nas_snapshots")), hosts=nas_hosts)

    appliance_raw = _section(raw, "appliance_backup", required=False)
    mariadb_raw = _section(appliance_raw, "mariadb", required=False)
    appliance_backup = ApplianceBackupConfig(
        # Off unless asked for: this writes into the repository, and a version
        # upgrade is not a reason to start.
        enabled=_opt_bool(appliance_raw, "enabled", False, "appliance_backup"),
        keep=_opt_int(appliance_raw, "keep", 2, "appliance_backup"),
        include_secrets=_opt_bool(
            appliance_raw, "include_secrets", True, "appliance_backup"
        ),
        secrets_recipient=_opt_str(
            appliance_raw, "secrets_recipient", "/etc/vmbackup/secrets-recipient.crt",
            "appliance_backup",
        ),
        time_of_day=_opt_str(appliance_raw, "time_of_day", "03:30", "appliance_backup"),
        days=_opt_str(
            appliance_raw, "days", "mon,tue,wed,thu,fri,sat,sun", "appliance_backup"
        ),
        timezone=_opt_str(appliance_raw, "timezone", "", "appliance_backup"),
        grace_seconds=_opt_int(appliance_raw, "grace_seconds", 0, "appliance_backup"),
        poll_seconds=_opt_int(appliance_raw, "poll_seconds", 300, "appliance_backup"),
        mariadb=MariadbConfig(
            enabled=_opt_bool(mariadb_raw, "enabled", True, "appliance_backup.mariadb"),
            host=_opt_str(
                mariadb_raw, "host", "127.0.0.1", "appliance_backup.mariadb"
            ),
            port=_opt_int(mariadb_raw, "port", 3306, "appliance_backup.mariadb"),
            name=_opt_str(
                mariadb_raw, "name", "vmbackup", "appliance_backup.mariadb"
            ),
            user=_opt_str(
                mariadb_raw, "user", "vmbackup", "appliance_backup.mariadb"
            ),
            password_file=_opt_str(
                mariadb_raw,
                "password_file",
                "/etc/vmbackup/web-db.pass",
                "appliance_backup.mariadb",
            ),
            exclude_tables=_opt_str_tuple(
                mariadb_raw,
                "exclude_tables",
                ("sessions",),
                "appliance_backup.mariadb",
            ),
        ),
    )
    if appliance_backup.keep < 1:
        raise ConfigError("'appliance_backup.keep' must be at least 1")
    if appliance_backup.grace_seconds < 0:
        raise ConfigError("'appliance_backup.grace_seconds' cannot be negative")
    if appliance_backup.poll_seconds < 5:
        raise ConfigError("'appliance_backup.poll_seconds' must be at least 5")
    if appliance_backup.enabled:
        # Validated here rather than at the first tick, for the same reason the
        # scrub is: a typo should stop the service with a reason, not produce an
        # appliance that looks healthy and never backs itself up.
        from .scheduler import parse_days, parse_time_of_day, resolve_timezone

        try:
            parse_time_of_day(appliance_backup.time_of_day)
        except Exception as exc:
            raise ConfigError(f"'appliance_backup.time_of_day' is invalid: {exc}") from None
        if not parse_days(appliance_backup.days):
            raise ConfigError(
                "'appliance_backup.days' must name at least one weekday "
                f"(mon,tue,wed,thu,fri,sat,sun); got {appliance_backup.days!r}"
            )
        try:
            resolve_timezone(appliance_backup.timezone)
        except Exception as exc:
            raise ConfigError(f"'appliance_backup.timezone' is invalid: {exc}") from None

    _validate(
        api, vsphere, storage, backup, nbd, scheduler, scrub, bootcheck, notify
    )

    return Config(
        api=api,
        vsphere=vsphere,
        storage=storage,
        backup=backup,
        nbd=nbd,
        scheduler=scheduler,
        scrub=scrub,
        bootcheck=bootcheck,
        appliance_backup=appliance_backup,
        notify=notify,
        vms=vms,
        path=resolved,
        sites=sites,
        desks=desks,
        journals=journals,
        nas_snapshots=nas_snapshots,
        log_forwarding=log_forwarding,
    )


def _parse_log_target(entry: Dict[str, Any], where: str, *, allow_empty: bool = True) -> LogTarget:
    """One forwarding target, checked the way the agent checks it (vmbackup.agentlogging)."""
    from .agentlogging import LoggingError, check_target  # noqa: PLC0415

    host = _opt_str(entry, "host", "", where)
    port = _opt_int(entry, "port", 514, where)
    protocol = _opt_str(entry, "protocol", "tcp", where).lower()
    if not host:
        if not allow_empty:
            raise ConfigError(f"'{where}.host' is required")
        return LogTarget(host="", port=port, protocol=protocol if protocol in ("tcp", "udp") else "tcp")
    try:
        checked = check_target(host, port, protocol)
    except LoggingError as exc:
        raise ConfigError(f"'{where}': {exc}") from None
    return LogTarget(host=checked["host"], port=checked["port"], protocol=checked["protocol"])


def _parse_log_forwarding(raw: Dict[str, Any]) -> LogForwardingConfig:
    """``log_forwarding:``: present means managed, unless it says ``managed: false``."""
    if not raw:
        return LogForwardingConfig()
    sites_raw = raw.get("sites") or {}
    if not isinstance(sites_raw, dict):
        raise ConfigError("'log_forwarding.sites' must map site names to a host, port and protocol")
    sites: Dict[str, LogTarget] = {}
    for name, entry in sites_raw.items():
        if not isinstance(entry, dict):
            raise ConfigError(f"'log_forwarding.sites.{name}' must be a mapping (host: \"\" for none)")
        sites[str(name)] = _parse_log_target(entry, f"log_forwarding.sites.{name}")
    return LogForwardingConfig(
        managed=_opt_bool(raw, "managed", True, "log_forwarding"),
        default=_parse_log_target(raw, "log_forwarding"),
        sites=sites,
    )


def _parse_notify(raw: Dict[str, Any]) -> NotifyConfig:
    """Parse the whole ``notify`` section, including its three sub-sections."""
    notify_raw = _section(raw, "notify", required=False)
    smtp_raw = _section(notify_raw, "smtp", required=False)
    webhook_raw = _section(notify_raw, "webhook", required=False)
    digest_raw = _section(notify_raw, "digest", required=False)

    def addresses(raw: Any, where: str) -> Tuple[str, ...]:
        if raw is None:
            return ()
        if isinstance(raw, str):
            # A single address, or a comma-separated list. Accepting the scalar
            # form avoids the classic YAML mistake of `to: ops@example.com` being
            # read as one string per character.
            return tuple(part.strip() for part in raw.split(",") if part.strip())
        if isinstance(raw, (list, tuple)):
            return tuple(str(part).strip() for part in raw if str(part).strip())
        raise ConfigError(f"'{where}' must be a list of addresses or a comma-separated string")

    recipients = addresses(smtp_raw.get("to"), "notify.smtp.to")
    recipients_short = addresses(smtp_raw.get("to_short"), "notify.smtp.to_short")

    raw_headers = webhook_raw.get("headers") or {}
    if not isinstance(raw_headers, dict):
        raise ConfigError("'notify.webhook.headers' must be a mapping")
    headers = {str(key): str(value) for key, value in raw_headers.items()}

    smtp = SmtpConfig(
        enabled=_opt_bool(smtp_raw, "enabled", False, "notify.smtp"),
        host=_opt_str(smtp_raw, "host", "", "notify.smtp"),
        port=_opt_int(smtp_raw, "port", 587, "notify.smtp"),
        user=_opt_str(smtp_raw, "user", "", "notify.smtp"),
        password_file=_opt_str(smtp_raw, "password_file", "", "notify.smtp"),
        sender=_opt_str(smtp_raw, "from", "", "notify.smtp"),
        recipients=recipients,
        recipients_short=recipients_short,
        starttls=_opt_bool(smtp_raw, "starttls", True, "notify.smtp"),
        implicit_tls=_opt_bool(smtp_raw, "implicit_tls", False, "notify.smtp"),
        verify_ssl=_opt_bool(smtp_raw, "verify_ssl", True, "notify.smtp"),
        timeout_seconds=_opt_int(smtp_raw, "timeout_seconds", 30, "notify.smtp"),
    )

    webhook = WebhookConfig(
        enabled=_opt_bool(webhook_raw, "enabled", False, "notify.webhook"),
        url=_opt_str(webhook_raw, "url", "", "notify.webhook"),
        url_file=_opt_str(webhook_raw, "url_file", "", "notify.webhook"),
        headers=headers,
        verify_ssl=_opt_bool(webhook_raw, "verify_ssl", True, "notify.webhook"),
        timeout_seconds=_opt_int(webhook_raw, "timeout_seconds", 15, "notify.webhook"),
    )

    digest = DigestConfig(
        enabled=_opt_bool(digest_raw, "enabled", False, "notify.digest"),
        time_of_day=_opt_str(digest_raw, "time_of_day", "07:00", "notify.digest"),
        days=_opt_str(
            digest_raw, "days", "mon,tue,wed,thu,fri,sat,sun", "notify.digest"
        ),
        timezone=_opt_str(digest_raw, "timezone", "", "notify.digest"),
        only_when_problems=_opt_bool(
            digest_raw, "only_when_problems", False, "notify.digest"
        ),
    )

    proof_raw = _section(notify_raw, "proof", required=False)
    proof = ProofConfig(
        enabled=_opt_bool(proof_raw, "enabled", False, "notify.proof"),
        days=_opt_str(proof_raw, "days", "mon", "notify.proof"),
        time_of_day=_opt_str(proof_raw, "time_of_day", "08:00", "notify.proof"),
        timezone=_opt_str(proof_raw, "timezone", "", "notify.proof"),
        recipients=addresses(proof_raw.get("to"), "notify.proof.to"),
    )

    return NotifyConfig(
        # Off unless a transport is switched on. An appliance that has been
        # upgraded must not start trying to send mail because a section it never
        # had now exists.
        enabled=_opt_bool(notify_raw, "enabled", False, "notify"),
        poll_seconds=_opt_int(notify_raw, "poll_seconds", 60, "notify"),
        on_failure=_opt_bool(notify_raw, "on_failure", True, "notify"),
        # A cancel is nearly always the operator who clicked cancel, so mailing
        # about it is noise. Available, off by default.
        on_cancel=_opt_bool(notify_raw, "on_cancel", False, "notify"),
        on_scrub_problems=_opt_bool(notify_raw, "on_scrub_problems", True, "notify"),
        on_site_problems=_opt_bool(notify_raw, "on_site_problems", True, "notify"),
        on_unrestorable=_opt_bool(notify_raw, "on_unrestorable", True, "notify"),
        old_snapshot_days=max(0, _opt_int(notify_raw, "old_snapshot_days", 7, "notify")),
        old_snapshot_ignore=_opt_str_tuple(
            notify_raw, "old_snapshot_ignore", ("vm-template-snapshot",), "notify"
        ),
        on_old_snapshots=_opt_bool(notify_raw, "on_old_snapshots", True, "notify"),
        site_repository_used_max_percent=min(100, max(0, _opt_int(
            notify_raw, "site_repository_used_max_percent", 90, "notify"))),
        site_repository_free_min_gib=max(0, _opt_int(notify_raw, "site_repository_free_min_gib", 20, "notify")),
        max_attempts=_opt_int(notify_raw, "max_attempts", 5, "notify"),
        retry_seconds=_opt_int(notify_raw, "retry_seconds", 60, "notify"),
        smtp=smtp,
        webhook=webhook,
        digest=digest,
        proof=proof,
    )


def _summarise_secret(secret: str) -> str:
    """A secret reduced to something worth logging or reporting over HTTP.

    Never the secret: a token-bearing webhook URL is as sensitive as the API
    token, and the settings page has no need for it.
    """
    text = (secret or "").strip()
    if not text:
        return ""
    match = re.match(r"^([a-zA-Z][a-zA-Z0-9+.-]*)://([^/@]+@)?([^/:?#]+)", text)
    if match:
        return f"{match.group(1)}://{match.group(3)}"
    return "(set)"


def _validate_notify(notify: NotifyConfig) -> None:
    """Reject an unusable notification configuration at load time.

    Every check here exists because the alternative is an appliance that believes
    it is alerting somebody. A notification system that fails silently is worse
    than none at all, because it removes the reason to go and look.
    """
    if notify.poll_seconds < 5:
        raise ConfigError("'notify.poll_seconds' must be at least 5")
    if notify.max_attempts < 1:
        raise ConfigError("'notify.max_attempts' must be at least 1")
    if notify.retry_seconds < 5:
        raise ConfigError("'notify.retry_seconds' must be at least 5")

    if notify.smtp.enabled:
        if not notify.smtp.host:
            raise ConfigError("'notify.smtp.host' is required when SMTP is enabled")
        if not (1 <= notify.smtp.port <= 65535):
            raise ConfigError(f"'notify.smtp.port' out of range: {notify.smtp.port}")
        if notify.smtp.timeout_seconds < 1:
            raise ConfigError("'notify.smtp.timeout_seconds' must be at least 1")
        if not notify.smtp.sender:
            raise ConfigError(
                "'notify.smtp.from' is required when SMTP is enabled: a message "
                "with no sender is rejected by most relays"
            )
        if not notify.smtp.recipients and not notify.smtp.recipients_short:
            raise ConfigError(
                "'notify.smtp.to' (or 'notify.smtp.to_short') must name at least "
                "one recipient, or the appliance would send mail to nobody"
            )
        both = {a.lower() for a in notify.smtp.recipients} & {a.lower() for a in notify.smtp.recipients_short}
        if both:
            raise ConfigError(
                f"{', '.join(sorted(both))} is in both 'notify.smtp.to' (private, full "
                "detail) and 'notify.smtp.to_short' (public, short): choose one"
            )
        if notify.smtp.starttls and notify.smtp.implicit_tls:
            raise ConfigError(
                "'notify.smtp.starttls' and 'notify.smtp.implicit_tls' are "
                "mutually exclusive: STARTTLS upgrades a plain connection, "
                "implicit TLS wraps it from the first byte"
            )
        if notify.smtp.user and not notify.smtp.password_file:
            raise ConfigError(
                "'notify.smtp.user' is set but 'notify.smtp.password_file' is "
                "not: either the relay is unauthenticated (remove the user) or "
                "the password is missing"
            )

    if notify.webhook.enabled:
        if not notify.webhook.url and not notify.webhook.url_file:
            raise ConfigError(
                "'notify.webhook.url' or 'notify.webhook.url_file' is required "
                "when the webhook is enabled"
            )
        if notify.webhook.url_file and not Path(notify.webhook.url_file).exists():
            # Caught here rather than at the first failure: a missing secret file
            # means notifications would only fail when something had already
            # gone wrong.
            raise ConfigError(
                f"'notify.webhook.url_file' does not exist: {notify.webhook.url_file}"
            )
        if notify.webhook.timeout_seconds < 1:
            raise ConfigError("'notify.webhook.timeout_seconds' must be at least 1")

    if notify.enabled and not notify.transports():
        raise ConfigError(
            "'notify.enabled' is true but no transport is enabled; enable "
            "'notify.smtp' or 'notify.webhook', or set 'notify.enabled' to false"
        )

    if notify.digest.enabled and not notify.usable():
        raise ConfigError(
            "'notify.digest.enabled' is true but no transport is enabled, so the "
            "digest has nowhere to go"
        )

    if notify.digest.enabled:
        from .scheduler import parse_days, parse_time_of_day, resolve_timezone

        try:
            parse_time_of_day(notify.digest.time_of_day)
        except Exception as exc:
            raise ConfigError(
                f"'notify.digest.time_of_day' is invalid: {exc}"
            ) from None
        if not parse_days(notify.digest.days):
            raise ConfigError(
                "'notify.digest.days' must name at least one weekday "
                f"(mon,tue,wed,thu,fri,sat,sun); got {notify.digest.days!r}"
            )
        try:
            resolve_timezone(notify.digest.timezone)
        except Exception as exc:
            raise ConfigError(f"'notify.digest.timezone' is invalid: {exc}") from None


def _scrub_description(scrub: "ScrubConfig") -> Optional[str]:
    """The scrub schedule as one line, or None when it is switched off.

    Imported lazily: :mod:`vmbackup.scrub` imports this module, so a top-level
    import here would be circular. The wording lives in one place so the
    settings page cannot drift from the log and the monitoring payload.
    """
    if not scrub.enabled:
        return None

    from .scrub import describe_scrub

    return describe_scrub(scrub)


def _vsphere_section(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Return the vSphere connection settings, accepting the legacy `esxi` key.

    The section was originally called ``esxi`` because only standalone hosts
    were supported. ``vsphere`` is now the canonical name; ``esxi`` still works
    so existing installations keep running, but supplying both is rejected
    rather than silently merged.
    """
    current = raw.get("vsphere")
    legacy = raw.get("esxi")

    if current is not None and legacy is not None:
        raise ConfigError(
            "Both 'vsphere' and 'esxi' sections are present. 'esxi' is a legacy "
            "alias for 'vsphere'; keep only one of them."
        )

    section = current if current is not None else legacy
    if section is None:
        # No vCenter or ESXi host: a manager of other sites only (the KVM
        # release, 2026-10-22). Everything that would reach vSphere says so.
        return {}
    if not isinstance(section, dict):
        raise ConfigError(
            f"Config section 'vsphere' must be a mapping, got {type(section).__name__}"
        )
    return section


def _parse_vms(vms_raw: Dict[str, Any]) -> VmSettings:
    allow_unlisted = _opt_bool(vms_raw, "allow_unlisted_vms", True, "vms")

    entries_raw = vms_raw.get("entries") or {}
    if not isinstance(entries_raw, dict):
        raise ConfigError("'vms.entries' must be a mapping of VM name to settings")

    entries: Dict[str, VmEntry] = {}
    for name, value in entries_raw.items():
        if value is None:
            value = {}
        if not isinstance(value, dict):
            raise ConfigError(f"'vms.entries.{name}' must be a mapping")
        entries[str(name)] = VmEntry(
            moid=value.get("moid"),
            label=value.get("label"),
        )

    return VmSettings(allow_unlisted_vms=allow_unlisted, entries=entries)


def _parse_desks(raw: Dict[str, Any]) -> Dict[str, DeskConfig]:
    """The ``desks`` section: restore desks whose scan verdicts are fetched."""
    desks: Dict[str, DeskConfig] = {}
    for name, value in (raw or {}).items():
        where = f"desks.{name}"
        if not _SITE_NAME.fullmatch(str(name)):
            raise ConfigError(f"'{where}' is not a usable name: letters, digits, dot, dash and underscore only")
        if not isinstance(value, dict):
            raise ConfigError(f"'{where}' must be a mapping")
        mounts = value.get("mounts")
        if not isinstance(mounts, dict) or not mounts:
            raise ConfigError(f"'{where}.mounts' must map each repository mount to its site, e.g. baremetal: ACME-WINPC")
        desk = DeskConfig(
            name=str(name),
            host=_req_str(value, "host", where),
            user=_req_str(value, "user", where),
            mounts={str(k): str(v) for k, v in mounts.items()},
            id_file=_opt_str(value, "id_file", "/etc/vmbackup/site-fetch.key", where),
            report_path=_opt_str(value, "report_path", "/var/lib/vmbackup-scan/summary.json", where),
            port=_opt_int(value, "port", 22, where),
            timeout_seconds=_opt_int(value, "timeout_seconds", 30, where),
            access_id_file=_opt_str(value, "access_id_file", "", where) or None,
            access_user=_opt_str(value, "access_user", "root", where),
            launcher_port=_opt_int(value, "launcher_port", 13389, where),
            operator_host=_opt_str(value, "operator_host", "", where),
            operator_port=_opt_int(value, "operator_port", 22, where),
            update_user=_opt_str(value, "update_user", "", where),
            update_site=_opt_str(value, "update_site", "", where),
        )
        if not 1 <= desk.operator_port <= 65535:
            raise ConfigError(f"'{where}.operator_port' must be 1 to 65535")
        if not 1024 <= desk.launcher_port <= 65535:
            raise ConfigError(f"'{where}.launcher_port' must be 1024 to 65535")
        if not desk.report_path.startswith("/"):
            raise ConfigError(f"'{where}.report_path' must be an absolute path")
        desks[desk.name] = desk
    ports: Dict[int, str] = {}
    for desk in desks.values():
        if desk.access_id_file:
            if desk.launcher_port in ports:
                raise ConfigError(f"desks {ports[desk.launcher_port]} and {desk.name} both use launcher_port "
                                  f"{desk.launcher_port}; give each desk its own")
            ports[desk.launcher_port] = desk.name
    return desks


def _parse_sites(raw: Dict[str, Any]) -> Dict[str, SiteConfig]:
    """The ``sites`` section: remote sites this appliance fetches reports from.

    Absent by default, and that is the right default: the primary direction is
    the site pushing to us, and a fetch configuration is only needed when the
    site cannot reach this API. The name is the key, so a report cannot be filed
    under a site the operator did not name.
    """
    sites: Dict[str, SiteConfig] = {}
    for name, value in raw.items():
        site_name = str(name)
        where = f"sites.{site_name}"
        if not _SITE_NAME.fullmatch(site_name):
            raise ConfigError(
                f"'{where}' is not a usable site name: letters, digits, dot, dash "
                "and underscore only, because it names a report and appears in URLs"
            )
        if value is None:
            value = {}
        if not isinstance(value, dict):
            raise ConfigError(f"'{where}' must be a mapping")
        site = SiteConfig(
            name=site_name,
            host=_req_str(value, "host", where),
            user=_req_str(value, "user", where),
            id_file=_opt_str(value, "id_file", "/etc/vmbackup/site-fetch.key", where),
            report_path=_opt_str(
                value, "report_path", "/var/lib/vmbackup/report.json", where
            ),
            dispatch_id_file=_opt_str(
                value, "dispatch_id_file", "/etc/vmbackup/dispatch.key", where
            ),
            jobs_path=_opt_str(value, "jobs_path", "/var/lib/vmbackup/jobs", where),
            results_path=_opt_str(
                value, "results_path", "/var/lib/vmbackup/results", where
            ),
            port=_opt_int(value, "port", 22, where),
            timeout_seconds=_opt_int(value, "timeout_seconds", 30, where),
        )
        if not (1 <= site.port <= 65535):
            raise ConfigError(f"'{where}.port' out of range: {site.port}")
        if site.timeout_seconds < 1:
            raise ConfigError(f"'{where}.timeout_seconds' must be at least 1 second")
        if not site.report_path.startswith("/"):
            raise ConfigError(
                f"'{where}.report_path' must be an absolute path: {site.report_path}"
            )
        sites[site_name] = site
    return sites


def _validate(
    api: ApiConfig,
    vsphere: VSphereConfig,
    storage: StorageConfig,
    backup: BackupConfig,
    nbd: NbdConfig,
    scheduler: SchedulerConfig,
    scrub: ScrubConfig,
    bootcheck: BootcheckConfig,
    notify: NotifyConfig,
) -> None:
    if not (1 <= api.port <= 65535):
        raise ConfigError(f"'api.port' out of range: {api.port}")
    if not (1 <= vsphere.port <= 65535):
        raise ConfigError(f"'vsphere.port' out of range: {vsphere.port}")
    if not (1 <= nbd.port <= 65535):
        raise ConfigError(f"'nbd.port' out of range: {nbd.port}")
    if nbd.startup_timeout < 1:
        raise ConfigError("'nbd.startup_timeout' must be at least 1 second")
    if backup.cancel_grace_seconds < 0:
        raise ConfigError("'backup.cancel_grace_seconds' cannot be negative")
    if backup.retention_keep_last < 0:
        raise ConfigError("'backup.retention_keep_last' cannot be negative")
    if backup.min_free_bytes < 0:
        raise ConfigError("'backup.min_free_bytes' cannot be negative")
    if scheduler.poll_seconds < 5:
        raise ConfigError("'scheduler.poll_seconds' must be at least 5")
    if scheduler.grace_seconds < 0:
        raise ConfigError("'scheduler.grace_seconds' cannot be negative")
    if bootcheck.timeout_seconds < 30:
        raise ConfigError("'bootcheck.timeout_seconds' must be at least 30")
    if bootcheck.datastore != bootcheck.datastore.strip():
        raise ConfigError("'bootcheck.datastore' must not have leading or trailing spaces")
    if scrub.limit < 0:
        raise ConfigError("'scrub.limit' cannot be negative")
    if scrub.grace_seconds < 0:
        raise ConfigError("'scrub.grace_seconds' cannot be negative")
    if scrub.poll_seconds < 5:
        raise ConfigError("'scrub.poll_seconds' must be at least 5")
    if scrub.enabled:
        # Validated here rather than at the first tick: a typo should stop the
        # service with a reason, not produce an appliance that looks healthy and
        # silently never verifies anything. The scheduler's own helpers are the
        # single definition of what these strings mean.
        from .scheduler import parse_days, parse_time_of_day, resolve_timezone

        try:
            parse_time_of_day(scrub.time_of_day)
        except Exception as exc:
            raise ConfigError(f"'scrub.time_of_day' is invalid: {exc}") from None
        if not parse_days(scrub.days):
            raise ConfigError(
                "'scrub.days' must name at least one weekday "
                f"(mon,tue,wed,thu,fri,sat,sun); got {scrub.days!r}"
            )
        try:
            resolve_timezone(scrub.timezone)
        except Exception as exc:
            raise ConfigError(f"'scrub.timezone' is invalid: {exc}") from None

    _validate_notify(notify)

    if Path(storage.staging) == Path(storage.repository):
        raise ConfigError("'storage.staging' and 'storage.repository' must differ")

    # The appliance mounts its own storage targets under this root and refuses to
    # touch anything outside it, so a relative path would silently disable that
    # boundary.
    if not Path(storage.mount_root).is_absolute():
        raise ConfigError("'storage.mount_root' must be an absolute path")

    # Mount options reach `mount` as a comma-separated argument. A space or a
    # stray comma changes how they parse, so the shape is checked here where the
    # operator can see it rather than at 02:00 when the backup runs.
    for option in [part.strip() for part in (storage.nfs_options or "").split(",") if part.strip()]:
        if not _NFS_OPTION.match(option):
            raise ConfigError(
                f"'storage.nfs_options' has an unusable option: {option!r}. Use "
                "comma-separated key or key=value pairs, for example vers=3."
            )

    # A thumbprint that is present but malformed would silently fail the pin
    # check later, so reject it now where the operator can see the reason.
    if vsphere.thumbprint:
        compact = vsphere.thumbprint.replace(":", "").replace(" ", "")
        if len(compact) != 40:
            raise ConfigError(
                "'vsphere.thumbprint' must be a 40-hex-character SHA-1 fingerprint "
                f"(with or without colons); got {len(compact)} characters"
            )
        try:
            int(compact, 16)
        except ValueError:
            raise ConfigError(
                "'vsphere.thumbprint' contains non-hexadecimal characters"
            ) from None
