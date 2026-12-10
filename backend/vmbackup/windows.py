"""A site's production hours, and the backup window they leave (the project's design notes).

The operator says when a site is busy - per weekday, in the site's own time
zone - and the backup window is everything else. Nothing here decides *what*
runs; it answers "is this moment production?" and "when does the window end?",
for the scheduler (a scheduled capture is not started once production begins)
and for the pages that show it.

Production hours are one range per weekday, ``"07:00-19:00"``; an empty day has
no production (the whole day is window). A range must start before it ends on
the same day: a site busy across midnight is two days' ranges. Times are the
site's wall clock, so daylight saving moves them with the site, not with UTC.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
#: How "24:00" is held: the last second of the day, read back as midnight.
END_OF_DAY = time(23, 59, 59)
_RANGE = re.compile(r"^\s*([01]\d|2[0-3]):([0-5]\d)\s*-\s*([01]\d|2[0-4]):([0-5]\d)\s*$")


class WindowError(ValueError):
    """Production hours or a time zone that cannot be used, said in words."""


def check_timezone(name: str) -> ZoneInfo:
    name = str(name or "").strip()
    if not name:
        raise WindowError("a time zone is required (for example America/New_York)")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise WindowError(f"'{name}' is not a time zone this appliance knows") from None


def parse_production(production: Any) -> Dict[str, Optional[Tuple[time, time]]]:
    """``{"mon": "07:00-19:00", ...}`` -> ``{"mon": (07:00, 19:00), "sat": None, ...}``.

    Every weekday is present in the result; a missing or empty day is ``None``.
    """
    if production is None:
        production = {}
    if not isinstance(production, dict):
        raise WindowError("production hours are given per weekday")
    unknown = sorted(set(production) - set(WEEKDAYS))
    if unknown:
        raise WindowError(f"not a weekday: {', '.join(unknown)} (use {', '.join(WEEKDAYS)})")
    parsed: Dict[str, Optional[Tuple[time, time]]] = {}
    for day in WEEKDAYS:
        text = str(production.get(day) or "").strip()
        if not text:
            parsed[day] = None
            continue
        match = _RANGE.match(text)
        if not match:
            raise WindowError(f"{day}: '{text}' is not a range like 07:00-19:00")
        h1, m1, h2, m2 = (int(x) for x in match.groups())
        if h2 == 24 and m2 != 0:
            raise WindowError(f"{day}: '{text}' ends after midnight")
        start = time(h1, m1)
        end = END_OF_DAY if h2 == 24 else time(h2, m2)
        if end <= start:
            raise WindowError(f"{day}: '{text}' ends before it starts; a site busy across "
                              "midnight is two days' ranges")
        parsed[day] = (start, end)
    return parsed


def normalised(production: Any) -> Dict[str, str]:
    """The stored form: every weekday, ``"HH:MM-HH:MM"`` or ``""``."""
    out = {}
    for day, span in parse_production(production).items():
        if span is None:
            out[day] = ""
        else:
            end = "24:00" if span[1] == END_OF_DAY else span[1].strftime("%H:%M")
            out[day] = f"{span[0].strftime('%H:%M')}-{end}"
    return out


def describe(production: Any) -> str:
    """'mon-fri 07:00-19:00, sat 09:00-13:00' - consecutive days with the same hours joined."""
    hours = normalised(production)
    parts: List[str] = []
    run: List[str] = []

    def close() -> None:
        if run and hours[run[0]]:
            label = run[0] if len(run) == 1 else f"{run[0]}-{run[-1]}"
            parts.append(f"{label} {hours[run[0]]}")

    for day in WEEKDAYS:
        if run and hours[day] == hours[run[0]]:
            run.append(day)
            continue
        close()
        run = [day]
    close()
    return ", ".join(parts) if parts else "no production hours (always a backup window)"


def _periods(production: Dict[str, Optional[Tuple[time, time]]], zone: ZoneInfo,
             around: datetime, days: int = 9) -> List[Tuple[datetime, datetime]]:
    """Production periods as UTC instants, from a day before ``around`` for ``days`` days."""
    local_day = around.astimezone(zone).date() - timedelta(days=1)
    periods = []
    for offset in range(days):
        day: date = local_day + timedelta(days=offset)
        span = production[WEEKDAYS[day.weekday()]]
        if span is None:
            continue
        start = datetime.combine(day, span[0], tzinfo=zone).astimezone(timezone.utc)
        if span[1] == END_OF_DAY:
            # "24:00": production runs to midnight, so the window begins at 00:00.
            end = datetime.combine(day + timedelta(days=1), time(0, 0), tzinfo=zone).astimezone(timezone.utc)
        else:
            end = datetime.combine(day, span[1], tzinfo=zone).astimezone(timezone.utc)
        periods.append((start, end))
    return periods


def in_production(moment: datetime, timezone_name: str, production: Any) -> bool:
    zone, parsed = check_timezone(timezone_name), parse_production(production)
    moment = moment.astimezone(timezone.utc)
    return any(start <= moment < end for start, end in _periods(parsed, zone, moment))


def next_production_start(moment: datetime, timezone_name: str, production: Any) -> Optional[datetime]:
    """The first production start strictly after ``moment`` (UTC); None if the site has none."""
    zone, parsed = check_timezone(timezone_name), parse_production(production)
    moment = moment.astimezone(timezone.utc)
    starts = [start for start, _ in _periods(parsed, zone, moment) if start > moment]
    return min(starts) if starts else None


def window_at(moment: datetime, timezone_name: str, production: Any) -> Optional[Tuple[datetime, datetime]]:
    """The backup window that contains ``moment``, or the next one: ``(start_utc, end_utc)``.

    None when the site has no production hours at all (the window never ends).
    """
    zone, parsed = check_timezone(timezone_name), parse_production(production)
    moment = moment.astimezone(timezone.utc)
    periods = sorted(_periods(parsed, zone, moment))
    if not periods:
        return None
    for start, end in periods:
        if start <= moment < end:        # inside production: the window after it
            later = [s for s, _ in periods if s > end]
            return end, (min(later) if later else end + timedelta(days=7))
    ended = [end for _, end in periods if end <= moment]
    begun = max(ended) if ended else moment
    upcoming = [start for start, _ in periods if start > moment]
    return begun, (min(upcoming) if upcoming else moment + timedelta(days=7))


def start_deadline(slot: datetime, grace_deadline: datetime, timezone_name: str,
                   production: Any) -> datetime:
    """The latest a capture scheduled at ``slot`` may start, given the site's hours.

    A slot outside production hours may not start once production begins: the
    earlier of the grace deadline and the next production start. A slot *inside*
    production hours was put there on purpose (a computer captured in the day), so
    its grace deadline stands.
    """
    if in_production(slot, timezone_name, production):
        return grace_deadline
    begins = next_production_start(slot, timezone_name, production)
    return min(grace_deadline, begins) if begins else grace_deadline


def queue_time(timezone_name: str, production: Any, local_day: date) -> Optional[time]:
    """When a schedule is queued on ``local_day``: the day's first minute outside production.

    00:00 for a day whose production starts later (every office); the end of
    production for a day that starts busy (a night shift ending at 06:00). None
    when the whole day is production - the schedule's own time is used then.
    """
    check_timezone(timezone_name)
    span = parse_production(production)[WEEKDAYS[local_day.weekday()]]
    if span is None or span[0] > time(0, 0):
        return time(0, 0)
    if span[1] == END_OF_DAY:
        return None
    return span[1]


def effective_schedule(schedule: Dict[str, Any], stored: Optional[Dict[str, Any]],
                       now: Optional[datetime] = None) -> Dict[str, Any]:
    """The schedule as the scheduler runs it, given its site's production hours.

    With hours set, the site decides when: the schedule is queued at the day's
    first minute outside production, in the site's zone, and its own
    ``time_of_day`` and ``timezone`` are not used (the project's design notes). Days,
    full days and everything else are the schedule's. Without hours, or hours
    that cannot be read, the schedule is returned as it is. ``window_site`` says
    which happened.
    """
    effective = dict(schedule)
    effective["window_site"] = ""
    if not stored:
        return effective
    zone_name = str(stored.get("timezone") or "")
    try:
        zone = check_timezone(zone_name)
        moment = (now or datetime.now(timezone.utc)).astimezone(zone)
        at = queue_time(zone_name, stored.get("production") or {}, moment.date())
    except WindowError:
        return effective
    if at is None:
        return effective
    effective["time_of_day"] = at.strftime("%H:%M")
    effective["timezone"] = zone.key
    effective["window_site"] = str(stored.get("site") or "")
    return effective


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def view(site: str, stored: Optional[Dict[str, Any]], *, now: Optional[datetime] = None) -> Dict[str, Any]:
    """What the API and the pages show for a site: its hours and its current or next window."""
    moment = now or datetime.now(timezone.utc)
    if not stored:
        return {"site": site, "configured": False, "timezone": "", "production": {d: "" for d in WEEKDAYS},
                "describe": "not set: scheduled captures keep the 6-hour grace window only",
                "in_production": False, "window": None, "updated_utc": "", "updated_by": ""}
    zone_name, production = str(stored.get("timezone") or ""), stored.get("production") or {}
    window = window_at(moment, zone_name, production)
    return {
        "site": site, "configured": True, "timezone": zone_name, "production": normalised(production),
        "describe": describe(production),
        "in_production": in_production(moment, zone_name, production),
        "window": {"start_utc": iso(window[0]), "end_utc": iso(window[1])} if window else None,
        "updated_utc": str(stored.get("updated_utc") or ""), "updated_by": str(stored.get("updated_by") or ""),
    }


__all__ = ["WEEKDAYS", "WindowError", "check_timezone", "describe", "effective_schedule", "in_production", "iso",
           "queue_time",
           "next_production_start", "normalised", "parse_production", "start_deadline", "view", "window_at"]
