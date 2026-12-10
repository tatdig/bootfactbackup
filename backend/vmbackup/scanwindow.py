"""When a restore desk scans: inside its sites' backup windows (the project's design notes,
decision 5).

A desk's scans read the backup storage, which may share hardware with production,
so nothing of them runs in production hours, and they come after the night's
captures and boot checks. This manager knows each site's production hours and
what its agent reports; the desk knows neither. So on the connection it already
opens to every desk (vmbackup.desks, every 15 minutes) it says when the desk may
scan: ``{"ready": ..., "until_utc": ..., "start_utc": ..., "why": ...}``.

The rule is fixed, so any night can be explained from it (DESIGN rule 13):

* a site's window is the time outside its production hours (vmbackup.windows);
* the site is **ready** an hour into its window at the earliest, once no capture
  of it is queued or running here and every VM captured in this window has a boot
  verdict on that backup (any verdict: passed, failed or inconclusive; a VM no
  check can prove does not hold it back);
* and at the latest **halfway through** the window, whatever is still running:
  a check refused every night must not keep the scans from running at all;
* a desk serving several sites scans when all of them are ready, and stops when
  production starts at the first of them.

A site with no production hours sets no window: a desk none of whose sites has one
is told nothing and keeps its fixed time.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

from . import windows

#: The earliest a site counts as ready, after its window opens: its captures are
#: queued as the window opens and are seen here as open dispatches by then.
READY_AFTER = timedelta(hours=1)
#: Boot verdicts that need no further check of the backup they are about.
UNPROVABLE = ("unprovable",)


def _parse(stamp: str) -> Optional[datetime]:
    try:
        return datetime.strptime(str(stamp), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def unchecked(payload: Any, since: datetime) -> List[str]:
    """The VMs of a site's report captured at or after ``since`` whose boot check
    has not yet judged that backup."""
    try:
        report = json.loads(payload) if isinstance(payload, str) and payload else {}
    except ValueError:
        return []
    waiting = []
    for vm in (report.get("vms_detail") or []) if isinstance(report, dict) else []:
        if not isinstance(vm, dict):
            continue
        newest = _parse(str(vm.get("newest_utc") or ""))
        verdict = vm.get("bootcheck") if isinstance(vm.get("bootcheck"), dict) else None
        if newest is None or newest < since or verdict is None:
            continue
        if verdict.get("proves_held_image") or str(verdict.get("status") or "") in UNPROVABLE:
            continue
        waiting.append(str(vm.get("name") or "?"))
    return sorted(waiting)


def site_window(site: str, stored: Optional[Dict[str, Any]], *, payload: Any, open_captures: int,
                now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """One site's scan window now: None when it has no production hours."""
    if not stored:
        return None
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    try:
        window = windows.window_at(now, str(stored.get("timezone") or ""), stored.get("production") or {})
    except windows.WindowError:
        return None
    if window is None:
        return None
    start, end = window
    found = {"site": site, "start_utc": _iso(start), "end_utc": _iso(end)}
    if now < start:
        return dict(found, ready=False, why=f"{site}: production until {_iso(start)}")
    halfway = start + (end - start) / 2
    if now >= halfway:
        return dict(found, ready=True, why=f"{site}: halfway through its window")
    if now < start + READY_AFTER:
        return dict(found, ready=False, why=f"{site}: its window opened under an hour ago")
    if open_captures:
        return dict(found, ready=False, why=f"{site}: {open_captures} capture(s) still queued or running")
    waiting = unchecked(payload, start)
    if waiting:
        return dict(found, ready=False, why=f"{site}: boot check(s) still to judge {', '.join(waiting[:5])}"
                    + (f" (+{len(waiting) - 5} more)" if len(waiting) > 5 else ""))
    return dict(found, ready=True, why=f"{site}: captures and boot checks done")


def desk_window(sites: Iterable[str], found: Dict[str, Optional[Dict[str, Any]]]) -> Optional[Dict[str, Any]]:
    """What a desk serving ``sites`` is told: None when none of them has a window."""
    known = [found[s] for s in sorted(set(sites)) if found.get(s)]
    if not known:
        return None
    ready = all(w["ready"] for w in known)
    # Not ready: what holds it back; ready: every site's reason.
    why = "; ".join(w["why"] for w in known if ready or not w["ready"])
    return {"ready": ready, "start_utc": max(w["start_utc"] for w in known),
            "until_utc": min(w["end_utc"] for w in known), "why": why,
            "sites": sorted(w["site"] for w in known)}


def for_desks(desks: Dict[str, Any], database, *, now: Optional[datetime] = None) -> Dict[str, Optional[Dict[str, Any]]]:
    """Each desk's scan window, from the sites its mounts serve."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    sites = sorted({site for desk in desks.values() for site in (desk.mounts or {}).values()})
    found: Dict[str, Optional[Dict[str, Any]]] = {}
    for site in sites:
        stored = database.get_site_window(site)
        if not stored:
            found[site] = None
            continue
        try:
            window = windows.window_at(now, str(stored.get("timezone") or ""), stored.get("production") or {})
        except windows.WindowError:
            window = None
        since = _iso(window[0]) if window else _iso(now)
        row = database.get_site(site) or {}
        found[site] = site_window(site, stored, payload=row.get("payload"),
                                  open_captures=database.open_captures(site, since), now=now)
    return {name: desk_window((desk.mounts or {}).values(), found) for name, desk in desks.items()}


__all__ = ["READY_AFTER", "desk_window", "for_desks", "site_window", "unchecked"]
