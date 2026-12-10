"""Running the repository integrity check on a timer, and remembering the answer.

E1 gave the appliance ``vmbackup verify``: a command an operator runs when they
want to know whether the stored images still match the digests recorded when they
were written. E2 is making that question answer itself, so that "is the
repository still good?" stops depending on somebody remembering to ask, and so
that monitoring can alarm on it like any other condition.

The due-date arithmetic is *not* a second implementation of the scheduler's
rules, but it is not the same rule either. A scrub asks a different question:
not "should a run start now?", which for a backup is bounded to the matching
weekday, but "has every slot this schedule has passed been covered?". So the
primitives are shared -- ``parse_days``, ``parse_time_of_day``,
``resolve_timezone``, ``WEEKDAYS``, ``next_instant`` -- while the comparison is
scrub-specific. The consequence is that a weekly scrub missed because the
appliance was down on Sunday still runs when it comes back, instead of waiting
for the next Sunday and silently costing a week of assurance.

Two things differ from a backup schedule, and both follow from verification
being read-only:

* **A missed scrub is not skipped by default.** ``scrub.grace_seconds`` defaults
  to 0, meaning "no bound: run it as soon as the appliance is back". Firing a
  week-old *backup* at an arbitrary moment is worse than skipping it; firing a
  week-old *scrub* is merely late. Setting ``grace_seconds`` bounds the catch-up
  and re-creates the backup's stricter behaviour.
* **A scrub does not run while the job queue is busy.** Hashing the repository
  competes for the same disks as the backup it is verifying. A backup that
  overruns its window is a worse outcome than a scrub that starts an hour later,
  so the scrub yields and the next tick retries.

The result is written to the ``scrubs`` table *before* hashing starts, so a scrub
killed by a reboot leaves a visible 'running' row rather than vanishing. See
``the project's design notes``.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from .config import Config, ScrubConfig
from .db import Database
from .logging_setup import LoggerLike, NullLogger
from .scheduler import (
    ScheduleError,
    _parse_iso as parse_iso,
    latest_slot,
    next_instant,
    parse_days,
)
from .util import age_seconds, to_iso, utcnow
from .verify import ImageCheck, VerifyReport, verify_repository

#: The scrub has never run. Not a fault on its own: a fresh appliance has
#: nothing to verify until the first backup lands.
STATUS_NEVER = "never"
#: In progress. A row left in this state is a crash, and is closed out at startup.
STATUS_RUNNING = "running"
#: Ran to completion, every image matched its recorded digest.
STATUS_OK = "ok"
#: Ran to completion and at least one image is unusable. The important one.
STATUS_PROBLEMS = "problems"
#: The scrub itself did not finish -- an unreadable repository, a crash, a
#: reboot. Distinct from 'problems' on purpose: a failed scrub tells you nothing
#: about the images, so it must never be read as "clean".
STATUS_FAILED = "failed"

#: Statuses that mean the scrub actually finished and its verdict is meaningful.
COMPLETED_STATUSES = (STATUS_OK, STATUS_PROBLEMS)

#: How long after a missed slot a scrub counts as overdue rather than merely
#: pending. It may legitimately be waiting for a running backup to finish, and an
#: alarm that fires the moment the clock passes the slot would cry wolf.
OVERDUE_GRACE_SECONDS = 6 * 3600

#: How many failing images are kept in the record's detail list. The count is
#: always exact; the list is a sample, because a total failure would otherwise
#: write a row for every image in the repository.
MAX_RECORDED_PROBLEMS = 25


def scrub_schedule(
    scrub: ScrubConfig,
    *,
    last_run_utc: Optional[str] = None,
) -> Dict[str, Any]:
    """Present the scrub config in the shape the scheduler's helpers expect.

    Used for :func:`describe` and :func:`next_instant`, which need the same keys
    a per-VM schedule has.
    """
    return {
        "enabled": 1 if scrub.enabled else 0,
        "time_of_day": scrub.time_of_day,
        "days": scrub.days,
        "timezone": scrub.timezone,
        "last_run_utc": last_run_utc,
    }


def latest_scrub_slot(
    scrub: ScrubConfig,
    now: datetime,
) -> Optional[datetime]:
    """The most recent instant this schedule should already have fired at.

    This is what gives a scrub its catch-up behaviour: on a Wednesday, a weekly
    Sunday scrub's most recent slot is the *previous* Sunday, not next week's.
    The scan itself is :func:`vmbackup.scheduler.latest_slot`, shared with the
    notification digest.
    """
    return latest_slot(
        time_of_day=scrub.time_of_day,
        days=scrub.days,
        timezone_name=scrub.timezone,
        now=now,
    )


def scrub_due(
    scrub: ScrubConfig,
    now: datetime,
    *,
    last_run_utc: Optional[str] = None,
) -> Optional[datetime]:
    """The slot this scrub owes, or None when it is up to date.

    Raises :class:`~vmbackup.scheduler.ScheduleError` for an unusable schedule.
    The configuration loader validates the common cases up front, so reaching
    that means the config changed underneath a running daemon.
    """
    if not scrub.enabled:
        return None

    slot = latest_scrub_slot(scrub, now)
    if slot is None:
        return None

    # Anything started at or after the slot has covered it. `last_run_utc` is the
    # *start* of the previous scrub, so a scrub that is still running suppresses
    # a second one for the same slot.
    last = parse_iso(last_run_utc)
    if last is not None and last >= slot:
        return None

    if scrub.grace_seconds > 0:
        overdue = (now.astimezone(timezone.utc) - slot).total_seconds()
        if overdue > scrub.grace_seconds:
            # Bounded catch-up: the slot is old enough that running it now would
            # be noise. The next slot will be picked up normally.
            return None

    return slot


def next_scrub_due(
    scrub: ScrubConfig,
    now: datetime,
    *,
    last_run_utc: Optional[str] = None,
) -> Optional[datetime]:
    """When the scrub will next be due, for the monitoring payload.

    A scrub that is already owed reports the slot it owes rather than next
    week's, so an overdue scrub does not look comfortably scheduled.
    """
    due = scrub_due(scrub, now, last_run_utc=last_run_utc)
    if due is not None:
        return due

    return next_instant(scrub_schedule(scrub), now)


def describe_scrub(scrub: ScrubConfig) -> str:
    """One-line human summary, used in logs, ``doctor`` and ``/monitor``.

    Deliberately not the scheduler's :func:`describe`: that one reports which
    days are *full* days, which means nothing for a scrub and reads as nonsense
    ("full on never") in the appliance log.
    """
    if not scrub.enabled:
        return "disabled"

    days = parse_days(scrub.days)
    cadence = "daily" if len(days) == 7 else (",".join(days) or "never")
    coverage = f"newest {scrub.limit} images" if scrub.limit else "every image"

    return f"{scrub.time_of_day} on {cadence}, {coverage}"


def report_status(report: VerifyReport) -> str:
    """The scrub status implied by a completed report."""
    return STATUS_PROBLEMS if report.problems else STATUS_OK


def problem_detail(check: ImageCheck) -> Dict[str, Any]:
    """The subset of a failing check worth storing and publishing."""
    return {
        "vm": check.vm,
        "disk_key": check.disk_key,
        "job_id": check.job_id,
        "image": check.image,
        "status": check.status,
        "detail": check.detail,
    }


class Scrubber:
    """Runs the integrity check when the scrub schedule says it is due.

    Shaped like :class:`vmbackup.scheduler.Scheduler` on purpose: a daemon
    thread, a poll loop, and a ``tick`` that takes an explicit ``now`` so the
    rules can be tested without a clock.
    """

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
        #: Guards against a second scrub starting while one is in flight: the
        #: poll interval is short compared with a full repository hash.
        self._running = threading.Lock()

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        # A 'running' row at this point can only be left over from a previous
        # process; this one has not started a scrub yet. Close them out before
        # the first tick, or a scrub interrupted by a reboot looks like one still
        # in progress and the staleness alarm never fires.
        orphans = self.db.fail_orphan_scrubs(
            "the appliance restarted while this scrub was running"
        )
        if orphans:
            self.log.warning(
                f"Marked {orphans} interrupted integrity scrub(s) as failed"
            )

        if not self.config.scrub.enabled:
            self.log.info("Scheduled integrity scrub is disabled in the configuration")
            return

        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="vmbackup-scrub", daemon=True
        )
        self._thread.start()
        self.log.info(
            f"Integrity scrub started (schedule: {describe_scrub(self.config.scrub)})"
        )

    def stop(self, timeout: int = 10) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None

    def _loop(self) -> None:
        interval = max(5, self.config.scrub.poll_seconds)
        # Tick before the first wait: an appliance that has just come back from
        # an outage is exactly when a missed scrub should run, not five minutes
        # later. It also means `overdue` clears almost immediately at boot.
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:  # pragma: no cover - defensive
                self.log.error(f"Scrub tick failed: {exc}")
            if self._stop.wait(interval):
                break

    # -- the work ----------------------------------------------------------

    def tick(self, now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
        """Run a scrub if one is due. Returns the recorded row, or None.

        Pure enough to call from a test with a synthetic ``now``.
        """
        moment = now or utcnow()

        if not self.config.scrub.enabled:
            return None

        # Only a run with the coverage this schedule is configured to make
        # satisfies it: a quick `verify --limit 5 --record` must not stand in for
        # a full sweep.
        last = self.db.latest_scrub(limited=self.config.scrub.limit)
        last_run = last.get("started_utc") if last else None

        try:
            due = scrub_due(self.config.scrub, moment, last_run_utc=last_run)
        except ScheduleError as exc:
            self.log.warning(f"Scrub schedule is invalid: {exc.message}")
            return None

        if due is None:
            return None

        return self.run()

    def run(self, *, actor: str = "schedule") -> Optional[Dict[str, Any]]:
        """Verify the repository and record the outcome.

        Never raises: a scrub that blows up must still leave a record, because
        the alternative is an appliance that looks like it was never due.
        """
        if not self._running.acquire(blocking=False):
            self.log.warning("An integrity scrub is already running")
            return None

        try:
            return self._run_locked(actor=actor)
        finally:
            self._running.release()

    def _run_locked(self, *, actor: str) -> Dict[str, Any]:
        scrub = self.config.scrub
        limit = scrub.limit or None

        scrub_id = self.db.start_scrub(limited=limit or 0, actor=actor)
        started_mono = time.monotonic()
        self.log.info(f"Integrity scrub {scrub_id} started: {describe_scrub(scrub)}")

        try:
            report = verify_repository(self.db, limit=limit, log=self.log)
        except Exception as exc:  # noqa: BLE001 - recorded, then re-reported
            elapsed = time.monotonic() - started_mono
            message = f"{type(exc).__name__}: {exc}"
            self.db.finish_scrub(
                scrub_id, status=STATUS_FAILED, seconds=elapsed, error=message
            )
            self.log.error(f"Integrity scrub {scrub_id} failed: {message}")
            return self._record(scrub_id)

        elapsed = time.monotonic() - started_mono
        status = report_status(report)
        problems = report.problems

        self.db.finish_scrub(
            scrub_id,
            status=status,
            checked=len(report.checks),
            problems=len(problems),
            counts=report.counts,
            problem_images=[
                problem_detail(check) for check in problems[:MAX_RECORDED_PROBLEMS]
            ],
            seconds=elapsed,
        )

        if status == STATUS_OK:
            self.log.info(
                f"Integrity scrub {scrub_id} passed: "
                f"{len(report.checks)} image(s) verified in {elapsed:.0f}s"
            )
        else:
            bad = ", ".join(
                f"{count} {name}"
                for name, count in sorted(report.counts.items())
                if name in ("mismatch", "missing", "unreadable")
            )
            self.log.error(
                f"Integrity scrub {scrub_id} found {len(problems)} bad image(s)"
                + (f" ({bad})" if bad else "")
            )

        return self._record(scrub_id)

    def _record(self, scrub_id: int) -> Dict[str, Any]:
        """Re-read the row just written, so the caller sees what was stored."""
        for row in self.db.recent_scrubs(1):
            if int(row.get("id") or 0) == scrub_id:
                return row

        return {"id": scrub_id}


def scrub_state(
    config: Config,
    database: Database,
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Everything monitoring needs to know about the scrub, in one dict.

    A module function rather than a method because ``/monitor`` and
    ``vmbackup doctor`` both need it, and they must not be able to disagree about
    whether a scrub is overdue.
    """
    moment = now or utcnow()
    scrub = config.scrub
    # What the last sweep found, whatever its size -- this is what an operator
    # wants to read.
    last = database.latest_scrub() or {}
    # ... and the last sweep of the size this schedule requires, which is what
    # decides whether another one is owed. A `verify --limit 5 --record` must not
    # stand in for a full sweep.
    qualifying = database.latest_scrub(limited=scrub.limit) or {}

    status = str(last.get("status") or STATUS_NEVER)
    finished = last.get("finished_utc")

    counts = last.get("counts")
    problem_images = last.get("problem_images")

    state: Dict[str, Any] = {
        "enabled": scrub.enabled,
        "schedule": describe_scrub(scrub),
        "status": status,
        "running": status == STATUS_RUNNING,
        #: How many images the repository currently holds. An appliance with none
        #: has nothing to verify, so a missed scrub is not a fault -- which is
        #: what stops a fresh install alarming before its first backup.
        "images_to_verify": database.count_stored_images(),
        "last_started_utc": last.get("started_utc"),
        "last_finished_utc": finished,
        # Age is measured from the finish of the last run when there is one: a
        # scrub still in flight has not answered anything yet.
        "last_age_seconds": age_seconds(
            finished or last.get("started_utc"), moment.timestamp()
        ),
        "seconds": last.get("seconds"),
        "checked": int(last.get("checked") or 0),
        "counts": counts if isinstance(counts, dict) else {},
        "problems": int(last.get("problems") or 0),
        "problem_images": problem_images if isinstance(problem_images, list) else [],
        "limited": int(last.get("limited") or 0),
        "actor": last.get("actor"),
        "error": last.get("error"),
        #: The last sweep that covered what the schedule asks for. Reported
        #: separately so "a sweep ran" and "the required sweep ran" cannot be
        #: confused when a partial check was recorded.
        "last_qualifying_utc": qualifying.get("started_utc"),
        "next_due_utc": None,
        "due": False,
        "overdue": False,
    }

    if not scrub.enabled:
        return state

    last_run = qualifying.get("started_utc")
    try:
        due = scrub_due(scrub, moment, last_run_utc=last_run)
        state["next_due_utc"] = to_iso(
            due if due is not None else next_scrub_due(scrub, moment, last_run_utc=last_run)
        )
    except ScheduleError as exc:
        state["error"] = state["error"] or exc.message
        return state

    if due is not None and status != STATUS_RUNNING:
        state["due"] = True
        overdue_by = (moment.astimezone(timezone.utc) - due).total_seconds()
        # An owed scrub is only a fault if there is something to verify. With an
        # empty repository there is nothing to check, so the alarm would be
        # firing about a job that has no work to do.
        state["overdue"] = bool(
            state["images_to_verify"] and overdue_by > OVERDUE_GRACE_SECONDS
        )

    return state


def scrub_problem_vms(state: Dict[str, Any]) -> Dict[str, int]:
    """Per-VM count of failing images from the last completed scrub.

    Drives the per-VM monitoring item, so a corrupt image can be reported against
    the VM it belongs to rather than only as a repository-wide number.
    """
    counts: Dict[str, int] = {}
    if state.get("status") not in COMPLETED_STATUSES:
        # A failed or absent scrub says nothing about any individual VM.
        return counts

    for problem in state.get("problem_images") or []:
        name = str(problem.get("vm") or "")
        if name:
            counts[name] = counts.get(name, 0) + 1

    return counts


def scrub_summary(state: Dict[str, Any]) -> Dict[str, int]:
    """The one-number-per-alarm view of a scrub, for ``/monitor``.

    Deliberately numeric and never null: a Zabbix trigger that has to cope with
    "no data" is a trigger that silently stops working.
    """
    status = state.get("status")

    return {
        "scrub_enabled": 1 if state.get("enabled") else 0,
        # Problem images from the last completed scrub. A *failed* scrub reports
        # 0 here and 1 in scrub_failed -- it must never be read as clean.
        "scrub_problems": (
            int(state.get("problems") or 0)
            if status in COMPLETED_STATUSES
            else 0
        ),
        "scrub_overdue": 1 if state.get("overdue") else 0,
        "scrub_failed": 1 if status == STATUS_FAILED else 0,
    }


__all__ = [
    "COMPLETED_STATUSES",
    "MAX_RECORDED_PROBLEMS",
    "OVERDUE_GRACE_SECONDS",
    "STATUS_FAILED",
    "STATUS_NEVER",
    "STATUS_OK",
    "STATUS_PROBLEMS",
    "STATUS_RUNNING",
    "Scrubber",
    "describe_scrub",
    "next_scrub_due",
    "problem_detail",
    "report_status",
    "scrub_due",
    "scrub_problem_vms",
    "scrub_schedule",
    "scrub_state",
    "scrub_summary",
]
