"""The erasure register (TODO 4b, 2026-10-22).

A backup is an image of a whole machine, so a person's data cannot be cut out of
the ones already taken: editing a stored image would break its digest and every
incremental built on it. What can be said instead, and what data-protection
guidance generally asks for, is that backups holding erased data are put beyond
use and expire on a known schedule, and that a restore re-applies the erasure.

So the register keeps, per request: a reference (the requester's case number, never
the person's data), the machines that held the data, and the date it was erased on
the live systems. From that and what the sites report it answers two questions:

* **When is it gone from every copy?** Per layer: the site's own backups (gone
  once the oldest backup a site holds of the machine is newer than the erasure;
  until then an estimate from how far back the machine reaches today), the NAS's
  own snapshots (that plus their lifetime), the nightly offsite copies (the
  erasure plus the bucket's lifecycle, 36 days) and the monthly archive (the
  erasure plus its lock and lifecycle, about 406 days), where the site uses them.
* **Does this restore bring it back?** The restore page names every request on
  the machine whose erasure is newer than the machine's oldest held backup.

The Operator Desktop's file browsing is not covered: it runs on the site, and the
register is the manager's.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from .errors import BadRequestError, NotFoundError

#: How long the NAS keeps its own snapshots of a backup share: the admin guide asks
#: for two weeks or more (``erasures.nas_snapshot_days`` would change it; not set).
DEFAULT_NAS_SNAPSHOT_DAYS = 14
#: The monthly archive's lifecycle after its lock: hidden at lock + 5, deleted a day
#: later (docs/OFFSITE.md, *The monthly archive*).
ARCHIVE_LIFECYCLE_EXTRA_DAYS = 6
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_REFERENCE = 80
MAX_NOTE = 500
MAX_MACHINES = 50


def _utc(text: str) -> Optional[datetime]:
    text = str(text or "")
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _day(moment: Optional[datetime]) -> str:
    return moment.strftime("%Y-%m-%d") if moment else ""


def check(payload: Dict[str, Any], *, known_sites: List[str], today: Optional[datetime] = None) -> Dict[str, Any]:
    """A new request, validated whole: refused in words, never trimmed."""
    reference = str(payload.get("reference") or "").strip()
    if not reference or len(reference) > MAX_REFERENCE:
        raise BadRequestError(f"a reference of 1 to {MAX_REFERENCE} characters is required "
                              "(your own case number; never the person's name or data)")
    erased = str(payload.get("erased") or "").strip()
    when = _utc(erased) if DATE.match(erased) else None
    if when is None:
        raise BadRequestError("the date the data was erased on the live systems must look like 2026-10-22")
    if when > (today or datetime.now(timezone.utc)) + timedelta(days=1):
        raise BadRequestError("the erasure date is in the future: record it once the data is erased")
    machines = payload.get("machines")
    if not isinstance(machines, list) or not machines or len(machines) > MAX_MACHINES:
        raise BadRequestError(f"name 1 to {MAX_MACHINES} machines that held the data")
    out, seen = [], set()
    for machine in machines:
        site = str((machine or {}).get("site") or "").strip() if isinstance(machine, dict) else ""
        vm = str((machine or {}).get("vm") or "").strip() if isinstance(machine, dict) else ""
        if site not in known_sites:
            raise BadRequestError(f"'{site}' is not a site in config.yaml")
        if not vm:
            raise BadRequestError("each machine needs its site and its name")
        if (site, vm) not in seen:
            seen.add((site, vm))
            out.append({"site": site, "vm": vm})
    note = str(payload.get("note") or "").strip()
    if len(note) > MAX_NOTE:
        raise BadRequestError(f"the note is at most {MAX_NOTE} characters")
    return {"reference": reference, "machines": out, "erased_utc": erased, "note": note}


def add(database, payload: Dict[str, Any], *, known_sites: List[str], actor: str = "",
        now: Optional[datetime] = None) -> Dict[str, Any]:
    moment = now or datetime.now(timezone.utc)
    request = check(payload, known_sites=known_sites, today=moment)
    new_id = database.add_erasure(reference=request["reference"], machines=json.dumps(request["machines"]),
                                  erased_utc=request["erased_utc"], note=request["note"],
                                  created_by=actor, created_utc=moment.strftime("%Y-%m-%dT%H:%M:%SZ"))
    return dict(request, id=new_id)


def delete(database, erasure_id: int) -> None:
    if not database.delete_erasure(int(erasure_id)):
        raise NotFoundError(f"no erasure request {erasure_id}")


def _rows(database) -> List[Dict[str, Any]]:
    out = []
    for row in database.list_erasures():
        try:
            machines = json.loads(row.get("machines") or "[]")
        except ValueError:
            machines = []
        out.append(dict(row, machines=[m for m in machines if isinstance(m, dict)]))
    return out


def _site_vms(database, site: str) -> Dict[str, Dict[str, Any]]:
    """The site's report, per VM: what it holds (``oldest_utc``, ``newest_utc``)."""
    row = database.get_site(site) or {}
    try:
        report = json.loads(row.get("payload") or "{}")
    except ValueError:
        report = {}
    return {str(v.get("name") or ""): v for v in (report.get("vms_detail") or []) if isinstance(v, dict)}


def machine_status(config, database, site: str, vm: str, erased: datetime, *,
                   held: Dict[str, Dict[str, Any]], now: datetime,
                   nas_days: int = DEFAULT_NAS_SNAPSHOT_DAYS) -> Dict[str, Any]:
    """When the erased data leaves each layer of copies of one machine."""
    from . import offsite  # noqa: PLC0415

    entry = held.get(vm) or {}
    oldest = _utc(str(entry.get("oldest_utc") or ""))
    if not entry:
        onsite = {"state": "none held", "clear_by": _day(now), "estimate": False,
                  "text": "the site holds no backup of it"}
        onsite_clear = now
    elif oldest is not None and oldest >= erased:
        onsite = {"state": "clear", "clear_by": _day(oldest), "estimate": False,
                  "text": f"every backup the site holds is from after the erasure (oldest {_day(oldest)})"}
        onsite_clear = oldest
    else:
        reach = (now - oldest) if oldest else timedelta(days=0)
        onsite_clear = erased + reach
        onsite = {"state": "held", "clear_by": _day(onsite_clear), "estimate": True,
                  "text": f"backups from before the erasure are still held (oldest {_day(oldest) or 'unknown'}); "
                          f"retention removes them by about {_day(onsite_clear)}"}
    layers: Dict[str, Any] = {"onsite": onsite,
                              "nas_snapshots": {"clear_by": _day(onsite_clear + timedelta(days=nas_days)),
                                                "estimate": onsite["estimate"]}}
    sites, _ = offsite.watched(config) if config is not None else ([], 0)
    if site in sites:
        layers["offsite"] = {"clear_by": _day(erased + timedelta(days=offsite.expiry(config))),
                             "estimate": False}
    archive_sites, _ = offsite.archive_watch(config) if config is not None else ([], 0)
    if site in archive_sites:
        path = str(getattr(config, "path", "") or "")
        block = offsite._section(path).get("archive") if path else None
        lock = int((block or {}).get("lock_days") or offsite.DEFAULT_ARCHIVE_LOCK_DAYS)
        layers["archive"] = {"clear_by": _day(erased + timedelta(days=lock + ARCHIVE_LIFECYCLE_EXTRA_DAYS)),
                             "estimate": False}
    gone_by = max(v["clear_by"] for v in layers.values() if v.get("clear_by"))
    return {"site": site, "vm": vm, "layers": layers, "gone_by": gone_by,
            "estimate": any(v.get("estimate") for v in layers.values()),
            # The restore page warns while a backup from before the erasure is held.
            "restore_warning": onsite["state"] == "held"}


def register(config, database, *, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Every request with, per machine, when its data is gone from each layer."""
    moment = now or datetime.now(timezone.utc)
    cache: Dict[str, Dict[str, Dict[str, Any]]] = {}
    requests = []
    for row in _rows(database):
        erased = _utc(row["erased_utc"]) or moment
        machines = []
        for machine in row["machines"]:
            site, vm = str(machine.get("site") or ""), str(machine.get("vm") or "")
            if site not in cache:
                cache[site] = _site_vms(database, site)
            machines.append(machine_status(config, database, site, vm, erased, held=cache[site], now=moment))
        gone = max((m["gone_by"] for m in machines), default="")
        requests.append({"id": row["id"], "reference": row["reference"], "erased_utc": row["erased_utc"],
                         "note": row.get("note") or "", "created_by": row.get("created_by") or "",
                         "created_utc": row.get("created_utc") or "", "machines": machines,
                         "gone_by": gone, "estimate": any(m["estimate"] for m in machines)})
    return {"requests": requests, "sites": sorted(getattr(config, "sites", {}) or {}) if config else []}


def restore_warnings(config, database, site: str, vm: str, *, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """The requests a restore of ``site``/``vm`` could undo: erased after the
    oldest backup the site still holds of it."""
    out = []
    for request in register(config, database, now=now)["requests"]:
        for machine in request["machines"]:
            if machine["site"] == site and machine["vm"] == vm and machine["restore_warning"]:
                out.append({"id": request["id"], "reference": request["reference"],
                            "erased_utc": request["erased_utc"]})
    return out


__all__ = ["DEFAULT_NAS_SNAPSHOT_DAYS", "add", "check", "delete", "machine_status", "register",
           "restore_warnings"]
