"""The FastAPI application the PHP frontend talks to.

Design notes:

* All path operations are declared with ``def`` rather than ``async def``.
  Everything they do is blocking (SQLite, pyVmomi, file reads), so FastAPI runs
  them in its threadpool instead of stalling the event loop.
* A broken config must not prevent the process from starting: the service comes
  up in a *degraded* state so ``GET /health`` can tell the operator exactly what
  is wrong, instead of the daemon dying in a restart loop.
* Exceptions are translated centrally into the error envelope from
  ``docs/API.md``; no endpoint builds error JSON by hand.
"""

from __future__ import annotations

import hmac
import json
import logging
import shutil
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from . import __version__, growth, storage, vcenter
from . import appliance
from .appliance import monitor_state as appliance_monitor_state
from .config import Config, load_config, resolve_config_path
from .db import Database
from .errors import (
    BadRequestError,
    ConfigError,
    ConflictError,
    NotFoundError,
    UnauthorizedError,
    UnavailableError,
    VmbackupError,
)
from . import syscan, waste
from .logging_setup import PythonLogger
from .scheduler import (
    WEEKDAYS,
    ScheduleError,
    Scheduler,
    next_instant,
    parse_days,
    parse_keys,
    parse_time_of_day,
    resolve_timezone,
)
from .outcome import capture_outcome
from .health import (
    health_summary,
    orphan_state,
    protection_problems,
    site_problems,
    sites_state,
    sites_summary,
    vm_health,
)
from .notify import (
    Notifier,
    notification_state,
    notification_summary,
)
from .scrub import (
    Scrubber,
    scrub_state,
    scrub_summary,
)
from .snapaudit import old_snapshot_state, old_snapshot_summary
from .nassnaps import nas_snapshot_state, nas_snapshot_summary
from .util import age_seconds, to_iso, utcnow, utcnow_iso
from .util import allocated_bytes as _allocated_bytes

logger = logging.getLogger("vmbackup.api")


#: How long the repository-derived blocks of `/monitor` may be reused.
#:
#: `/monitor` is polled once a minute by a monitoring agent, and it is the one
#: endpoint that has to keep answering while a backup is saturating the share
#: these numbers live on. Everything else in the payload is a database read;
#: these four are not — the free-space figure is a statvfs on the share, the map
#: coverage opens a sidecar per stored image, and the duplicate accounting stats
#: every one of them.
#:
#: Measured 2026-09-21: 43 ms per poll while the appliance was idle, and **9.8 s**
#: during the 06:00 backup window, against a monitoring agent item timeout of 3 s.
#: The *master* item goes unsupported when that happens, all 35 dependent items
#: inherit it, and any alarm that was open keeps its last value instead of
#: clearing. The agent's own `Timeout` does not help: an active check carries the
#: timeout the server sends with it — measured, the item failed again at 06:00:37
#: with `Timeout=15` in the agent's configuration.
#:
#: So the sample is taken by a background thread (`MONITOR_REFRESH_SECONDS`) and
#: a request is answered from memory. The TTL is deliberately longer than the
#: refresh interval: the cache should only ever be built on the request path in
#: the seconds after startup, before nothing is running and a build is
#: milliseconds.
MONITOR_CACHE_SECONDS = 300.0

#: How often the background thread re-reads the share for `/monitor`. Shorter
#: than the TTL above, so a poll always finds a sample the thread has replaced.
MONITOR_REFRESH_SECONDS = 240.0


class _RepositorySampler:
    """The `/monitor` blocks that have to touch the repository share.

    Held warm by a thread and served from memory, with the sample's age, so that
    no poll ever waits for a filesystem a backup is writing to.
    """

    def __init__(
        self,
        build,
        *,
        ttl_seconds: float = MONITOR_CACHE_SECONDS,
        refresh_seconds: float = MONITOR_REFRESH_SECONDS,
    ) -> None:
        self._build = build
        self._ttl = ttl_seconds
        self._refresh = max(1.0, float(refresh_seconds))
        self._lock = threading.Lock()
        self._sampled_at = 0.0
        self._value: Optional[Dict[str, Any]] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def snapshot(self) -> tuple:
        """Return ``(sample, age_seconds)``, building only if the cache is cold.

        A cold cache — the first poll after startup — is the one case where a
        request reads the share itself. That is deliberate: the alternative is a
        payload with a missing block, and a JSONPath that finds nothing leaves the
        monitoring item on its previous value, which reads as a current number
        for ever. A failure here reaches the caller rather than being swallowed,
        exactly as it did before the sampler existed.

        The lock is held across the build, so concurrent polls on a cold cache
        wait for one reading instead of starting several.
        """
        now = time.monotonic()
        with self._lock:
            if self._value is not None and (now - self._sampled_at) < self._ttl:
                return self._value, now - self._sampled_at
            self._value = self._build()
            self._sampled_at = time.monotonic()
            return self._value, 0.0

    def refresh(self) -> None:
        """Re-read the share off the request path.

        Called by the sampler's own thread, and by anything that has just changed
        the store and wants a poll to see it without waiting for the next tick.
        """
        try:
            value = self._build()
        except Exception:  # noqa: BLE001 - a failed sample must not kill the thread
            logger.exception("Could not sample the repository for /monitor")
            return
        with self._lock:
            self._value = value
            self._sampled_at = time.monotonic()

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="vmbackup-repository-sample", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def _loop(self) -> None:
        # Sample once before the first wait. An appliance that has just started
        # has an empty cache, and starting up is exactly when a backup may already
        # be running.
        while not self._stop.is_set():
            self.refresh()
            if self._stop.wait(self._refresh):
                return


def _sample_repository(config, database: Database, repository: str) -> Dict[str, Any]:
    """One reading of everything `/monitor` reports *from the share*.

    Kept together because they share a failure mode and a cost: every one of them
    blocks while a backup saturates the filesystem. Everything else in the
    payload is answered from the history database or from memory.
    """
    usage = None
    try:
        stats = shutil.disk_usage(repository)
        usage = {
            "path": repository,
            "total_bytes": stats.total,
            "free_bytes": stats.free,
            "used_percent": round(100.0 * stats.used / stats.total, 2)
            if stats.total
            else None,
        }
    except OSError as exc:
        logger.debug(f"Could not stat the repository: {exc}")

    return {
        "usage": usage,
        # How fast the repository is filling and when it would run out,
        # computed from stored history rather than sampled.
        "growth": growth.repository_growth(database, config),
        # How much of the repository has to be read to check it. On this
        # share the kernel cannot report holes, so an unmapped image costs its
        # apparent size; this is what decides whether a nightly sweep still fits
        # in a night, and it is the number that should come down over time.
        "reading": reading_state(database),
        # E18/E22: bytes the repository is holding that buy nothing — a query
        # and a stat per image, which is why it is sampled here too.
        "held": waste.report(database),
    }


class AppContext:
    """State shared by the endpoints for the lifetime of the process."""

    def __init__(self) -> None:
        self.config: Optional[Config] = None
        self.config_error: Optional[str] = None
        self.database: Optional[Database] = None
        self.scheduler = None
        #: The integrity scrub thread (the project's design notes). None when disabled.
        self.scrubber = None
        #: The appliance's own bundle writer. None when disabled.
        self.appliance_backupper = None
        #: The notification outbox thread (docs/NOTIFICATIONS.md).
        self.notifier = None
        self.snapshot_auditor = None
        self.nas_watcher = None
        self.token: Optional[str] = None
        #: Read-only token for the monitoring endpoint. None disables it.
        self.monitor_token: Optional[str] = None
        #: Token a remote *site* reports with. None disables the report endpoint;
        #: separate from both other tokens because a site only ever needs to say
        #: what it has backed up, and it sits on somebody else's host.
        self.site_token: Optional[str] = None
        #: The file the configuration was loaded from (a site's delete edits it).
        self.config_path: Optional[str] = None
        #: When vSphere was last reached successfully, for monitoring.
        self.endpoint_seen_utc: Optional[str] = None
        #: What the vSphere endpoint turned out to be, learned from the last
        #: successful connection. `None` until something has connected; this is
        #: reported by /health without spending a call of its own.
        self.endpoint: Optional[Dict[str, Any]] = None
        #: The repository-derived `/monitor` blocks, kept warm by their own
        #: thread so a poll never waits for the share (see `_RepositorySampler`).
        #: None until the app starts.
        self.repository_sampler: Optional[_RepositorySampler] = None

    def note_endpoint(self, endpoint) -> None:
        if endpoint is None:
            return
        self.endpoint_seen_utc = utcnow_iso()
        self.endpoint = {
            "kind": endpoint.kind,
            "api_type": endpoint.api_type,
            "name": endpoint.full_name,
            "version": endpoint.version,
            "host": endpoint.host,
        }

    @property
    def ready(self) -> bool:
        return self.config is not None and self.database is not None

    def require_config(self) -> Config:
        if self.config is None:
            raise UnavailableError(self.config_error or "Configuration is not available")
        return self.config

    def require_database(self) -> Database:
        if self.database is None:
            raise UnavailableError(self.config_error or "History database is not available")
        return self.database


class DispatchRequest(BaseModel):
    """A job for a remote agent, as the UI submits it.

    A typed intent, like every other job: a closed kind, a closed parameter set
    per kind, and no field anywhere that could carry a command. The agent refuses
    anything else by name, and so does the manager, which is why this endpoint
    passes the request through the same builder the command line uses rather than
    assembling a document of its own.
    """

    model_config = ConfigDict(extra="forbid")

    #: The configured site to send to. Never an arbitrary host: the allow-list is
    #: the appliance's own configuration.
    agent: str
    #: capture, bootcheck, prune or verify.
    kind: str
    #: The VM the job is about.
    vm: str
    #: Parameters for that kind, checked against the closed set the protocol
    #: declares. A shell-shaped key is refused with a sentence, not ignored.
    params: Dict[str, Any] = Field(default_factory=dict)
    #: The signed-in name, for the audit log the frontend keeps.
    actor: Optional[str] = None


class WindowRequest(BaseModel):
    """A site's production hours: its time zone and one range per weekday (the project's design notes)."""

    model_config = ConfigDict(extra="forbid")

    timezone: str
    production: Dict[str, str] = Field(default_factory=dict)
    actor: Optional[str] = None


class StorageRequest(BaseModel):
    """Where an operator has decided a site's backups should live.

    The same three fields the site's own config declares under ``storage`` and the
    same three the protocol's storage job carries, deliberately: the declaration,
    the job and the site's report all name a location the same way, so "declared
    versus in effect" is a comparison rather than a translation.
    """

    model_config = ConfigDict(extra="forbid")

    nas: str
    mount: str
    root: str
    #: Only when the current repository cannot be read (its share is gone): start
    #: the site empty on the new share rather than refuse. Never a default - it
    #: leaves the old backups behind (review 2026-10-27).
    start_empty: bool = False
    #: The signed-in name, kept on the declaration row as well as in the
    #: frontend's audit log: the manager's own history has to be able to say who
    #: asked for the move without joining to another database.
    actor: Optional[str] = None


class ApplianceBackupRequest(BaseModel):
    """Write the appliance's own bundle now, and who asked."""

    model_config = ConfigDict(extra="forbid")

    actor: Optional[str] = None
    #: The operator answering the consent question. Required only when the
    #: destination holds something that is not ours, which the status reports.
    confirm: bool = False


class LogTargetModel(BaseModel):
    """One syslog server; ``host`` empty means no forwarding."""

    model_config = ConfigDict(extra="forbid")

    host: str = ""
    port: int = 514
    protocol: str = "tcp"


class LogForwardingRequest(BaseModel):
    """The agents' log forwarding as the Settings page sets it (vmbackup.logforward)."""

    model_config = ConfigDict(extra="forbid")

    actor: Optional[str] = None
    managed: Optional[bool] = None
    default: Optional[LogTargetModel] = None
    #: Only the sites that differ from the default.
    sites: Dict[str, LogTargetModel] = Field(default_factory=dict)
    #: Forget the page's choices and go back to what config.yaml says.
    reset: bool = False


class RecipientModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    address: str
    #: True: the full text (machine names, errors); False: a short message.
    private: bool


class RecipientsRequest(BaseModel):
    """The alert addresses as the Settings page sets them (vmbackup.recipients)."""

    model_config = ConfigDict(extra="forbid")

    actor: Optional[str] = None
    recipients: List[RecipientModel] = Field(default_factory=list)
    #: Forget the page's list and go back to config.yaml's to / to_short.
    reset: bool = False


class ErasureMachine(BaseModel):
    model_config = ConfigDict(extra="forbid")

    site: str
    vm: str


class SupportPrepareRequest(BaseModel):
    """The Support page's Prepare (vmbackup.supportbundle)."""

    model_config = ConfigDict(extra="forbid")

    days: int = Field(default=3, ge=1, le=14)
    keep_names: bool = False
    problem: str = Field(default="", max_length=2000)
    learning: bool = False


class SupportFileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str


class SupportCaseRequest(BaseModel):
    """A support case (vmbackup.supportcases, P32): support's number for it."""

    model_config = ConfigDict(extra="forbid")

    number: str = Field(min_length=1, max_length=40)
    title: str = Field(default="", max_length=200)


class SupportCaseBundleRequest(BaseModel):
    """A bundle for a case: prepared from the case's key, or one already prepared."""

    model_config = ConfigDict(extra="forbid")

    days: int = Field(default=3, ge=1, le=14)
    bundle_id: str = ""
    problem: str = Field(default="", max_length=2000)
    learning: bool = False


class SupportTextRequest(BaseModel):
    """A reply from support, or what the user writes back."""

    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=1_000_000)
    source: str = Field(default="pasted", max_length=40)


class SupportKeyRequest(BaseModel):
    """A names key from a bundle made elsewhere (a KVM host's --support), for a case."""

    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=1_000_000)
    label: str = Field(default="the host bundle", max_length=60)


class SupportCloseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reopen: bool = False


class ErasureRequest(BaseModel):
    """A request to erase a person's data, as the Erasures page records it (TODO 4b)."""

    model_config = ConfigDict(extra="forbid")

    reference: str
    machines: List[ErasureMachine]
    #: The day the data was erased on the live systems, YYYY-MM-DD.
    erased: str
    note: str = ""
    actor: Optional[str] = None


class ApplianceSettingsRequest(BaseModel):
    """The appliance-backup settings the page can change."""

    model_config = ConfigDict(extra="forbid")

    actor: Optional[str] = None
    enabled: Optional[bool] = None
    time_of_day: Optional[str] = None
    keep: Optional[int] = None
    #: Forget the page's choices and go back to what config.yaml says.
    reset: bool = False


class ScheduleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: Optional[bool] = None
    time_of_day: Optional[str] = None
    days: Optional[List[str]] = None
    full_on: Optional[List[str]] = None
    full_every_days: Optional[int] = None
    timezone: Optional[str] = None
    disks: Optional[List[str]] = None
    verify: Optional[bool] = None
    #: The agent that captures this VM; "" (the default) for this appliance.
    agent: Optional[str] = None
    #: Whether its site's nightly offsite job copies it. On by default.
    offsite: Optional[bool] = None


class StorageTargetRequest(BaseModel):
    """Where backups should be stored, and how the appliance reaches it.

    One of the two modes: an NFS location the appliance mounts, or a share the
    operator mounted themselves. (Picking a datastore out of vCenter went with
    the manager's own backups, 2026-11-01.)
    """

    model_config = ConfigDict(extra="forbid")

    #: "nfs" or "path".
    mode: str
    #: "server:/export", for mode "nfs".
    uri: Optional[str] = None
    #: An already-mounted share, for mode "path".
    path: Optional[str] = None


class StorageAdoptRequest(BaseModel):
    """Re-point recorded backups at the repository now in use."""

    model_config = ConfigDict(extra="forbid")

    #: Report what would change, and change nothing.
    dry_run: bool = False
    #: Adopt what is there and leave paths that are already gone from their old
    #: location alone, instead of refusing on them.
    allow_missing_source: bool = False


class ScanAllowRequest(BaseModel):
    """Allow one file a restore desk flagged: by exact SHA-256 and size.

    Accepted only for a file some desk's check showed to be a genuine Microsoft
    file, unchanged since it was signed; the web interface offers it to
    administrators only and writes it to the audit log.
    """

    model_config = ConfigDict(extra="forbid")

    sha256: str
    bytes: int
    reason: Optional[str] = None
    actor: str
    #: An administrator confirms a flagged file as the site's own, on purpose (a
    #: tool they run): allowed by exact hash and size like a Microsoft one, with
    #: a reason required and the kind recorded (2026-10-23).
    confirmed: bool = False


class ScanUnallowRequest(BaseModel):
    """Take an allowance back; the row stays, stamped with who and when."""

    model_config = ConfigDict(extra="forbid")

    actor: str


class DeskKeyRequest(BaseModel):
    """Issue or rotate an operator's tunnel key for one restore desk.

    Without ``public_key`` the manager generates the pair and returns the private
    half in this one response, never again; with it, only that public key is used.
    """

    model_config = ConfigDict(extra="forbid")

    operator: Optional[str] = None
    public_key: Optional[str] = None
    grace_hours: Optional[int] = None
    actor: str


class DeskKeyRevokeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Optional[str] = None
    actor: str


class FollowRenameRequest(BaseModel):
    """Follow a VM renamed on a site's hypervisor (TODO P28): ``old`` is the name
    its backups and schedule are under, as the site's report shows the rename."""

    model_config = ConfigDict(extra="forbid")

    old: str
    actor: str


class SiteLifecycleRequest(BaseModel):
    """An administrator's freeze or unfreeze of a site (vmbackup.lifecycle).
    A freeze needs the site's name typed again in ``confirm``."""

    model_config = ConfigDict(extra="forbid")

    reason: Optional[str] = None
    confirm: str = ""
    actor: str


class SiteDeleteRequest(BaseModel):
    """An administrator's delete of a frozen site: the name typed again to confirm."""

    model_config = ConfigDict(extra="forbid")

    reason: Optional[str] = None
    confirm: str = ""
    actor: str


class SiteRetentionRequest(BaseModel):
    """Retention for an agent's VM, or (``vm`` empty) the site's default."""

    model_config = ConfigDict(extra="forbid")

    site: str
    vm: str = ""
    keep: int
    weekly: int = 0
    monthly: int = 0


class SiteRetentionClear(BaseModel):
    model_config = ConfigDict(extra="forbid")

    site: str
    vm: str = ""


def _storage_view(database: Database, name: str, *, history_limit: int = 20) -> Dict[str, Any]:
    """Declared, in effect, and the history between them, for one site.

    Three answers, not two: ``match`` is ``True``, ``False`` or ``None``, and the
    third is the one that matters. A site that has not reported since the
    declaration, or an agent that reports no storage block, cannot be said to
    agree with what was asked — and "unknown" shown as agreement is the failure
    this whole split exists to avoid.
    """
    from .health import site_storage, storage_status

    row = database.get_site(name)
    in_effect = site_storage(row.get("payload")) if row else None
    latest = database.latest_storage_declaration(name)
    status = storage_status(latest, in_effect)
    return {
        "site": name,
        "declared": status["declared"],
        "in_effect": status["in_effect"],
        "match": status["match"],
        "differs": status["differs"],
        "note": status["note"],
        "state": str((latest or {}).get("state") or ""),
        "declared_utc": str((latest or {}).get("declared_utc") or ""),
        "declared_by": str((latest or {}).get("declared_by") or ""),
        "job_id": str((latest or {}).get("job_id") or ""),
        "detail": str((latest or {}).get("detail") or ""),
        "finished_utc": str((latest or {}).get("finished_utc") or ""),
        # The declaration history *is* the audit: what was asked, by whom, which
        # job carried it, and how it ended.
        "history": database.list_storage_declarations(name, limit=history_limit),
    }


def create_app(config_path: Optional[str] = None) -> FastAPI:
    resolved_path = resolve_config_path(config_path)
    context = AppContext()
    #: Where the configuration came from: a site's delete edits that file.
    context.config_path = resolved_path

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        _startup(context, resolved_path)
        try:
            yield
        finally:
            _shutdown(context)

    app = FastAPI(
        title="vmbackup API",
        version=__version__,
        lifespan=lifespan,
        docs_url="/api/v1/docs",
        openapi_url="/api/v1/openapi.json",
    )
    app.state.context = context

    _register_error_handlers(app)

    router = APIRouter(prefix="/api/v1")
    _register_routes(router)
    app.include_router(router)

    return app


# ---------------------------------------------------------------------------
# startup / shutdown
# ---------------------------------------------------------------------------


def _startup(context: AppContext, config_path: str) -> None:
    try:
        config = load_config(config_path)
    except ConfigError as exc:
        context.config_error = str(exc.message)
        logger.error("Configuration error: %s", exc.message)
        return
    except Exception as exc:  # pragma: no cover - defensive
        context.config_error = f"Unexpected configuration failure: {exc}"
        logger.exception("Unexpected configuration failure")
        return

    context.config = config

    try:
        context.token = config.api_token()
    except ConfigError as exc:
        # The token is required for every authenticated endpoint, so a missing
        # token is a configuration failure rather than a warning.
        context.config_error = str(exc.message)
        logger.error("API token unavailable: %s", exc.message)
        return

    # The monitoring token is optional: without it the monitoring endpoint
    # reports that it is switched off, and nothing else changes.
    monitor_path = (config.api.monitor_token_file or "").strip()
    if monitor_path:
        try:
            context.monitor_token = Path(monitor_path).read_text(encoding="utf-8").strip()
            logger.info("Monitoring endpoint enabled")
        except OSError:
            context.monitor_token = None

    # The site token is optional in the same way: without it, remote sites cannot
    # report and nothing else changes.
    site_path = (getattr(config.api, "site_token_file", "") or "").strip()
    if site_path:
        try:
            context.site_token = Path(site_path).read_text(encoding="utf-8").strip()
            logger.info("Site report endpoint enabled")
        except OSError:
            context.site_token = None

    try:
        Path(config.api.log_dir).mkdir(parents=True, exist_ok=True)
        Path(config.storage.staging).mkdir(parents=True, exist_ok=True)
        Path(config.storage.repository).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        context.config_error = f"Could not create required directories: {exc}"
        logger.error(context.config_error)
        return

    try:
        database = Database(config.api.database)
    except Exception as exc:
        context.config_error = f"Could not open the history database: {exc}"
        logger.error(context.config_error)
        return

    context.database = database

    # A boot check recorded as running when the process died did not pass, and
    # leaving it running would make both the doctor line and the did-not-boot
    # count unreadable. Settled here because no job queue owns the row (the
    # manager has none since TODO P27).
    try:
        orphaned_checks = database.fail_orphan_bootchecks()
        if orphaned_checks:
            logger.warning(
                "Settled %d interrupted boot check(s) as cancelled at startup; "
                "nothing was proved by them",
                orphaned_checks,
            )
    except Exception:  # pragma: no cover - defensive
        logger.exception("Could not settle interrupted boot checks")

    # A storage target the operator chose is mounted again here, because the
    # appliance reboots and the mount does not survive it. This is attempted,
    # never assumed: if the share is unreachable the API still starts and says so
    # through /storage and /health, and a backup refuses to run rather than
    # writing to the appliance's own disk where the share should have been.
    try:
        target = storage.active_target(database)
        if target is not None:
            storage.ensure_mounted(config, target, log=PythonLogger(logger))
            logger.info(
                "Storage target ready: %s at %s", target.source, target.mount_point
            )
    except VmbackupError as exc:
        logger.error(f"Storage target is not available: {exc.message}")

    # Say at startup that an interrupted restore may have left a VM behind.
    # This is the local half only — whether a VM is really registered takes a
    # vSphere lookup — and it is deliberately not a scan: startup must not depend
    # on the hypervisor, least of all when it is recovering from the crash that
    # interrupted the restore in the first place.
    try:
        # `vcenter.leftover_state`, not the restore table alone: a boot check registers a
        # throwaway before it writes anything too, and it is the newer of the two,
        # so an appliance that has just been power-cycled is at least as likely to
        # have one of those behind it.
        suspected = vcenter.leftover_state(database)
        if suspected["suspects"]:
            names = ", ".join(
                sorted({str(job.get("target") or "?") for job in suspected["jobs"]})
            )
            logger.warning(
                "%d interrupted run(s) may have left a VM registered (%s). "
                "Run 'vmbackup leftovers' to look, and 'vmbackup leftovers "
                "--remove all --yes' to clean up.",
                suspected["suspects"],
                names,
            )
    except Exception:  # pragma: no cover - defensive
        logger.exception("Could not check for leftover restores at startup")

    # The schedules run on their own thread and send each due capture to its
    # site's agent. The manager has no job worker of its own (TODO P27): it backs
    # up and restores nothing itself.
    scheduler = Scheduler(config, database, PythonLogger(logger))
    scheduler.start()
    context.scheduler = scheduler

    # The integrity scrub reuses the poll-loop shape but gets its own thread:
    # hashing the repository takes minutes and must not delay a due dispatch.
    scrubber = Scrubber(config, database, log=PythonLogger(logger))
    scrubber.start()
    context.scrubber = scrubber

    # The appliance's own backup gets its own thread for the same reason: it
    # reads the history and the web database and must not wait behind a backup
    # queue, nor delay one.
    from .appliance import ApplianceBackupper

    backupper = ApplianceBackupper(config, database, PythonLogger(logger))
    backupper.start()
    context.appliance_backupper = backupper

    # Notifications are derived from the jobs table and sent from a persisted
    # outbox, so this thread is the only thing that reaches out. It is started
    # last on purpose: the queue, the scheduler and the scrub all work without
    # it, and a broken mail relay must never delay a backup.
    notifier = Notifier(config, database, PythonLogger(logger))
    notifier.start()
    context.notifier = notifier

    # Snapshots anybody left on any VM. A live inventory walk
    # once an hour on its own thread; the digest and /monitor read its result.
    from .snapaudit import SnapshotAuditor

    auditor = SnapshotAuditor(config, database, PythonLogger(logger))
    # Its vCenter half needs the manager's own vSphere session, which a build
    # without the old engine does not carry; the agents' snapshots still read.
    if config.vsphere.configured and vcenter.available():
        auditor.start()
    context.snapshot_auditor = auditor

    # The NAS snapshots that make each backup share recoverable - asked once
    # an hour, read-only, certificate pinned; /monitor and the digest read the result.
    from .nassnaps import NasSnapshotWatcher

    nas_watcher = NasSnapshotWatcher(config, database, PythonLogger(logger))
    nas_watcher.start()
    context.nas_watcher = nas_watcher

    # Monitoring's own thread. `/monitor` is the one endpoint that has to answer
    # while a backup is saturating the share, and the blocks it reports from that
    # share are read here instead of in the request: measured, a poll that read
    # them itself took 9.8 s during a backup window against the 3 s item timeout
    # the monitoring agent uses, which stops every item in the template.
    sampler = _RepositorySampler(
        lambda: _sample_repository(
            config, database, storage.repository_root(config, database)
        )
    )
    sampler.start()
    context.repository_sampler = sampler

    logger.info(
        "vmbackup API ready (config=%s, endpoint=%s, storage=%s, repository=%s)",
        config.path,
        config.vsphere.host,
        config.storage.staging,
        config.storage.repository,
    )


def _shutdown(context: AppContext) -> None:
    if context.repository_sampler is not None:
        context.repository_sampler.stop()
        context.repository_sampler = None

    if context.notifier is not None:
        context.notifier.stop()
        context.notifier = None

    if getattr(context, "snapshot_auditor", None) is not None:
        context.snapshot_auditor.stop()
        context.snapshot_auditor = None

    if getattr(context, "nas_watcher", None) is not None:
        context.nas_watcher.stop()
        context.nas_watcher = None

    if context.scrubber is not None:
        context.scrubber.stop()
        context.scrubber = None

    if context.appliance_backupper is not None:
        context.appliance_backupper.stop()
        context.appliance_backupper = None

    if context.scheduler is not None:
        context.scheduler.stop()
        context.scheduler = None

    if context.database is not None:
        context.database.close()

    context.database = None


# ---------------------------------------------------------------------------
# error handling
# ---------------------------------------------------------------------------


def _register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(VmbackupError)
    async def handle_vmbackup_error(request: Request, exc: VmbackupError) -> JSONResponse:
        # 5xx conditions are worth a server-side log; 4xx are caller mistakes.
        if exc.http_status >= 500:
            logger.error("%s %s -> %s: %s", request.method, request.url.path, exc.code, exc.message)
        else:
            logger.info("%s %s -> %s: %s", request.method, request.url.path, exc.code, exc.message)

        return JSONResponse(status_code=exc.http_status, content=exc.to_dict())

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=400,
            content={
                "error": {
                    "code": "bad_request",
                    "message": "The request body or parameters are invalid",
                    "detail": _plain(exc.errors()),
                }
            },
        )

    @app.exception_handler(Exception)
    async def handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
        # Never leak a traceback or filesystem path to the caller; log it and
        # return the generic envelope.
        logger.exception("Unhandled error for %s %s", request.method, request.url.path)
        return JSONResponse(
            status_code=500,
            content={
                "error": {
                    "code": "internal_error",
                    "message": "An internal error occurred",
                    "detail": None,
                }
            },
        )


def _plain(value: Any) -> Any:
    """Make a pydantic error structure JSON-safe."""
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


# ---------------------------------------------------------------------------
# dependencies
# ---------------------------------------------------------------------------


def _auth(request: Request, x_api_token: Optional[str] = Header(default=None)) -> None:
    context: AppContext = request.app.state.context

    if context.token is None:
        raise UnavailableError(context.config_error or "API token is not configured")

    if not x_api_token or not hmac.compare_digest(x_api_token, context.token):
        raise UnauthorizedError("Missing or invalid API token")


Authenticated = Depends(_auth)


def _monitor_auth(
    request: Request, x_monitor_token: Optional[str] = Header(default=None)
) -> None:
    """Authenticate the monitoring endpoint with its *own* token.

    Deliberately not the API token. Everything else under ``/api/v1`` can start
    and cancel jobs and begin restores; a monitoring system should not be able
    to do any of that, and a token that lives in a template on a Zabbix server
    eventually leaks.
    """
    context: AppContext = request.app.state.context

    if context.monitor_token is None:
        raise UnavailableError(
            "Monitoring is not enabled. Create the monitor token file "
            "(api.monitor_token_file) to turn this endpoint on."
        )

    if not x_monitor_token or not hmac.compare_digest(
        x_monitor_token, context.monitor_token
    ):
        raise UnauthorizedError("Missing or invalid monitor token")


def _site_auth(
    request: Request, name: str, x_site_token: Optional[str] = Header(default=None)
) -> None:
    """Authenticate a remote site's report with its own token.

    Its own, for the site in the URL: derived from api.site_token_file and the
    name (sites.site_report_token), so a site that leaks its token can report
    for itself and for no other site.

    Not the API token: a site runner holds the credentials of the host it backs
    up, so it is the component most likely to be compromised, and the API token
    can delete every backup in this repository. Not the monitor token either —
    that one is handed to monitoring systems that must not be able to write
    anything, and this endpoint writes.
    """
    context: AppContext = request.app.state.context

    if context.site_token is None:
        raise UnavailableError(
            "Site reporting is not enabled. Create the site token file "
            "(api.site_token_file) to turn this endpoint on."
        )

    from .sites import site_report_token

    if not x_site_token or not hmac.compare_digest(
        x_site_token, site_report_token(context.site_token, name)
    ):
        raise UnauthorizedError("Missing or invalid site token")


MonitorAuthenticated = Depends(_monitor_auth)
SiteAuthenticated = Depends(_site_auth)


def _session(request: Request):
    """The manager's own vSphere session; a 503 in a build without one."""
    context: AppContext = request.app.state.context
    config = context.require_config()
    return vcenter.session(config, PythonLogger(logger))


# ---------------------------------------------------------------------------
# serialisation
# ---------------------------------------------------------------------------


def allocated_bytes(path: Optional[str]) -> Optional[int]:
    """Blocks the filesystem actually handed to a backup image.

    Kept as a name here because the API's own tests and callers use it; the
    implementation is shared with the growth report, which needs the same
    measurement for the same reason.
    """
    return _allocated_bytes(path)


def _require_capture_agent(config, database, agent: str) -> None:
    """Refuse a schedule for an agent that does not exist or cannot capture.

    "Cannot capture" is the agent's own declaration in its last report, so a
    schedule is never saved that would fire into a refusal every night.
    """
    from .health import _json_object  # noqa: PLC0415
    from .protocol import declared_kinds  # noqa: PLC0415

    sites = (config.sites if config else None) or {}
    if agent not in sites:
        known = ", ".join(sorted(sites)) or "none"
        raise BadRequestError(f"no agent named '{agent}' is configured (configured: {known})")
    from . import lifecycle  # noqa: PLC0415

    lifecycle.require_watched(database, agent, "a schedule for it")
    row = database.get_site(agent) or {}
    capabilities = _json_object(row.get("capabilities"))
    if "capture" not in declared_kinds(capabilities):
        blocked = str(capabilities.get("capture_blocked_by") or "")
        raise BadRequestError(
            f"'{agent}' does not accept a capture job"
            + (f": {blocked}" if blocked else
               " (it has not declared one in its last report)")
        )


def reading_state(database) -> Dict[str, Any]:
    """How much of the stored repository has a data map, and what it would read.

    Deliberately cheap: a stat and a small file read per image, no image content.
    Reads local state, so it answers whether or not vSphere is reachable.
    """
    from . import holes

    images = [
        Path(str(row["image"]))
        for row in database.list_images_for_rehash(None, include_removed=False)
        if row.get("image") and Path(str(row["image"])).is_file()
    ]
    report = holes.coverage(images)
    return {
        "images": report.images,
        "mapped": report.mapped,
        "unmapped": report.images - report.mapped,
        "apparent_bytes": report.apparent_bytes,
        "data_bytes": report.data_bytes,
        "sources": report.sources,
    }


# ---------------------------------------------------------------------------
# routes
# ---------------------------------------------------------------------------


def _register_routes(router: APIRouter) -> None:
    @router.get("/health")
    def health(request: Request) -> Dict[str, Any]:
        """Liveness plus enough state for the UI banner. No authentication."""
        context: AppContext = request.app.state.context
        config = context.config

        from .build import code_version

        return {
            "status": "ok" if context.ready and context.config_error is None else "degraded",
            "version": __version__,
            # The commit the running process loaded (vmbackup.build): what an
            # upgrade checks to know the new code is serving, not merely installed.
            "code": code_version(),
            "config_ok": context.config_error is None,
            "config_error": context.config_error,
            # The manager has no job queue of its own since TODO P27; the fields
            # stay, at their idle values, for the UI and monitoring that read them.
            "worker_busy": False,
            "queue_depth": 0,
            # False on a manager with no vsphere section (the KVM release): the
            # dashboard then leaves the vCenter row out.
            "vsphere_configured": config.vsphere.configured if config else None,
            "endpoint_host": config.vsphere.host if config else None,
            # Configured expectation ("auto"/"vcenter"/"esxi") ...
            "endpoint_kind": config.vsphere.kind if config else None,
            # ... and what the server actually reported, once we have talked to
            # it. Null before the first successful connection.
            "endpoint_type": (context.endpoint or {}).get("kind"),
            "endpoint_name": (context.endpoint or {}).get("name"),
        }

    @router.post("/sites/{name}/report")
    def record_site_report(
        request: Request,
        name: str,
        report: Dict[str, Any],
        _: None = SiteAuthenticated,
    ) -> Dict[str, Any]:
        """A remote site reporting what it has backed up.

        The site pushes to us; we never reach into it. The link is a 300-mile WAN
        and its repository is not mounted here, so what arrives is a *claim*
        with a timestamp — and the age of the last one is the fact this appliance
        can actually stand behind. Everything the site sends is stored as it sent
        it, because recomputing a number we cannot see would be inventing it.
        """
        context: AppContext = request.app.state.context
        database = context.require_database()

        # The same rules the fetch and `sites --ingest` apply, from one place, so
        # a check enforced on one of the three paths cannot be missing from the
        # other two. Stricter than before in one way: a report that does not name
        # its site is refused rather than attributed to the name in the URL. The
        # site knows what it is; the appliance should not be guessing.
        from .sites import report_problem

        problem = report_problem(report, expected=name)
        if problem:
            raise BadRequestError(problem)

        report = dict(report)
        report.setdefault("generated_utc", utcnow_iso())
        database.record_site_report(name, report)
        logger.info(
            "Site '%s' reported: %d VM(s), %d run(s), %s free",
            name,
            int(report.get("vms") or 0),
            int(report.get("runs") or 0),
            (report.get("repository") or {}).get("free_bytes", "?"),
        )
        return {"status": "recorded", "site": name, "received_utc": utcnow_iso()}

    @router.get("/protection")
    def protection(request: Request, _: None = Authenticated) -> Dict[str, Any]:
        """What the dashboard needs to say "is everything protected?" in one call.

        The same computation as ``/monitor`` and the daily digest — so the three
        cannot disagree — but behind the API token, because ``/monitor`` keeps its
        own on purpose. Per VM: whether its newest backup can be restored from
        disk and the newest point that can; per site: what is wrong right now.
        """
        context: AppContext = request.app.state.context
        config = context.config
        database = context.require_database()
        if config is None:
            raise UnavailableError("The appliance configuration is not loaded")
        now = utcnow()
        vms = vm_health(config, database, now_epoch=now.timestamp())
        problems = protection_problems(vms)
        from .desks import desks_state  # noqa: PLC0415

        configured = set(config.sites or {})
        state = sites_state(database, configured=configured, now_epoch=now.timestamp(), config=config)
        snaps = old_snapshot_state(config, database, now_epoch=now.timestamp())
        return {
            "generated_utc": to_iso(now),
            "summary": health_summary(vms),
            "problems": {key: [vm["name"] for vm in entries] for key, entries in problems.items()},
            "vms": [
                {
                    "name": vm["name"],
                    "agent": vm.get("agent") or "",
                    "scheduled": vm["scheduled"],
                    # The manager's verdict on lateness, the one /monitor alarms on:
                    # the dashboard shows it rather than judging a schedule again
                    # (review, 2026-11-09: the two used different grace periods).
                    "overdue": bool(vm.get("overdue")),
                    "awaiting_first_run": bool(vm.get("awaiting_first_run")),
                    "restorable": vm.get("restorable"),
                    "restore_problem": vm.get("restore_problem") or "",
                    "restorable_point_utc": vm.get("restorable_point_utc"),
                    "no_restorable_backup": bool(vm.get("no_restorable_backup")),
                    # The summary counts them; without it the names behind the count
                    # could not be told (support's review, 2026-10-31).
                    "never_backed_up": bool(vm.get("never_backed_up")),
                    "skipped_something": bool(vm.get("skipped_something")),
                    "last_skipped": vm.get("last_skipped") or [],
                    "last_notes": vm.get("last_notes") or [],
                }
                for vm in vms
            ],
            "sites": {
                "count": len([s for s in state.get("sites") or [] if s.get("admitted")]),
                "stale": state.get("stale", 0),
                "problems": site_problems(state, today=now.strftime("%Y-%m-%d")),
            },
            # The manager's and the desks' weekly scans of their own systems; an
            # agent's problem is among its site's above (vmbackup.syscan).
            "system_scans": {
                "problems": [{"machine": r["machine"], "text": r["problem"],
                              "infected": (r["state"].get("last") or {}).get("verdict") == "infected"}
                             for r in syscan.machines(config, database, now=now.timestamp()) if r["problem"]]
                + [{"machine": f"desk {r['name']}", "text": r[field], "infected": False, "kind": kind}
                   for r in desks_state(getattr(config, "desks", {}) or {}, now=now.timestamp())["desks"]
                   for field, kind in (("stale_problem", "stale"), ("release_problem", "update"),
                                    ("mount_problem", "mount"))
                   if r[field]],
            },
            "old_snapshots": snaps,
        }

    @router.get("/release")
    def this_release(_: None = Authenticated) -> Dict[str, Any]:
        """This manager's release, read from this machine alone.

        Its commit and build time, how it was installed and whether it takes only
        signed releases (vmbackup.build.release); nothing asks anyone whether a
        newer release exists. Behind the token, unlike /health, because
        how the manager was installed is nobody else's business.
        """
        from .build import release

        return release()

    @router.get("/sites")
    def list_sites(request: Request, _: None = Authenticated) -> Dict[str, Any]:
        """Every site that has reported, with the age of its last report."""
        database = request.app.state.context.require_database()
        # The allow-list is the manager's own configuration, so it is passed in
        # rather than remembered: an agent is admitted because a name is in this
        # appliance's config, not because a row exists saying so.
        config = request.app.state.context.config
        state = sites_state(database, configured=set(config.sites if config else {}), config=config)
        # Declared-versus-in-effect for every site, attached here rather than
        # fetched per site: a page that lists the estate must not issue one
        # request per row, and the declaration is one indexed lookup per site.
        from .health import storage_status

        from .build import code_version
        from .windows import WindowError, view as window_view

        from . import offsite as offsite_copies

        # The manager's own commit, so the page can say whether each agent runs the same code.
        state["manager_code"] = code_version()
        # Which sites copy offsite (offsite.sites), so the schedule form offers
        # Copy offsite only where it does something.
        copying = set(offsite_copies.watched(config)[0]) if config is not None else set()
        for site in state["sites"]:
            site["copies_offsite"] = site["name"] in copying
            site["storage_status"] = storage_status(
                database.latest_storage_declaration(site["name"]), site.get("storage")
            )
            # Its production hours and its current or next backup window.
            try:
                site["window"] = window_view(site["name"], database.get_site_window(site["name"]))
            except WindowError:
                site["window"] = window_view(site["name"], None)
        return state

    def _configured_site(request: Request, name: str) -> None:
        config = request.app.state.context.config
        if name not in (config.sites if config else {}):
            raise NotFoundError(f"No site called '{name}' is configured on this manager")

    @router.get("/nas-snapshots")
    def get_nas_snapshots(request: Request, _: None = Authenticated) -> Dict[str, Any]:
        """Every watched backup dataset's NAS snapshots, and the problem with each."""
        context = request.app.state.context
        if context.config is None:
            raise UnavailableError("The appliance configuration is not loaded")
        return nas_snapshot_state(context.config, context.require_database())

    @router.get("/sites/{name}/window")
    def get_site_window(request: Request, name: str, _: None = Authenticated) -> Dict[str, Any]:
        """A site's production hours, and the backup window they leave (now or next)."""
        from .windows import view as window_view

        _configured_site(request, name)
        database = request.app.state.context.require_database()
        return window_view(name, database.get_site_window(name))

    @router.post("/sites/{name}/window")
    def set_site_window(request: Request, name: str, body: WindowRequest,
                        _: None = Authenticated) -> Dict[str, Any]:
        """Set a site's time zone and production hours.

        From the next scheduled capture on, a capture scheduled outside production
        hours is not started once production begins (its deadline is the earlier
        of that and the grace window). Refused with the reason when the zone or a
        range cannot be used; nothing is stored then.
        """
        from .windows import WindowError, check_timezone, normalised, view as window_view

        _configured_site(request, name)
        database = request.app.state.context.require_database()
        try:
            zone = check_timezone(body.timezone).key
            production = normalised(body.production)
        except WindowError as exc:
            raise BadRequestError(str(exc)) from None
        database.set_site_window(name, timezone_name=zone, production=production,
                                 updated_by=(body.actor or "").strip()[:120])
        return window_view(name, database.get_site_window(name))

    @router.post("/sites/{name}/window/delete")
    def clear_site_window(request: Request, name: str, _: None = Authenticated) -> Dict[str, Any]:
        """Forget a site's production hours: captures keep the grace deadline only."""
        from .windows import view as window_view

        _configured_site(request, name)
        database = request.app.state.context.require_database()
        database.delete_site_window(name)
        return window_view(name, None)

    @router.get("/sites/{name}/lifecycle")
    def get_site_lifecycle(request: Request, name: str, _: None = Authenticated) -> Dict[str, Any]:
        """The site's state as administrators decided it, and every decision, newest first."""
        from . import lifecycle  # noqa: PLC0415

        database = request.app.state.context.require_database()
        history = database.site_lifecycle_history(name)
        if not history:
            _configured_site(request, name)
        return {"site": name, "state": lifecycle.current(database, name), "history": history}

    @router.post("/sites/{name}/renames/follow", status_code=202)
    def follow_site_rename(request: Request, name: str, body: FollowRenameRequest,
                           _: None = Authenticated) -> Dict[str, Any]:
        """Send the site's agent a ``rename`` job for a rename its report shows.

        Only a rename the latest report shows can be followed, and only one the
        agent declares it can do. The schedule and the retention setting move when
        the agent reports the runs moved (vmbackup.dispatch.record_results), so a
        refused or failed move leaves everything where it was.
        """
        from .dispatch import DispatchError, dispatch as send_job  # noqa: PLC0415
        from .health import open_renames, site_renames  # noqa: PLC0415
        from .protocol import RENAME, supports  # noqa: PLC0415
        from . import lifecycle  # noqa: PLC0415

        context = request.app.state.context
        config = context.require_config()
        database = context.require_database()
        site = (config.sites or {}).get(name)
        if site is None:
            raise NotFoundError(f"No site called '{name}' is configured on this manager")
        lifecycle.require_watched(database, name, "following a rename")
        row = database.get_site(name) or {}
        found = next((r for r in open_renames(database, name, row.get("payload"),
                                              str(row.get("last_report_utc") or ""))
                      if r["old"] == body.old), None)
        if found is None:
            if any(r["old"] == body.old for r in site_renames(row.get("payload"))):
                raise ConflictError(f"the rename of '{body.old}' is already followed, or being followed, "
                                    f"since {name}'s last report; its next report shows the result. "
                                    "Nothing was sent")
            raise ConflictError(f"{name}'s latest report does not show '{body.old}' as renamed; "
                                "nothing was sent")
        if found["new_held"]:
            raise ConflictError(
                f"'{found['new']}' already has backups of its own at {name}; joining two "
                "histories is not done automatically, so nothing was sent")
        try:
            capabilities = json.loads(row.get("capabilities") or "null")
        except ValueError:
            capabilities = None
        if not supports(capabilities, RENAME):
            raise ConflictError(f"{name}'s agent does not follow renames yet (update it first)")
        clash = next((s for s in database.list_schedules() if s.get("vm") == found["new"]), None)
        if clash is not None:
            raise ConflictError(
                f"a schedule for '{found['new']}' already exists"
                + (f" (agent {clash.get('agent')})" if clash.get("agent") else "")
                + "; remove it first so the old schedule can move to that name")
        try:
            sent = send_job(database, site, kind=RENAME, vm=found["old"],
                            params={"new_name": found["new"], "vm_id": found["id"]})
        except DispatchError as exc:
            raise BadRequestError(exc.message) from None
        logger.info("Rename of '%s' to '%s' at %s sent as %s, by %s",
                    found["old"], found["new"], name, sent["job"], body.actor)
        return {**sent, "old": found["old"], "new": found["new"], "vm_id": found["id"]}

    @router.post("/sites/{name}/freeze")
    def freeze_site(request: Request, name: str, body: SiteLifecycleRequest,
                    _: None = Authenticated) -> Dict[str, Any]:
        """Keep the site's setup and stop every check, schedule and round on it."""
        from . import lifecycle  # noqa: PLC0415

        context = request.app.state.context
        row = lifecycle.freeze(context.require_config(), context.require_database(), name,
                               by=body.actor, reason=body.reason, confirm=body.confirm)
        return {"site": name, "state": lifecycle.FROZEN, "decision": row}

    @router.post("/sites/{name}/unfreeze")
    def unfreeze_site(request: Request, name: str, body: SiteLifecycleRequest,
                      _: None = Authenticated) -> Dict[str, Any]:
        """Watch the site again from the next round."""
        from . import lifecycle  # noqa: PLC0415

        context = request.app.state.context
        row = lifecycle.unfreeze(context.require_config(), context.require_database(), name,
                                 by=body.actor, reason=body.reason)
        return {"site": name, "state": lifecycle.ACTIVE, "decision": row}

    @router.post("/sites/{name}/delete")
    def delete_site(request: Request, name: str, body: SiteDeleteRequest,
                    _: None = Authenticated) -> Dict[str, Any]:
        """Delete a frozen site's setup, keeping its history; its backups are never touched."""
        from . import lifecycle  # noqa: PLC0415

        context = request.app.state.context
        row = lifecycle.delete(context.require_config(), context.require_database(), name,
                               by=body.actor, reason=body.reason, confirm=body.confirm,
                               config_path=context.config_path)
        return {"site": name, "state": lifecycle.RETIRED, "decision": row}

    @router.get("/sites/{name}/storage")
    def get_site_storage(request: Request, name: str,
                         _: None = Authenticated) -> Dict[str, Any]:
        """What was declared for this site's storage, and what it is doing.

        Two claims kept apart on purpose. The declaration is the operator's and
        lives in this manager's database; the effect is the site's own report of
        where it writes. This appliance cannot see a site's share, so only the
        site can say what is true — and the useful screen is the two side by
        side, never either one alone.
        """
        database = request.app.state.context.require_database()
        return _storage_view(database, name)

    @router.post("/sites/{name}/storage", status_code=202)
    def declare_site_storage(request: Request, name: str, body: StorageRequest,
                             _: None = Authenticated) -> Dict[str, Any]:
        """Record where a site's backups should live, and send it a storage job.

        Recorded before delivery, and the declaration is *settled* by the job's
        result with the agent's own words: what was asked for is the manager's
        fact and outlives the job that carried it. A refusal to deliver settles
        it as failed immediately, so a declaration is never left looking pending
        because the network was down.
        """
        from .dispatch import DispatchError, dispatch as send_job
        from .protocol import storage_problem

        context = request.app.state.context
        config = context.config
        database = context.require_database()
        site = (config.sites if config else {}).get(name)
        if site is None:
            known = ", ".join(sorted(config.sites)) if config and config.sites else "none"
            raise BadRequestError(
                f"no site named '{name}' is configured (configured: {known})"
            )
        from . import lifecycle  # noqa: PLC0415

        lifecycle.require_watched(database, name, "a storage declaration")

        wanted = {"nas": body.nas.strip(), "mount": body.mount.strip(),
                  "root": body.root.strip()}
        if body.start_empty:
            # Sent only when chosen: an agent older than the option refuses the
            # parameter, which is the right answer to a choice it cannot honour.
            wanted["start_empty"] = True
        problem = storage_problem(wanted)
        if problem:
            raise BadRequestError(f"this storage intent is not usable: {problem}")

        job_id = uuid.uuid4().hex
        database.record_storage_declaration(
            site=name, nas=wanted["nas"], mount=wanted["mount"], root=wanted["root"],
            declared_utc=utcnow_iso(), declared_by=str(body.actor or ""),
            job_id=job_id, state="declared",
            detail="recorded here; the site has not answered yet"
                   + ("; start empty if the current repository cannot be read" if body.start_empty else ""),
        )
        try:
            sent = send_job(database, site, kind="storage", vm="", params=wanted,
                            job_id=job_id)
        except DispatchError as exc:
            database.settle_storage_declaration(
                job_id, state="failed", detail=exc.message,
                finished_utc=utcnow_iso(),
            )
            raise BadRequestError(exc.message) from None
        logger.info(
            "Declared storage for '%s' as %s at %s (job %s), by %s",
            name, wanted["nas"], wanted["mount"], job_id, body.actor or "unknown",
        )
        return {"site": name, "job": sent,
                "declaration": database.latest_storage_declaration(name)}

    @router.get("/dispatches")
    def list_dispatches(
        request: Request, limit: int = 100, _: None = Authenticated
    ) -> Dict[str, Any]:
        """Work handed to remote agents, and what became of it.

        The manager's ledger, not the agent's. What the *agent* holds is the
        repository and the evidence; this is what this appliance asked for, when
        it was accepted, what a running job last said, and what came back — which
        is the half a UI can show without reaching across the link.
        """
        database = request.app.state.context.require_database()
        rows = database.list_dispatches(limit=max(1, min(int(limit), 500)))
        for row in rows:
            # A success is read in two halves - what it skipped, what it noted.
            row.update(capture_outcome(row.pop("metrics", None)))
            # When it had to start by, and where it stood in the agent's queue.
            try:
                sent = (json.loads(row.get("payload") or "{}").get("job") or {})
            except ValueError:
                sent = {}
            row["deadline_utc"] = str(sent.get("deadline_utc") or "")
            plan = sent.get("plan") if isinstance(sent.get("plan"), dict) else {}
            row["expected_bytes"] = plan.get("expected_bytes")
        return {"dispatches": rows, "count": len(rows)}

    @router.post("/dispatches", status_code=202)
    def create_dispatch(
        request: Request, body: DispatchRequest, _: None = Authenticated
    ) -> Dict[str, Any]:
        """Hand one job to one agent.

        Delivery is synchronous and confirmed — the agent answers with an
        acceptance document — so a 202 here means the job is on the agent's disk,
        not merely that it was written somewhere. A refusal is a 400 in the
        agent's own words, because "it never arrived" and "it arrived and was
        refused" are different facts and an operator needs to know which one they
        have.
        """
        from .dispatch import DispatchError, dispatch as send_job

        context = request.app.state.context
        config = context.config
        database = context.require_database()
        site = (config.sites if config else {}).get(body.agent)
        if site is None:
            known = ", ".join(sorted(config.sites)) if config and config.sites else "none"
            raise BadRequestError(
                f"no site named '{body.agent}' is configured (configured: {known})"
            )
        from . import lifecycle  # noqa: PLC0415

        lifecycle.require_watched(database, body.agent, "sending it a job")
        try:
            sent = send_job(
                database, site, kind=body.kind, vm=body.vm, params=dict(body.params)
            )
        except DispatchError as exc:
            raise BadRequestError(exc.message) from None
        logger.info(
            "Dispatched %s of '%s' to '%s' as %s (accepted %s)",
            sent["kind"], sent["vm"], sent["agent"], sent["job"], sent["queued_utc"],
        )
        return sent

    @router.post("/dispatches/collect")
    def collect_dispatches(request: Request, _: None = Authenticated) -> Dict[str, Any]:
        """Read what agents have reported, and fold it into the ledger.

        Per site and best-effort: one agent that cannot be reached must not stop
        the others from being read, and the failures are returned per site so the
        caller can say which one, rather than only that something went wrong.
        """
        from .dispatch import DispatchError, collect_results, record_results

        context = request.app.state.context
        config = context.config
        database = context.require_database()
        collected: Dict[str, Any] = {}
        errors: Dict[str, str] = {}
        from . import lifecycle  # noqa: PLC0415

        serviced, _frozen = lifecycle.round_sites(config.sites if config else {}, database)
        for name, site in sorted(serviced.items()):
            try:
                results = collect_results(site)
            except DispatchError as exc:
                errors[name] = exc.message
                continue
            collected[name] = record_results(database, site, results)
        return {"collected": collected, "errors": errors}

    @router.post("/dispatches/retry")
    def retry_dispatches(request: Request, _: None = Authenticated) -> Dict[str, Any]:
        """Re-offer jobs whose delivery never happened.

        Bounded in :func:`vmbackup.dispatch.retry_pending`, and safe in a way worth
        remembering when reading the result: the agent writes its ledger before it
        acts, so a job that did arrive is refused rather than run twice.
        """
        from .dispatch import retry_pending

        context = request.app.state.context
        config = context.config
        database = context.require_database()
        from . import lifecycle  # noqa: PLC0415

        rows = retry_pending(database, lifecycle.round_sites(config.sites if config else {}, database)[0])
        return {"retried": rows, "count": len(rows)}

    @router.get("/monitor")
    def monitor(request: Request, _: None = MonitorAuthenticated) -> Dict[str, Any]:
        """Everything a monitoring system needs, in one read-only call.

        Shaped so that Zabbix (or anything else) needs exactly one request per
        poll, and so that ``vms`` can be turned into one item per VM by
        low-level discovery without a second call or a second schema.
        """
        context: AppContext = request.app.state.context
        config = context.require_config()
        database = context.require_database()
        scheduler = context.scheduler

        now_epoch = time.time()

        # The integrity scrub's verdict, computed once and shared between the
        # per-VM rows and the scrub block below. The count is from the last
        # *completed* scrub: a scrub that failed to run says nothing about any
        # image, so it must not mark a VM.
        scrub = scrub_state(config, database)
        # Leftovers are read once and shared with the per-VM rows, so the
        # block and the flags cannot disagree within one poll.
        orphans = orphan_state(database, now_epoch=now_epoch)
        # Shared with the notification digest; see vmbackup.health.
        vms = vm_health(
            config, database, now_epoch=now_epoch, scrub=scrub, orphans=orphans
        )

        # The storage in use right now, not the configured default: a target
        # changes where backups go, and monitoring has to follow it or it reports
        # free space for a filesystem nothing is being written to. The path is
        # cheap and stays current; the numbers under it come from the sampled
        # view, because reading them means touching the share.
        repository = storage.repository_root(config, context.database)
        sampler = context.repository_sampler
        if sampler is None:  # a context built by hand, as some tests do
            sample, sample_age = _sample_repository(config, database, repository), 0.0
        else:
            sample, sample_age = sampler.snapshot()
        usage = sample["usage"]
        reading = sample["reading"]
        held_state = sample["held"]

        notifications = notification_state(config, database)
        # The newest boot check per VM. Read from the database, so it is
        # reported whether or not vSphere can be reached right now.
        checks = vcenter.bootcheck_state(config, database, now_epoch=now_epoch)
        # Interrupted restores that may have left a VM registered. A local
        # read, on purpose — whether a VM is really there takes a vSphere lookup,
        # so this is the honest "nobody has looked yet" count, and `doctor` or
        # `vmbackup leftovers` is what settles it.
        leftover_state = vcenter.leftover_state(database)
        # Federation: what the remote sites last said about themselves. Reported
        # as *claims with an age*, never as something this appliance measured.
        site_state = sites_state(
            database, configured=set(config.sites), now_epoch=now_epoch, config=config
        )
        from .desks import desks_state  # noqa: PLC0415

        desks_monitor = desks_state(getattr(config, "desks", {}) or {}, now=now_epoch)
        syscan_monitor = syscan.summary(syscan.machines(config, database, now=now_epoch))
        # snapshots anybody left on any VM, from the hourly
        # inventory walk — a local read, with the age of that walk.
        old_snaps = old_snapshot_state(config, database, now_epoch=now_epoch)
        nas_snaps = nas_snapshot_state(config, database, now_epoch=now_epoch)

        return {
            "version": __version__,
            "generated_utc": utcnow_iso(),
            "service": {
                "status": "ok" if context.ready and context.config_error is None
                else "degraded",
                "config_ok": context.config_error is None,
                "config_error": context.config_error,
                # Since TODO P27 the manager runs no jobs itself: the work it
                # starts is the scheduler's dispatches to the agents, so "the
                # worker is running" is the scheduler's thread being alive. Its
                # queue is the agents' and is reported per site.
                "worker_running": bool(scheduler is not None and scheduler.running),
                "worker_busy": False,
                "queue_depth": 0,
            },
            "endpoint": {
                "host": config.vsphere.host,
                "kind": config.vsphere.kind,
                "type": (context.endpoint or {}).get("kind"),
                "name": (context.endpoint or {}).get("name"),
                "last_contact_utc": context.endpoint_seen_utc,
                "last_contact_age_seconds": age_seconds(
                    context.endpoint_seen_utc, now_epoch
                ),
            },
            "repository": usage,
            # How old the repository-derived numbers are — `repository`,
            # `growth`, `held` and `reading` are one sample, taken at most once
            # per MONITOR_CACHE_SECONDS so that no poll has to wait for the
            # share while a backup is writing to it.
            "repository_sample_age_seconds": round(sample_age),
            # How fast the repository is filling and when it would run out,
            # computed from stored history rather than sampled. Every field is
            # present and numeric even when no projection can be made
            # (`days_to_full: -1`), because a missing JSONPath leaves the item on
            # its previous value — a stale number that reads as current.
            "growth": sample["growth"],
            # The scheduled integrity scrub: what it last found, and whether it
            # is keeping up (the project's design notes).
            "scrub": scrub,
            # The appliance's own catalogue — how old it is, whether the last
            # attempt failed, and whether a slot has passed without one. Every
            # field is always present: a JSONPath that finds nothing leaves the
            # Zabbix item on its previous value, which is a lie that persists.
            "appliance_backup": appliance_monitor_state(config, database),
            # Whether the appliance can reach anybody, and whether it has
            # (docs/NOTIFICATIONS.md).
            "notifications": notifications,
            # Whether a restored machine actually boots, which is the one
            # thing an integrity check cannot answer. Counts only, per VM, from
            # the `bootchecks` table — no schedule and no scanning here, so this
            # stays a database read like everything else in the payload.
            "bootchecks": checks,
            # E18/E22: a failed run's published images, and the same content
            # stored twice. `held_duplicate_bytes` is the figure a storage
            # decision needs; a failed run's space is `held_failed_bytes`, of
            # which only `held_failed_removable_bytes` is spare.
            "held": held_state,
            # Interrupted restores that asked for a new VM. `suspects` is
            # the number of those nobody has looked at since; a scan that finds
            # nothing clears it, so it is not a permanent alarm about a restore
            # that cleaned up after itself.
            "leftovers": leftover_state,
            # The remote sites: each one's own figures, with the age of the report
            # they came in. A site going quiet is the failure this exists for.
            "sites": site_state,
            # The restore desks whose malware-scan verdicts are fetched, and
            # whether each has said anything recently (the verdicts themselves are
            # per site, under `sites`).
            "desks": desks_monitor,
            # The cost of reading the stored images, and how much of the
            # repository has a data map to make that cost the data rather than the
            # apparent size.
            "reading": reading,
            # Temporary snapshots this appliance left behind, which block
            # the next backup of that VM until they are removed. Read from local
            # state, so it is reported whether or not vSphere can be reached.
            "orphan_snapshots": orphans,
            "old_snapshots": old_snaps,
            # Every backup dataset's NAS snapshots, and which are missing or old.
            "nas_snapshots": nas_snaps,
            # One number per alarm, so a trigger never has to iterate.
            "summary": {
                **health_summary(vms),
                **scrub_summary(scrub),
                **notification_summary(notifications),
                **sites_summary(site_state),
                "desks_configured": desks_monitor["configured"],
                "desks_stale": desks_monitor["stale"],
                "desks_freshclam_problem": desks_monitor["freshclam_problem"],
                "desks_freshclam_detail": desks_monitor["freshclam_detail"],
                # Desks left on an older release than the manager's for over a day.
                "desks_outdated": desks_monitor["outdated"],
                "desks_outdated_detail": desks_monitor["outdated_detail"],
                # Desks that do not mount a repository their configuration gives them:
                # that site's backups are not being scanned.
                "desks_unmounted": desks_monitor["unmounted"],
                "desks_unmounted_detail": desks_monitor["unmounted_detail"],
                # The weekly scans of the manager's and the desks' own systems
                # (an agent's is in its site's figures, sites_syscan_bad).
                **syscan_monitor,
                **old_snapshot_summary(old_snaps),
                **nas_snapshot_summary(nas_snaps),
                # One number per alarm: the count of VMs left with a snapshot.
                "snapshots_orphan": orphans["count"],
                # One number per alarm for boot verification. `checked` is how
                # many VMs have ever been checked, so a trigger can tell "no
                # failures" from "nobody has ever looked".
                "bootchecks_checked": checks["checked"],
                "bootchecks_passed": checks["passed"],
                "bootchecks_failed": checks["failed"],
                "bootchecks_inconclusive": checks["inconclusive"],
                "bootchecks_kept": checks["kept"],
                # One number per alarm for the read cost. `unmapped` is the
                # actionable one: it is how far the sweep still is from costing
                # what the data costs.
                **waste.summary(held_state),
                "leftovers_suspects": leftover_state["suspects"],
                "reading_mapped": reading["mapped"],
                "reading_unmapped": reading["unmapped"],
                "reading_data_bytes": reading["data_bytes"],
                "reading_apparent_bytes": reading["apparent_bytes"],
            },
            "vms": vms,
        }

    @router.get("/scans/findings")
    def get_scan_findings(request: Request, _: None = Authenticated) -> Dict[str, Any]:
        """Infected verdicts from the restore desks, with each file and its check, and
        the active allow-list."""
        from .desks import findings  # noqa: PLC0415

        database = request.app.state.context.require_database()
        return {"findings": findings(), "allowed": database.list_scan_allowlist()}

    @router.post("/scans/allowlist")
    def allow_scan_file(request: Request, payload: ScanAllowRequest, _: None = Authenticated) -> Dict[str, Any]:
        """Allow a file a desk flagged. Either a desk verified it as genuine Microsoft
        (kind "microsoft"), or an administrator confirms it as the site's own, on
        purpose (``confirmed``, kind "confirmed", a reason required). Both by exact
        SHA-256 and size: a changed file (a new build, or a tampered one) is flagged
        again. It reaches the desks with the next fetch; an infected verdict whose
        every finding is allowed turns clean."""
        from .desks import flagged_file, verified_file  # noqa: PLC0415

        database = request.app.state.context.require_database()
        actor = payload.actor.strip()
        if not actor:
            raise BadRequestError("Allowing a file needs the name of who allows it")
        reason = (payload.reason or "").strip()
        verified = verified_file(payload.sha256, payload.bytes)
        if verified is not None:
            return database.allow_scan_file(dict(verified, reason=reason or None, kind="microsoft"), by=actor)
        if not payload.confirmed:
            raise ConflictError("No restore desk has checked this exact file (SHA-256 and size) as a genuine "
                                "Microsoft file, unchanged since signing. If it is the site's own on purpose, "
                                "an administrator can confirm it as such, with a reason")
        flagged = flagged_file(payload.sha256, payload.bytes)
        if flagged is None:
            raise ConflictError("No restore desk has flagged this exact file (SHA-256 and size): only a file a "
                                "scan found can be confirmed")
        if len(reason) < 10:
            raise BadRequestError("Confirming a flagged file as the site's own needs a reason (at least 10 "
                                  "characters): it disarms the scan for this file everywhere")
        entry = {k: v for k, v in flagged.items() if k != "check"}
        return database.allow_scan_file(dict(entry, reason=reason, kind="confirmed"), by=actor)

    @router.post("/scans/allowlist/{sha256}/delete")
    def unallow_scan_file(request: Request, sha256: str, payload: ScanUnallowRequest,
                          _: None = Authenticated) -> Dict[str, Any]:
        """Take an allowance back: the desks flag that file again from their next scan."""
        database = request.app.state.context.require_database()
        actor = payload.actor.strip()
        if not actor:
            raise BadRequestError("Removing an allowance needs the name of who removes it")
        if not database.remove_scan_allowance(sha256, by=actor):
            raise NotFoundError(f"No active allowance for {sha256}")
        return {"sha256": sha256.lower(), "removed": True, "removed_by": actor}

    @router.get("/desks/access")
    def get_desk_access(request: Request, _: None = Authenticated) -> Dict[str, Any]:
        """Each restore desk's operator tunnel keys, their status and last use, and
        the desk's last exchange (including keys it has that the manager does not)."""
        from . import deskaccess  # noqa: PLC0415

        context = request.app.state.context
        return deskaccess.overview(context.require_config(), context.require_database())

    def _desk_key_answer(context, desk: str, row: Dict[str, Any], private: Optional[str],
                         **extra: Any) -> Dict[str, Any]:
        """The key, the private half when generated (this response only), and the delivery."""
        from . import deskaccess  # noqa: PLC0415

        config, database = context.require_config(), context.require_database()
        delivery = deskaccess.deliver(config.desks[desk], database, config=config)
        answer = {"key": dict(row, status=deskaccess.status(row)), "private_key": private,
                  "delivery": {k: delivery.get(k) for k in ("ok", "detail", "in_step", "checked_utc")},
                  # Where the operator's launcher tunnels to: the desk's address for
                  # operators where it has one (a desk in a container), else its own.
                  "host": deskaccess.operator_host(config.desks[desk], delivery.get("state")),
                  "ssh_port": config.desks[desk].operator_port,
                  "launcher_port": config.desks[desk].launcher_port,
                  "host_key": (delivery.get("state") or {}).get("host_key") or ""}
        answer.update(extra)
        return answer

    @router.post("/desks/{desk}/access/keys")
    def create_desk_key(request: Request, desk: str, payload: DeskKeyRequest,
                        _: None = Authenticated) -> Dict[str, Any]:
        """A new key for one operator on this desk, sent to the desk at once."""
        from . import deskaccess  # noqa: PLC0415

        context = request.app.state.context
        row, private = deskaccess.create(context.require_config(), context.require_database(), desk,
                                         payload.operator or "", by=payload.actor, public_key=payload.public_key)
        return _desk_key_answer(context, desk, row, private)

    @router.post("/desks/{desk}/access/keys/{key_id}/rotate")
    def rotate_desk_key(request: Request, desk: str, key_id: str, payload: DeskKeyRequest,
                        _: None = Authenticated) -> Dict[str, Any]:
        """A replacement for the same operator; the old key keeps working until the
        new one is first used, or the grace period ends."""
        from . import deskaccess  # noqa: PLC0415

        context = request.app.state.context
        grace = deskaccess.DEFAULT_GRACE_HOURS if payload.grace_hours is None else payload.grace_hours
        row, private, old = deskaccess.rotate(context.require_config(), context.require_database(), desk, key_id,
                                              by=payload.actor, public_key=payload.public_key, grace_hours=grace)
        return _desk_key_answer(context, desk, row, private, replaced=dict(old, status=deskaccess.status(old)))

    @router.post("/desks/{desk}/access/keys/{key_id}/revoke")
    def revoke_desk_key(request: Request, desk: str, key_id: str, payload: DeskKeyRevokeRequest,
                        _: None = Authenticated) -> Dict[str, Any]:
        """Take a key away now: the desk's list without it is sent at once."""
        from . import deskaccess  # noqa: PLC0415

        context = request.app.state.context
        row = deskaccess.revoke(context.require_config(), context.require_database(), desk, key_id,
                                by=payload.actor, reason=payload.reason)
        return _desk_key_answer(context, desk, row, None)

    @router.get("/retention")
    def get_site_retention(request: Request, _: None = Authenticated) -> Dict[str, Any]:
        """The Retention page: each site's default and each agent VM's
        setting, what its agent applies, and what the setting means."""
        from .retention import page  # noqa: PLC0415

        context: AppContext = request.app.state.context
        return page(context.require_database(), context.require_config())

    def _retention_site(context, name: str) -> str:
        config = context.require_config()
        site = (name or "").strip()
        if site not in (config.sites or {}):
            raise NotFoundError(f"No site called '{site}' is configured on this manager")
        from .dispatch import site_declares_retention  # noqa: PLC0415

        if not site_declares_retention(context.require_database(), site):
            raise BadRequestError(
                f"{site}'s agent does not apply a retention sent by the manager yet; "
                "update the agent first (it keeps its own number until then)")
        return site

    @router.post("/retention")
    def set_site_retention(
        request: Request, payload: SiteRetentionRequest, _: None = Authenticated
    ) -> Dict[str, Any]:
        """Set a site's default (``vm`` empty) or one VM's retention. It reaches the
        agent with the VM's next capture, scheduled or by hand."""
        context: AppContext = request.app.state.context
        database = context.require_database()
        site = _retention_site(context, payload.site)
        try:
            database.set_site_retention(site, payload.vm.strip(), keep=payload.keep,
                                        weekly=payload.weekly, monthly=payload.monthly)
        except ConfigError as exc:
            raise BadRequestError(str(exc)) from None
        logger.info("Retention for %s/%s set to keep %s, weekly %s, monthly %s",
                    site, payload.vm or "(site default)", payload.keep, payload.weekly, payload.monthly)
        return {"site": site, "vm": payload.vm.strip(), "keep": payload.keep,
                "weekly": payload.weekly, "monthly": payload.monthly}

    @router.post("/retention/delete")
    def clear_site_retention(
        request: Request, payload: SiteRetentionClear, _: None = Authenticated
    ) -> Dict[str, Any]:
        """Back to the site's default (a VM) or to the agent's own number (the site)."""
        context: AppContext = request.app.state.context
        database = context.require_database()
        site = _retention_site(context, payload.site)
        cleared = database.clear_site_retention(site, payload.vm.strip())
        logger.info("Retention for %s/%s cleared", site, payload.vm or "(site default)")
        return {"site": site, "vm": payload.vm.strip(), "cleared": cleared}

    @router.get("/removals")
    def removals(
        request: Request,
        limit: int = Query(default=50, ge=1, le=500),
        _: None = Authenticated,
    ) -> Dict[str, Any]:
        """Backups that were deliberately removed, newest first.

        A separate path rather than a sub-path of /repository, because
        /repository/{vm} already means "the backups of this VM" and any name
        underneath it could belong to a VM.
        """
        database = request.app.state.context.require_database()
        rows = database.recent_removals(limit=limit)
        return {
            "removals": [
                {
                    "job_id": row["job_id"],
                    "vm": row["vm"],
                    "disk_key": row["disk_key"],
                    "image": row["image"],
                    "name": Path(str(row["image"])).name,
                    "size_bytes": row["size_bytes"],
                    "backup_type": row["backup_type"],
                    "backup_created_utc": row["created_utc"],
                    "removed_utc": row["removed_utc"],
                    "removed_reason": row["removed_reason"],
                    "removed_by": row["removed_by"],
                }
                for row in rows
            ],
            "count": len(rows),
        }

    # -- the appliance's own backup -----------------------------------

    @router.get("/appliance")
    def get_appliance(request: Request, _: None = Authenticated) -> Dict[str, Any]:
        """The catalogue's status, and what its destination folder holds.

        Reports rather than repairs, and does not mount anything: the page has to
        be readable when the share is *not* there, because that is exactly when
        somebody looks at it. Deleted files are never touched here.
        """
        context: AppContext = request.app.state.context
        return appliance.status_payload(
            context.require_config(), context.require_database()
        )

    @router.post("/appliance/backup")
    def post_appliance_backup(
        request: Request, payload: ApplianceBackupRequest, _: None = Authenticated
    ) -> Dict[str, Any]:
        """Write a bundle now, on the operator's instruction.

        Refused with 409 when the destination holds data that is not ours and
        ``confirm`` is false — the answer to "what does this folder hold?" has to
        be read before it can be overwritten around.
        """
        context: AppContext = request.app.state.context
        config = context.require_config()
        database = context.require_database()
        result = appliance.run_now(
            config,
            database,
            confirm=payload.confirm,
            actor=(payload.actor or "").strip() or None,
            log=PythonLogger(logger),
        )
        logger.info("Appliance bundle written on request: %s", result["path"])
        return result

    @router.post("/appliance/settings")
    def post_appliance_settings(
        request: Request, payload: ApplianceSettingsRequest, _: None = Authenticated
    ) -> Dict[str, Any]:
        """Change when the appliance backs itself up, and how many it keeps.

        Stored in the database rather than written back into ``config.yaml``: the
        file belongs to the operator, the change has to take effect without a
        restart, and every reader — the tick, `doctor`, monitoring — resolves it
        through one function so they cannot disagree.
        """
        context: AppContext = request.app.state.context
        result = appliance.update_settings(
            context.require_config(),
            context.require_database(),
            enabled=payload.enabled,
            time_of_day=payload.time_of_day,
            keep=payload.keep,
            reset=payload.reset,
            actor=(payload.actor or "").strip() or None,
            log=PythonLogger(logger),
        )
        return result

    # -- the agents' log forwarding (Hardening 8 and 10) ---------------------

    @router.get("/logging")
    def get_logging(request: Request, _: None = Authenticated) -> Dict[str, Any]:
        """The forwarding setting, where it comes from, and each agent's logging."""
        from . import logforward  # noqa: PLC0415

        context: AppContext = request.app.state.context
        return logforward.status_payload(context.require_config(), context.require_database())

    @router.post("/logging/settings")
    def post_logging_settings(
        request: Request, payload: LogForwardingRequest, _: None = Authenticated
    ) -> Dict[str, Any]:
        """Save it, and start the push at once rather than at the next timer pass.

        Stored in the database, as the appliance backup's settings are; the push
        itself is vmbackup-logging.service (root, the update channel), so this
        request never waits on an agent.
        """
        from . import logforward  # noqa: PLC0415

        context: AppContext = request.app.state.context
        body: Dict[str, Any] = {
            "managed": payload.managed,
            "default": payload.default.model_dump() if payload.default else {},
            "sites": {name: target.model_dump() for name, target in payload.sites.items()},
        }
        result = logforward.update_settings(
            context.require_config(), context.require_database(), body,
            reset=payload.reset, actor=(payload.actor or "").strip() or None,
            log=PythonLogger(logger),
        )
        if shutil.which("systemctl"):
            import subprocess  # noqa: PLC0415

            subprocess.run(["systemctl", "start", "--no-block", "vmbackup-logging.service"],
                           capture_output=True, timeout=30, check=False)
            result["push_started"] = True
        return result

    # -- the erasure register (TODO 4b) ---------------------------------------

    @router.get("/erasures")
    def get_erasures(request: Request, _: None = Authenticated) -> Dict[str, Any]:
        """The erasure register: each request, and when its data is gone from every copy."""
        from . import erasures  # noqa: PLC0415

        context: AppContext = request.app.state.context
        return erasures.register(context.require_config(), context.require_database())

    @router.post("/erasures")
    def post_erasure(request: Request, payload: ErasureRequest, _: None = Authenticated) -> Dict[str, Any]:
        """Record an erasure request: a reference, the machines that held the data, the day it was erased."""
        from . import erasures  # noqa: PLC0415

        context: AppContext = request.app.state.context
        config = context.require_config()
        body = payload.model_dump()
        actor = str(body.pop("actor", "") or "")
        return erasures.add(context.require_database(), body, known_sites=sorted(config.sites or {}),
                            actor=actor)

    @router.post("/erasures/{erasure_id}/delete")
    def delete_erasure(request: Request, erasure_id: int, _: None = Authenticated) -> Dict[str, Any]:
        """Remove an erasure request from the register (recorded in the audit log)."""
        from . import erasures  # noqa: PLC0415

        context: AppContext = request.app.state.context
        erasures.delete(context.require_database(), erasure_id)
        return {"deleted": erasure_id}

    @router.get("/erasures/warnings")
    def get_erasure_warnings(request: Request, site: str, vm: str,
                             _: None = Authenticated) -> Dict[str, Any]:
        """The requests a restore of this machine could undo (the restore page)."""
        from . import erasures  # noqa: PLC0415

        context: AppContext = request.app.state.context
        return {"warnings": erasures.restore_warnings(context.require_config(), context.require_database(),
                                                     site, vm)}

    # -- support bundles (the Support page; vmbackup.supportbundle) ---------
    # Prepared as a folder the administrator reads through and deletes from,
    # packaged after a second check, downloaded by the page. Nothing is sent.

    def _support_call(action):
        from . import supportbundle  # noqa: PLC0415

        try:
            return action(supportbundle, Path(supportbundle.STORE))
        except supportbundle.StoreError as exc:
            raise NotFoundError(str(exc)) from exc
        except (supportbundle.BundleLeak, FileNotFoundError, FileExistsError) as exc:
            raise BadRequestError(str(exc)) from exc

    @router.get("/support-bundles")
    def list_support_bundles(request: Request, _: None = Authenticated) -> Dict[str, Any]:
        """The support bundles kept on the manager (the newest five, and those of open cases)."""
        return {"bundles": _support_call(lambda sb, store: sb.store_list(store)),
                "keep": 5}

    @router.post("/support-bundles")
    def prepare_support_bundle(request: Request, payload: SupportPrepareRequest,
                               _: None = Authenticated) -> Dict[str, Any]:
        """Prepare a support bundle to read through: the manager's checks, configuration and logs, names hidden."""
        context: AppContext = request.app.state.context
        config, database = context.require_config(), context.require_database()

        def prepare(sb, store):
            try:
                files, redactor, problems = sb.collect(config, database, days=payload.days,
                                                       keep_names=payload.keep_names, problem=payload.problem,
                                                       learning=payload.learning)
            except ValueError as exc:
                raise BadRequestError(str(exc)) from exc
            return {"id": sb.store_prepare(store, files, redactor), "files": len(files),
                    "not_collected": [redactor.text(p) for p in problems]}

        return _support_call(prepare)

    @router.get("/support-bundles/{bundle_id}")
    def support_bundle_files(request: Request, bundle_id: str, _: None = Authenticated) -> Dict[str, Any]:
        """The files a prepared bundle holds, to read before packaging."""
        return {"id": bundle_id, "files": _support_call(lambda sb, store: sb.store_files(store, bundle_id)),
                "bundle": next((b for b in _support_call(lambda sb, store: sb.store_list(store))
                                if b["id"] == bundle_id), None)}

    @router.get("/support-bundles/{bundle_id}/file")
    def support_bundle_file(request: Request, bundle_id: str, path: str, _: None = Authenticated) -> Dict[str, Any]:
        """One file of a prepared bundle, as it would be sent."""
        return _support_call(lambda sb, store: sb.store_read(store, bundle_id, path))

    @router.post("/support-bundles/{bundle_id}/file/delete")
    def support_bundle_remove_file(request: Request, bundle_id: str, payload: SupportFileRequest,
                                   _: None = Authenticated) -> Dict[str, Any]:
        """Leave one file out of a prepared bundle."""
        _support_call(lambda sb, store: sb.store_remove_file(store, bundle_id, payload.path))
        return {"removed": payload.path}

    @router.post("/support-bundles/{bundle_id}/package")
    def package_support_bundle(request: Request, bundle_id: str, _: None = Authenticated) -> Dict[str, Any]:
        """Check every file of a prepared bundle once more and pack it, sealed for support."""
        context: AppContext = request.app.state.context
        config = context.require_config()
        return _support_call(lambda sb, store: sb.store_package(store, bundle_id, config))

    @router.get("/support-bundles/{bundle_id}/key")
    def support_bundle_key(request: Request, bundle_id: str, _: None = Authenticated) -> Dict[str, Any]:
        """The substitutions the bundle made, for the person to copy and keep off the manager."""
        return _support_call(lambda sb, store: sb.store_key(store, bundle_id))

    @router.get("/support-bundles/{bundle_id}/download")
    def download_support_bundle(request: Request, bundle_id: str, part: str = "bundle",
                                _: None = Authenticated) -> Dict[str, Any]:
        """A packaged bundle (or its names key), base64-encoded, for the browser to save."""
        import base64  # noqa: PLC0415

        name, data = _support_call(lambda sb, store: sb.store_download(store, bundle_id, part))
        return {"filename": name, "bytes": len(data), "content_b64": base64.b64encode(data).decode("ascii")}

    @router.post("/support-bundles/{bundle_id}/delete")
    def delete_support_bundle(request: Request, bundle_id: str, _: None = Authenticated) -> Dict[str, Any]:
        """Delete a bundle from the manager."""
        _support_call(lambda sb, store: sb.store_delete(store, bundle_id))
        return {"deleted": bundle_id}

    # -- support cases (P32; vmbackup.supportcases) -------------------------

    def _case_call(action):
        from . import supportbundle, supportcases  # noqa: PLC0415

        try:
            return action(supportcases, Path(supportbundle.STORE))
        except supportcases.CaseError as exc:
            if str(exc).startswith("there is no support case"):
                raise NotFoundError(str(exc)) from exc
            raise BadRequestError(str(exc)) from exc
        except supportbundle.StoreError as exc:
            raise NotFoundError(str(exc)) from exc
        except (supportbundle.BundleLeak, FileNotFoundError, FileExistsError) as exc:
            raise BadRequestError(str(exc)) from exc

    @router.get("/support-cases")
    def list_support_cases(request: Request, _: None = Authenticated) -> Dict[str, Any]:
        """The support cases on the manager."""
        return {"cases": _case_call(lambda sc, store: sc.list_cases(store))}

    @router.post("/support-cases")
    def open_support_case(request: Request, payload: SupportCaseRequest,
                          _: None = Authenticated) -> Dict[str, Any]:
        """Open a support case under support's case number."""
        return _case_call(lambda sc, store: sc.open_case(store, payload.number.strip(), payload.title))

    @router.get("/support-cases/{number}")
    def get_support_case(request: Request, number: str, _: None = Authenticated) -> Dict[str, Any]:
        """One support case: its bundles, replies and keys."""
        from . import supportbundle  # noqa: PLC0415

        case = _case_call(lambda sc, store: sc.read_case(store, number))
        listed = {b["id"]: b for b in supportbundle.store_list(Path(supportbundle.STORE))}
        case["bundle_rows"] = [listed[b] for b in case.get("bundles") or [] if b in listed]
        return case

    @router.post("/support-cases/{number}/bundles")
    def support_case_bundle(request: Request, number: str, payload: SupportCaseBundleRequest,
                            _: None = Authenticated) -> Dict[str, Any]:
        """Prepare a bundle from the case's key (or add one already prepared)."""
        context: AppContext = request.app.state.context

        def prepare(sc, store):
            from . import supportbundle  # noqa: PLC0415

            if payload.bundle_id:
                sc.add_bundle(store, number, payload.bundle_id)
                return {"id": payload.bundle_id, "files": None, "not_collected": []}
            seed = sc.case_key(store, number)
            files, redactor, problems = supportbundle.collect(
                context.require_config(), context.require_database(), days=payload.days, seed=seed,
                problem=payload.problem, learning=payload.learning)
            bundle_id = supportbundle.store_prepare(store, files, redactor)
            sc.add_bundle(store, number, bundle_id)
            return {"id": bundle_id, "files": len(files), "not_collected": [redactor.text(p) for p in problems]}

        return _case_call(prepare)

    @router.post("/support-cases/{number}/replies")
    def add_support_reply(request: Request, number: str, payload: SupportTextRequest,
                          _: None = Authenticated) -> Dict[str, Any]:
        """Add a reply from support to a case, read back in your own names."""
        return _case_call(lambda sc, store: sc.add_reply(store, number, payload.text, source=payload.source))

    @router.get("/support-cases/{number}/replies/{reply_id}")
    def read_support_reply(request: Request, number: str, reply_id: int,
                           _: None = Authenticated) -> Dict[str, Any]:
        """One reply of a case, as written and in your names."""
        return _case_call(lambda sc, store: sc.read_reply(store, number, reply_id))

    @router.post("/support-cases/{number}/outgoing")
    def support_outgoing(request: Request, number: str, payload: SupportTextRequest,
                         _: None = Authenticated) -> Dict[str, Any]:
        """What the user writes back, in the case's placeholders, to copy out."""
        context: AppContext = request.app.state.context
        return _case_call(lambda sc, store: sc.outgoing(store, number, payload.text, context.require_config()))

    @router.post("/support-cases/{number}/keys")
    def add_support_case_key(request: Request, number: str, payload: SupportKeyRequest,
                             _: None = Authenticated) -> Dict[str, Any]:
        """A KVM host's own bundle's key (made before the manager was up), kept beside the case's."""
        return _case_call(lambda sc, store: sc.add_key(store, number, payload.text, label=payload.label))

    @router.post("/support-cases/{number}/close")
    def close_support_case(request: Request, number: str, payload: SupportCloseRequest,
                           _: None = Authenticated) -> Dict[str, Any]:
        """Close a support case, or reopen it."""
        return _case_call(lambda sc, store: sc.close_case(store, number, reopen=payload.reopen))

    @router.post("/support-cases/{number}/delete")
    def delete_support_case(request: Request, number: str, _: None = Authenticated) -> Dict[str, Any]:
        """Delete a support case with its names key, bundles and replies."""
        return _case_call(lambda sc, store: sc.delete_case(store, number))

    # -- who the alert e-mails go to, and how much each is told ------------

    @router.get("/notify/recipients")
    def get_recipients(request: Request, _: None = Authenticated) -> Dict[str, Any]:
        """Who gets the alert e-mail, and whether each address is private or public."""
        from . import recipients  # noqa: PLC0415

        context: AppContext = request.app.state.context
        return recipients.status_payload(context.require_config(), context.require_database())

    @router.post("/notify/recipients")
    def post_recipients(
        request: Request, payload: RecipientsRequest, _: None = Authenticated
    ) -> Dict[str, Any]:
        """Save the page's list (validated whole) or go back to config.yaml's."""
        from . import recipients  # noqa: PLC0415

        context: AppContext = request.app.state.context
        return recipients.update(
            context.require_config(), context.require_database(),
            [entry.model_dump() for entry in payload.recipients], reset=payload.reset,
            actor=(payload.actor or "").strip() or None, log=PythonLogger(logger),
        )

    @router.get("/config")
    def get_config(request: Request, _: None = Authenticated) -> Dict[str, Any]:
        """The appliance's configuration, with the storage in use reported.

        ``repository`` is where backups actually go — the active storage target
        when there is one — and ``repository_configured`` is what the file says.
        Showing only the file's value would make the settings page disagree with
        every job that runs. ``staging`` moves with it: on a managed target the
        engine stages images beside the repository so its final move stays a
        rename instead of a second copy across filesystems.
        """
        context: AppContext = request.app.state.context
        config = context.require_config()
        payload = config.sanitized()
        target = storage.active_target(context.database)
        payload["repository_configured"] = config.storage.repository
        payload["repository"] = storage.repository_root(config, context.database)
        payload["staging"] = (
            storage.staging_root(config, target)
            if target is not None
            else config.storage.staging
        )
        return payload

    # -- storage -----------------------------------------------------------

    @router.get("/storage")
    def get_storage(request: Request, _: None = Authenticated) -> Dict[str, Any]:
        """Where backups are stored, and whether it is usable right now.

        Reports rather than repairs: looking at the page must not be what
        remounts a share. ``problems`` says what is wrong when it is wrong.
        """
        context: AppContext = request.app.state.context
        config = context.require_config()
        database = context.require_database()
        return storage.status(config, database)

    @router.post("/storage/target")
    def set_storage_target(
        request: Request, payload: StorageTargetRequest, _: None = Authenticated
    ) -> Dict[str, Any]:
        """Mount it if the appliance has to, prove it, and use it from now on.

        Nothing is recorded until the share has been written to: a target that
        cannot be written to must not become the record every later job trusts.
        """
        context: AppContext = request.app.state.context
        config = context.require_config()
        database = context.require_database()

        target = storage.build_target(
            config, mode=(payload.mode or "").strip().lower(), uri=payload.uri, path=payload.path
        )

        storage.apply_target(config, target, log=PythonLogger(logger))
        database.set_storage_target(target.as_dict())
        logger.info("Storage target set to %s (%s)", target.source, target.repository)

        return storage.status(config, database)

    @router.post("/storage/remount")
    def remount_storage(request: Request, _: None = Authenticated) -> Dict[str, Any]:
        """Try the active target's mount again, after a share or a server came back."""
        context: AppContext = request.app.state.context
        config = context.require_config()
        database = context.require_database()

        target = storage.active_target(database)
        if target is None:
            raise BadRequestError(
                "No storage target is set, so there is nothing to mount. Backups "
                f"use the configured repository ({config.storage.repository})."
            )

        try:
            storage.ensure_mounted(config, target, log=PythonLogger(logger))
        except VmbackupError as exc:
            raise UnavailableError(exc.message) from exc

        return storage.status(config, database)

    @router.post("/storage/adopt")
    def adopt_storage(
        request: Request, payload: StorageAdoptRequest, _: None = Authenticated
    ) -> Dict[str, Any]:
        """Re-point history at the active repository, after proving every file.

        The operator copies the repository; this moves the record. Nothing is
        rewritten unless *every* recorded path is already there at the expected
        size, because half a repository re-pointed is worse than none: the
        originals would still be the only copies that work, and they would have
        stopped being the ones history names.
        """
        context: AppContext = request.app.state.context
        config = context.require_config()
        database = context.require_database()

        result = storage.adopt(
            config,
            database,
            dry_run=payload.dry_run,
            allow_missing_source=payload.allow_missing_source,
            log=PythonLogger(logger),
        )
        if result.get("adopted"):
            logger.info(
                "Adopted %s recorded path(s) into %s",
                result["adopted"],
                result["repository"],
            )
        return result

    @router.post("/storage/target/delete")
    def clear_storage_target(
        request: Request, _: None = Authenticated
    ) -> Dict[str, Any]:
        """Go back to the configured repository, unmounting what we mounted.

        POST with a /delete suffix rather than DELETE, for the same reason as
        schedules: the PHP frontend's HTTP client only issues GET and POST.
        """
        context: AppContext = request.app.state.context
        config = context.require_config()
        database = context.require_database()

        storage.clear(config, database, log=PythonLogger(logger))
        logger.info("Storage target cleared; using %s", config.storage.repository)

        return storage.status(config, database)

    # -- schedules ---------------------------------------------------------

    def _offsite_status(context: AppContext, payload: Dict[str, Any],
                        site_row: Dict[str, Any]) -> Dict[str, Any]:
        """Where this VM stands offsite, for the Schedules page.

        ``state`` is one of: ``"off"`` (its site is not in ``offsite.sites``),
        ``"unticked"`` (left out on this page), ``"config"`` (left out by
        ``offsite.only`` / ``offsite.exclude``), ``"copied"`` (with the newest
        copy's run and time, from the agent's report) or ``"none"`` (selected,
        nothing copied yet).
        """
        from . import offsite as offsite_copies  # noqa: PLC0415

        config, agent, vm = context.config, payload["agent"], payload["vm"]
        sites, hours = offsite_copies.watched(config) if config is not None else ([], 0)
        out: Dict[str, Any] = {"state": "off", "alarm_hours": hours, "run": "", "copied_utc": ""}
        if not agent or agent not in sites:
            return out
        if not payload["offsite"]:
            out["state"] = "unticked"
            return out
        only, exclude = offsite_copies.selection(config, agent)
        if not offsite_copies.selected(vm, only, exclude):
            out["state"] = "config"
            return out
        try:
            report = json.loads(site_row.get("payload") or "{}")
        except ValueError:
            report = {}
        block = report.get("offsite") if isinstance(report, dict) else None
        entry = block.get(vm) if isinstance(block, dict) and isinstance(block.get(vm), dict) else {}
        out.update({"state": "copied" if entry.get("copied_utc") else "none",
                    "run": str(entry.get("run") or ""), "copied_utc": str(entry.get("copied_utc") or "")})
        return out

    def _schedule_payload(context: AppContext, row: Dict[str, Any]) -> Dict[str, Any]:
        """Serialise a schedule, adding the computed next run.

        Computed here rather than in the UI so the due-date rules live in one
        place and cannot drift between the two.
        """
        payload = {
            "vm": row["vm"],
            "enabled": bool(int(row.get("enabled", 1) or 0)),
            "time_of_day": row.get("time_of_day") or "02:00",
            "days": parse_days(row.get("days")),
            "full_on": parse_days(row.get("full_on")),
            "full_every_days": int(row.get("full_every_days", 0) or 0),
            "timezone": row.get("timezone") or "",
            "disks": parse_keys(row.get("disks")),
            "verify": bool(int(row.get("verify", 1) or 0)),
            "agent": str(row.get("agent") or ""),
            "offsite": bool(int(row.get("offsite", 1) or 0)),
            "last_run_utc": row.get("last_run_utc"),
            "last_job_id": row.get("last_job_id"),
            "last_status": row.get("last_status"),
            "last_full_utc": row.get("last_full_utc"),
            "created_utc": row.get("created_utc"),
            "updated_utc": row.get("updated_utc"),
        }

        # When it is really queued: its site's window when the site has production
        # hours (the project's design notes), else its own time.
        from .windows import effective_schedule  # noqa: PLC0415

        database = context.database
        # A site that picks its own fulls (wbadmin): the page shows no full days.
        from .schedulemath import agent_chooses_full  # noqa: PLC0415

        site_row = (database.get_site(payload["agent"]) or {}) if (database is not None and payload["agent"]) else {}
        payload["agent_chooses_full"] = agent_chooses_full(site_row.get("hypervisor"))
        stored = database.get_site_window(payload["agent"]) if (database is not None and payload["agent"]) else None
        effective = effective_schedule(row, stored)
        # A failed last run that a later backup made good (one sent by hand once
        # the cause was fixed): the page says so rather than show a bare "failed".
        payload["later_success_utc"] = None
        if payload["last_status"] == "failed" and database is not None and payload["agent"]:
            later = database.latest_capture_success(payload["agent"], payload["vm"]) or {}
            finished = str(later.get("finished_utc") or "")
            if finished and finished > str(payload["last_run_utc"] or ""):
                payload["later_success_utc"] = finished
        payload["offsite_status"] = _offsite_status(context, payload, site_row)
        payload["queued_at"] = {
            "source": "window" if effective["window_site"] else "time",
            "site": effective["window_site"],
            "time_of_day": effective.get("time_of_day") or "02:00",
            "timezone": effective.get("timezone") or "",
        }
        try:
            parse_time_of_day(payload["time_of_day"])
            nxt = next_instant(effective, utcnow())
            payload["next_run_utc"] = (
                nxt.strftime("%Y-%m-%dT%H:%M:%SZ") if nxt is not None else None
            )
        except VmbackupError:
            # An invalid schedule is reported rather than hidden; next_run simply
            # cannot be computed.
            payload["next_run_utc"] = None

        return payload

    @router.get("/schedules")
    def list_schedules(request: Request, _: None = Authenticated) -> Dict[str, Any]:
        """Every backup schedule."""
        context: AppContext = request.app.state.context
        database = context.require_database()
        schedules = [_schedule_payload(context, row) for row in database.list_schedules()]

        return {"schedules": schedules, "count": len(schedules)}

    @router.get("/schedules/{vm}")
    def get_schedule(request: Request, vm: str, _: None = Authenticated) -> Dict[str, Any]:
        """One VM's backup schedule."""
        context: AppContext = request.app.state.context
        database = context.require_database()
        row = database.get_schedule(vm)
        if row is None:
            raise NotFoundError(f"No schedule for VM '{vm}'")

        return _schedule_payload(context, row)

    @router.post("/schedules/{vm}")
    def upsert_schedule(
        request: Request,
        vm: str,
        payload: ScheduleRequest,
        _: None = Authenticated,
    ) -> Dict[str, Any]:
        """Create or replace a VM's schedule.

        POST rather than PUT because the PHP frontend's HTTP client only issues
        GET and POST; the semantics are still a full replace.
        """
        context: AppContext = request.app.state.context
        config = context.require_config()
        database = context.require_database()

        name = (vm or "").strip()
        if not name:
            raise BadRequestError("A VM name is required")

        current = database.get_schedule(name) or {}

        # Start from what is stored so a partial update does not silently reset
        # the other fields.
        fields: Dict[str, Any] = {
            "enabled": payload.enabled if payload.enabled is not None else bool(int(current.get("enabled", 1) or 0)),
            "time_of_day": payload.time_of_day or current.get("time_of_day") or "02:00",
            "days": payload.days if payload.days is not None else parse_days(current.get("days")) or list(WEEKDAYS),
            "full_on": payload.full_on if payload.full_on is not None else parse_days(current.get("full_on")) or ["sun"],
            "full_every_days": payload.full_every_days if payload.full_every_days is not None else int(current.get("full_every_days", 0) or 0),
            "timezone": payload.timezone if payload.timezone is not None else (current.get("timezone") or ""),
            "disks": payload.disks if payload.disks is not None else parse_keys(current.get("disks")),
            "verify": payload.verify if payload.verify is not None else bool(int(current.get("verify", 1) or 0)),
            "agent": (payload.agent if payload.agent is not None
                      else str(current.get("agent") or "")).strip(),
            "offsite": payload.offsite if payload.offsite is not None
            else bool(int(current.get("offsite", 1) or 0)),
        }

        # The manager does no agent work: an enabled schedule names its agent.
        # A disabled one may stay without (an old local schedule being retired).
        if fields["enabled"] and not fields["agent"] and not config.backup.local_backups:
            from .config import LOCAL_BACKUPS_OFF  # noqa: PLC0415

            raise BadRequestError(f"A schedule must name the agent that captures its VM: {LOCAL_BACKUPS_OFF}")

        # Validate before storing, so a bad schedule is rejected at the door
        # rather than quietly never firing.
        try:
            parse_time_of_day(fields["time_of_day"])
            resolve_timezone(fields["timezone"])
        except ScheduleError as exc:
            raise BadRequestError(exc.message) from exc

        day_list = parse_days(fields["days"])
        if not day_list:
            raise BadRequestError("'days' must name at least one weekday (mon..sun)")

        unknown_days = [
            day for day in (fields["days"] if isinstance(fields["days"], list) else [])
            if str(day).lower() not in WEEKDAYS
        ]
        if unknown_days:
            raise BadRequestError(
                f"Unknown weekday(s): {', '.join(str(d) for d in unknown_days)}. "
                f"Use {', '.join(WEEKDAYS)}."
            )

        unknown_full = [
            day for day in (fields["full_on"] if isinstance(fields["full_on"], list) else [])
            if str(day).lower() not in WEEKDAYS
        ]
        if unknown_full:
            raise BadRequestError(
                f"Unknown weekday(s) in full_on: {', '.join(str(d) for d in unknown_full)}"
            )

        if fields["full_every_days"] < 0:
            raise BadRequestError("'full_every_days' cannot be negative")

        if fields["agent"]:
            # The agent's VM, captured by the agent: this appliance does not look
            # it up in its own vSphere, and the agent refuses a VM or a disk it
            # cannot find. What is checked here is that the agent exists and has
            # said it can take a capture at all.
            _require_capture_agent(config, database, fields["agent"])
            from .schedulemath import agent_chooses_full  # noqa: PLC0415

            if agent_chooses_full((database.get_site(fields["agent"]) or {}).get("hypervisor")):
                # Its captures decide full or incremental themselves; a full day
                # kept here would only be shown, never done.
                fields["full_on"] = []
                fields["full_every_days"] = 0
        else:
            # A schedule may only reference a VM that exists.
            with _session(request) as session:
                info = session.get_vm_info(name, moid=None)
                context.note_endpoint(session.endpoint)
                available = {disk.key for disk in info.disks}

            unknown_disks = [key for key in fields["disks"] if key not in available]
            if unknown_disks:
                raise BadRequestError(
                    f"Unknown disk key(s) for VM '{name}': {', '.join(unknown_disks)}. "
                    f"Available: {', '.join(sorted(available)) or 'none'}"
                )

        stored = database.upsert_schedule(name, {
            "enabled": fields["enabled"],
            "time_of_day": fields["time_of_day"],
            "days": ",".join(parse_days(fields["days"])),
            "full_on": ",".join(parse_days(fields["full_on"])),
            "full_every_days": fields["full_every_days"],
            "timezone": fields["timezone"],
            "disks": ",".join(fields["disks"]),
            "verify": fields["verify"],
            "agent": fields["agent"],
            "offsite": fields["offsite"],
        })

        logger.info("Schedule saved for %s: %s%s", name, fields["time_of_day"],
                    f" on {fields['agent']}" if fields["agent"] else "")

        return _schedule_payload(context, stored)

    @router.post("/schedules/{vm}/delete")
    def delete_schedule(request: Request, vm: str, _: None = Authenticated) -> Dict[str, Any]:
        """Delete one VM's backup schedule."""
        context: AppContext = request.app.state.context
        database = context.require_database()

        if not database.delete_schedule(vm):
            raise NotFoundError(f"No schedule for VM '{vm}'")

        return {"deleted": vm}


#: Module-level app so ``uvicorn vmbackup.api:app`` works as a systemd target.
app = create_app()
