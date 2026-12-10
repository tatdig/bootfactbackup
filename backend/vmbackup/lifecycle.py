"""A site's lifecycle as an administrator decides it: active, frozen, retired.

Decided 2026-10-17, before a hypervisor is retired (Proxmox, for plain KVM):

- **Frozen** keeps the site's setup - its ``sites`` entry, keys, storage
  declaration, production hours, history - and stops everything this manager
  does with it: no report fetch, no jobs (except the pause and resume that tell
  its agent), no retries, no scan lists, no journal pulls, no log-forwarding
  pushes, no updates, and none of its alarms in the dashboard, the digest,
  ``/monitor`` or Zabbix. Unfreezing undoes it with no edit anywhere.
- **Retired** is a deleted site: its setup is gone from this manager, its history
  stays, named, so a report row it left is never taken for a stranger.

The decision is a database row (``site_lifecycle``), one per change, with who,
when and why, so the history is the audit. A site with no row is active. The
word outranks any evidence (vmbackup.protocol.agent_state): a frozen agent that
keeps reporting is still frozen.

Every round that acts on sites takes its list from :func:`watched`, so a frozen
site drops out of all of them at once rather than each remembering to check.
"""

from __future__ import annotations

import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, TypeVar

from .errors import BadRequestError, ConflictError, NotFoundError
from .protocol import AGENT_FROZEN, AGENT_RETIRED, JOB_ACTIVE, JOB_QUEUED, LIFECYCLE_JOB_KINDS, PAUSE, RESUME

ACTIVE = "active"
FROZEN = AGENT_FROZEN
RETIRED = AGENT_RETIRED
#: What a decision may say. ``active`` ends a freeze.
STATES = (ACTIVE, FROZEN, RETIRED)
#: The decisions that take a site out of every round.
NOT_WATCHED = (FROZEN, RETIRED)
MAX_REASON = 500

T = TypeVar("T")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def declared(database) -> Dict[str, str]:
    """The state in force for each site an administrator froze or retired."""
    if database is None:
        return {}
    return {site: str(row["state"]) for site, row in database.site_lifecycles().items()
            if row.get("state") in NOT_WATCHED}


def decisions(database) -> Dict[str, Dict[str, Any]]:
    """The decision in force for each site that has one (any state), for display."""
    return {} if database is None else database.site_lifecycles()


def watched(sites: Optional[Mapping[str, T]], database) -> Dict[str, T]:
    """``sites`` without the frozen and retired ones: the list every round acts on."""
    held = declared(database)
    return {name: site for name, site in (sites or {}).items() if name not in held}


def is_watched(name: str, database) -> bool:
    return name not in declared(database)


def require_watched(database, name: str, doing: str) -> None:
    """Refuse ``doing`` for a frozen or retired site, saying which and since when."""
    row = (database.site_lifecycles() if database is not None else {}).get(name)
    if row and row.get("state") in NOT_WATCHED:
        raise ConflictError(f"'{name}' is {row['state']} (by {row.get('decided_by')}, {row.get('decided_utc')}): "
                            f"{doing} is not possible until it is unfrozen")


def _who(by: str) -> str:
    by = (by or "").strip()
    if not by:
        raise BadRequestError("A site's freeze or unfreeze needs the name of who decides it")
    return by


def _reason(reason: Optional[str], *, required: bool) -> str:
    reason = " ".join((reason or "").split())
    if required and not reason:
        raise BadRequestError("Say why: the reason is kept with the decision")
    if len(reason) > MAX_REASON:
        raise BadRequestError(f"The reason is at most {MAX_REASON} characters")
    return reason


def current(database, name: str) -> str:
    row = database.site_lifecycles().get(name)
    return str(row["state"]) if row else ACTIVE


def agent_hears(database, name: str) -> bool:
    """Whether the site's agent declared pause and resume in its last report."""
    from .health import _json_object  # noqa: PLC0415
    from .protocol import declared_kinds  # noqa: PLC0415

    row = database.get_site(name) or {}
    kinds = declared_kinds(_json_object(row.get("capabilities")))
    return PAUSE in kinds and RESUME in kinds


def open_jobs(database, name: str) -> list:
    """The site's jobs not settled yet (queued, offered, claimed, running)."""
    return [row for row in database.list_dispatches(limit=500)
            if row.get("agent") == name and row.get("state") in JOB_ACTIVE]


def lifecycle_jobs(database) -> Dict[str, Dict[str, Any]]:
    """Each site's newest pause or resume, as the manager recorded it."""
    newest: Dict[str, Dict[str, Any]] = {}
    for row in database.list_dispatches(limit=500):  # newest first
        if row.get("kind") in LIFECYCLE_JOB_KINDS:
            newest.setdefault(str(row.get("agent") or ""), row)
    return newest


def lifecycle_job(database, name: str) -> Optional[Dict[str, Any]]:
    """The site's newest pause or resume, as the manager recorded it."""
    return lifecycle_jobs(database).get(name)


def job_view(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """A pause or resume as the Agents page shows it."""
    if not row:
        return None
    return {"kind": str(row.get("kind") or ""), "job": str(row.get("id") or ""),
            "state": str(row.get("state") or ""), "created_utc": str(row.get("created_utc") or ""),
            "finished_utc": str(row.get("finished_utc") or ""),
            "evidence": str(row.get("evidence") or ""),
            "detail": str(row.get("detail") or row.get("error") or "")}


def round_sites(sites: Optional[Mapping[str, T]], database) -> "tuple[Dict[str, T], set]":
    """The sites a job round services, and which of them are frozen.

    A frozen site is serviced only while it has a job not yet settled - its pause,
    or work it was given before the freeze - so the agent's answer is still read
    and a pause whose delivery failed is offered again; nothing else is sent."""
    held = declared(database)
    active = {row.get("agent") for row in database.list_dispatches(limit=500)
              if row.get("state") in JOB_ACTIVE} if held else set()
    # A retired site is never serviced: it is gone, whatever a stale copy of the
    # configuration still says.
    chosen = {n: s for n, s in (sites or {}).items()
              if n not in held or (held[n] == FROZEN and n in active)}
    return chosen, {n for n in chosen if n in held}


def _tell_agent(config, database, name: str, kind: str, reason: str) -> Dict[str, Any]:
    """Send the agent its pause or resume, when it declares them; never fails the decision."""
    if not agent_hears(database, name):
        return {"sent": False, "detail": "the agent does not declare pause and resume (older than them): "
                "its own timers keep running until it is updated or switched off"}
    from .dispatch import DispatchError, dispatch  # noqa: PLC0415

    site = config.sites[name]
    try:
        sent = dispatch(database, site, kind=kind, vm="", params={"reason": reason} if reason else {})
    except DispatchError as exc:
        return {"sent": False, "detail": f"{kind} recorded, not delivered yet ({exc.message}); "
                "offered again every round"}
    return {"sent": True, "job": sent["job"], "detail": f"{kind} delivered to the agent"}


def freeze(config, database, name: str, *, by: str, reason: Optional[str], confirm: str) -> Dict[str, Any]:
    """Freeze a configured site: keep its setup, stop every round and alarm on it.

    Jobs it was never handed are closed; what it already holds it finishes or
    refuses. Then its agent is told to pause its own timers."""
    who = _who(by)
    why = _reason(reason, required=True)
    if name not in (getattr(config, "sites", None) or {}):
        raise NotFoundError(f"No site named '{name}' is configured")
    # Typed again, as for a delete: a freeze silences every alarm about the site
    # (ACME-VMWARE was frozen by mistake for ACME-PVE on 2026-10-17).
    if (confirm or "").strip() != name:
        raise BadRequestError(f"Type the site's name ({name}) to confirm the freeze")
    state = current(database, name)
    if state != ACTIVE:
        raise ConflictError(f"'{name}' is already {state}")
    row = database.record_site_lifecycle(name, FROZEN, by=who, reason=why, utc=_now())
    for job in open_jobs(database, name):
        if job.get("state") == JOB_QUEUED and job.get("kind") not in LIFECYCLE_JOB_KINDS:
            database.cancel_dispatch(str(job["id"]), detail=f"not sent: {name} was frozen by {who}",
                                     finished_utc=_now())
    return dict(row, agent=_tell_agent(config, database, name, PAUSE, why))


def unfreeze(config, database, name: str, *, by: str, reason: Optional[str] = None) -> Dict[str, Any]:
    """End a freeze: the site is watched again from the next round."""
    who = _who(by)
    why = _reason(reason, required=False)
    if name not in (getattr(config, "sites", None) or {}):
        raise NotFoundError(f"No site named '{name}' is configured")
    state = current(database, name)
    if state != FROZEN:
        raise ConflictError(f"'{name}' is {state}, not frozen")
    row = database.record_site_lifecycle(name, ACTIVE, by=who, reason=why, utc=_now())
    # A pause never delivered must not arrive after the resume.
    for job in open_jobs(database, name):
        if job.get("state") == JOB_QUEUED and job.get("kind") == PAUSE:
            database.cancel_dispatch(str(job["id"]), detail=f"not sent: {name} was unfrozen by {who}",
                                     finished_utc=_now())
    return dict(row, agent=_tell_agent(config, database, name, RESUME, why))


BREAKGLASS_DIR = Path("/etc/vmbackup/breakglass")


def delete(config, database, name: str, *, by: str, reason: Optional[str], confirm: str,
           config_path: Optional[str], breakglass_dir: Path = BREAKGLASS_DIR, load=None) -> Dict[str, Any]:
    """Delete a frozen site's setup; keep its history (decided 2026-10-17).

    Gone: its ``sites:`` and ``journals.hosts`` entries in config.yaml (and its
    ``log_forwarding.sites`` one), its last report, its schedules, production
    hours and log-forwarding override, and its jobs not yet settled. Kept: every
    job and result, the decisions, the audit - and its backups, which the manager
    never touches. Its break-glass file moves to ``retired/``. A desk's mount of
    its repository stays (removed separately), so its backups can still be opened.

    The site becomes ``retired`` at once, everywhere; the API's own copy of the
    configuration loses the entry at its next restart, and ignores it until then.
    """
    who = _who(by)
    why = _reason(reason, required=True)
    if (confirm or "").strip() != name:
        raise BadRequestError(f"Type the site's name ({name}) to confirm the delete")
    state = current(database, name)
    if state == RETIRED:
        raise ConflictError(f"'{name}' is already deleted")
    if state != FROZEN:
        raise ConflictError(f"'{name}' is {state}: freeze it first, then delete it")
    stamp = _now()
    removed: List[str] = []
    if config_path and name in (getattr(config, "sites", None) or {}):
        from .configedit import ConfigEditError, remove_site  # noqa: PLC0415

        try:
            removed = remove_site(config_path, name, stamp=stamp.replace("-", "").replace(":", ""), load=load)
        except ConfigEditError as exc:
            raise ConflictError(f"Not deleted: {exc}") from None
    row = database.record_site_lifecycle(name, RETIRED, by=who, reason=why, utc=stamp)
    cancelled = lost = 0
    for job in open_jobs(database, name):
        if job.get("state") == JOB_QUEUED:
            database.cancel_dispatch(str(job["id"]), detail=f"not sent: {name} was deleted by {who}",
                                     finished_utc=stamp)
            cancelled += 1
        else:
            database.lose_dispatch(str(job["id"]), detail=f"{name} was deleted by {who} while it held this job",
                                   finished_utc=stamp)
            lost += 1
    schedules = [s["vm"] for s in database.list_schedules() if str(s.get("agent") or "").strip() == name]
    for vm in schedules:
        database.delete_schedule(vm)
    database.delete_site_window(name)
    database.delete_site(name)
    override = _drop_log_override(database, name)
    breakglass = _retire_breakglass(breakglass_dir, name, stamp)
    return dict(row, removed_from_config=removed, schedules_removed=schedules, jobs_cancelled=cancelled,
                jobs_lost=lost, log_override_removed=override, breakglass=breakglass)


def _drop_log_override(database, name: str) -> bool:
    from .logforward import SETTINGS_KEY, stored_settings  # noqa: PLC0415

    stored = stored_settings(database)
    sites = stored.get("sites") if isinstance(stored.get("sites"), dict) else None
    if not sites or name not in sites:
        return False
    del sites[name]
    database.set_setting(SETTINGS_KEY, json.dumps(stored, sort_keys=True))
    return True


def _retire_breakglass(directory: Path, name: str, stamp: str) -> str:
    """Move the site's sealed break-glass file aside (never deleted here)."""
    sealed = Path(directory) / f"{name}.cms"
    if not sealed.is_file():
        return ""
    retired = Path(directory) / "retired"
    retired.mkdir(mode=0o700, exist_ok=True)
    target = retired / f"{name}-{stamp.replace(':', '').replace('-', '')}.cms"
    shutil.move(str(sealed), str(target))
    os.chmod(target, 0o600)
    return str(target)
