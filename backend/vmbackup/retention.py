"""The Retention page: how many chains each agent VM keeps, and what that means (TODO P26).

Each agent prunes to its own count unless the manager says otherwise. The
manager says otherwise here: a site default, a VM's own value, each carried in
every capture to an agent that declares ``capabilities.retention`` (the agent
records it in :data:`vmbackup.chains.RETENTION` and every prune of that VM
applies it). An older agent is shown with its own number and cannot be edited -
a page that says 5 while the agent prunes to 2 is history lost.

Beside each setting, what it means for that VM, from its own runs as the agent
reports them: how far back it reaches today, about how far it would reach and
about what it would occupy on the repository. Offsite is not affected: the
offsite job copies each VM's newest chain only, and the bucket's lifecycle rule
removes every copy 36 days after upload (docs/OFFSITE.md).
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .chains import MAX_POINTS, parse_policy
from .util import vm_folder

#: Days between fulls assumed when a VM has neither a schedule nor two fulls to
#: measure: the agents start a new chain every 7 runs.
DEFAULT_FULL_INTERVAL_DAYS = 7.0


def _when(text: str) -> Optional[float]:
    try:
        return datetime.strptime(str(text)[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def full_interval_days(schedule: Optional[Dict[str, Any]], fulls: List[List[Any]]) -> float:
    """Days between fulls: the schedule's full days when it has them, else the
    VM's own fulls measured, else :data:`DEFAULT_FULL_INTERVAL_DAYS`."""
    if schedule:
        every = int(schedule.get("full_every_days") or 0)
        if every > 0:
            return float(every)
        days = [d for d in str(schedule.get("full_on") or "").split(",") if d.strip()]
        if days:
            return 7.0 / len(days)
    stamps = sorted(t for t in (_when(f[0]) for f in fulls if f) if t is not None)
    if len(stamps) >= 2:
        return max(1.0, (stamps[-1] - stamps[0]) / 86400 / (len(stamps) - 1))
    return DEFAULT_FULL_INTERVAL_DAYS


def estimate(policy: Dict[str, int], *, interval: float, fulls: List[List[Any]],
             stored_bytes: int, now: Optional[float] = None) -> Dict[str, Any]:
    """About how far back ``policy`` reaches and what it occupies.

    Fulls are laid out every ``interval`` days back from now and the agents' own
    rule (:func:`vmbackup.chains.points`, the newest ``keep`` chains) is run over
    them, at every phase of the interval: the reach is the oldest full kept, from
    the least to the most; the points beyond the chains are what costs a full each.
    Space: the chains as they are now, scaled to the count, plus those fulls."""
    from .chains import points  # noqa: PLC0415

    keep = int(policy["keep"])
    weekly, monthly = int(policy.get("weekly") or 0), int(policy.get("monthly") or 0)
    interval = max(0.5, float(interval))
    now = time.time() if now is None else now
    horizon = max(keep * interval, weekly * 7.0, monthly * 31.0) + 2 * interval
    reach, extras = [], []
    for step in range(8):
        start = now - (step / 8.0) * interval * 86400
        made = [start - k * interval * 86400 for k in range(int(horizon / interval) + 2)]
        stamps = [time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t)) for t in made]
        chosen = points(list(enumerate(stamps)), weekly=weekly, monthly=monthly) if (weekly or monthly) else set()
        kept = set(range(min(keep, len(made)))) | chosen
        reach.append((now - min(made[k] for k in kept)) / 86400)
        extras.append(len(chosen - set(range(keep))))
    chains_now = max(1, len(fulls))
    per_chain = stored_bytes / chains_now if stored_bytes else 0
    sizes = [int(f[1]) for f in fulls if len(f) > 1 and int(f[1] or 0) > 0]
    full_bytes = sum(sizes[-4:]) / len(sizes[-4:]) if sizes else per_chain
    extra = max(extras)
    return {"reach_days_low": round(min(reach), 1), "reach_days_high": round(max(reach), 1),
            "bytes": int(per_chain * keep + full_bytes * extra), "extra_fulls": extra}


def _report(row: Dict[str, Any]) -> Dict[str, Any]:
    try:
        data = json.loads(row.get("payload") or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _capabilities(row: Dict[str, Any], report: Dict[str, Any]) -> Dict[str, Any]:
    value = row.get("capabilities")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = None
    if not isinstance(value, dict):
        value = report.get("capabilities") if isinstance(report.get("capabilities"), dict) else {}
    return value


def page(database, config, *, now: Optional[float] = None) -> Dict[str, Any]:
    """Every configured site and its VMs, as the page shows them."""
    from . import lifecycle  # noqa: PLC0415

    now = time.time() if now is None else now
    held = lifecycle.declared(database)
    schedules = {(str(s.get("agent") or ""), str(s.get("vm") or "")): s for s in database.list_schedules()}
    sites = []
    for name in sorted((getattr(config, "sites", None) or {})):
        row = database.get_site(name) or {}
        report = _report(row)
        capabilities = _capabilities(row, report)
        try:
            supported = int(capabilities.get("retention") or 0) >= 1
        except (TypeError, ValueError):
            supported = False
        agent_default = int(capabilities.get("retention_default") or 2)
        rows = {r["vm"]: r for r in database.site_retention(name)}
        site_row = rows.get("")
        site_policy = None if site_row is None else {k: int(site_row[k]) for k in ("keep", "weekly", "monthly")}
        holds = report.get("retention") if isinstance(report.get("retention"), dict) else {}
        vms = []
        for detail in report.get("vms_detail") or []:
            if not isinstance(detail, dict) or not detail.get("name"):
                continue
            vm = str(detail["name"])
            folder = str(detail.get("folder") or vm_folder(vm))
            windows_image = str(detail.get("source") or "") == "wbadmin-iscsi"
            own = rows.get(vm)
            own_policy = None if own is None else {k: int(own[k]) for k in ("keep", "weekly", "monthly")}
            if own_policy is not None:
                effective, source = own_policy, "vm"
            elif site_policy is not None:
                effective, source = site_policy, "site"
            else:
                effective, source = {"keep": 60 if windows_image else agent_default, "weekly": 0, "monthly": 0}, "agent"
            agent_has = parse_policy(holds.get(folder)) if isinstance(holds, dict) else None
            applied = ({"keep": agent_has.keep, "weekly": agent_has.weekly, "monthly": agent_has.monthly}
                       if agent_has is not None else None)
            in_step = (applied == effective) if source != "agent" else applied is None
            fulls = [f for f in detail.get("fulls") or [] if isinstance(f, list)]
            oldest = _when(str(detail.get("oldest_utc") or ""))
            interval = full_interval_days(schedules.get((name, vm)), fulls)
            vms.append({
                "vm": vm, "folder": folder, "runs": int(detail.get("runs") or 0),
                "stored_bytes": int(detail.get("stored_bytes") or 0),
                "oldest_utc": str(detail.get("oldest_utc") or ""),
                "reach_days_now": -1.0 if oldest is None else round((now - oldest) / 86400, 1),
                "fulls": len(fulls), "full_interval_days": round(interval, 1),
                "own": own_policy, "effective": effective, "source": source,
                "applied_on_agent": applied, "in_step": bool(in_step),
                "unit": "records" if windows_image else "chains",
                "estimate": estimate(effective, interval=interval, fulls=fulls,
                                     stored_bytes=int(detail.get("stored_bytes") or 0), now=now),
            })
        sites.append({
            "name": name, "held": name in held, "supported": supported, "reported": bool(report),
            "agent_default": agent_default, "default": site_policy,
            "hypervisor": str(row.get("hypervisor") or report.get("hypervisor") or ""),
            "vms": sorted(vms, key=lambda v: v["vm"].lower()),
        })
    return {"sites": sites, "max_points": MAX_POINTS,
            "offsite": "unchanged: the offsite job copies each VM's newest chain only, and the "
                       "bucket's lifecycle rule removes every copy 36 days after upload"}


__all__ = ["DEFAULT_FULL_INTERVAL_DAYS", "estimate", "full_interval_days", "page"]
