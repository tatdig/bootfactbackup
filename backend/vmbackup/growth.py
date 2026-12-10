"""How fast the repository is filling, and when that becomes a problem.

"Repository full in 11 days" is the failure everybody sees too late: free
space alone says nothing about direction, and a repository that is 30% full can
be a week from failing while one that is 80% full sits there for a year.

Two facts decide it, and both are already recorded:

* what each stored image costs on disk, which is measured while the file is
  there and — for one that has since been pruned — was captured as
  ``removed_bytes`` at the only moment it could be (just before deletion);
* the space left on the filesystem that currently holds the repository.

So the answer is a rate: bytes added by runs, minus bytes freed by removals,
divided by the days that history actually covers. Everything here is computed
from stored history rather than sampled, which means the figure does not drift
with how often somebody looks at it, and it survives a restart.

Two judgement calls are worth stating, because both are visible in the numbers:

* **Churn is not net.** An image that was written and later pruned appears as an
  addition on the day of its run *and* a subtraction on the day it left. That is
  deliberate: it is what makes a big cleanup day legible instead of silently
  lowering the average.
* **The window is what happened, not what was asked for.** A rate averaged over
  14 days when only 9 days of history exist would be a fiction, so the divisor is
  the span that has data, capped at the window, and ``days_observed`` reports it.

Nothing here decides whether the projection is *alarming*: the threshold belongs
to whoever is watching, so this reports days and a date and lets the monitoring
system compare them with its own macro.
"""

from __future__ import annotations

import shutil
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from . import storage
from .db import Database
from .util import allocated_bytes, to_iso, utcnow

#: How many days of history to average over. Long enough to smooth one weekly
#: full, short enough that a change of policy shows up within a fortnight.
DEFAULT_WINDOW_DAYS = 14

#: Fewer days than this and the number is noise rather than a trend, so no
#: projection is offered. One day of history always projects something.
MINIMUM_DAYS = 2

#: Past this the answer stops being a projection and becomes arithmetic: a rate
#: so small that the date is a century away means "this is not going to fill".
#: It is also what keeps ``timedelta`` from overflowing on a small rate against
#: a large volume — a real case, not a hypothetical one.
MAX_PROJECTION_DAYS = 36500


def _day(value: Optional[str]) -> Optional[str]:
    """The calendar day of an RFC 3339 stamp, or None if it is unusable.

    Stored stamps are ``YYYY-MM-DDTHH:MM:SSZ``, so the day is the first ten
    characters — taken as text rather than parsed, because a row with a stamp
    this appliance did not write should be skipped, not crash a report.
    """
    text = (value or "").strip()
    if len(text) < 10 or text[4] != "-" or text[7] != "-":
        return None
    return text[:10]


def repository_growth(
    database: Database,
    config,
    *,
    now_epoch: Optional[float] = None,
    window_days: int = DEFAULT_WINDOW_DAYS,
) -> Dict[str, Any]:
    """Net repository growth per day, and when it runs out of space.

    Every field is always present and every numeric field is a number — never
    null — because this feeds a monitoring item: a JSONPath that finds nothing
    leaves the item on its previous value, which is a lie that persists. A
    projection that cannot be made is ``-1`` days, not a missing key.
    """
    days = max(1, int(window_days))
    now = (
        datetime.fromtimestamp(now_epoch, tz=timezone.utc)
        if now_epoch is not None
        else utcnow()
    )
    today = now.date()
    floor = today - timedelta(days=days - 1)

    added: Dict[str, int] = {}
    freed: Dict[str, int] = {}

    for row in database.image_history():
        image_day = _day(row.get("created_utc"))
        if image_day is not None and image_day >= floor.isoformat():
            # A removed image still counts as having been written on the day it
            # was taken; its cost then comes back off on the day it left. What
            # is left after both is what the run still costs the repository:
            # nothing, for an image that has since been pruned.
            cost = (
                int(row.get("removed_bytes") or 0)
                if row.get("removed_utc")
                else (allocated_bytes(row.get("image")) or 0)
            )
            added[image_day] = added.get(image_day, 0) + cost

        removed_day = _day(row.get("removed_utc"))
        if removed_day is not None and removed_day >= floor.isoformat():
            freed[removed_day] = freed.get(removed_day, 0) + int(
                row.get("removed_bytes") or 0
            )

    # The span the rate is divided by: from the first day with anything to say
    # up to today, capped at the window. Not the window itself — see the note on
    # honesty at the top of this module.
    active = sorted(set(added) | set(freed))
    if active:
        first = datetime.strptime(min(active), "%Y-%m-%d").date()
        if first < floor:
            first = floor
        observed = min(days, (today - first).days + 1)
        from_day = first.isoformat()
    else:
        observed = 0
        from_day = ""

    added_bytes = sum(added.values())
    freed_bytes = sum(freed.values())
    net_bytes = added_bytes - freed_bytes
    per_day = net_bytes // observed if observed else 0

    usage = None
    try:
        usage = shutil.disk_usage(storage.repository_root(config, database))
    except OSError:
        # A repository that cannot be stat'ed is itself an alarm, raised by the
        # repository items; here it only means no projection can be made.
        usage = None

    free_bytes = int(usage.free) if usage is not None else 0
    sufficient = observed >= MINIMUM_DAYS
    # A projection needs somewhere to grow into *and* a positive rate: a
    # repository that is emptying is not going to fill at this rate, ever.
    estimate = free_bytes // per_day if (sufficient and per_day > 0 and usage is not None) else -1
    if 0 <= estimate <= MAX_PROJECTION_DAYS:
        days_to_full = estimate
        full_by = to_iso(now + timedelta(days=days_to_full))
    else:
        days_to_full = -1
        full_by = ""

    series: List[Dict[str, Any]] = []
    if observed:
        for offset in range(observed):
            day = (first + timedelta(days=offset)).isoformat()
            day_added = added.get(day, 0)
            day_freed = freed.get(day, 0)
            series.append(
                {
                    "day": day,
                    "added_bytes": day_added,
                    "freed_bytes": day_freed,
                    "net_bytes": day_added - day_freed,
                }
            )

    return {
        "window_days": days,
        "days_observed": observed,
        "from_utc": from_day,
        "added_bytes": added_bytes,
        "freed_bytes": freed_bytes,
        "net_bytes": net_bytes,
        "bytes_per_day": per_day,
        "free_bytes": free_bytes,
        # 1/0 rather than true/false: every item reading this block is numeric,
        # and a JSON boolean on a numeric item makes it unsupported in Zabbix
        # without saying so.
        "readable": 1 if usage is not None else 0,
        "sufficient": 1 if sufficient else 0,
        "days_to_full": days_to_full,
        "full_by_utc": full_by,
        "series": series,
    }
