"""The schedule a site agent keeps, and what it means for each VM it protects.

Two scripts on the site runner need this and must not answer it differently:
``site-schedule.py`` fires a push when a slot is due, and ``site-intake.py``
reports what the schedule says and whether it is being kept. So the parsing and
the "is this VM late?" rule live here, beside the arithmetic in
:mod:`vmbackup.schedulemath` that the appliance's own scheduler uses.

The shape is deliberately the appliance's — ``days``, ``time_of_day``,
``timezone``, a grace window — minus the half that cannot apply here:
``full_on`` and ``full_every_days`` are absent because client Hyper-V has no
reference-point backup, so **every** capture at a site is already a full.

Two numbers matter to monitoring, and they are different faults:

* ``overdue`` — the VM has been captured before and has now gone longer than its
  own schedule gap plus the shared grace. This is the site equivalent of the
  appliance's ``vms_overdue``;
* ``never`` — the VM is scheduled and has no capture at all. A site has no
  "schedule created at" to measure lateness from, and inventing one (the config
  file's mtime moves whenever *any* schedule is edited) would let an edit reset
  the clock on a VM that has been failing for a week. So it is reported as its
  own fact rather than as overdue, exactly as the appliance reports
  ``never_backed_up`` beside ``overdue``.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .schedulemath import (
    OVERDUE_GRACE_SECONDS,
    next_instant,
    parse_days,
    parse_time_of_day,
    resolve_timezone,
    schedule_gap_seconds,
)

#: A slot missed by more than this is skipped rather than fired late. Same
#: default as the appliance's ``scheduler.grace_seconds``.
DEFAULT_GRACE_SECONDS = 6 * 3600

#: How long a failed push suppresses the next attempt. Without it a host that is
#: off would be dialled every tick; with it, the retry still lands inside the
#: default grace window.
DEFAULT_RETRY_SECONDS = 15 * 60


#: What an attempt ledger entry can say. Shared with the script that writes it,
#: because the report and the scheduler must read the same words.
STATE_RUNNING = "running"
STATE_OK = "ok"
STATE_FAILED = "failed"
STATE_NONE = "none"


class ScheduleConfigError(Exception):
    """The site's schedule file is missing or unusable."""


def load_schedule_config(path: Path) -> Dict[str, Any]:
    """Read a site's schedule file.

    Raises :class:`ScheduleConfigError` with a human-readable reason; the callers
    turn that into a clear message rather than a traceback, because this file is
    edited by hand on a machine nobody is watching.
    """
    try:
        import yaml
    except ImportError:  # pragma: no cover - the runner installs it
        raise ScheduleConfigError(
            "PyYAML is required to read the site schedule (pip install pyyaml)"
        ) from None

    path = Path(path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        # Not an error: a site with no schedule is one somebody pushes by hand,
        # which is how this deployment started. The caller decides what to say.
        return {"schedules": {}, "grace_seconds": DEFAULT_GRACE_SECONDS,
                "retry_seconds": DEFAULT_RETRY_SECONDS, "path": str(path)}
    except OSError as exc:
        raise ScheduleConfigError(f"could not read {path}: {exc}") from None
    except yaml.YAMLError as exc:
        raise ScheduleConfigError(f"{path} is not valid YAML: {exc}") from None

    if not isinstance(raw, dict):
        raise ScheduleConfigError(f"{path} must contain a mapping at the top level")

    entries = raw.get("schedules") or {}
    if not isinstance(entries, dict):
        raise ScheduleConfigError(f"'schedules' in {path} must be a mapping of VM name to settings")

    schedules: Dict[str, Dict[str, Any]] = {}
    for name, value in entries.items():
        where = f"schedules.{name}"
        if value is None:
            value = {}
        if not isinstance(value, dict):
            raise ScheduleConfigError(f"'{where}' in {path} must be a mapping")
        entry: Dict[str, Any] = {
            "vm": str(name),
            "enabled": bool(value.get("enabled", True)),
            "days": str(value.get("days", "mon,tue,wed,thu,fri,sat,sun")),
            "time_of_day": str(value.get("time_of_day", "02:00")),
            "timezone": str(value.get("timezone", "") or ""),
            # Never used here (every capture is a full) but the arithmetic asks
            # for it, and an empty list means "no full-only weekdays".
            "full_on": "",
            "full_every_days": 0,
        }
        if not parse_days(entry["days"]):
            raise ScheduleConfigError(
                f"'{where}.days' must name at least one weekday "
                f"(mon,tue,wed,thu,fri,sat,sun); got {entry['days']!r}"
            )
        try:
            parse_time_of_day(entry["time_of_day"])
            resolve_timezone(entry["timezone"])
        except Exception as exc:  # ScheduleError from the shared arithmetic
            raise ScheduleConfigError(f"'{where}' in {path} is not usable: {exc}") from None
        schedules[entry["vm"]] = entry

    return {
        "schedules": schedules,
        "grace_seconds": int(raw.get("grace_seconds", DEFAULT_GRACE_SECONDS) or 0),
        "retry_seconds": int(raw.get("retry_seconds", DEFAULT_RETRY_SECONDS) or 0),
        "path": str(path),
    }


def load_manager_copy(state_dir: Path) -> Optional[Dict[str, Any]]:
    """The schedules the manager sent this agent, in :func:`load_schedule_config`'s shape.

    Since the manager schedules every capture, a site's own file holds none, and
    a report built from that file alone called every VM unscheduled: the site's
    overdue count could never be more than 0 (review, 2026-11-09). The copy
    (:mod:`vmbackup.ownsched`, kept for running a slot the manager missed) is the
    schedule in force, so the report reads it when the file schedules nothing.
    Judged with the manager's own overdue grace, so a VM is late here exactly
    when the manager calls it late. None when there is no usable copy.
    """
    from .ownsched import load  # noqa: PLC0415

    copy = load(Path(state_dir))
    if copy is None:
        return None
    schedules: Dict[str, Dict[str, Any]] = {}
    for name, value in (copy.get("schedules") or {}).items():
        if not isinstance(value, dict) or not parse_days(value.get("days")):
            continue
        entry = {
            "vm": str(name),
            "enabled": bool(int(value.get("enabled", 1) or 0)),
            "days": ",".join(parse_days(value.get("days"))),
            "time_of_day": str(value.get("time_of_day") or "02:00"),
            "timezone": str(value.get("timezone") or ""),
            "full_on": "",
            "full_every_days": 0,
        }
        try:
            parse_time_of_day(entry["time_of_day"])
            resolve_timezone(entry["timezone"])
        except Exception:  # a schedule the arithmetic cannot use is left out, not guessed
            continue
        schedules[entry["vm"]] = entry
    return {
        "schedules": schedules,
        "grace_seconds": OVERDUE_GRACE_SECONDS,
        "retry_seconds": DEFAULT_RETRY_SECONDS,
        "path": str(Path(state_dir) / "schedule-copy.json"),
        "source": "manager",
    }


def load_attempts(path: Path) -> Dict[str, Any]:
    """The agent's attempt ledger, if it has one.

    Read here rather than by each caller so the report and the scheduler cannot
    disagree about what the agent last did. A damaged file reads as empty: the
    ledger is a convenience, and the repository is the record.
    """
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def describe_site(entry: Dict[str, Any]) -> str:
    """One line for a site's schedule: when it captures.

    The appliance's ``describe`` ends with "(full on sunday)" because its
    schedules choose between fulls and incrementals. A site has no such choice —
    every capture there is already a full — so repeating that half would print
    "(full on never)", which reads as the opposite of the truth.
    """
    days = parse_days(entry.get("days"))
    cadence = "daily" if len(days) == 7 else (",".join(days) or "never")
    return f"{entry.get('time_of_day', '?')} on {cadence}"


def load_ledger(path) -> Dict[str, Any]:
    """A ledger file: a damaged or missing one reads as empty.

    Losing it costs at most one repeated action, which the repository and the
    host's own guards make harmless, so refusing to run on it would be the worse
    trade. Shared by the two site scripts that keep one.
    """
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_ledger(path, ledger: Dict[str, Any]) -> None:
    """Write a ledger atomically, or raise so the caller knows it did not stick.

    A half-written ledger is worse than none: it reads as empty, which loses the
    record that stops the same work being done twice.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(ledger, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temp, path)


def ledger_state(entry: Optional[Dict[str, Any]]) -> str:
    """One of running/ok/failed/none, including for ledgers written earlier.

    The first ledger shape recorded ``ok`` and no ``state``; those entries are
    still read, so an upgrade does not lose the knowledge of what the agent last
    did. Defined here rather than in the script because the *report* reads the
    same file — and a report that read it with different rules called a finished
    push a failure for the whole gap between the two edits.
    """
    entry = entry or {}
    state = str(entry.get("state") or "")
    if state in (STATE_RUNNING, STATE_OK, STATE_FAILED):
        return state
    if "ok" in entry:
        return STATE_OK if entry.get("ok") else STATE_FAILED
    return STATE_NONE


def attempt_times(attempt: Optional[Dict[str, Any]]) -> Tuple[str, str]:
    """When the last attempt started and when it settled, from either ledger shape.

    The schedule script records ``started_utc`` when it starts a push and
    ``finished_utc`` when the host's status file settles it; an older ledger kept
    one ``attempt_utc``. Reading only that older key left ``last_attempt_utc``
    empty in every report since the ledger changed — measured 2026-10-03, when an
    operator could not tell whether ACME-DESK's failed attempt was today's or a
    week old. ``finished_utc`` is empty while a push is still in flight.
    """
    entry = attempt or {}
    started = str(entry.get("started_utc") or entry.get("attempt_utc") or "")
    finished = str(entry.get("finished_utc") or "")
    if not finished and "ok" in entry:
        # The older shape settled the attempt as it recorded it.
        finished = str(entry.get("attempt_utc") or "")
    return started, finished


def describe_vm(
    entry: Optional[Dict[str, Any]],
    *,
    newest_utc: str,
    attempt: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
    grace_seconds: int = OVERDUE_GRACE_SECONDS,
) -> Dict[str, Any]:
    """One VM's schedule, as the report carries it.

    Every field is always present, and numerics use ``-1`` for "not applicable"
    rather than null, so a monitoring item reading one sees "no answer" instead
    of holding its previous value and looking current.
    """
    moment = now or datetime.now(timezone.utc)
    if not entry:
        return {
            "scheduled": False, "enabled": False, "days": "", "time_of_day": "",
            "timezone": "", "grace_seconds": -1, "expected_max_gap_seconds": -1,
            "last_success_utc": newest_utc, "last_success_age_seconds": -1,
            "next_due_utc": "", "never": False, "overdue": False, "overdue_seconds": -1,
            "last_attempt_utc": attempt_times(attempt)[0],
            "last_attempt_finished_utc": attempt_times(attempt)[1],
            "last_attempt_state": STATE_NONE,
            "last_attempt_ok": -1,
            "last_attempt_detail": str((attempt or {}).get("detail") or ""),
        }

    enabled = bool(entry.get("enabled"))
    gap = schedule_gap_seconds(parse_days(entry.get("days")))
    next_due = next_instant(entry, moment) if enabled else None
    age = _age_seconds(newest_utc, moment)
    never = bool(enabled and not newest_utc)

    deadline = gap + grace_seconds if gap else 0
    overdue = bool(enabled and not never and deadline and age is not None and age > deadline)
    attempt_state = ledger_state(attempt)

    return {
        "scheduled": enabled,
        "enabled": enabled,
        "days": str(entry.get("days") or ""),
        "time_of_day": str(entry.get("time_of_day") or ""),
        "timezone": str(entry.get("timezone") or ""),
        "grace_seconds": grace_seconds if enabled else -1,
        "expected_max_gap_seconds": gap if enabled else -1,
        "last_success_utc": newest_utc,
        "last_success_age_seconds": -1 if age is None else age,
        "next_due_utc": _iso(next_due),
        # Scheduled with nothing captured at all: its own fault, reported as its
        # own fact rather than folded into "overdue" (see the module docstring).
        "never": never,
        "overdue": overdue,
        "overdue_seconds": int(age - deadline) if overdue and age is not None else -1,
        "last_attempt_utc": attempt_times(attempt)[0],
        "last_attempt_finished_utc": attempt_times(attempt)[1],
        "last_attempt_state": attempt_state,
        # -1 is "no answer": nothing attempted yet, or a push still in flight.
        # Zero is reserved for a push that actually failed, because that is what
        # the site summary counts.
        "last_attempt_ok": -1 if attempt_state in (STATE_NONE, STATE_RUNNING) else int(attempt_state == STATE_OK),
        "last_attempt_detail": str((attempt or {}).get("detail") or ""),
    }


def summarise(blocks: list) -> Dict[str, int]:
    """The site-level tally of the per-VM schedule blocks.

    A push in flight is not a failure: it is not counted here, which is why the
    per-VM field carries a state as well as a boolean.
    """
    return {
        "scheduled": sum(1 for b in blocks if b["scheduled"]),
        "overdue": sum(1 for b in blocks if b["overdue"]),
        "never": sum(1 for b in blocks if b["never"]),
        "unscheduled": sum(1 for b in blocks if not b["scheduled"]),
        "failed_attempts": sum(1 for b in blocks if b["last_attempt_state"] == STATE_FAILED),
        "running": sum(1 for b in blocks if b["last_attempt_state"] == STATE_RUNNING),
    }


def _age_seconds(stamp: str, now: datetime) -> Optional[int]:
    if not stamp:
        return None
    try:
        when = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None
    return max(0, int((now - when).total_seconds()))


def _iso(moment: Optional[datetime]) -> str:
    if moment is None:
        return ""
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


__all__ = [
    "DEFAULT_GRACE_SECONDS",
    "STATE_FAILED",
    "STATE_NONE",
    "STATE_OK",
    "STATE_RUNNING",
    "describe_site",
    "DEFAULT_RETRY_SECONDS",
    "ScheduleConfigError",
    "describe_vm",
    "ledger_state",
    "load_ledger",
    "save_ledger",
    "load_attempts",
    "load_schedule_config",
    "summarise",
]
