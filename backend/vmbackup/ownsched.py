"""The agent's own copy of its schedules, run when the manager does not (TODO P29).

The manager's scheduler starts every capture by delivering a job. A manager, or a
link, that is down at backup time used to cost every site it touched its night.
So the manager sends each agent a copy of that agent's schedules (job kind
``schedules``, from the site round: on a change and once a day), and the agent
keeps it here. Every minute, before it runs its queue, the agent looks for a slot
that has passed by ``margin_seconds`` (two hours) and is still inside the grace
window, for which no capture of that VM has arrived and nothing has been filed
since: that slot's capture is written into the agent's own queue, as if the
manager had sent it, and the runner does the rest - the ledger, one job at a time,
the deadline, retention, progress.

What keeps it from fighting the manager:

* **It only acts on a slot the manager has visibly missed.** Any capture job of
  that VM made since the slot (the manager's, a retry of it, one sent by hand), a
  run filed since, or a capture of it still running, and nothing is queued.
* **One job per slot, ever.** The job's id is made from the slot and the VM, so
  a second look at the same slot finds it in the ledger.
* **A late manager job for a covered slot is answered, not run.** It gets the
  agent's own run as its answer ("already captured by this agent's own
  schedule"), so the schedule settles and no second capture is taken.
* **The same rules.** The slot, the production hours and the full-or-incremental
  choice are :mod:`vmbackup.schedulemath` and :mod:`vmbackup.windows`, the code the
  manager's scheduler runs; the last full is read from this agent's repository.
* **A paused agent runs nothing** (the caller checks), and a copy older than
  :data:`STALE_DAYS` still runs but says so in every job it makes, so a schedule
  deleted on a manager that could not tell the agent does not live on unseen.

The offsite copy is not run from here: it catches up on the next night the
manager can reach the site (2026-10-21).
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

#: The copy, beside the agent's ledger.
COPY_NAME = "schedule-copy.json"
#: How long after a slot the agent waits for the manager before it acts.
DEFAULT_MARGIN_SECONDS = 2 * 3600
#: A copy older than this still runs, and says so.
STALE_DAYS = 3
#: Clock skew allowed between the manager's job stamps and this agent's.
SKEW = timedelta(minutes=15)
#: What an agent-started job's id begins with, and what its results carry.
ID_PREFIX = "own-"
ORIGIN = "own-schedule"


def _stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(text: Any) -> Optional[datetime]:
    try:
        parsed = datetime.strptime(str(text or ""), "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc)


def store(state_dir: Path, params: Dict[str, Any], *, received_utc: str) -> int:
    """Keep the copy the manager sent; returns how many schedules it holds."""
    data = {"received_utc": received_utc, **{k: params.get(k) for k in
                                             ("schedules", "window", "grace_seconds",
                                              "margin_seconds", "sent_utc")}}
    target = Path(state_dir) / COPY_NAME
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return len(data.get("schedules") or {})


def load(state_dir: Path) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads((Path(state_dir) / COPY_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("schedules"), dict) else None


def job_id(vm: str, slot: datetime) -> str:
    digest = hashlib.sha256(vm.encode("utf-8")).hexdigest()[:10]
    return f"{ID_PREFIX}{slot.astimezone(timezone.utc).strftime('%Y%m%dT%H%MZ')}-{digest}"


def _capture_jobs(jobs_dir: Path, since: datetime) -> List[Dict[str, Any]]:
    """Capture jobs in the queue and among the done ones, written since ``since``."""
    found = []
    floor = since.timestamp()
    for directory in (jobs_dir, jobs_dir / "done"):
        if not directory.is_dir():
            continue
        for path in directory.glob("*.json"):
            try:
                if path.stat().st_mtime < floor:
                    continue
                job = json.loads(path.read_text(encoding="utf-8")).get("job") or {}
            except (OSError, ValueError, AttributeError):
                continue
            if isinstance(job, dict) and job.get("kind") == "capture":
                found.append(job)
    return found


def _waiting_vms(jobs_dir: Path) -> set:
    """The VMs with a capture in the queue not yet started, whenever it was made."""
    waiting = set()
    for path in jobs_dir.glob("*.json") if jobs_dir.is_dir() else []:
        try:
            job = json.loads(path.read_text(encoding="utf-8")).get("job") or {}
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(job, dict) and job.get("kind") == "capture":
            waiting.add(str((job.get("params") or {}).get("vm") or ""))
    return waiting


def _last_full_utc(vm_dir: Path) -> str:
    from . import chains  # noqa: PLC0415

    if not Path(vm_dir).is_dir():
        return ""   # never captured here

    fulls = [s.created_utc for s in chains.load(vm_dir) if s.is_full and s.created_utc]
    return max(fulls) if fulls else ""


def _newest_run_utc(vm_dir: Path) -> str:
    from . import chains  # noqa: PLC0415

    if not Path(vm_dir).is_dir():
        return ""   # never captured here

    stamps = [s.created_utc for s in chains.load(vm_dir) if s.created_utc]
    return max(stamps) if stamps else ""


def due_jobs(state_dir: Path, root: Path, *, agent: str, now: datetime,
             running_vms: Optional[set] = None) -> List[Dict[str, Any]]:
    """The capture jobs this agent should queue for itself now, as job messages."""
    from .protocol import build_job  # noqa: PLC0415
    from .schedulemath import decide, is_full_run, resolve_timezone  # noqa: PLC0415
    from .util import vm_dir  # noqa: PLC0415
    from .windows import effective_schedule  # noqa: PLC0415

    copy = load(state_dir)
    if copy is None:
        return []
    grace = int(copy.get("grace_seconds") or 0)
    margin = int(copy.get("margin_seconds") or DEFAULT_MARGIN_SECONDS)
    if grace <= margin:
        return []   # no room between waiting for the manager and the deadline
    received = _parse(copy.get("received_utc"))
    stale = received is not None and now - received > timedelta(days=STALE_DAYS)
    jobs_dir = Path(state_dir) / "jobs"
    out = []
    for vm, entry in sorted((copy.get("schedules") or {}).items()):
        if not isinstance(entry, dict) or not int(entry.get("enabled", 1) or 0):
            continue
        # The slot as the manager's scheduler would have fired it: asked at the
        # moment the margin ran out, with no run recorded since.
        probe = now - timedelta(seconds=margin)
        schedule = effective_schedule(dict(entry, vm=vm), copy.get("window"), probe)
        try:
            decision = decide(dict(schedule, last_run_utc=None), probe, grace_seconds=grace - margin)
        except Exception:  # noqa: BLE001 - one unreadable schedule must not stop the rest
            continue
        if decision is None:
            continue
        slot = decision[0]
        if not (slot + timedelta(seconds=margin) <= now < slot + timedelta(seconds=grace)):
            continue
        if vm in (running_vms or set()):
            continue
        made = [j for j in _capture_jobs(jobs_dir, slot - SKEW)
                if str((j.get("params") or {}).get("vm") or "") == vm
                and (_parse(j.get("created_utc")) or slot) >= slot - SKEW]
        if made or vm in _waiting_vms(jobs_dir):
            # Sent for this slot, or an earlier capture of it is still waiting
            # its turn here - the manager does not send a second one then either.
            continue
        held = vm_dir(root, vm)
        newest = _parse(_newest_run_utc(held))
        if newest is not None and newest >= slot - SKEW:
            continue
        tz = resolve_timezone(schedule.get("timezone", ""))
        local = slot.astimezone(tz) if tz is not None else slot.astimezone()
        params: Dict[str, Any] = {"vm": vm, "verify": bool(int(entry.get("verify", 1) or 0)),
                                  "trigger": "schedule"}
        if not entry.get("own_fulls"):
            full = is_full_run(dict(schedule, last_full_utc=_last_full_utc(held) or None), slot, local)
            params["backup_type"] = "full" if full else "incremental"
        if entry.get("disks"):
            params["disks"] = list(entry["disks"])
        if "retention" in entry:
            params["retention"] = entry["retention"]
        note = (f"started by {agent}'s own schedule: the manager sent no capture for the "
                f"{_stamp(slot)} slot within {margin // 60} minutes")
        if stale:
            note += (f"; this schedule copy is from {copy.get('received_utc')}, more than "
                     f"{STALE_DAYS} days old")
        message = build_job(job_id=job_id(vm, slot), agent=agent, kind="capture", params=params,
                            manager=f"{agent} ({ORIGIN})",
                            deadline_utc=_stamp(slot + timedelta(seconds=grace)))
        # Beside the protocol's fields, which a manager's job never carries: what
        # made it, for the slot, and the sentence its result is told with.
        message["job"].update(created_utc=_stamp(slot), origin=ORIGIN, slot_utc=_stamp(slot),
                              note=note)
        out.append(message)
    return out


def next_slot(state_dir: Path, now: datetime) -> Optional[Dict[str, Any]]:
    """The next backup this agent's schedules start, from its copy: {"vm", "slot_utc"},
    or None with no copy or no enabled schedule. The weekly scan of the agent's own
    system (vmbackup-syscan) starts only when it would end before this."""
    from .schedulemath import next_instant  # noqa: PLC0415
    from .windows import effective_schedule  # noqa: PLC0415

    copy = load(state_dir)
    if copy is None:
        return None
    soonest = None
    for vm, entry in sorted((copy.get("schedules") or {}).items()):
        if not isinstance(entry, dict) or not int(entry.get("enabled", 1) or 0):
            continue
        try:
            slot = next_instant(effective_schedule(dict(entry, vm=vm), copy.get("window"), now), now)
        except Exception:  # noqa: BLE001 - one unreadable schedule must not hide the rest
            continue
        if slot is not None and (soonest is None or slot < soonest[1]):
            soonest = (vm, slot)
    return {"vm": soonest[0], "slot_utc": _stamp(soonest[1])} if soonest else None


def covering_run(job: Dict[str, Any], ledger: Dict[str, Any], results_dir: Path,
                 grace_seconds: int) -> Optional[Dict[str, Any]]:
    """For a manager's scheduled capture: the agent's own settled run of the same
    slot, as its result, or None. Same VM, the own job's slot no more than
    :data:`SKEW` after this job was made and this job made within the grace."""
    if str(job.get("kind") or "") != "capture" or str(job.get("id") or "").startswith(ID_PREFIX):
        return None
    params = job.get("params") or {}
    if params.get("trigger") == "hand":
        return None
    vm = str(params.get("vm") or "")
    made = _parse(job.get("created_utc"))
    if not vm or made is None:
        return None
    for own_id, entry in ledger.items():
        if not str(own_id).startswith(ID_PREFIX) or not isinstance(entry, dict):
            continue
        if entry.get("vm") != vm or entry.get("result") != "success":
            continue
        try:
            body = json.loads((Path(results_dir) / f"{own_id}.json").read_text(encoding="utf-8"))
            result = body.get("result") or {}
        except (OSError, ValueError, AttributeError):
            continue
        slot = _parse(result.get("slot_utc"))
        if slot is None or not (slot - SKEW <= made <= slot + timedelta(seconds=grace_seconds)):
            continue
        return {"state": "success",
                "evidence": f"already captured by this agent's own schedule as {own_id}: "
                            f"{result.get('evidence') or ''}".rstrip(": "),
                "detail": "not run again", "metrics": dict(result.get("metrics") or {},
                                                           covered_by=own_id)}
    return None


__all__ = ["COPY_NAME", "ID_PREFIX", "ORIGIN", "covering_run", "due_jobs", "job_id", "load", "store"]
