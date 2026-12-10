"""One definition of "is this VM protected?".

`/monitor` and the notification digest both need to know which VMs are overdue,
which have never been backed up, and which failed last. Computing that twice
would guarantee the two eventually disagree, and a digest that contradicts the
dashboard is worse than no digest at all — the operator stops believing both.

So the per-VM arithmetic lives here, and the two callers only decide how to
present it. This is the same reason `restore.verify_image` delegates to
`verify.digest_status` and the scrub reuses the scheduler's primitives.
"""

from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Collection, Dict, List, Optional, Tuple

from . import hosthealth, syscan
from .config import Config
from .db import Database
from .outcome import capture_outcome
from .windows import effective_schedule
from .protocol import (
    AGENT_ACTIVE,
    AGENT_DEGRADED,
    AGENT_DRAINING,
    AGENT_FROZEN,
    AGENT_PENDING,
    AGENT_RETIRED,
    AGENT_STALE,
    JOB_KINDS,
    agent_accepts_work,
    agent_state,
    declared_kinds,
    supports,
    uninterpretable_kinds,
    version_note,
)
from .schedulemath import OVERDUE_GRACE_SECONDS
from .scheduler import (
    ScheduleError,
    _parse_iso as parse_iso,
    latest_slot,
    next_instant,
    parse_days,
    schedule_gap_seconds,
)
from .scrub import scrub_problem_vms, scrub_state
from .util import age_seconds, to_iso, utcnow



def first_expected_run(
    schedule: Dict[str, Any],
    *,
    grace_seconds: int,
) -> Optional[datetime]:
    """When this schedule's *first* run is expected, given when it was created.

    A schedule is not late until it has had a chance to fire. Without this a VM
    that is given a 02:00 daily schedule at 10:00 alarms immediately — for a run
    that is not due until tomorrow — and the first thing an operator learns about
    the monitoring is that it cries wolf.

    The answer deliberately mirrors :func:`vmbackup.scheduler.decide`, including
    its grace window, so the two cannot disagree about whether a run is owed:

    * if the slot on the creation day was recent enough that the scheduler would
      still fire it, that slot is the first expected run;
    * otherwise it is the next slot after creation.

    So a daily 02:00 schedule created at 03:00 is expected to run that same day
    (the scheduler fires it inside its 6-hour grace), while one created at 10:00
    is expected tomorrow — which is exactly what the scheduler does.
    """
    created = parse_iso(schedule.get("created_utc"))
    if created is None:
        return None

    try:
        slot = latest_slot(
            time_of_day=schedule.get("time_of_day", "02:00"),
            days=schedule.get("days"),
            timezone_name=schedule.get("timezone", "") or "",
            now=created,
        )
    except ScheduleError:
        return None

    if slot is not None:
        late = (created - slot).total_seconds()
        if grace_seconds <= 0 or late <= grace_seconds:
            return slot

    try:
        return next_instant(schedule, created)
    except ScheduleError:
        return None


def vm_health(
    config: Config,
    database: Database,
    *,
    now_epoch: Optional[float] = None,
    scrub: Optional[Dict[str, Any]] = None,
    orphans: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Per-VM protection state, newest information per VM, sorted by name.

    ``scrub`` and ``orphans`` may be passed in when the caller has already
    computed them, so a single ``/monitor`` request does not read the same tables
    twice.
    """
    moment = utcnow() if now_epoch is None else datetime.fromtimestamp(
        now_epoch, tz=timezone.utc
    )
    now = moment.timestamp()

    if scrub is None:
        scrub = scrub_state(config, database)
    scrub_by_vm = scrub_problem_vms(scrub)

    if orphans is None:
        orphans = orphan_state(database, now_epoch=now)
    orphans_by_vm = {
        str(row["name"]): row for row in orphans.get("vms") or []
    }

    health = database.backup_health()
    schedules = {row["vm"]: row for row in database.list_schedules()}
    from . import lifecycle  # noqa: PLC0415

    # A VM whose agent's site is frozen is not watched: never overdue, never failed.
    held = lifecycle.declared(database)

    # Each agent's report, read once per call, by agent name: its per-VM records
    # and the moment the agent wrote it.
    agent_cache: Dict[str, Tuple[Dict[str, Dict[str, Any]], str]] = {}

    def agent_report(agent: str) -> Tuple[Dict[str, Dict[str, Any]], str]:
        if agent not in agent_cache:
            row = database.get_site(agent) or {}
            payload = _json_object(row.get("payload"))
            agent_cache[agent] = (
                {str(record.get("name") or ""): record
                 for record in site_vm_records(row.get("payload"))},
                str(payload.get("generated_utc") or row.get("last_report_utc") or ""),
            )
        return agent_cache[agent]

    vms: List[Dict[str, Any]] = []
    for name in sorted(health):
        entry = health[name]
        last = entry["last"] or {}
        # A backup whose images were handed to a site counts as a success here:
        # the VM *was* protected on that date and the bytes still exist, so
        # treating it as never-backed-up would raise the loudest alarm the estate
        # has about a machine that is, in fact, backed up. `transferred_to` says
        # who holds it, and the schedule's lateness still measures from that date.
        transferred = entry.get("transferred") or {}
        success = entry["last_success"] or transferred or {}
        schedule = schedules.get(name) or {}
        agent = str(schedule.get("agent") or "").strip()
        # What the newest successful capture skipped, and what it only noted.
        outcome: Dict[str, List[str]] = {"skipped": [], "notes": []}
        outcome_job = ""
        if agent:
            # This VM is captured by an agent, so its protection is what that
            # agent reports holding — the newest run in its report — and not
            # this appliance's own history, which stops the day the schedule
            # moved. Lateness is still judged here, against the schedule the
            # manager keeps: the agent does not know when it is meant to run.
            records, reported_utc = agent_report(agent)
            record = records.get(name) or {}
            newest = str(record.get("newest_utc") or "") or None
            # A capture the agent finished after its last report is not in that
            # report yet; its job result says it succeeded. Counted only until a
            # report written after it arrives — from then on the report is the
            # truth, so a run pruned or lost since cannot keep a VM "protected".
            capture = database.latest_capture_success(agent, name) or {}
            outcome = capture_outcome(capture.get("metrics"))
            outcome_job = str(capture.get("id") or "")
            finished = str(capture.get("finished_utc") or "")
            if finished and finished > reported_utc and finished > (newest or ""):
                newest = finished
            status = schedule.get("last_status")
            error = None
            if status == "failed":
                attempt = database.get_dispatch(str(schedule.get("last_job_id") or "")) or {}
                # Why it failed is in the agent's result, not in any job here.
                error = str(attempt.get("detail") or attempt.get("error") or "") or None
                # A backup that succeeded after the failed attempt (one sent by hand
                # once the cause was fixed) is the machine's state now: the failure
                # is history, and an alarm about it would be a stale one.
                tried = str(attempt.get("created_utc") or schedule.get("last_run_utc") or "")
                if newest and tried and newest > tried:
                    status, error = "success", None
            last = {"status": status,
                    "error": error,
                    "finished_utc": newest,
                    # The agent keeps the definition beside each run; the
                    # manager has no other evidence and does not invent a fault.
                    "vm_config_status": "success" if newest else None}
            success = {"finished_utc": newest} if newest else {}
        gap = schedule_gap_seconds(parse_days(schedule.get("days")))

        last_utc = last.get("finished_utc") or last.get("created_utc")
        success_utc = success.get("finished_utc") or success.get("created_utc")

        success_age = age_seconds(success_utc, now)
        frozen_site = agent if agent in held else ""
        scheduled = bool(schedule) and bool(schedule.get("enabled", 1)) and not frozen_site
        deadline = (gap + OVERDUE_GRACE_SECONDS) if gap else 0
        never = success_utc is None
        # Whether the newest backup captured the machine's definition, named once
        # so the boolean and the conclusion below cannot drift apart.
        definition_ok = last.get("vm_config_status") == "success"

        # When the first run is expected. None means "no run is foreseeable",
        # which is treated as "nothing to be late for" rather than as a fault:
        # a schedule with no usable days never fires, so a missing backup is
        # expected rather than overdue.
        first_due = (
            first_expected_run(
                # When its site decides when it is queued, the first run is then.
                effective_schedule(schedule, database.get_site_window(agent) if agent else None,
                                   moment),
                grace_seconds=config.scheduler.grace_seconds
            )
            if scheduled
            else None
        )
        #: The schedule exists but has not yet had a chance to run.
        awaiting_first = bool(scheduled and never and (first_due is None or moment < first_due))

        if never:
            # Lateness for a first backup is measured from the first *expected*
            # run, not from the beginning of time. Using a schedule gap here
            # would mark a fresh schedule overdue before its first slot.
            overdue = bool(
                scheduled
                and not awaiting_first
                and first_due is not None
                and now > first_due.timestamp() + OVERDUE_GRACE_SECONDS
            )
        else:
            overdue = bool(scheduled and deadline and success_age > deadline)

        # Whether the newest held backup can actually be restored from disk, and
        # the newest point that can. "success" in the job table is not the same
        # claim (measured 2026-10-01: two VMs showed success with nothing
        # restorable behind it).
        restore = database.restorability(name) if not agent else {
            # The agent's own verify and boot check answer this, in its report.
            "restorable": None, "problem": "", "restorable_point_utc": None,
            "restorable_job_id": None, "newest_job_id": None,
        }

        vms.append(
            {
                "name": name,
                #: The agent that captures this VM, or "" for this appliance.
                "agent": agent,
                "last_backup_utc": last_utc,
                "last_status": last.get("status"),
                "last_backup_type": last.get("backup_type"),
                "last_error": last.get("error"),
                "last_age_seconds": age_seconds(last_utc, now),
                "last_success_utc": success_utc,
                "last_success_age_seconds": success_age,
                "vm_config_status": last.get("vm_config_status"),
                #: The site holding this VM's newest backup, when the appliance
                #: handed the images over rather than losing them. None means the
                #: appliance still holds them (or never had them).
                "transferred_to": str(transferred.get("transferred_to") or ""),
                "transferred_utc": transferred.get("transferred_utc"),
                "schedule_enabled": scheduled,
                #: How long this VM may legitimately be silent. A daily schedule
                #: is 86400; Mon/Wed/Fri is 259200.
                "max_gap_seconds": gap,
                "deadline_seconds": deadline,
                # When this VM's schedule was created, and when its first run is
                # therefore expected. Exposed so an operator (and a trigger) can
                # see *why* a never-backed-up VM is not being alarmed about yet.
                "schedule_created_utc": schedule.get("created_utc") if scheduled else None,
                "first_expected_run_utc": (
                    to_iso(first_due) if first_due is not None else None
                ),
                # How many of this VM's stored images failed the last completed
                # integrity scrub. 0 when there has not been one, so the per-VM
                # monitoring item is never unsupported.
                "scrub_problem_images": scrub_by_vm.get(name, 0),
                # The signals a trigger needs, reduced to booleans so that no
                # template has to cope with a missing value.
                "never_backed_up": never,
                #: 1 while the schedule is still waiting for its first run, so a
                #: trigger can require that the chance has actually arrived.
                "awaiting_first_run": awaiting_first,
                "overdue": overdue,
                "last_failed": last.get("status") == "failed" and not frozen_site,
                #: The frozen (or retired) site this VM's agent belongs to, or "".
                "site_frozen": frozen_site,
                #: The newest successful capture *succeeded, but skipped
                #: something* - a disk, a mount, a dump, a volume the agent names.
                #: Lists are always present (empty), so no item reads a missing value.
                "skipped_something": bool(outcome["skipped"]) and not frozen_site,
                "last_skipped": outcome["skipped"],
                #: What that capture only noted (a live copy, a restore limitation):
                #: shown, never alarmed.
                "last_notes": outcome["notes"],
                "last_capture_job_id": outcome_job,
                "definition_ok": definition_ok,
                "scheduled": scheduled,
                #: The two *conclusions* a trigger would otherwise have to reach
                #: by combining several items. Zabbix collects each field as its
                #: own dependent item, so a trigger that ANDs them can be
                #: evaluated while one of them still holds the previous poll's
                #: value — and it fires on that mixture. It did: a schedule
                #: created at 00:58 raised "scheduled but never backed up" at
                #: 00:59 and cleared itself a minute later, because
                #: `awaiting_first_run` had not been refreshed yet in the poll
                #: where `scheduled` first read 1. Deciding here leaves each
                #: trigger one value that cannot disagree with itself.
                "unprotected": bool(scheduled and never and not awaiting_first),
                "definition_missing": bool(not never and not definition_ok),
                #: True/False whether the newest held backup restores from what is
                #: on disk; None when it does not apply (never backed up, or the
                #: backups were handed to a site).
                "restorable": restore["restorable"],
                "restore_problem": restore["problem"],
                #: The newest point that *can* be restored — often the answer an
                #: operator needs when the newest one cannot.
                "restorable_point_utc": restore["restorable_point_utc"],
                "restorable_job_id": restore["restorable_job_id"],
                "newest_held_job_id": restore["newest_job_id"],
                #: The alarm: a scheduled VM whose newest backup cannot be restored.
                "no_restorable_backup": bool(scheduled and restore["restorable"] is False),
                # A temporary snapshot this appliance left on the VM, which
                # will make the next run refuse to start. Recorded when it was
                # left, not discovered when a run trips over it, and 0/0 rather
                # than null when there is none, because a JSONPath that finds
                # nothing leaves a monitoring item on its previous value.
                "orphan_snapshot": 1 if name in orphans_by_vm else 0,
                "orphan_snapshot_name": (
                    str(orphans_by_vm.get(name, {}).get("snapshot") or "")
                ),
                "orphan_snapshot_age_seconds": int(
                    orphans_by_vm.get(name, {}).get("age_seconds") or 0
                ),
            }
        )

    return vms


def orphan_state(
    database: Database, *, now_epoch: Optional[float] = None
) -> Dict[str, Any]:
    """Leftover backup snapshots, as monitoring needs to see them.

    Read from the database rather than from vSphere, deliberately: the engine
    records a leftover the moment it fails to remove one, and a refusal records
    the one it tripped over — so this is reportable even when vSphere is the
    thing that is broken, which is exactly when somebody wants to know.

    ``age_seconds`` is measured from ``first_seen_utc``: a snapshot noticed a
    minute ago may be a run that is still finishing, and one noticed a day ago is
    why tonight's backup will fail. Every field is present, and the counts are
    numbers, so a trigger never has to interpret a missing value.
    """
    moment = time.time() if now_epoch is None else now_epoch
    rows = database.list_orphan_snapshots()

    vms: List[Dict[str, Any]] = []
    oldest = 0
    for row in rows:
        first = row.get("first_seen_utc")
        age = age_seconds(first, moment) or 0
        oldest = max(oldest, age)
        vms.append(
            {
                "name": str(row.get("vm") or ""),
                "snapshot": str(row.get("snapshot") or ""),
                "first_seen_utc": first,
                "last_seen_utc": row.get("last_seen_utc"),
                "source": str(row.get("source") or ""),
                "age_seconds": int(age),
            }
        )

    return {
        "count": len(vms),
        "oldest_age_seconds": int(oldest),
        "vms": vms,
    }


def health_summary(vms: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The repository-wide counters derived from :func:`vm_health`.

    One number per alarm, so a trigger never has to iterate.
    """
    return {
        "vms_total": len(vms),
        "vms_scheduled": sum(1 for vm in vms if vm["scheduled"]),
        "vms_overdue": sum(1 for vm in vms if vm["overdue"]),
        "vms_never_backed_up": sum(1 for vm in vms if vm["never_backed_up"]),
        #: Scheduled, never backed up, and the first run is not due yet. Counted
        #: so the *fact* stays visible while nothing is alarmed about.
        "vms_awaiting_first_run": sum(1 for vm in vms if vm["awaiting_first_run"]),
        "vms_last_failed": sum(1 for vm in vms if vm["last_failed"]),
        "vms_skipped_something": sum(1 for vm in vms if vm.get("skipped_something")),
        "vms_definition_missing": sum(1 for vm in vms if vm.get("definition_missing")),
        "vms_scrub_problems": sum(1 for vm in vms if vm["scrub_problem_images"]),
        "vms_unrestorable": sum(1 for vm in vms if vm.get("no_restorable_backup")),
        "oldest_success_age_seconds": max(
            (
                vm["last_success_age_seconds"]
                for vm in vms
                if vm["last_success_age_seconds"] is not None
            ),
            default=None,
        ),
    }


def protection_problems(vms: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """The VMs a digest should actually name, grouped by why.

    A digest that says only "1 VM is overdue" makes the reader open the UI.
    Naming the VM is the difference between a notification and a reminder to go
    and look for yourself.
    """
    return {
        "overdue": [vm for vm in vms if vm["overdue"]],
        "never_backed_up": [
            vm
            for vm in vms
            if vm["never_backed_up"] and vm["scheduled"] and not vm["awaiting_first_run"]
        ],
        "last_failed": [vm for vm in vms if vm["last_failed"]],
        "skipped": [vm for vm in vms if vm.get("skipped_something")],
        # The per-VM conclusion, so a VM whose only job was cancelled - never
        # backed up - is not reported as "backed up without its definition".
        "definition_missing": [vm for vm in vms if vm.get("definition_missing")],
        "scrub_problem_images": [vm for vm in vms if vm["scrub_problem_images"]],
        "unrestorable": [vm for vm in vms if vm.get("no_restorable_backup")],
    }


def has_problems(problems: Dict[str, List[Dict[str, Any]]]) -> bool:
    return any(entries for entries in problems.values())


__all__ = [
    "OVERDUE_GRACE_SECONDS",
    "scrub_problem",
    "site_problems",
    "site_scrub",
    "has_problems",
    "health_summary",
    "protection_problems",
    "vm_health",
]


#: A site that has not reported for this long is stale. Agents write a report
#: every 15 minutes (their intake timer) and the manager fetches it as often, so
#: three hours is a dozen missed reports — and still longer than any single
#: intake pass here, which on a Hyper-V site includes the capture it is taking.
#: It was 36 hours while sites reported once a day; with 15-minute reports that
#: let an agent that died at 03:00 go unnoticed until the next afternoon. A
#: *site* going quiet is precisely what a central view exists to notice, because
#: nobody there is watching this appliance.
SITE_STALE_SECONDS = 3 * 3600

#: Sentinels for a site report that carries no boot-check block at all — an agent
#: older than the feature. `-1` means "this site does not report it", which is a
#: different fact from `0` ("it reports, and none failed") and must not be shown
#: as one: a central view claiming every image is proved to boot, on the strength
#: of a site that never told it, is exactly the silent lie this codebase refuses.
_ABSENT = -1

_BOOTCHECK_KEYS = ("never", "passed", "failed", "inconclusive", "unprovable",
                   "checked", "unproved_newest")


def site_bootchecks(payload: Any) -> Dict[str, Any]:
    """The site's own boot-check tally, and the verdicts it reports per VM.

    The tally alone answers "is anything at that site proved to boot"; the VMs
    answer "which ones, and what was the evidence" — and the second question is
    the one an operator asks next, twice over: once about an image that was
    checked and failed, and once about an image that is stored and has never been
    checked at all. The site's report carries both per VM (``vms_detail``), so
    this reads them the way it reads the tally: a block that cannot be read is
    unknown rather than a crash.
    """
    absent: Dict[str, Any] = {key: _ABSENT for key in _BOOTCHECK_KEYS}
    absent["no_known_good"] = _ABSENT
    absent["vms"] = []
    if not isinstance(payload, str) or not payload:
        return absent
    try:
        report = json.loads(payload)
    except ValueError:
        return absent
    block = report.get("bootchecks") if isinstance(report, dict) else None
    if not isinstance(block, dict):
        return absent
    try:
        # The report arrived over the network from a machine this appliance does
        # not administer, so a block it cannot read is unknown rather than a
        # crash in /monitor.
        tally = {key: int(block.get(key) or 0) for key in _BOOTCHECK_KEYS}
        # G3's count arrived later than the rest. An agent that boot-checks and
        # does not send it is older than it: unknown, not "every machine has a
        # proved backup". Where nothing is boot-checked there is nothing to lose.
        from .siteboot import BOOT_CHECKED_KINDS  # noqa: PLC0415

        if "no_known_good" in block:
            tally["no_known_good"] = int(block.get("no_known_good") or 0)
        else:
            tally["no_known_good"] = (_ABSENT if str(report.get("hypervisor") or "") in BOOT_CHECKED_KINDS
                                      else 0)
    except (TypeError, ValueError):
        return absent

    verdicts: List[Dict[str, Any]] = []
    for vm in report.get("vms_detail") or []:
        if not isinstance(vm, dict):
            continue
        verdict = vm.get("bootcheck")
        if not isinstance(verdict, dict):
            continue
        name = str(vm.get("name") or "")
        if not name:
            continue
        age = verdict.get("age_seconds")
        verdicts.append(
            {
                "name": name,
                "status": str(verdict.get("status") or ""),
                "checked_utc": str(verdict.get("checked_utc") or ""),
                # -1 rather than null, so a monitoring item that reads it is never
                # left on its previous value.
                "age_seconds": int(age) if isinstance(age, int) else -1,
                "evidence": str(verdict.get("evidence") or ""),
                # The strict one: whether the image the site is *holding* has been
                # booted. A verdict on identical bytes counts, because it is the
                # same image; a capture since the last check does not, and saying
                # so is the difference between "it boots" and "something it once
                # held booted".
                "proves_held_image": bool(verdict.get("proves_held_image")),
                "is_newest_run": bool(verdict.get("is_newest_run")),
                "run": str(verdict.get("run") or ""),
                # Its throwaway VM was left on the hypervisor for inspection.
                "kept": bool(verdict.get("kept")),
                # The newest held run proved to boot, "" when none is; None
                # when the agent does not say (older than the field).
                "last_known_good": (str((vm.get("last_known_good") or {}).get("run") or "")
                                    if isinstance(vm.get("last_known_good"), dict) else None),
            }
        )
    tally["vms"] = verdicts
    return tally


#: A site's agent proves each new image on its own timer, within a day of the
#: capture. A VM whose held image is not proved and whose last check is older
#: than this has stopped being proved: checks refused or not run, every night.
BOOTCHECK_STALL_DAYS = 3


def stalled_bootchecks(verdicts: List[Dict[str, Any]], now: datetime,
                       days: int = BOOTCHECK_STALL_DAYS) -> List[str]:
    """The VMs whose newest backups have gone unproved for ``days``: proved once,
    not since, though newer backups came. Found 2026-11-25: a site's checks were
    refused for three weeks (its folder on vCenter gone) and nothing said so, as
    the old proofs were not yet a month old. A VM never checked, one no check can
    prove, and one that failed are left to their own signals."""
    limit = now - timedelta(days=days)
    stalled = []
    for verdict in verdicts or []:
        if verdict.get("proves_held_image") or verdict.get("status") not in ("passed", "inconclusive"):
            continue
        try:
            checked = datetime.strptime(str(verdict.get("checked_utc")), "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=timezone.utc)
        except ValueError:
            continue
        if checked < limit:
            stalled.append(str(verdict.get("name")))
    return sorted(stalled)


def site_inventory(payload: Any) -> Optional[Dict[str, Any]]:
    """The VMs the agent's hypervisor holds, as its report lists them.

    ``None`` when the report has no inventory (an agent older than the field):
    that is "not said", and the page must not present it as an empty hypervisor.
    """
    if not isinstance(payload, str) or not payload:
        return None
    try:
        report = json.loads(payload)
    except ValueError:
        return None
    block = report.get("inventory") if isinstance(report, dict) else None
    if not isinstance(block, dict):
        return None
    vms = []
    for vm in block.get("vms") or []:
        if not isinstance(vm, dict):
            continue
        name = str(vm.get("name") or "")
        ident = str(vm.get("id") or "")
        if name or ident:
            vms.append({"name": name or ident, "id": ident,
                        "power_state": str(vm.get("power_state") or "")})
    return {"vms": vms, "error": str(block.get("error") or ""),
            "listed_utc": str(block.get("listed_utc") or "")}


def inventory_problem(inventory: Optional[Dict[str, Any]], held: int, hypervisor: str = "") -> str:
    """What is wrong with what the agent's hypervisor shows it ("" when nothing).

    After the 2026-11-03 outage vCenter's inventory was rebuilt and the site's
    account lost its role on the datacenter: it saw no VMs at all, and six
    captures failed one by one with "VM not found" while every name was right.
    A listing that is empty while the site holds backups, or that failed, says so
    once, with the likely cause. A listing that only lacks some held machines is
    normal (a Windows site's computers are not all in it) and is not judged here;
    an agent older than the listing (``None``) is not checked."""
    if not inventory or held <= 0:
        return ""
    error = str(inventory.get("error") or "").strip()
    if error:
        return f"could not list its hypervisor's machines: {error}"[:300]
    if inventory.get("vms"):
        return ""
    why = (" - on vSphere, the agent's account has likely lost its role on the datacenter"
           if hypervisor == "vmware" else " - the agent's access to its hypervisor has likely changed")
    return (f"its hypervisor shows the agent no machines at all, while the site holds backups of {held}{why}; "
            "every capture will fail with \"not found\"")


def open_renames(database: Any, site: str, payload: Any, report_utc: str) -> List[Dict[str, Any]]:
    """:func:`site_renames` less those already followed, or being followed, since
    the report was written: a ``rename`` job for the same old and new name sent
    after it, not failed or expired. The report says what the agent saw when it
    wrote it, so for up to one report interval after a follow it still shows the
    rename, and the page offered to follow it again (2026-10-28, a1-test)."""
    renames = site_renames(payload)
    if not renames or not report_utc or database is None:
        return renames
    followed = set()
    for row in database.dispatches_since(site, "rename", since_utc=report_utc):
        if str(row.get("state") or "") in ("failed", "expired", "cancelled", "lost"):
            continue
        try:
            params = (json.loads(row.get("payload") or "{}").get("job") or {}).get("params") or {}
        except (ValueError, AttributeError):
            continue
        followed.add((str(params.get("vm") or ""), str(params.get("new_name") or "")))
    return [r for r in renames if (r["old"], r["new"]) not in followed]


def site_renames(payload: Any) -> List[Dict[str, Any]]:
    """VMs this site holds backups of under a name its hypervisor no longer has,
    whose recorded ID it now lists under another name: renamed.

    Read from one report: each held VM's ``vm_id`` (the vSphere MoRef, Hyper-V VM
    Id or libvirt UUID its captures recorded) against the inventory's ``id``.
    Where a platform's id *is* the name - a Docker project, a Windows computer,
    a libvirt agent older than its UUID listing - a rename changes both and
    nothing matches, so it is never mistaken for one. A listing that failed or
    is absent says nothing, and neither does this.

    ``new_held`` is True when the new name already has backups of its own
    (someone scheduled it under the new name): following the rename then has
    two histories to join, not one to move.
    """
    if not isinstance(payload, str) or not payload:
        return []
    try:
        report = json.loads(payload)
    except ValueError:
        return []
    if not isinstance(report, dict):
        return []
    block = report.get("inventory")
    if not isinstance(block, dict) or block.get("error"):
        return []
    listed = [vm for vm in block.get("vms") or [] if isinstance(vm, dict)]
    names = {str(vm.get("name") or "") for vm in listed}
    by_id: Dict[str, str] = {}
    for vm in listed:
        ident, name = str(vm.get("id") or ""), str(vm.get("name") or "")
        if ident and name and ident != name:
            by_id[ident] = name
    held = [vm for vm in report.get("vms_detail") or [] if isinstance(vm, dict)]
    held_names = {str(vm.get("name") or "") for vm in held}
    renames: List[Dict[str, Any]] = []
    for vm in held:
        old, ident = str(vm.get("name") or ""), str(vm.get("vm_id") or "")
        if not old or not ident or ident == old or old in names:
            continue
        new = by_id.get(ident)
        if new and new != old:
            renames.append({"old": old, "new": new, "id": ident,
                            "folder": str(vm.get("folder") or old),
                            "new_held": new in held_names})
    return sorted(renames, key=lambda r: r["old"].lower())


def site_vm_schedules(payload: Any) -> List[Dict[str, Any]]:
    """The schedules an agent keeps *itself*, one per VM, as its report states them.

    Most agents keep none — the manager holds the schedule and sends the capture —
    but a Hyper-V agent fires its own host push from ``site-schedule.py``, and
    those schedules exist nowhere else. They are listed so an operator sees every
    schedule in one place; they are the agent's, so nothing here edits them.
    Only entries the agent marks as scheduled are returned.
    """
    if not isinstance(payload, str) or not payload:
        return []
    try:
        report = json.loads(payload)
    except ValueError:
        return []
    if not isinstance(report, dict):
        return []
    entries: List[Dict[str, Any]] = []
    for vm in report.get("vms_detail") or []:
        if not isinstance(vm, dict):
            continue
        schedule = vm.get("schedule") if isinstance(vm.get("schedule"), dict) else {}
        if not schedule.get("scheduled"):
            continue
        entries.append({
            "vm": str(vm.get("name") or ""),
            "enabled": bool(schedule.get("enabled", True)),
            "time_of_day": str(schedule.get("time_of_day") or ""),
            # A list, as the manager's own schedules carry it; the agent writes CSV.
            "days": [day.strip() for day in str(schedule.get("days") or "").split(",")
                     if day.strip()],
            "timezone": str(schedule.get("timezone") or ""),
            "next_due_utc": str(schedule.get("next_due_utc") or ""),
            "last_success_utc": str(schedule.get("last_success_utc") or ""),
            "overdue": bool(schedule.get("overdue")),
            "never": bool(schedule.get("never")),
            "last_attempt_state": str(schedule.get("last_attempt_state") or ""),
            "last_attempt_detail": str(schedule.get("last_attempt_detail") or "").strip(),
            "last_attempt_utc": str(schedule.get("last_attempt_utc") or ""),
            "last_attempt_finished_utc": str(schedule.get("last_attempt_finished_utc") or ""),
            **_full_pattern(vm),
        })
    return [entry for entry in entries if entry["vm"]]


def _full_pattern(vm: Dict[str, Any]) -> Dict[str, Any]:
    """What the VM's held backups show about fulls, since an agent-kept schedule
    does not say: ``incrementals`` (more runs held than fulls), ``every_full`` (every
    one of at least two is a full) or ``unknown``, and the newest full's date. Found
    2026-11-27: the page said "each capture is a full" for every such schedule, true
    of a Docker project and false of a VMware or Hyper-V site's incrementals."""
    fulls = [f for f in vm.get("fulls") or [] if isinstance(f, (list, tuple)) and f]
    try:
        runs = int(vm.get("runs") or 0)
    except (TypeError, ValueError):
        runs = 0
    if runs > len(fulls) and fulls:
        pattern = "incrementals"
    elif runs >= 2 and runs == len(fulls):
        pattern = "every_full"
    else:
        pattern = "unknown"
    return {"full_pattern": pattern, "last_full_utc": max((str(f[0]) for f in fulls), default="")}


def _plus_days(stamp: str, days: int) -> str:
    try:
        moment = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return ""
    return (moment + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def assurance(vm: Dict[str, Any], facts: Dict[str, Any], *, scanned_here: bool, offsite_here: bool,
              booted_here: bool = True) -> Dict[str, Any]:
    """One colour for a VM's backups: *green* when every fact
    that applies was established and passed, *yellow* when none failed but some are
    not established yet, *grey* when none failed and none is established yet (nothing
    is known), *red* when one failed. Scanning applies only where a desk
    scans the site, the offsite copy only where the site copies offsite, and the boot
    check and the backup kept as proved good only where the site's kind is proved by
    booting (not a Docker project or a computer); a check that failed counts anywhere."""
    boot = str((vm.get("bootcheck") or {}).get("status") or "")
    proves = bool((vm.get("bootcheck") or {}).get("proves_held_image"))
    failed: List[str] = []
    missing: List[str] = []
    if boot == "failed":
        failed.append("did not boot")
    elif booted_here and not (boot == "passed" and proves):
        missing.append("newest backup not booted yet" if boot == "passed"
                       else "not booted yet" if boot in ("", "never") else f"boot check {boot}")
    scan = facts.get("scan")
    if scan and scan.get("verdict") == "infected":
        failed.append("infected")
    elif scanned_here and not (scan and scan.get("verdict") == "clean" and scan.get("newest")):
        missing.append("not scanned yet" if not scan
                       else "newest backup not scanned yet" if scan.get("verdict") == "clean"
                       else f"scan {scan.get('verdict')}")
    reread = facts.get("reread")
    if reread and reread.get("state") == "bad":
        failed.append("failed its re-read")
    elif not reread:
        missing.append("not re-read yet")
    elif not reread.get("newest"):
        missing.append("newest backup not re-read yet")
    offsite = facts.get("offsite")
    if offsite_here and not offsite:
        missing.append("not copied offsite yet")
    elif offsite_here and not offsite.get("newest"):
        missing.append("newest backup not copied offsite yet")
    if booted_here and not facts.get("kept"):
        missing.append("none kept as proved good yet")
    established = ((boot == "passed" and proves) or bool(scan and scan.get("verdict") == "clean")
                   or bool(reread and reread.get("state") == "ok") or bool(offsite)
                   or bool(facts.get("kept")))
    level = "red" if failed else "green" if not missing else "yellow" if established else "grey"
    return {"level": level, "failed": failed, "missing": missing}


def vm_facts(vm: Dict[str, Any], report: Dict[str, Any], *, scans: Optional[Dict[str, Any]] = None,
             lock_days: Optional[int] = None, offsite_here: bool = False) -> Dict[str, Any]:
    from .siteboot import BOOT_CHECKED_KINDS  # noqa: PLC0415

    """What is known about one VM's backups beyond the boot check, for the Repository
    page's *Proved* column: its malware scan, the integrity sweep's re-read, its
    newest offsite copy and the backup retention keeps. Each part is ``None`` where
    nothing is known, never a guess: an unknown is shown as unknown."""
    name, newest_run = str(vm.get("name") or ""), str((vm.get("bootcheck") or {}).get("run") or "")
    scan = (scans or {}).get(name)
    scrub = report.get("scrub") if isinstance(report.get("scrub"), dict) else {}
    folder = str(vm.get("folder") or "")
    bad = [p for p in scrub.get("problems") or [] if isinstance(p, dict) and folder and p.get("vm") == folder]
    offsite = (report.get("offsite") or {}).get(name) if isinstance(report.get("offsite"), dict) else None
    kept = vm.get("last_known_good") if isinstance(vm.get("last_known_good"), dict) else {}
    facts = {
        "scan": {"verdict": str(scan.get("verdict") or ""), "run": str(scan.get("run") or ""),
                 "scanned_utc": str(scan.get("scanned_utc") or ""), "detail": str(scan.get("detail") or ""),
                 "newest": bool(newest_run) and str(scan.get("run") or "") == newest_run}
        if isinstance(scan, dict) else None,
        # A sweep covers the backups there when it starts: one taken later is not re-read yet.
        "reread": ({"state": "bad" if bad else "ok", "finished_utc": str(scrub.get("finished_utc") or ""),
                    "detail": str(bad[0].get("detail") or "") if bad else "",
                    "newest": str(scrub.get("started_utc") or "") >= str(vm.get("newest_utc") or "~")}
                   if scrub.get("finished_utc") and scrub.get("state") == "done" else None),
        # The newest copy offsite may be of an older backup than the newest one here.
        "offsite": ({"run": str(offsite.get("run") or ""), "copied_utc": str(offsite.get("copied_utc") or ""),
                     "locked_until": _plus_days(str(offsite.get("copied_utc") or ""), lock_days)
                     if lock_days else "",
                     "newest": bool(newest_run) and str(offsite.get("run") or "") == newest_run}
                    if isinstance(offsite, dict) and offsite.get("copied_utc") else None),
        "kept": ({"run": str(kept.get("run") or ""), "created_utc": str(kept.get("created_utc") or ""),
                  "proof": str(kept.get("proof") or "")} if kept.get("run") else None),
    }
    facts["assurance"] = assurance(vm, facts, scanned_here=bool(scans), offsite_here=offsite_here,
                                   booted_here=str(report.get("hypervisor") or "") in BOOT_CHECKED_KINDS)
    return facts


def site_vm_records(payload: Any, *, scans: Optional[Dict[str, Any]] = None,
                    lock_days: Optional[int] = None, offsite_here: bool = False) -> List[Dict[str, Any]]:
    """The backup records a site reports per VM: what it holds, not just how much.

    The Repository page groups its records by the machine that holds them, and for
    a site the appliance holds no runs of its own — everything it knows arrives in
    the report. This is that half: one entry per VM with the run count, the space
    it occupies, its newest run and digest, and whether that run's image is the one
    proved to boot. The per-run history is *not* here, because a site does not send
    it; the page says so rather than implying a list it does not have.
    """
    if not isinstance(payload, str) or not payload:
        return []
    try:
        report = json.loads(payload)
    except ValueError:
        return []
    if not isinstance(report, dict):
        return []
    records: List[Dict[str, Any]] = []
    seen = set()
    for vm in report.get("vms_detail") or []:
        if not isinstance(vm, dict):
            continue
        name = str(vm.get("name") or "")
        if not name or name in seen:
            continue
        seen.add(name)
        verdict = vm.get("bootcheck") if isinstance(vm.get("bootcheck"), dict) else {}
        schedule = vm.get("schedule") if isinstance(vm.get("schedule"), dict) else {}
        records.append(
            {
                "name": name,
                "runs": int(vm.get("runs") or 0),
                "stored_bytes": int(vm.get("stored_bytes") or 0),
                "newest_utc": str(vm.get("newest_utc") or ""),
                "newest_digest": str(vm.get("newest_digest") or ""),
                "checkpoint_type": str(vm.get("checkpoint_type") or ""),
                "boot_status": str(verdict.get("status") or ""),
                "proves_held_image": bool(verdict.get("proves_held_image")),
                "overdue": bool(schedule.get("overdue")),
                "never_captured": bool(schedule.get("never")),
                "facts": vm_facts(vm, report, scans=scans, lock_days=lock_days, offsite_here=offsite_here),
            }
        )
    return records


def site_vm_names(payload: Any) -> List[str]:
    """The VMs a site's report says it holds images for, in the order it listed them.

    Read from ``vms_detail``, which is the report's own inventory — every VM it
    holds, not only the ones with something wrong. That matters for anything that
    offers to *act* on a site's VM (asking the agent to check one, say): the list
    has to be the set of VMs there is a backup for, and the vSphere inventory here
    is the wrong answer to that question, because this appliance cannot see a
    site's repository at all.
    """
    if not isinstance(payload, str) or not payload:
        return []
    try:
        report = json.loads(payload)
    except ValueError:
        return []
    if not isinstance(report, dict):
        return []
    names: List[str] = []
    for vm in report.get("vms_detail") or []:
        if not isinstance(vm, dict):
            continue
        name = str(vm.get("name") or "")
        if name and name not in names:
            names.append(name)
    return names


_SCHEDULE_KEYS = ("scheduled", "overdue", "never", "unscheduled", "failed_attempts",
                  "running")


def site_schedules(payload: Any) -> Dict[str, Any]:
    """The site's own schedule tally, and the VMs it says are late.

    ``-1`` throughout when the site's agent does not report schedules at all —
    an agent older than the feature. That is not the same as zero, and the
    difference matters here more than anywhere: zero says "every scheduled VM at
    that site has been captured on time", which is a guarantee this appliance
    would otherwise be inventing on a site's behalf.
    """
    absent = {key: _ABSENT for key in _SCHEDULE_KEYS}
    absent["vms"] = []
    if not isinstance(payload, str) or not payload:
        return absent
    try:
        report = json.loads(payload)
    except ValueError:
        return absent
    if not isinstance(report, dict):
        return absent

    block = report.get("schedules")
    if not isinstance(block, dict):
        return absent
    try:
        tally = {key: int(block.get(key) or 0) for key in _SCHEDULE_KEYS}
    except (TypeError, ValueError):
        return absent

    # Only the VMs that are actually late, named: doctor and the CLI say which
    # one, and a count alone would send an operator into the site's own logs.
    late = []
    for vm in report.get("vms_detail") or []:
        if not isinstance(vm, dict):
            continue
        schedule = vm.get("schedule") or {}
        if not isinstance(schedule, dict) or not (
            schedule.get("overdue") or schedule.get("never")
        ):
            continue
        late.append(
            {
                "name": str(vm.get("name") or ""),
                "never": bool(schedule.get("never")),
                "overdue": bool(schedule.get("overdue")),
                "overdue_seconds": int(schedule.get("overdue_seconds") or -1),
                "last_success_utc": str(schedule.get("last_success_utc") or ""),
                "next_due_utc": str(schedule.get("next_due_utc") or ""),
                "time_of_day": str(schedule.get("time_of_day") or ""),
                "days": str(schedule.get("days") or ""),
                "last_attempt_utc": str(schedule.get("last_attempt_utc") or ""),
                "last_attempt_finished_utc": str(schedule.get("last_attempt_finished_utc") or ""),
                "last_attempt_ok": int(schedule.get("last_attempt_ok", -1)),
                "last_attempt_detail": str(schedule.get("last_attempt_detail") or ""),
            }
        )
    tally["vms"] = late
    return tally


#: The three fields that describe where a site writes. The agent's report carries
#: them from its site config and a manager declaration carries the same three, so
#: "declared" and "in effect" are a comparison of like with like.
_STORAGE_KEYS = ("nas", "mount", "root")


def site_storage(payload: Any) -> Optional[Dict[str, str]]:
    """Where the site says it is writing, or ``None`` when it did not say.

    ``None`` and an empty mapping are different facts: an agent older than the
    feature says nothing at all, while an agent that declared a location has
    three strings. Comparing a declaration against "said nothing" must never
    read as "matches", which is why absence is ``None`` rather than zeroes.
    """
    if not isinstance(payload, str) or not payload:
        return None
    try:
        report = json.loads(payload)
    except ValueError:
        return None
    block = report.get("storage") if isinstance(report, dict) else None
    if not isinstance(block, dict):
        return None
    values = {key: str(block.get(key) or "").strip() for key in _STORAGE_KEYS}
    return values if any(values.values()) else None


def site_proxmox(payload: Any) -> Optional[Dict[str, Any]]:
    """A kvm site's own check of its node (vmbackup.pvehealth), or ``None``.

    ``None`` when the agent did not say — not a kvm site, or older than the field.
    """
    if not isinstance(payload, str) or not payload:
        return None
    try:
        report = json.loads(payload)
    except ValueError:
        return None
    block = report.get("proxmox") if isinstance(report, dict) else None
    if not isinstance(block, dict):
        return None
    return {
        "provider_storage": str(block.get("provider_storage") or ""),
        "provider_active": block.get("provider_active"),
        "fleecing": [f for f in block.get("fleecing") or [] if isinstance(f, dict)],
        "chains": [c for c in block.get("chains") or [] if isinstance(c, dict)],
        "problem": str(block.get("problem") or "").strip(),
    }


def site_system_scan(payload: Any) -> Optional[Dict[str, Any]]:
    """The agent's weekly scan of its own system (vmbackup.syscan), or ``None``
    when the agent has none (older, or not a KVM appliance)."""
    if not isinstance(payload, str) or not payload:
        return None
    try:
        section = json.loads(payload).get("system_scan")
    except (ValueError, AttributeError):
        return None
    return section if isinstance(section, dict) else None


def site_system_scan_off(payload: Any) -> Optional[Dict[str, Any]]:
    """Why the agent has no system scan (vmbackup.syscan.OFF_FILE: removed, refused,
    not set up), or ``None``: it scans, nothing was recorded, or it is older."""
    if not isinstance(payload, str) or not payload:
        return None
    try:
        section = json.loads(payload).get("system_scan_off")
    except (ValueError, AttributeError):
        return None
    return section if isinstance(section, dict) and section.get("state") in syscan.OFF_STATES else None


def site_host(payload: Any) -> Optional[Dict[str, Any]]:
    """The agent machine's own health section (vmbackup.hosthealth, P11), or
    ``None`` when the agent is older than it."""
    if not isinstance(payload, str) or not payload:
        return None
    try:
        return hosthealth.from_report(json.loads(payload))
    except ValueError:
        return None


def site_vddk(payload: Any) -> Optional[Dict[str, Any]]:
    """Whether the site can read a vSphere disk, or ``None`` when it did not say.

    ``None`` is the tri-state that matters: an agent older than this field says
    nothing, and "says nothing" must not be read as "cannot", which would make a
    vmware site look unready for a reason nobody can act on.
    """
    if not isinstance(payload, str) or not payload:
        return None
    try:
        report = json.loads(payload)
    except ValueError:
        return None
    block = report.get("vddk") if isinstance(report, dict) else None
    if not isinstance(block, dict):
        return None
    return {
        "ready": bool(block.get("ready")),
        "nbdkit": str(block.get("nbdkit") or ""),
        "plugin": str(block.get("plugin") or ""),
        "library": str(block.get("library") or ""),
        "loads": bool(block.get("loads")),
    }


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def site_share_health(payload: Any) -> Optional[Dict[str, Any]]:
    """Whether the site's share is *serving*, from the site's own probe.

    ``None`` when the agent is older than the probe, which must not read as
    healthy: "we did not measure" and "we measured and it was fine" are different
    facts, and only the second is reassuring. The figures beside this one come
    from a ``stat``, which stays correct on a share that has stopped answering
    reads — this is the only part of a site's report that read a byte.

    ``canary_ok`` keeps the agent's tri-state: ``None`` when it had nothing to
    read. ``nfs_retrans`` and ``lost_locks`` are since the site's previous report
    (an older agent sent totals since boot), ``-1`` when unknown. Each field is
    read on its own, so one odd value does not lose the rest of the block.
    """
    if not isinstance(payload, str) or not payload:
        return None
    try:
        report = json.loads(payload)
    except ValueError:
        return None
    block = report.get("share_health") if isinstance(report, dict) else None
    if not isinstance(block, dict):
        return None
    canary = block.get("canary_ok")
    offset = block.get("canary_offset")
    return {
        "canary_ok": None if canary is None else bool(canary),
        "canary_seconds": _as_float(block.get("canary_seconds"), -1.0),
        "canary_bytes": _as_int(block.get("canary_bytes"), 0),
        # Where in the image the probe read. An agent older than the deep read
        # sends no offset and reports -1: unknown, never "byte 0".
        "canary_offset": int(offset) if isinstance(offset, (int, float)) else -1,
        # Why the probe did not read, or how the read failed; empty from an agent
        # older than the note.
        "canary_note": str(block.get("canary_note") or ""),
        "nfs_retrans": _as_int(block.get("nfs_retrans"), -1),
        "lost_locks": _as_int(block.get("lost_locks"), -1),
        "nfs_version": str(block.get("nfs_version") or ""),
    }


#: How old a site's last completed sweep may be before it is a problem. The
#: agents sweep daily, so two days is one missed sweep plus slack.
SCRUB_STALE_SECONDS = 2 * 86400


def site_scrub(payload: Any) -> Optional[Dict[str, Any]]:
    """The site's last sweep of its own repository, from its report, or ``None``.

    ``None`` is "not reported" — an agent older than the sweep, or one that has
    not swept yet — and is never read as "all good".
    """
    if not isinstance(payload, str) or not payload:
        return None
    try:
        report = json.loads(payload)
    except ValueError:
        return None
    block = report.get("scrub") if isinstance(report, dict) else None
    if not isinstance(block, dict):
        return None
    return {
        "state": str(block.get("state") or ""),
        "started_utc": str(block.get("started_utc") or ""),
        "finished_utc": str(block.get("finished_utc") or ""),
        "runs": _as_int(block.get("runs"), 0),
        "ok": _as_int(block.get("ok"), 0),
        "bad": _as_int(block.get("bad"), 0),
        "seconds": _as_float(block.get("seconds"), -1.0),
        "problems": [p for p in block.get("problems") or [] if isinstance(p, dict)][:20],
    }


def site_offsite(payload: Any, held: List[str], *, now_epoch: float, alarm_hours: int) -> Optional[Dict[str, Any]]:
    """Per VM the site holds, its newest offsite copy and how old it is, or
    ``None`` when the report has no ``offsite`` block (an agent older than G1).

    The agent records a VM after every offsite job that leaves the VM's newest
    chain in the bucket, so the age is "how long since the bucket was last known
    to hold this VM's newest backup". A held VM with no copy is late as well.
    """
    if not isinstance(payload, str) or not payload:
        return None
    try:
        report = json.loads(payload)
    except ValueError:
        return None
    if not isinstance(report, dict) or "offsite" not in report:
        return None
    block = report.get("offsite") if isinstance(report.get("offsite"), dict) else {}
    limit = alarm_hours * 3600
    vms: Dict[str, Dict[str, Any]] = {}
    for vm in held:
        entry = block.get(vm) if isinstance(block.get(vm), dict) else {}
        copied = str(entry.get("copied_utc") or "")
        age = age_seconds(copied, now_epoch)
        vms[vm] = {"run": str(entry.get("run") or ""), "copied_utc": copied,
                   "age_seconds": -1 if age is None else age,
                   "late": age is None or age > limit}
    late = sorted(vm for vm, info in vms.items() if info["late"])
    return {"vms": vms, "late": len(late), "late_vms": late, "alarm_hours": alarm_hours}


def site_offsite_archive(payload: Any, held: List[str], *, now_epoch: float,
                         late_day: int) -> Optional[Dict[str, Any]]:
    """Per VM, the newest month in the monthly archive bucket (TODO 4a), or ``None``
    when the report has no ``offsite_archive`` key (an agent older than the archive).

    A VM is late once the month's ``late_day`` has passed (UTC) and its newest
    archive copy is from an earlier month, or there is none: a weekly full lands in
    the first week, and the nightly job archives the first one it sees.
    """
    if not isinstance(payload, str) or not payload:
        return None
    try:
        report = json.loads(payload)
    except ValueError:
        return None
    if not isinstance(report, dict) or "offsite_archive" not in report:
        return None
    block = report.get("offsite_archive") if isinstance(report.get("offsite_archive"), dict) else {}
    moment = datetime.fromtimestamp(now_epoch, tz=timezone.utc)
    month = moment.strftime("%Y%m")
    due = moment.day > late_day
    vms: Dict[str, Dict[str, Any]] = {}
    for vm in held:
        entry = block.get(vm) if isinstance(block.get(vm), dict) else {}
        newest = str(entry.get("month") or "")
        vms[vm] = {"month": newest, "run": str(entry.get("run") or ""),
                   "late": due and newest < month}
    late = sorted(vm for vm, info in vms.items() if info["late"])
    return {"vms": vms, "late": len(late), "late_vms": late, "month": month, "late_day": late_day}


def site_offsite_bucket(payload: Any, *, now_epoch: float, expire_days: int,
                        grace_days: int = 3) -> Optional[Dict[str, Any]]:
    """What the bucket held for the site at its last offsite job (every version,
    hidden ones too), and whether its lifecycle rule is deleting: a copy older
    than ``expire_days`` + ``grace_days`` should be gone, and the agent's key
    cannot delete, so one still there means storage only grows (and the bill).
    ``None`` when the agent has not counted (older code, or no job since)."""
    if not isinstance(payload, str) or not payload:
        return None
    try:
        report = json.loads(payload)
    except ValueError:
        return None
    block = report.get("offsite_bucket") if isinstance(report, dict) else None
    if not isinstance(block, dict):
        return None
    oldest = str(block.get("oldest_utc") or "")
    age = age_seconds(oldest, now_epoch) if oldest else None
    oldest_days = -1.0 if age is None else round(age / 86400, 1)
    limit = expire_days + grace_days
    not_deleting = oldest_days > limit
    try:
        size = int(block.get("bytes") or 0)
    except (TypeError, ValueError):
        size = 0
    problem = (f"the offsite bucket still holds a copy uploaded {oldest_days:.0f} days ago ({oldest}); "
               f"its lifecycle rule should remove every copy {expire_days} days after upload, so "
               f"storage is growing ({size / 2**30:.1f} GiB in {int(block.get('versions') or 0)} version(s))"
               if not_deleting else "")
    return {"bytes": size, "versions": int(block.get("versions") or 0),
            "hidden": int(block.get("hidden") or 0), "oldest_utc": oldest,
            "oldest_days": oldest_days, "checked_utc": str(block.get("checked_utc") or ""),
            "expire_days": expire_days, "not_deleting": not_deleting, "problem": problem}


def scrub_problem(scrub: Any, *, now_epoch: Optional[float] = None) -> str:
    """One sentence when a site's sweep found damage, failed, or is overdue; else ``""``."""
    if not isinstance(scrub, dict):
        return ""
    now = time.time() if now_epoch is None else now_epoch
    if scrub.get("bad"):
        first = (scrub.get("problems") or [{}])[0]
        where = f" (first: {first.get('vm')}/{first.get('run')}: {first.get('detail')})" if first else ""
        return f"{scrub['bad']} stored run(s) no longer match what was written{where}"
    if scrub.get("state") == "failed":
        first = (scrub.get("problems") or [{}])[0]
        return f"the sweep could not run: {first.get('detail') or 'no detail'}"
    finished = scrub.get("finished_utc") or ""
    age = age_seconds(finished, now) if finished else None
    if scrub.get("state") == "done" and age is not None and age > SCRUB_STALE_SECONDS:
        return f"no sweep has completed for {_friendly_seconds(int(age))} (last {finished})"
    started = age_seconds(scrub.get("started_utc") or "", now)
    if scrub.get("state") == "running" and started is not None and started > SCRUB_STALE_SECONDS:
        return f"a sweep started {scrub.get('started_utc')} never finished"
    return ""


def share_problem(health: Any) -> str:
    """One sentence for an operator when a site's share is not serving, or ``""``.

    Empty when the probe says the share answered, and empty when the site is too
    old to probe or had nothing to read — those are "unknown" and are reported as
    such (``None``), not by inventing a fault.
    """
    if not isinstance(health, dict):
        return ""
    notes = []
    if health.get("canary_ok") is False:
        seconds = health.get("canary_seconds")
        when = f" within {seconds}s" if isinstance(seconds, (int, float)) and seconds > 0 else ""
        offset = health.get("canary_offset")
        where = f" from offset {offset}" if isinstance(offset, int) and offset > 0 else ""
        reason = str(health.get("canary_note") or "")
        notes.append(f"its share did not return one mebibyte of the newest image{where}{when}"
                     + (f" ({reason})" if reason else ""))
    retrans = _as_int(health.get("nfs_retrans"), -1)
    if retrans > 0:
        notes.append(f"{retrans} NFS RPC(s) had to be retransmitted")
    lost = _as_int(health.get("lost_locks"), -1)
    if lost > 0:
        notes.append(f"the kernel logged {lost} lost-lock event(s)")
    return "; ".join(notes)


def storage_status(declaration: Any, in_effect: Any) -> Dict[str, Any]:
    """Declared versus in effect, with "cannot tell" kept as its own answer.

    Three outcomes, and the third is the one that would otherwise become a lie:
    a site that has not reported since the declaration cannot be said to agree
    with it, and an agent that reports no storage block leaves nothing to compare.
    Both are ``match: False``? No — both are ``None``: "we have not heard" is not
    agreement and it is not disagreement either.
    """
    declared = declaration if isinstance(declaration, dict) else None
    effect = in_effect if isinstance(in_effect, dict) else None
    clean_declared = (
        {key: str(declared.get(key) or "").strip() for key in _STORAGE_KEYS}
        if declared else None
    )
    if clean_declared is None:
        return {"declared": None, "in_effect": effect, "match": None, "differs": [],
                "note": "no storage has been declared for this site"}
    if effect is None:
        return {
            "declared": clean_declared, "in_effect": None, "match": None, "differs": [],
            "note": (
                "this site has not reported where it writes, so the declaration "
                "is unconfirmed"
            ),
        }
    differs = [key for key in _STORAGE_KEYS
               if clean_declared[key] != str(effect.get(key) or "").strip()]
    if differs:
        return {
            "declared": clean_declared, "in_effect": effect, "match": False,
            "differs": differs,
            "note": "the site is writing somewhere else than declared: "
                    + ", ".join(differs),
        }
    return {"declared": clean_declared, "in_effect": effect, "match": True,
            "differs": [], "note": ""}


def _json_object(text: Any) -> Dict[str, Any]:
    """A JSON object a previous report stored, or an empty one.

    A block that cannot be parsed reads as absent rather than as an error: it is
    a claim recorded on the way past, and the report it came in with is still in
    ``payload``, so nothing is actually lost by not being able to read this copy.
    """
    if isinstance(text, dict):
        return text
    if not isinstance(text, str) or not text:
        return {}
    try:
        value = json.loads(text)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _friendly_seconds(seconds: Any) -> str:
    try:
        value = int(seconds)
    except (TypeError, ValueError):
        return "an unknown time"
    if value < 0:
        return "an unknown time"
    days, rest = divmod(value, 86400)
    hours = rest // 3600
    if days:
        return f"{days} day(s) {hours} h"
    return f"{hours} h {(rest % 3600) // 60} min"


def site_problems(state: Dict[str, Any], *, today: str) -> List[Dict[str, str]]:
    """What is wrong at each admitted site, one entry per kind of problem.

    ``key`` is what makes an alert about it unique, and so decides how often it
    is sent: a silence is one alert per silence (keyed by the last report), an
    error is one alert per distinct error, and the conditions whose details
    change with every report — a share problem, failed boot checks, overdue VMs —
    are at most one alert per site per day (keyed by ``today``). Shared by the
    alerts and the daily digest so the two cannot disagree.
    """
    problems: List[Dict[str, str]] = []
    for site in state.get("sites") or []:
        # A stranger is not ours; a frozen site is ours but not watched.
        if not site.get("admitted") or not site.get("watched", True):
            continue
        name = str(site.get("name") or "")

        def add(kind: str, text: str, key: str) -> None:
            problems.append({"site": name, "kind": kind, "text": text, "key": key})

        if site.get("stale"):
            if site.get("reported"):
                add("stale", f"has not reported for {_friendly_seconds(site.get('last_report_age_seconds'))}"
                             f" (last report {site.get('last_report_utc') or 'unknown'})",
                    str(site.get("last_report_utc") or "never"))
            else:
                add("stale", "has never reported", "never")
        error = str(site.get("last_error") or "").strip()
        if error:
            add("error", f"reports an error: {error}",
                hashlib.sha1(error.encode("utf-8"), usedforsecurity=False).hexdigest()[:12])
        share = str(site.get("share_problem") or "").strip()
        if share:
            add("share", f"reports a share problem: {share}", today)
        malware = str(site.get("scan_problem") or "").strip()
        if malware:
            # Once a day while it stands, again whenever the set of machines changes,
            # and again when a desk's check of the files comes in.
            add("malware", f"operator desktop scan: {malware}",
                today + ":" + ",".join(sorted(site.get("scan_infected_vms") or []))
                + f":unchecked={int(site.get('scan_unchecked') or 0)}")
        node = str(site.get("proxmox_problem") or "").strip()
        if node:
            add("proxmox", f"reports a Proxmox problem: {node}", today)
        machine = str(site.get("host_problem") or "").strip()
        if machine:
            add("host", f"its machine: {machine}", today)
        filling = str(site.get("repository_problem") or "").strip()
        if filling:
            add("repository", f"its repository is nearly full: {filling}", today)
        listing = str(site.get("inventory_problem") or "").strip()
        if listing:
            add("inventory", listing, today)
        own_scan = str(site.get("syscan_problem") or "").strip()
        if own_scan:
            add("syscan", f"its agent: {own_scan}", today)
        logging_text = str(site.get("logging_problem") or "").strip()
        if logging_text:
            add("logging", f"reports a logging problem: {logging_text}", today)
        swept = str(site.get("scrub_problem") or "").strip()
        if swept:
            add("scrub", f"reports a backup integrity problem: {swept}", today)
        # Counts are -1 when the agent did not say (older code): unknown is not a problem.
        failed = int(site.get("bootcheck_failed") or 0)
        if failed > 0:
            add("bootcheck", f"{failed} image(s) failed their boot check", today)
        for kept in site.get("bootcheck_kept") or []:
            # Once per kept test VM (its run), not daily: the digest keeps listing it.
            verdict = kept["status"] or "finished"
            article = "an" if verdict[:1] in "aeiou" else "a"
            add("bootcheck_kept",
                f"boot-check test VM 'vmbackup-bootcheck-{kept['vm']}' was left powered off on the "
                f"hypervisor after {article} {verdict} check of {kept['vm']} "
                f"({kept['checked_utc'] or 'time unknown'}): look at it, or delete it - the next "
                "check of that VM removes it", f"{kept['vm']}:{kept['run']}")
        stalled = list(site.get("bootcheck_stalled") or [])
        if stalled:
            add("bootcheck_stalled",
                f"{len(stalled)} VM(s) with newer backups not proved to boot for more than "
                f"{BOOTCHECK_STALL_DAYS} days - the boot checks are not running or are refused: "
                + ", ".join(stalled[:5]) + (f" (+{len(stalled) - 5} more)" if len(stalled) > 5 else ""),
                today)
        late = int(site.get("bootcheck_stale_late") or 0)
        if late > 0:
            limit = int(site.get("bootcheck_renew_days") or 30) + 7
            add("bootcheck_stale", f"{late} image(s) last proved to boot more than {limit} days ago "
                                   "(the daily renewal is not keeping up)", today)
        offsite_late = int(site.get("offsite_late") or 0)
        if offsite_late > 0:
            shown = list(site.get("offsite_late_vms") or [])
            add("offsite", f"{offsite_late} VM(s) without an offsite copy in the last "
                           f"{int(site.get('offsite_alarm_hours') or 0)} hours: {', '.join(shown[:5])}"
                           + (f" (+{len(shown) - 5} more)" if len(shown) > 5 else ""), today)
        archive_late = int(site.get("archive_late") or 0)
        if archive_late > 0:
            shown = list(site.get("archive_late_vms") or [])
            month = str(site.get("archive_month") or "")
            add("archive", f"{archive_late} VM(s) without a monthly archive copy for "
                           f"{month[:4]}-{month[4:]}: {', '.join(shown[:5])}"
                           + (f" (+{len(shown) - 5} more)" if len(shown) > 5 else ""), today)
        if site.get("offsite_bucket_problem"):
            add("offsite_bucket", str(site["offsite_bucket_problem"]), today)
        renamed = list(site.get("renamed") or [])
        if renamed:
            # Once a day while it stands, and again when the set of renames changes.
            add("renamed", "; ".join(
                f"VM '{r['old']}' was renamed to '{r['new']}' on the hypervisor - its backups and "
                f"schedule are still under '{r['old']}', so it is not being captured"
                + (f" ('{r['new']}' has backups of its own too)" if r.get("new_held") else "")
                for r in renamed), today + ":" + ",".join(f"{r['old']}>{r['new']}" for r in renamed))
        overdue = int(site.get("vms_overdue") or 0)
        if overdue > 0:
            add("overdue", f"{overdue} VM(s) not captured within their schedule", today)
    return problems


def infected_text(vm: str, verdict: Dict[str, Any]) -> str:
    """One infected machine for the problem text: which files, and what the desk's
    check of them found (or that nobody has checked yet)."""
    files = [str(f.get("path") or "") for f in verdict.get("files") or [] if f.get("path")]
    count = int(verdict.get("found") or len(files) or 0)
    shown = ", ".join(files[:3]) + (f" (+{count - 3} more)" if count > 3 else "")
    check = str(verdict.get("check") or "")
    return (f"newest backup of {vm} INFECTED (malware found: {count} file(s)"
            + (f": {shown}" if shown else "") + ")"
            + (f"; checked: {check}" if check else
               "; not checked yet: Check a malware finding on the operator desktop"))


#: The per-site numbers an alarm reads (docs/MONITORING.md) and the sentences
#: beside them: all clear for a site that is frozen or retired.
_SITE_ALARMS = ("scrub_bad", "scrub_stalled", "share_bad", "proxmox_bad", "logging_bad", "host_bad", "syscan_bad",
                "inventory_bad", "repository_bad",
                "scan_infected", "scan_incomplete", "scan_full_outdated", "scan_unchecked",
                "offsite_late", "offsite_not_deleting", "archive_late")
_SITE_PROBLEMS = ("scrub_problem", "share_problem", "proxmox_problem", "logging_problem", "scan_problem",
                  "host_problem", "offsite_bucket_problem", "syscan_problem", "inventory_problem",
                  "repository_problem")


def repository_problem(free_bytes: int, total_bytes: int, *, used_max_percent: int = 90,
                       free_min_gib: int = 20) -> str:
    """Why a site's repository is too full to go on, or ``""``.

    From the free and total bytes the agent reports for the filesystem its
    repository is on; the agent machine's own disks are hosthealth's. An agent
    that could not read them reports -1, and an older one nothing (0): not
    checked, never a problem. Either limit at 0 is off.
    """
    if total_bytes <= 0 or free_bytes < 0:
        return ""
    used = 100.0 * (total_bytes - free_bytes) / total_bytes
    floor = free_min_gib * 2**30
    if (used_max_percent and used > used_max_percent) or (floor and free_bytes < floor):
        return (f"{hosthealth._size(free_bytes)} free of {hosthealth._size(total_bytes)} "
                f"({100.0 - used:.0f}% free); the next backups may fail for want of space")
    return ""


def sites_state(
    database: Database,
    *,
    configured: Collection[str],
    now_epoch: Optional[float] = None,
    desks_dir: Optional[Any] = None,
    config: Optional[Any] = None,
) -> Dict[str, Any]:
    """What the remote agents are, and what they last said about themselves.

    Every figure from a report is the site's own. This appliance cannot see those
    repositories — the site is 300 miles away and its storage is not mounted here
    — so the honest shape is "site X said Y, N seconds ago", never a number that
    looks locally measured. The age is the interesting part: a site that stops
    reporting is the failure a central appliance can actually detect.

    The registry is built from two sources that are *not* the same list, and
    keeping them apart is the point:

    * what the manager *expects* — ``configured``, its own list of site names,
      which is the allow-list as well as the roll-call; and
    * what it has *heard from* — the rows an agent's reports created.

    A configured site that has never reported is ``enrolled``: expected, silent,
    and only visible at all because the two are compared. An agent that has
    reported and is not configured is ``pending``: heard, not admitted, given no
    work. Either way the state is derived here rather than stored, because a
    stored state is a second thing to keep in step with the evidence and the
    configuration that produced it.

    ``configured`` is required rather than defaulted: the one dangerous answer
    this function can give is calling a stranger an agent, and a default of
    "everything is configured" would do exactly that the first time a caller
    forgot to pass it.

    The boot-check tally comes from the same payload, because "the bytes are
    stored" and "the image boots" are different claims and only the site can make
    the second one.
    """
    now = time.time() if now_epoch is None else now_epoch
    # The newest signatures ClamAV publishes, as this manager's last round confirmed
    # them: an agent whose signatures are that new is not behind (vmbackup.syscan).
    from .signatures import confirmed_newest, last_status  # noqa: PLC0415

    signatures_newest = confirmed_newest(last_status(), now)
    admitted_names = {str(name) for name in configured}
    rows = {str(row.get("name") or ""): row for row in database.list_sites()}

    from .desks import DESKS_DIR, verdicts_by_site  # noqa: PLC0415

    scan_verdicts = verdicts_by_site(desks_dir if desks_dir is not None else DESKS_DIR, now=now)
    from . import logforward  # noqa: PLC0415

    # Whether each agent's audit trail leaves it: its setting needs
    # the configuration; without one only what the report says is judged.
    log_settings = logforward.effective(config, database) if config is not None else None
    log_pushes = logforward.pushes(database) if config is not None else {}
    from . import lifecycle  # noqa: PLC0415

    # An administrator's word (frozen, retired) outranks the evidence below, and
    # takes the site out of every alarm: its row stays, its numbers do not count.
    decided = lifecycle.decisions(database)
    from . import offsite as offsite_copies  # noqa: PLC0415

    # The sites whose offsite copies are watched, and how old one may get.
    offsite_sites, offsite_hours = offsite_copies.watched(config) if config is not None \
        else ([], offsite_copies.DEFAULT_ALARM_HOURS)
    # How long each offsite copy is locked, so the Repository page can say until when.
    offsite_lock = offsite_copies.lock(config) if config is not None else None
    offsite_expire = offsite_copies.expiry(config) if config is not None \
        else offsite_copies.DEFAULT_EXPIRE_DAYS
    # TODO 4a: the sites whose monthly archive is watched, and from which day of the
    # month a VM without this month's archive copy is late.
    archive_sites, archive_late_day = offsite_copies.archive_watch(config) if config is not None \
        else ([], offsite_copies.DEFAULT_ARCHIVE_LATE_DAY)
    held = lifecycle.declared(database)
    told = lifecycle.lifecycle_jobs(database)
    from .dispatch import schedule_copy_status  # noqa: PLC0415
    sites: List[Dict[str, Any]] = []
    for name in sorted(set(rows) | admitted_names | set(held)):
        row = rows.get(name)
        reported = row is not None
        age = age_seconds(row.get("last_report_utc"), now) if row else None
        stale = reported and (age is None or age > SITE_STALE_SECONDS)
        admitted = name in admitted_names
        payload = row.get("payload") if row else None
        share = site_share_health(payload)
        scrub = site_scrub(payload)
        bootchecks = site_bootchecks(payload)
        schedules = site_schedules(payload)
        # Passed proofs of unchanged images older than the renewal age (the
        # manager renews one a day per site, vmbackup.renewal), and those a week
        # past it, which means the renewals are not keeping up: the alarm.
        from . import renewal  # noqa: PLC0415

        renew_days = int(getattr(getattr(config, "scheduler", None), "bootcheck_renew_days", 30) or 0)
        moment = datetime.fromtimestamp(now, timezone.utc)
        if bootchecks["failed"] < 0 or renew_days <= 0:
            proof_stale = proof_late = -1 if bootchecks["failed"] < 0 else 0
        else:
            proof_stale = len(renewal.stale_proofs(payload, moment, renew_days))
            proof_late = len(renewal.stale_proofs(payload, moment, renew_days + 7))

        identity = _json_object(row.get("identity")) if row else {}
        capabilities = _json_object(row.get("capabilities")) if row else {}
        version = row.get("protocol_version") if row else None
        version = version if isinstance(version, int) else None
        # A site with no row has never said anything, so there is no protocol to
        # be skewed against and nothing to note. -1 rather than null for the
        # version, and an empty string for the note, following the rule that every
        # field a monitoring item reads is always present.
        note = version_note({"protocol": version}) if version else ""
        kinds = declared_kinds(capabilities)
        stranger_kinds = uninterpretable_kinds(capabilities)

        state = agent_state(
            admitted=admitted,
            reported=reported,
            stale=bool(stale),
            degraded=bool(row.get("last_error")) if row else False,
            declared=held.get(name, ""),
        )
        accepts, refusal = agent_accepts_work(state)
        decision = decided.get(name) or {}

        sites.append(
            {
                "name": name,
                "configured": admitted,
                "admitted": admitted,
                # False when an administrator froze or retired it: shown, never alarmed on.
                "watched": name not in held,
                "lifecycle": {
                    "state": str(decision.get("state") or lifecycle.ACTIVE),
                    "reason": str(decision.get("reason") or ""),
                    "by": str(decision.get("decided_by") or ""),
                    "utc": str(decision.get("decided_utc") or ""),
                    # The agent's side: its newest pause or resume, and what its
                    # report last said (None when it is not paused or did not say).
                    "agent_job": lifecycle.job_view(told.get(name)),
                    "agent_hears": lifecycle.agent_hears(database, name) if row else False,
                    "agent_paused": (_json_object(payload).get("paused") if payload else None) or None,
                },
                "reported": reported,
                "state": state,
                "accepts_work": accepts,
                # Always a string, empty when it accepts: a monitoring item that
                # reads this must never be left on its previous value.
                "refusal": refusal,
                "first_seen_utc": (row.get("first_seen_utc") if row else "") or "",
                "last_report_utc": (row.get("last_report_utc") if row else "") or "",
                # -1 rather than null: a missing JSONPath leaves a monitoring
                # item on its previous value, which reads as current.
                "last_report_age_seconds": -1 if age is None else int(age),
                "stale": bool(stale),
                "agent_version": (row.get("agent_version") if row else "") or "",
                # The commit its code was built from (vmbackup.build); "" from an
                # agent updated before agents said so.
                "code_commit": str(((_json_object(payload) if payload else {}).get("code") or {}).get("commit") or ""),
                "code_built_utc": str(((_json_object(payload) if payload else {}).get("code") or {}).get("built_utc") or ""),
                "hypervisor": (row.get("hypervisor") if row else "") or "",
                # The identity the agent claimed, and the one fact worth
                # comparing it with: whether it matched the name it reported
                # under. A mismatch is refused at ingest, so this being false
                # would mean a row written before that check existed.
                "identity_name": str(identity.get("name") or ""),
                "identity_matches": (
                    not identity
                    or str(identity.get("name") or "") == name
                ),
                "protocol_version": -1 if version is None else version,
                "protocol_skewed": bool(note),
                "protocol_note": note,
                "capabilities_declared": bool(capabilities),
                # The VMs the site's report says it holds images for. An empty
                # list means either "it holds none" or "it did not say", and the
                # two are told apart by `reported` and `vms` above rather than by
                # guessing here.
                "vms_held": site_vm_names(payload),
                # The same report's per-VM backup records: what the *Repository*
                # page groups behind a site, since the appliance holds no runs of
                # its own for a site.
                "vm_records": site_vm_records(payload, scans=(scan_verdicts.get(name) or {}).get("vms"),
                                              lock_days=offsite_lock, offsite_here=name in offsite_sites),
                # Per VM, what this agent's newest successful capture skipped
                # and what it only noted, from the results the manager recorded.
                "capture_outcomes": {
                    vm: {**capture_outcome(row.get("metrics")),
                         "job_id": str(row.get("id") or ""),
                         "finished_utc": str(row.get("finished_utc") or "")}
                    for vm, row in database.latest_capture_successes(name).items()
                } if admitted else {},
                # Schedules this agent keeps itself (a Hyper-V agent's host push),
                # which the manager's own schedule list does not hold.
                "vm_schedules": site_vm_schedules(payload),
                # What the agent's hypervisor holds, listed by the agent: the VMs a
                # schedule naming this agent may be for. None when not reported.
                "inventory": site_inventory(payload),
                # The agent's copy of its schedules, from this manager's ledger.
                "schedule_copy": schedule_copy_status(
                    database, config, name, capabilities,
                    now=datetime.fromtimestamp(now, timezone.utc), frozen=name in held,
                ) if admitted else schedule_copy_status(database, None, name, None),
                # Held VMs the hypervisor now calls something else.
                "renamed": open_renames(database, name, payload, str((row or {}).get("last_report_utc") or "")),
                "vms_renamed": len(open_renames(database, name, payload, str((row or {}).get("last_report_utc") or ""))),
                "job_kinds": list(kinds),
                # Kinds the agent named that this manager has no vocabulary for:
                # the evidence for "it is newer than me", kept rather than
                # dropped. It is not an error and must not be shown as one.
                "unknown_job_kinds": list(stranger_kinds),
                # Tri-state, and the tri-state is the answer: True and False are
                # the agent's declaration, None means it declared nothing.
                "supports": {kind: supports(capabilities, kind) for kind in JOB_KINDS},
                "vms": int(row.get("vms") or 0) if row else 0,
                "runs": int(row.get("runs") or 0) if row else 0,
                "stored_bytes": int(row.get("stored_bytes") or 0) if row else 0,
                "free_bytes": int(row.get("free_bytes") or 0) if row else 0,
                "total_bytes": int(row.get("total_bytes") or 0) if row else 0,
                "last_error": (row.get("last_error") if row else "") or "",
                "bootchecks": bootchecks,
                "bootcheck_failed": bootchecks["failed"],
                # Boot-check test VMs left on the hypervisor: the newest verdict
                # of each VM that says its throwaway was kept. The next check of
                # that VM removes it; until then somebody should look, or delete it.
                "bootcheck_kept": [{"vm": v["name"], "run": v["run"], "status": v["status"],
                                    "checked_utc": v["checked_utc"]}
                                   for v in bootchecks.get("vms") or [] if v.get("kept")],
                "bootcheck_unproved": bootchecks["unproved_newest"],
                # An image no check can ever pass, because the capture recorded
                # a guest whose agent did not answer. Not a failed check and not
                # one waiting to happen: the action is to fix the guest.
                "bootcheck_unprovable": bootchecks["unprovable"],
                # Machines here holding no run proved to boot - retention has
                # nothing to protect for them. -1: an agent older than the count.
                "bootcheck_no_known_good": bootchecks["no_known_good"],
                "bootcheck_stale": proof_stale,
                "bootcheck_stale_late": proof_late,
                "bootcheck_renew_days": renew_days,
                "bootcheck_stalled": stalled_bootchecks(bootchecks.get("vms") or [], moment),
                "schedules": schedules,
                "vms_overdue": schedules["overdue"],
                "vms_never": schedules["never"],
                # Where the site says it writes, straight from its report. The
                # manager's own declaration lives in the database, so this is the
                # half of "declared versus in effect" that the site owns — and it
                # is `None`, never `{}`, when the agent did not say.
                "storage": site_storage(payload),
                # Whether that share is serving bytes, from the site's own bounded
                # read — the half a `stat` cannot see.
                "vddk": site_vddk(payload),
                "vddk_ready": (site_vddk(payload) or {}).get("ready"),
                # A kvm site's node: provider storage, fleecing space, chains.
                "proxmox": site_proxmox(payload),
                "proxmox_problem": (site_proxmox(payload) or {}).get("problem", ""),
                "share_health": share,
                "share_problem": share_problem(share),
                # The site's own re-read of its stored runs. -1 when it has not
                # reported a sweep, which must not sum into a false zero.
                "scrub": scrub,
                "scrub_bad": -1 if scrub is None else int(scrub.get("bad") or 0),
                "scrub_problem": scrub_problem(scrub, now_epoch=now),
            }
        )
        # Only a site in offsite.sites is expected to have copies; -1 when it
        # is but its agent does not report them.
        # A VM left out by offsite.only / offsite.exclude is not expected to have one.
        only, exclude = offsite_copies.selection(config, name, database) if name in offsite_sites else (None, [])
        expected_vms = [vm for vm in site_vm_names(payload)
                        if offsite_copies.selected(vm, only, exclude)]
        copies = site_offsite(payload, expected_vms, now_epoch=now, alarm_hours=offsite_hours) \
            if name in offsite_sites else None
        sites[-1].update({
            "offsite_expected": name in offsite_sites,
            "offsite_left_out": sorted(set(site_vm_names(payload)) - set(expected_vms))
            if name in offsite_sites else [],
            "offsite_copies": copies,
            "offsite_alarm_hours": offsite_hours,
            "offsite_late": (0 if name not in offsite_sites or not reported
                             else -1 if copies is None else copies["late"]),
            "offsite_late_vms": list((copies or {}).get("late_vms") or []),
        })
        # TODO 4a: the monthly archive, for the VMs that go offsite.
        archive = site_offsite_archive(payload, expected_vms, now_epoch=now, late_day=archive_late_day) \
            if name in archive_sites else None
        sites[-1].update({
            "archive_expected": name in archive_sites,
            "archive_copies": archive,
            "archive_late": (0 if name not in archive_sites or not reported
                             else -1 if archive is None else archive["late"]),
            "archive_late_vms": list((archive or {}).get("late_vms") or []),
            "archive_month": (archive or {}).get("month", ""),
        })
        # What the bucket holds, and whether its lifecycle rule deletes.
        bucket = site_offsite_bucket(payload, now_epoch=now, expire_days=offsite_expire) \
            if name in offsite_sites else None
        sites[-1].update({
            "offsite_bucket": bucket,
            "offsite_bucket_gib": -1.0 if bucket is None else round(bucket["bytes"] / 2**30, 2),
            "offsite_oldest_days": -1.0 if bucket is None else bucket["oldest_days"],
            "offsite_not_deleting": int(bool(bucket and bucket["not_deleting"])),
            "offsite_bucket_problem": (bucket or {}).get("problem", ""),
        })
        reported_logging = logforward.site_logging(payload)
        verdict = logforward.assess(
            name,
            logforward.desired(log_settings, name) if log_settings is not None
            else {"managed": False, "forward": None, "source": "unmanaged"},
            reported_logging,
            logforward.journal_copy(config, name, now) if config is not None else None,
            log_pushes.get(name),
            has_reported=reported,
        ) if admitted else {"problem": "", "offsite": None, "forwarding_ok": False}
        offsite = verdict["offsite"]
        sites[-1].update({
            "logging": reported_logging,
            "logging_problem": verdict["problem"],
            # 1 off the machine, 0 not, -1 no evidence either way.
            "logs_offsite": -1 if offsite is None else int(bool(offsite)),
        })
        # The agent machine itself - its filesystems, memory, failed units, clock.
        machine = hosthealth.assess(site_host(payload) if reported else None)
        sites[-1].update({
            "host": site_host(payload) if reported else None,
            "host_checked": machine["checked"],
            "host_problem": machine["problem"],
            "host_fs_free_percent": machine["fs_free_percent"],
            "host_mem_available_percent": machine["mem_available_percent"],
            "host_uptime_seconds": machine["uptime_seconds"],
            "host_reboot_required": machine["reboot_required"],
            # What the agent's hypervisor shows it: nothing at all while backups
            # are held is a lost permission (2026-11-04), not six missing VMs.
            "inventory_problem": inventory_problem(site_inventory(payload) if reported else None,
                                                   len(site_vm_names(payload)) if reported else 0,
                                                   str((row or {}).get("hypervisor") or "")),
            # The filesystem the site's backups are written to, which is often not
            # one of the machine's own (an NFS share), so hosthealth never sees it.
            "repository_problem": repository_problem(
                int((row or {}).get("free_bytes") or 0) if reported else 0,
                int((row or {}).get("total_bytes") or 0) if reported else 0,
                used_max_percent=int(getattr(getattr(config, "notify", None),
                                             "site_repository_used_max_percent", 90)),
                free_min_gib=int(getattr(getattr(config, "notify", None), "site_repository_free_min_gib", 20)),
            ),
        })
        # The weekly malware scan of the agent's own system (vmbackup.syscan).
        own_scan = site_system_scan(payload) if reported else None
        # Where it has none, why (removed, refused, not set up): said, never alarmed.
        scan_off = site_system_scan_off(payload) if reported and own_scan is None else None
        sites[-1].update({
            "system_scan": own_scan,
            "syscan_problem": syscan.assess(own_scan, now, newest_utc=signatures_newest),
            "system_scan_off": scan_off,
            "syscan_off": syscan.off_text(scan_off),
        })
        # The operator desktop's malware-scan verdicts on this site's machines,
        # each machine's newest scanned backup (vmbackup.desks).
        scanned = scan_verdicts.get(name) or {}
        sites[-1].update({
            "scans": scanned or None,
            "scan_infected": int(scanned.get("infected") or 0),
            "scan_infected_vms": list(scanned.get("infected_vms") or []),
            "scan_incomplete": int(scanned.get("incomplete") or 0),
            # A machine too big for the desk's window, cut off night after night.
            "scan_cut_off": "; ".join(scanned.get("cut_off") or []),
            "scan_full_outdated": int(scanned.get("full_outdated") or 0),
            "scan_problem": "; ".join(infected_text(vm, (scanned.get("vms") or {}).get(vm) or {})
                                      for vm in scanned.get("infected_vms") or []),
            "scan_unchecked": sum(1 for vm in scanned.get("infected_vms") or []
                                  if not ((scanned.get("vms") or {}).get(vm) or {}).get("check")),
        })
        # One number per alarm, decided here from the sentences above, so that a
        # Zabbix trigger reads one item and never ANDs two that are collected a
        # poll apart (docs/MONITORING.md, "One item per alarm"). `scrub_stalled`
        # is a sweep that failed or stopped happening, *not* one that found
        # damage — that is `scrub_bad`, a different and worse alarm.
        sites[-1].update(
            {
                "scrub_stalled": int(bool(sites[-1]["scrub_problem"]) and sites[-1]["scrub_bad"] <= 0),
                "share_bad": int(bool(sites[-1]["share_problem"])),
                "proxmox_bad": int(bool(sites[-1]["proxmox_problem"])),
                "logging_bad": int(bool(sites[-1]["logging_problem"])),
                "host_bad": int(bool(sites[-1]["host_problem"])),
                "repository_bad": int(bool(sites[-1]["repository_problem"])),
                "syscan_bad": int(bool(sites[-1]["syscan_problem"])),
                "inventory_bad": int(bool(sites[-1]["inventory_problem"])),
            }
        )
        if name in held:
            # Frozen or retired: every per-site alarm reads clear, so its Zabbix
            # triggers resolve and stay quiet; the facts above are kept for display.
            sites[-1].update({key: 0 for key in _SITE_ALARMS})
            sites[-1].update({key: "" for key in _SITE_PROBLEMS})

    # Frozen sites are this manager's but are not watched: they are counted on
    # their own and kept out of every total an alarm reads.
    frozen = [site for site in sites if site["state"] == AGENT_FROZEN]
    ours = [site for site in sites if site["admitted"] and site["watched"]]
    pending = [site for site in sites if site["state"] == AGENT_PENDING]
    reporting = [site for site in ours if site["reported"]]
    registry = {
        # Every figure here is about *this manager's* agents, because that is what
        # an operator's alarms are about. A stranger that reports is counted
        # separately, by `pending`: if its rows were summed in, an agent nobody
        # admitted could inflate a total, or turn one unknown into "unknown" for
        # the whole estate, and either way the estate's numbers would depend on
        # who happened to be talking to this appliance.
        "agents": len(ours),
        "reporting": len(reporting),
        # Configured and silent: the roll-call's other half.
        "never_reported": sum(1 for site in ours if not site["reported"]),
        # Heard from, not admitted. This is the number that must be zero, or
        # explained, and it is here rather than buried in the list because a
        # stranger reporting is not something an operator should have to scroll
        # for.
        "pending": len(pending),
        "active": sum(1 for site in ours if site["state"] == AGENT_ACTIVE),
        "degraded": sum(1 for site in ours if site["state"] == AGENT_DEGRADED),
        "stale": sum(1 for site in ours if site["state"] == AGENT_STALE),
        "draining": sum(1 for site in ours if site["state"] == AGENT_DRAINING),
        "retired": sum(1 for site in sites if site["state"] == AGENT_RETIRED),
        "frozen": len(frozen),
        "accepting_work": sum(1 for site in ours if site["accepts_work"]),
        # Declared nothing *while reporting*: unknown, not incapable. Counted so
        # that "every agent is undeclared" is visible as a fact rather than
        # looking like health. An agent that has never reported is not counted
        # here — it has not failed to declare anything, it has said nothing at
        # all, and that is `never_reported` above.
        "capabilities_undeclared": sum(
            1 for site in reporting if not site["capabilities_declared"]
        ),
        "protocol_skewed": sum(1 for site in reporting if site["protocol_skewed"]),
    }
    return {
        # Every agent known: this manager's, and any stranger that reported.
        # `count == reporting + never_reported + pending`, which the tests hold to.
        "count": len(sites),
        # The Zabbix item `vmbackup.sites.sites_reporting` means "sites that have
        # reported", so it keeps reading the reporting count even though the list
        # below now also contains agents expected to report and not doing it.
        "reporting": len(reporting),
        "never_reported": registry["never_reported"],
        "pending": len(pending),
        "stale": sum(1 for site in reporting if site["stale"]),
        "errors": sum(1 for site in reporting if site["last_error"]),
        # A count over sites, with -1 meaning "at least one site does not report
        # boot checks" rather than summing unknowns into a false zero.
        "bootcheck_failed": _sum_across(reporting, "bootcheck_failed"),
        "bootcheck_unproved": _sum_across(reporting, "bootcheck_unproved"),
        "bootcheck_unprovable": _sum_across(reporting, "bootcheck_unprovable"),
        "bootcheck_no_known_good": _sum_across(reporting, "bootcheck_no_known_good"),
        "bootcheck_stale": _sum_across(reporting, "bootcheck_stale"),
        "bootcheck_stale_late": _sum_across(reporting, "bootcheck_stale_late"),
        "bootcheck_stalled": sum(len(s.get("bootcheck_stalled") or []) for s in reporting),
        # VMs at watched sites whose newest offsite copy is missing or late.
        "offsite_late": _sum_across(reporting, "offsite_late"),
        # Watched sites whose bucket keeps copies past its lifecycle rule.
        "offsite_not_deleting": _sum_across(reporting, "offsite_not_deleting"),
        # The site-side counterpart of the appliance's own `vms_overdue` and
        # `vms_never_backed_up`: a site VM that has gone quiet, or one that a
        # schedule promises to capture and never has.
        "vms_overdue": _sum_across(reporting, "vms_overdue"),
        "vms_never": _sum_across(reporting, "vms_never"),
        "vms_renamed": _sum_across(reporting, "vms_renamed"),
        # Stored runs a site's own sweep found no longer matching; -1 while any
        # site has not reported a sweep.
        "scrub_bad": _sum_across(reporting, "scrub_bad"),
        # Sites whose sweep failed or has not completed for two days, and sites
        # whose own share is misbehaving (its bounded read failed, NFS RPCs were
        # retransmitted, or the kernel lost locks — health.share_problem).
        "scrub_stalled": sum(site["scrub_stalled"] for site in reporting),
        "share_bad": sum(site["share_bad"] for site in reporting),
        # Machines whose newest scanned backup holds malware, across sites.
        "scan_infected": sum(site.get("scan_infected", 0) for site in reporting),
        # kvm sites whose node check found something (vmbackup.pvehealth).
        "proxmox_bad": sum(site["proxmox_bad"] for site in reporting),
        # Agents whose audit trail is not recorded or not leaving the machine,
        # or whose forwarding is not what the manager set (vmbackup.logforward).
        "logging_bad": sum(site["logging_bad"] for site in reporting),
        # Agent machines whose own disk, memory, units or clock are wrong.
        "host_bad": sum(site["host_bad"] for site in reporting),
        # Sites whose repository is nearly full (repository_problem).
        "repository_bad": sum(site["repository_bad"] for site in reporting),
        # Agents whose hypervisor shows them no machines while they hold backups.
        "inventory_bad": sum(site["inventory_bad"] for site in reporting),
        # Agents whose weekly scan of their own system found malware, did not run or
        # has old signatures (vmbackup.syscan).
        "syscan_bad": sum(site["syscan_bad"] for site in reporting),
        # Agents with no system scan by decision (removed, refused, not set up): not
        # an alarm, a count to read beside syscan_bad.
        "syscan_off": sum(1 for site in reporting if site.get("syscan_off")),
        "stale_after_seconds": SITE_STALE_SECONDS,
        "registry": registry,
        "sites": sites,
    }


def _sum_across(sites: List[Dict[str, Any]], key: str) -> int:
    """Total a per-site figure, but never report a total that hides an unknown."""
    values = [int(site.get(key, _ABSENT)) for site in sites]
    if any(value < 0 for value in values):
        return _ABSENT
    return sum(values)


def sites_summary(sites: Dict[str, Any]) -> Dict[str, Any]:
    """One number per alarm for the sites block.

    The same keys as before the registry existed, and the same *meanings*, which
    is why ``sites_reporting`` reads ``reporting`` rather than ``count``: the
    sites list now also contains configured agents that have never reported, and
    an item called "sites reporting" must not start counting silent ones. A
    monitoring key that quietly changes meaning is worse than a missing one,
    because the operator's template keeps working and alarms on the wrong number.
    """
    return {
        "sites_reporting": int(sites.get("reporting") or 0),
        "sites_stale": int(sites.get("stale") or 0),
        "sites_errors": int(sites.get("errors") or 0),
        "sites_bootcheck_failed": int(sites.get("bootcheck_failed", _ABSENT)),
        "sites_bootcheck_unproved": int(sites.get("bootcheck_unproved", _ABSENT)),
        "sites_bootcheck_unprovable": int(sites.get("bootcheck_unprovable", _ABSENT)),
        "sites_bootcheck_no_known_good": int(sites.get("bootcheck_no_known_good", _ABSENT)),
        "sites_bootcheck_stale": int(sites.get("bootcheck_stale", _ABSENT)),
        "sites_bootcheck_stale_late": int(sites.get("bootcheck_stale_late", _ABSENT)),
        "sites_bootcheck_stalled": int(sites.get("bootcheck_stalled", _ABSENT)),
        "sites_offsite_late": int(sites.get("offsite_late", _ABSENT)),
        "sites_offsite_not_deleting": int(sites.get("offsite_not_deleting", _ABSENT)),
        "sites_vms_overdue": int(sites.get("vms_overdue", _ABSENT)),
        "sites_vms_never": int(sites.get("vms_never", _ABSENT)),
        # Held VMs renamed on the hypervisor and not yet followed.
        "sites_vms_renamed": int(sites.get("vms_renamed", _ABSENT)),
        "sites_scrub_bad": int(sites.get("scrub_bad", _ABSENT)),
        "sites_scrub_stalled": int(sites.get("scrub_stalled") or 0),
        "sites_share_bad": int(sites.get("share_bad") or 0),
        "sites_scan_infected": int(sites.get("scan_infected") or 0),
        "sites_proxmox_bad": int(sites.get("proxmox_bad") or 0),
        "sites_logging_bad": int(sites.get("logging_bad") or 0),
        "sites_host_bad": int(sites.get("host_bad") or 0),
        "sites_repository_bad": int(sites.get("repository_bad") or 0),
        "sites_inventory_bad": int(sites.get("inventory_bad") or 0),
        "sites_syscan_bad": int(sites.get("syscan_bad") or 0),
        "sites_syscan_off": int(sites.get("syscan_off") or 0),
        # An agent configured here that has never reported, and one reporting
        # that nobody configured: both must be zero or explained.
        "sites_never_reported": int(sites.get("never_reported") or 0),
        "sites_pending": int(sites.get("pending") or 0),
    }
