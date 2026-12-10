"""Automatic execution of per-VM backup schedules.

The due-date arithmetic lives in :mod:`vmbackup.schedulemath` — pure functions
that take a "now" and return a decision, so the rules can be tested without
waiting for a clock or standing up a hypervisor, and so a *site agent* can apply
the same rules without a job queue or vSphere. This module is the half that acts
on them: :meth:`Scheduler.tick` sends each due capture to its site's agent. The
manager backs up nothing itself (TODO P27), so a schedule that names no agent is
not run.

Everything the arithmetic module defines is re-exported here, because that is
where callers have always found it.
"""

from __future__ import annotations

import re
import threading
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from .config import Config
from .db import Database
from .logging_setup import LoggerLike, NullLogger
from .schedulemath import (  # noqa: F401 - re-exported for existing callers
    WEEKDAYS,
    ScheduleError,
    agent_chooses_full,
    _parse_iso,
    _WEEKDAY_INDEX,
    decide,
    DEFAULT_RETRY_SECONDS,
    decide_retry,
    describe,
    is_full_run,
    latest_slot,
    next_instant,
    parse_days,
    parse_keys,
    parse_time_of_day,
    resolve_timezone,
    schedule_gap_seconds,
    scheduled_instant,
)
from .util import utcnow

__all__ = [
    "WEEKDAYS",
    "ScheduleError",
    "Scheduler",
    "decide",
    "describe",
    "is_full_run",
    "latest_slot",
    "next_instant",
    "parse_days",
    "parse_keys",
    "parse_time_of_day",
    "resolve_timezone",
    "schedule_gap_seconds",
    "scheduled_instant",
]



#: How an agent says the machine did not answer (vmbackup.windowscapture:
#: "<computer> is unreachable: <reason>"). Only such a failure is retried.
_UNREACHABLE = re.compile(r"\bis unreachable: ")

class Scheduler:
    """Watches the schedules table and sends each due capture to its agent."""

    def __init__(
        self,
        config: Config,
        database: Database,
        log: Optional[LoggerLike] = None,
    ) -> None:
        self.config = config
        self.db = database
        self.log: LoggerLike = log or NullLogger()

        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        #: (vm, day) of each agentless schedule already warned about today.
        self._refused_local: set = set()

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if not self.config.scheduler.enabled:
            self.log.info("Scheduler is disabled in the configuration")
            return

        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="vmbackup-scheduler", daemon=True
        )
        self._thread.start()
        self.log.info(
            f"Scheduler started (poll every {self.config.scheduler.poll_seconds}s, "
            f"grace {self.config.scheduler.grace_seconds}s)"
        )

    @property
    def running(self) -> bool:
        """Whether the scheduler's thread is alive: what /monitor's worker_running
        reports since the manager stopped running jobs itself (TODO P27)."""
        return self._thread is not None and self._thread.is_alive()

    def stop(self, timeout: int = 10) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None

    def _loop(self) -> None:
        interval = max(5, self.config.scheduler.poll_seconds)
        while not self._stop.wait(interval):
            try:
                self.tick()
            except Exception as exc:  # pragma: no cover - defensive
                self.log.error(f"Scheduler tick failed: {exc}")

    # -- the work ----------------------------------------------------------

    def tick(self, now: Optional[datetime] = None) -> List[str]:
        """Dispatch every schedule that is due. Returns the new dispatch ids.

        Pure enough to call directly from a test with a synthetic ``now``.
        """
        now = now or utcnow()
        grace = self.config.scheduler.grace_seconds

        # Old proofs of unchanged images renewed, one VM per site per day. Its
        # own guard: nothing here may stop a backup from being scheduled.
        try:
            from . import renewal  # noqa: PLC0415

            renewal.renew(self.config, self.db, now, log=self.log.info)
        except Exception as exc:  # noqa: BLE001
            self.log.warning(f"Boot-check renewal skipped this tick: {exc}")
        # The nightly offsite copy, the same guard.
        try:
            from . import offsite  # noqa: PLC0415

            offsite.send_due(self.config, self.db, now, log=self.log.info)
        except Exception as exc:  # noqa: BLE001
            self.log.warning(f"Nightly offsite job skipped this tick: {exc}")

        due: List[Tuple[Dict[str, Any], bool]] = []
        windows: Dict[str, Any] = {}
        from . import lifecycle  # noqa: PLC0415

        # A frozen site's schedules are kept, not run (vmbackup.lifecycle): they
        # resume from the next slot once it is unfrozen, without a catch-up burst.
        held = lifecycle.declared(self.db)
        for schedule in self.db.list_schedules():
            if str(schedule.get("agent") or "").strip() in held:
                continue
            # A site with production hours decides when its schedules are queued
            # (the project's design notes); the schedule's own time is the fallback.
            schedule = self._effective(schedule, now, windows)
            try:
                decision = decide(schedule, now, grace_seconds=grace)
            except ScheduleError as exc:
                self.log.warning(f"Schedule for {schedule.get('vm')} is invalid: {exc.message}")
                continue
            if decision is None:
                decision = self._retry_decision(schedule, now, grace)
            if decision is not None:
                due.append((schedule, decision[1], decision[0]))

        if not due:
            return []

        # A schedule that names an agent is that agent's work: the manager sends
        # the capture and never touches vSphere for it.
        started: List[str] = []
        for schedule, is_full, slot in due:
            if str(schedule.get("agent") or "").strip():
                job_id = self._dispatch_capture(schedule, is_full, now, slot=slot)
                if job_id:
                    started.append(job_id)
                continue
            # The manager does no backups of its own (TODO P27): a schedule with
            # no agent is left alone, and said so - once a day, not on every tick
            # of its grace window.
            from .config import LOCAL_BACKUPS_OFF  # noqa: PLC0415

            key = (schedule["vm"], now.strftime("%Y-%m-%d"))
            if key not in self._refused_local:
                self._refused_local.add(key)
                self.log.warning(f"Schedule for {schedule['vm']} is due and names no agent; "
                                 f"not run: {LOCAL_BACKUPS_OFF}")
        return started

    def _retry_decision(self, schedule: Dict[str, Any], now: datetime, grace: int):
        """Today's slot again, for an agent whose machine did not answer last time.

        Only a capture that failed *because the machine was unreachable* is
        retried — a laptop asleep at the scheduled time. Any other failure is a
        real error, and repeating it every half hour would only repeat the alarm.
        """
        if not str(schedule.get("agent") or "").strip():
            return None
        if str(schedule.get("last_status") or "") != "failed" or not schedule.get("last_job_id"):
            return None
        record = self.db.get_dispatch(str(schedule["last_job_id"])) or {}
        if not _UNREACHABLE.search(str(record.get("detail") or "")):
            return None
        decision = decide_retry(schedule, now, grace_seconds=grace,
                                retry_seconds=getattr(self.config.scheduler, "retry_seconds",
                                                      DEFAULT_RETRY_SECONDS))
        if decision is not None:
            self.log.info(f"Schedule for {schedule.get('vm')}: the machine was unreachable "
                          "last time; trying again")
        return decision

    def _dispatch_capture(self, schedule: Dict[str, Any], is_full: bool,
                          now: datetime, slot: Optional[datetime] = None) -> Optional[str]:
        """Send a due schedule's capture to its agent. Returns the job id, if any.

        The same decisions a local run makes, in the agent's terms: one capture
        of a VM at a time, full or incremental by the same rule, the schedule
        marked as fired so the next tick does not send it again. A delivery that
        fails still leaves a recorded job — `queued`, with the error — which the
        site fetch re-offers, so the schedule is marked fired either way rather
        than retried every tick.
        """
        from .dispatch import DispatchError, dispatch  # noqa: PLC0415

        vm = schedule["vm"]
        agent = str(schedule.get("agent") or "").strip()
        site = (self.config.sites or {}).get(agent)
        if site is None:
            self.log.warning(
                f"Schedule for {vm} is due but its agent '{agent}' is not configured"
            )
            return None
        since = (now - timedelta(days=1)).astimezone(timezone.utc)
        if self.db.active_capture(agent, vm,
                                  since_utc=since.strftime("%Y-%m-%dT%H:%M:%SZ")):
            self.log.info(f"Schedule for {vm} is due but {agent} is still capturing it; "
                          "retrying later")
            return None

        # A site that picks its own fulls is sent no type, and the dispatch is not
        # counted as a full: the result says what the run was (settled on collect).
        own_choice = agent_chooses_full((self.db.get_site(agent) or {}).get("hypervisor"))
        if own_choice:
            is_full = False
        backup_type = "full" if is_full else "incremental"
        params: Dict[str, Any] = {
            "verify": bool(int(schedule.get("verify", 1) or 0)),
        }
        if not own_choice:
            params["backup_type"] = backup_type
        keys = self._disk_keys(schedule)
        if keys:
            params["disks"] = keys
        job_id = uuid.uuid4().hex
        status = "dispatched"
        try:
            dispatch(self.db, site, kind="capture", vm=vm, params=params, job_id=job_id,
                     deadline_utc=self._deadline(slot or now, agent),
                     plan=self._plan(agent, vm, backup_type), scheduled=True)
        except DispatchError as exc:
            if self.db.get_dispatch(job_id) is None:
                # Refused before anything was recorded: nothing to re-offer.
                self.log.warning(f"Schedule for {vm}: {agent} was not sent the "
                                 f"capture: {exc.message}")
                return None
            status = "queued"
            self.log.warning(f"Schedule for {vm}: the capture for {agent} is recorded "
                             f"but not delivered yet ({exc.message}); it is re-offered "
                             "on the next site fetch")
        # Not is_full: the last full is the agent's word, settled when its result
        # says a full finished (dispatch.record_results), so a full that fails or
        # is never delivered is still owed and the next run makes it up.
        self.db.record_schedule_run(
            vm,
            job_id=job_id,
            when=now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            status=status,
            is_full=False,
        )
        self.log.info(f"Scheduled {'' if own_choice else backup_type + ' '}capture of {vm} sent to {agent} as job "
                      f"{job_id} ({describe(schedule)})")
        return job_id

    def _effective(self, schedule: Dict[str, Any], now: datetime, cache: Dict[str, Any]) -> Dict[str, Any]:
        from .windows import effective_schedule  # noqa: PLC0415

        agent = str(schedule.get("agent") or "").strip()
        if not agent:
            return schedule
        if agent not in cache:
            cache[agent] = self.db.get_site_window(agent)
        return effective_schedule(schedule, cache[agent], now)

    def _deadline(self, slot: datetime, agent: str = "") -> str:
        """The latest a scheduled capture may *start*.

        Its slot plus the grace window the scheduler already allows itself (it
        fires a missed slot up to ``grace_seconds`` late) - and, when the site has
        production hours, no later than production begins (the project's design notes).
        After it the agent settles the job ``expired`` rather than start a backup
        while the site is busy. No grace and no hours, no deadline.
        """
        from .windows import WindowError, iso, start_deadline  # noqa: PLC0415

        grace = int(self.config.scheduler.grace_seconds or 0)
        slot = slot.astimezone(timezone.utc)
        deadline = slot + timedelta(seconds=grace) if grace > 0 else None
        stored = self.db.get_site_window(agent) if agent else None
        if stored:
            try:
                # With hours set, the window - not the grace - is how long a
                # backup may still start: until production begins, however long
                # the night (a week at most, for a site whose hours are all weekend).
                deadline = start_deadline(slot, slot + timedelta(days=7), stored.get("timezone") or "",
                                          stored.get("production") or {})
            except WindowError as exc:
                self.log.warning(f"{agent}'s production hours cannot be used ({exc}); "
                                 "keeping the grace deadline")
        return iso(deadline) if deadline else ""

    def _plan(self, agent: str, vm: str, backup_type: str) -> Dict[str, Any]:
        """Where this capture goes in the agent's queue: its expected size, from the
        VM's own recent captures (the project's design notes). None known, no advice."""
        from .jobqueue import History, capture_bytes  # noqa: PLC0415

        past = History()
        for row in reversed(self.db.recent_captures(agent, vm)):
            try:
                metrics = json.loads(row.get("metrics") or "{}")
                params = (json.loads(row.get("payload") or "{}").get("job") or {}).get("params") or {}
            except ValueError:
                continue
            size = capture_bytes(metrics)
            if size is not None:
                past.record(vm, str(metrics.get("backup_type") or params.get("backup_type") or "incremental"),
                            size)
        expected = past.predict(vm, backup_type)
        return {"expected_bytes": int(expected)} if expected is not None else {}

    def _disk_keys(self, schedule: Dict[str, Any]) -> Optional[List[str]]:
        """Disk device keys for this schedule, or None for "every disk".

        Held as a comma-separated string in the database. An incremental has to
        cover the same disks as its base, so a schedule that names disks must
        keep naming the same ones; a mismatch only costs a fallback to full.
        """
        return parse_keys(schedule.get("disks")) or None

