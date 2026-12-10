"""When a recurring slot is due — the arithmetic, with nothing attached to it.

Split out of :mod:`vmbackup.scheduler` so the same rules can run where the
scheduler itself cannot. The appliance's ``Scheduler`` needs the job queue and
vSphere to *do* anything about a due slot; a remote site agent has neither — the
site's "job" is a PowerShell script on a Windows host — but it still has to
answer "is this VM due?" with the same semantics, or a site would silently
differ from the appliance about what a schedule means.

Nothing here imports the database, the job queue or vSphere, so it is safe to
install on a site runner beside ``digest`` and ``holes``, and it can be tested
with a synthetic ``now``.

Semantics are specified in ``the project's design notes``. In short: a schedule fires
once per selected day at its configured time; the run is a *full* on the
weekdays listed in ``full_on`` (and whenever there is no full to build on) and an
*incremental* otherwise. A run missed because the daemon was down still fires,
but only inside a bounded grace window.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

try:  # Python 3.9+
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore

from .errors import VmbackupError


#: How long past its own schedule gap a VM may be before it counts as overdue.
#: The grace exists so that a backup still running — which can take hours on a
#: large disk — does not read as a missed one. Defined here, beside the schedule
#: arithmetic, because the appliance's health view and a site's own report both
#: have to answer "is this VM overdue?" the same way.
OVERDUE_GRACE_SECONDS = 6 * 3600

#: Sites whose captures decide full or incremental themselves, so a job cannot
#: ask for a full: wbadmin's first version on a target is a full and every later
#: one adds what changed (vmbackup.windowscapture). Their schedules keep no full
#: days, and whether a run was a full comes from the run itself.
AGENT_CHOOSES_FULL = frozenset({"windows"})


def agent_chooses_full(hypervisor: Any) -> bool:
    """Whether a site of this hypervisor kind picks its own fulls."""
    return str(hypervisor or "").strip().lower() in AGENT_CHOOSES_FULL

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
#: datetime.weekday(): Monday is 0.
_WEEKDAY_INDEX = {name: index for index, name in enumerate(WEEKDAYS)}


class ScheduleError(VmbackupError):
    """The stored schedule is malformed."""

    code = "bad_request"
    http_status = 400


def parse_days(value: Any) -> List[str]:
    """Normalise a day list ('mon,tue' or ['mon','tue']) to weekday names."""
    if value is None:
        return []
    if isinstance(value, str):
        items = [part.strip().lower() for part in value.split(",")]
    elif isinstance(value, (list, tuple, set)):
        items = [str(part).strip().lower() for part in value]
    else:
        return []

    out: List[str] = []
    for item in items:
        if item in _WEEKDAY_INDEX and item not in out:
            out.append(item)

    return out


def parse_keys(value: Any) -> List[str]:
    """Split a stored comma-separated list of opaque keys (disk device keys).

    Deliberately separate from :func:`parse_days`: that one filters to known
    weekday names, which would silently drop every disk key.
    """
    if value is None:
        return []
    if isinstance(value, str):
        items = value.split(",")
    elif isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        return []

    out: List[str] = []
    for item in items:
        text = str(item).strip()
        if text and text not in out:
            out.append(text)

    return out


def parse_time_of_day(value: Any) -> Tuple[int, int]:
    """Parse 'HH:MM' into (hour, minute). Raises :class:`ScheduleError`."""
    if isinstance(value, str):
        text = value.strip()
        parts = text.split(":")
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            hour, minute = int(parts[0]), int(parts[1])
            if 0 <= hour <= 23 and 0 <= minute <= 59:
                return hour, minute

    raise ScheduleError(f"'time_of_day' must look like \"HH:MM\"; got {value!r}")


def resolve_timezone(name: str):
    """Return a tzinfo for an IANA name, or None for server-local time."""
    name = (name or "").strip()
    if name == "":
        return None
    if ZoneInfo is None:
        raise ScheduleError("Timezone support is unavailable in this Python build.")
    try:
        return ZoneInfo(name)
    except Exception as exc:
        raise ScheduleError(f"Unknown timezone {name!r}: {exc}") from exc


def local_zone_name(localtime: str = "/etc/localtime") -> str:
    """This machine's IANA zone name ("America/New_York"), or "" if it cannot be
    told. What an empty schedule ``timezone`` means here, said so another
    machine (an agent keeping a copy of the schedules) runs the same instant."""
    import os  # noqa: PLC0415

    name = os.environ.get("TZ", "").strip().lstrip(":")
    if not name:
        try:
            target = os.path.realpath(localtime)
        except OSError:
            target = ""
        marker = "/zoneinfo/"
        if marker in target:
            name = target.split(marker, 1)[1]
    if not name or ZoneInfo is None:
        return ""
    try:
        ZoneInfo(name)
    except Exception:  # noqa: BLE001 - an unreadable name is no name
        return ""
    return name


def _parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None

    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def scheduled_instant(schedule: Dict[str, Any], day: datetime) -> datetime:
    """The scheduled instant on the calendar day of ``day``, in schedule-local time."""
    hour, minute = parse_time_of_day(schedule.get("time_of_day", "02:00"))
    tz = resolve_timezone(schedule.get("timezone", ""))
    local = day.astimezone(tz) if tz is not None else day.astimezone()

    return local.replace(hour=hour, minute=minute, second=0, microsecond=0)


def decide(
    schedule: Dict[str, Any],
    now: datetime,
    *,
    grace_seconds: int,
) -> Optional[Tuple[datetime, bool]]:
    """Should this schedule fire at ``now``?

    Returns ``(scheduled_utc, is_full)`` when it should, otherwise None.
    """
    if not int(schedule.get("enabled", 1) or 0):
        return None

    days = parse_days(schedule.get("days"))
    if not days:
        return None

    local_now = now.astimezone(resolve_timezone(schedule.get("timezone", "")))
    last_run = _parse_iso(schedule.get("last_run_utc"))
    # A slot that passed before the schedule existed is not owed: one saved at 05:21
    # fired that morning's 02:00 at once while the Schedules page named the next
    # day's (Docker run, 2026-11-15). The first backup is the next slot, or Back up.
    created = _parse_iso(schedule.get("created_utc"))
    # Today's slot, and - while a bounded grace window still covers it - yesterday's:
    # a 23:00 slot missed while the manager was down could not be caught up after
    # midnight, though its window ran on into the night (review 2026-10-27).
    # Unbounded grace (0) looks at today only: a day-old backup is not fired then.
    days_back = (0, 1) if grace_seconds > 0 else (0,)
    for back in days_back:
        day = now - timedelta(days=back)
        instant = scheduled_instant(schedule, day)
        if WEEKDAYS[instant.weekday()] not in days:
            continue
        if local_now < instant:
            # Today's run is still in the future.
            continue
        instant_utc = instant.astimezone(timezone.utc)
        if created is not None and instant_utc < created:
            continue
        if last_run is not None and last_run >= instant_utc:
            # Already fired for this slot.
            return None
        overdue = (now.astimezone(timezone.utc) - instant_utc).total_seconds()
        if grace_seconds > 0 and overdue > grace_seconds:
            # Missed by more than the grace window. Skipping is deliberate: firing a
            # week-old backup at an arbitrary moment is worse than skipping it, and
            # the next slot will run normally.
            return None
        return instant_utc, is_full_run(schedule, instant_utc, instant)
    return None


#: How long after an unreachable computer's failed capture the schedule tries
#: again, within the same slot's grace window.
DEFAULT_RETRY_SECONDS = 30 * 60


def decide_retry(
    schedule: Dict[str, Any],
    now: datetime,
    *,
    grace_seconds: int,
    retry_seconds: int = DEFAULT_RETRY_SECONDS,
) -> Optional[Tuple[datetime, bool]]:
    """Should a schedule whose capture found its computer unreachable try again?

    For agents whose machines come and go — a laptop that is asleep at 02:00 —
    "missed the slot" must not mean "no backup until tomorrow". The caller has
    already established that the last attempt failed *because the machine did
    not answer*; this decides when: only for today's slot, only inside its grace
    window, and no sooner than ``retry_seconds`` after the last attempt (which
    each retry moves forward). Returns ``(scheduled_utc, is_full)`` like
    :func:`decide`.
    """
    if not int(schedule.get("enabled", 1) or 0):
        return None
    days = parse_days(schedule.get("days"))
    local_now = now.astimezone(resolve_timezone(schedule.get("timezone", "")))
    if not days or WEEKDAYS[local_now.weekday()] not in days:
        return None
    instant = scheduled_instant(schedule, now)
    if local_now < instant:
        return None
    instant_utc = instant.astimezone(timezone.utc)
    last_run = _parse_iso(schedule.get("last_run_utc"))
    if last_run is None or last_run < instant_utc:
        return None  # the failure was not today's slot
    now_utc = now.astimezone(timezone.utc)
    if grace_seconds > 0 and (now_utc - instant_utc).total_seconds() > grace_seconds:
        return None
    if (now_utc - last_run).total_seconds() < max(60, int(retry_seconds)):
        return None
    return instant_utc, is_full_run(schedule, instant_utc, local_now)


def is_full_run(
    schedule: Dict[str, Any],
    instant_utc: datetime,
    local_now: datetime,
) -> bool:
    """Whether this run should be a full rather than an incremental.

    A full day's full that did not succeed is made up by the next run, and by
    every run after it until one does: ``last_full_utc`` is advanced only by a
    full that finished, so a last full older than the most recent full day's slot
    means that day's full is still owed. Until 2026-10-21 a failed or undelivered
    weekly full left the VM on incrementals for another week.
    """
    full_days = parse_days(schedule.get("full_on"))
    weekday = WEEKDAYS[local_now.weekday()]
    if weekday in full_days:
        return True

    last_full = _parse_iso(schedule.get("last_full_utc"))
    if last_full is None:
        # Nothing to base an incremental on, so the first run must be a full.
        return True

    # A day of slack: the slot a full is judged against is the schedule's time,
    # and a site's production hours or an edited time of day can run it up to a
    # day earlier. A full that really did not happen leaves the last one a whole
    # full-day cycle back, far below that.
    owed = _last_full_day_slot(schedule, instant_utc, full_days)
    if owed is not None and last_full < owed - timedelta(days=1):
        return True

    every = int(schedule.get("full_every_days", 0) or 0)
    if every > 0 and (instant_utc - last_full) >= timedelta(days=every):
        return True

    return False


def _last_full_day_slot(schedule: Dict[str, Any], instant_utc: datetime,
                        full_days) -> Optional[datetime]:
    """The scheduled instant of the most recent full day before ``instant_utc``'s
    day, within the last week; None when the schedule names no full day."""
    if not full_days:
        return None
    tz = resolve_timezone(schedule.get("timezone", ""))
    for back in range(1, 8):
        day = instant_utc - timedelta(days=back)
        local = day.astimezone(tz) if tz is not None else day.astimezone()
        if WEEKDAYS[local.weekday()] in full_days:
            return scheduled_instant(schedule, day).astimezone(timezone.utc)
    return None


def next_instant(schedule: Dict[str, Any], after: datetime) -> Optional[datetime]:
    """The next instant this schedule will fire, from ``after``.

    Scans a fortnight so a once-a-week schedule is always found. Disabled
    schedules and those with no days return None.
    """
    if not int(schedule.get("enabled", 1) or 0):
        return None
    if not parse_days(schedule.get("days")):
        return None

    try:
        for offset in range(0, 15):
            day = after + timedelta(days=offset)
            local_day = day.astimezone(resolve_timezone(schedule.get("timezone", "")))
            if WEEKDAYS[local_day.weekday()] not in parse_days(schedule.get("days")):
                continue
            instant = scheduled_instant(schedule, day).astimezone(timezone.utc)
            if instant > after.astimezone(timezone.utc):
                return instant
    except ScheduleError:
        return None

    return None


def latest_slot(
    *,
    time_of_day: str,
    days: Any,
    timezone_name: str,
    now: datetime,
) -> Optional[datetime]:
    """The most recent instant this recurring slot should already have fired at.

    Shared by the integrity scrub and the notification digest, which both need
    "catch up on anything I missed" rather than the scheduler's "fire only on a
    matching weekday" rule. Scanning a fortnight covers a once-a-week slot from
    any day.

    Returns None when the schedule names no weekdays.
    """
    names = parse_days(days)
    if not names:
        return None

    hour, minute = parse_time_of_day(time_of_day)
    tz = resolve_timezone(timezone_name)
    moment = now.astimezone(timezone.utc)
    local_now = now.astimezone(tz)

    for offset in range(0, 15):
        # Step over *local* days, so the weekday test matches the weekday the
        # operator reads on the wall clock rather than the UTC one.
        local_day = local_now - timedelta(days=offset)
        if WEEKDAYS[local_day.weekday()] not in names:
            continue
        slot = local_day.replace(
            hour=hour, minute=minute, second=0, microsecond=0
        ).astimezone(timezone.utc)
        if slot <= moment:
            return slot

    return None


def describe(schedule: Dict[str, Any]) -> str:
    """One-line human summary, used in logs."""
    days = parse_days(schedule.get("days"))
    full_on = parse_days(schedule.get("full_on"))
    cadence = "daily" if len(days) == 7 else ",".join(days) or "never"
    if schedule.get("agent_chooses_full"):
        return f"{schedule.get('time_of_day', '?')} on {cadence} (fulls: the agent's)"
    full = ",".join(full_on) or "never"

    return f"{schedule.get('time_of_day', '?')} on {cadence} (full on {full})"


def schedule_gap_seconds(days) -> int:
    """The longest a schedule legitimately leaves a VM un-backed-up.

    A daily schedule is 24 hours; Mon/Wed/Fri is 72, because the gap from
    Friday to Monday is the one that matters. Monitoring needs this to know
    when silence is a fault rather than a weekend.

    Returns 0 when there are no days, meaning "this schedule never fires" and
    nothing should be expected of it.
    """
    index = {day: position for position, day in enumerate(WEEKDAYS)}
    positions = sorted(index[day] for day in set(days or []) if day in index)
    if not positions:
        return 0
    if len(positions) == 1:
        return 7 * 86400

    gaps = [
        (positions[(i + 1) % len(positions)] - positions[i]) % 7 or 7
        for i in range(len(positions))
    ]
    return max(gaps) * 86400


__all__ = [
    "AGENT_CHOOSES_FULL",
    "DEFAULT_RETRY_SECONDS",
    "OVERDUE_GRACE_SECONDS",
    "agent_chooses_full",
    "WEEKDAYS",
    "ScheduleError",
    "decide",
    "decide_retry",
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
