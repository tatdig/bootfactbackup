"""vCenter's own record of the last days: its tasks and its events (support's G5).

A chain reset was inferred from two full backups a day apart, and a snapshot that
would not consolidate from our side of the log alone: the bundle held what this
tool did and nothing of what vCenter saw (0 lines of a task or a CBT reset in the
manager's journal, support's review of 2026-10-31). vCenter keeps both:

* its tasks (TaskHistoryCollector): snapshot create and remove, consolidation,
  reconfiguration - which is how a CBT reset or a disk change shows - migration,
  each with who started it, when, how it ended and its error;
* its events (EventHistoryCollector), only those that say something of a VM's
  health or life: everything of category warning or error, power, migration,
  reconfiguration and alarm changes, and what an operator did to the hosts and to
  permissions: maintenance, shutdown, a host removed or added, a logged note, a
  permission or role changed. Not the logins and logouts, which are most of
  any vCenter's events (each backup opens a session).

Read only, a page at a time, and at most :data:`MOST` of each: a bundle stays small.

An event this tool's vSphere library cannot read (a type newer than it, such as the
``ContentLibraryItem`` an EAM issue carried on 2026-11-04) fails its whole page, and
the collector does not move past it: every read after fails the same. The history
was lost whole for two such events. Now the reader steps over one in time, keeps
the rest and says which second it left out (:func:`_drain_events`).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

#: At most this many tasks, and this many events, newest kept.
MOST = 5000
#: An event said again and again - the same kind, VM and message - is kept this
#: many times, then counted: 4,319 failed logins of one account in 3 days were 94%
#: of this vCenter's events on 2026-11-03 and buried the rest.
REPEATS = 5
PAGE = 500
#: At most this many unreadable events stepped over; past it the rest is left out.
MOST_UNREADABLE = 20
#: What a page fails with when it holds a type the library does not know.
UNREADABLE = (TypeError, KeyError)
#: Events that are not a warning or an error and still belong in an incident's story.
EVENT_TYPES = (
    "VmReconfiguredEvent", "VmPoweredOnEvent", "VmPoweredOffEvent", "VmSuspendedEvent", "VmResettingEvent",
    "VmGuestRebootEvent", "VmGuestShutdownEvent", "VmMigratedEvent", "VmRelocatedEvent", "DrsVmMigratedEvent",
    "VmRemovedEvent", "VmRegisteredEvent", "VmRenamedEvent", "AlarmStatusChangedEvent",
    # What an operator did to the hosts and to who may do what: the 2026-11-03 outage
    # began with a host put in maintenance and shut down ("ups"), and ended with hosts
    # removed and added back and an agent's role gone - none of it a warning or error.
    "EnteringMaintenanceModeEvent", "EnteredMaintenanceModeEvent", "ExitMaintenanceModeEvent",
    "HostShutdownEvent", "HostRemovedEvent", "HostAddedEvent", "HostConnectedEvent", "GeneralUserEvent",
    "PermissionAddedEvent", "PermissionRemovedEvent", "PermissionUpdatedEvent", "RoleUpdatedEvent",
)


def _utc(value: Any) -> Optional[str]:
    if not isinstance(value, datetime):
        return None
    moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fault(error: Any) -> Optional[str]:
    if error is None:
        return None
    message = getattr(error, "localizedMessage", None) or getattr(getattr(error, "fault", None), "msg", None)
    return str(message or type(getattr(error, "fault", error)).__name__)


def _drain(collector, read, *, most: int = MOST) -> List[Any]:
    """Every item a history collector holds, oldest first, the newest ``most`` kept."""
    items: List[Any] = []
    try:
        while True:
            page = read(collector, PAGE) or []
            if not page:
                break
            items.extend(page)
            if len(items) > 2 * most:  # keep memory bounded on a busy vCenter
                items = items[-most:]
    finally:
        try:
            collector.DestroyCollector()
        except Exception:  # noqa: BLE001 - it expires on its own
            pass
    return items[-most:]


def _read_once(make: Callable[[datetime], Any], read, at: datetime, count: int) -> List[Any]:
    """One read of ``count`` from a collector started at ``at``, the collector destroyed."""
    collector = make(at)
    try:
        return read(collector, count) or []
    finally:
        try:
            collector.DestroyCollector()
        except Exception:  # noqa: BLE001 - it expires on its own
            pass


def _first_readable(make: Callable[[datetime], Any], read, after: datetime, until: datetime) -> datetime:
    """The earliest time, to the second, after ``after`` from which a collector's
    first read works: just past the unreadable event (none lies between ``after``
    and it, since ``after`` is the last one read before it).

    It steps forward first, 1 s, 2 s, 4 s..., and halves only within the last step:
    halving from ``until`` assumed a single unreadable event, and with a second one
    later a probe beyond it failed and the readable events between the two were
    left out (bundle 20261107T153028Z lost 30 between 01:17 and 01:55 on 2026-11-04)."""
    def readable(at: datetime) -> bool:
        try:
            # An empty single read can be vCenter's early empty page: a page then says.
            return bool(_read_once(make, read, at, 1)) or _read_once(make, read, at, PAGE) is not None
        except UNREADABLE:
            return False

    step = timedelta(seconds=1)
    while True:
        probe = min(after + step, until)
        if probe >= until or readable(probe):
            break
        after, step = probe, step * 2
    while (probe - after) > timedelta(seconds=1):
        middle = after + (probe - after) / 2
        if readable(middle):
            probe = middle
        else:
            after = middle
    return probe


def _drain_events(make: Callable[[datetime], Any], read, since: datetime, now: datetime, *,
                  stamp: Callable[[Any], Optional[datetime]] = lambda e: getattr(e, "createdTime", None),
                  most: int = MOST) -> Tuple[List[Any], List[Dict[str, Any]]]:
    """Every event the collectors that ``make(begin)`` returns hold from ``since``,
    and the stretches left out because an event in them could not be read.

    A failed page is read again one event at a time from the last time read, to
    find the last readable one; the first readable start after it is then found
    by stepping forward and halving (:func:`_first_readable`), and reading goes on
    from there. The
    same event can come twice across the restarts: the caller keys them."""
    items: List[Any] = []
    skipped: List[Dict[str, Any]] = []
    begin = since
    while True:
        collector, last, error = make(begin), None, None
        try:
            while True:
                page = read(collector, PAGE) or []
                if not page:
                    break
                items.extend(page)
                last = stamp(page[-1]) or last
                if len(items) > 2 * most:
                    items = items[-most:]
        except UNREADABLE as exc:
            error = exc
        finally:
            try:
                collector.DestroyCollector()
            except Exception:  # noqa: BLE001 - it expires on its own
                pass
        if error is None:
            return items[-most:], skipped
        after, stuck = last or begin, False
        while True:
            collector = make(after)
            try:
                while True:
                    page = read(collector, 1) or []
                    if not page:
                        break
                    items.extend(page)
                    after = stamp(page[0]) or after
            except UNREADABLE:
                stuck = True
            finally:
                try:
                    collector.DestroyCollector()
                except Exception:  # noqa: BLE001 - it expires on its own
                    pass
            if stuck:
                break
            # Empty: the end, or vCenter's early empty page, which it gives for small
            # pages (2026-11-07: 1, 1, 1, 1, then nothing of 296). A page says which;
            # one that holds the unreadable event is halved until it reads.
            count, page = PAGE, None
            while count > 1 and page is None:
                try:
                    page = _read_once(make, read, after, count)
                except UNREADABLE:
                    count //= 2
            if page is None:
                stuck = True
                break
            newer = [e for e in page if (stamp(e) or after) > after]
            if not newer:
                if count == PAGE:
                    return items[-most:], skipped
                stuck = True
                break
            items.extend(page)
            after = stamp(page[-1]) or after
            if len(items) > 2 * most:
                items = items[-most:]
        begin = _first_readable(make, read, after, now)
        # The end rounded up: the left-out stretch is reported no shorter than it is.
        skipped.append({"after_utc": _utc(after), "until_utc": _utc(begin + timedelta(microseconds=999999)),
                        "error": f"{type(error).__name__}: {error}"[:200]})
        if len(skipped) >= MOST_UNREADABLE:
            skipped.append({"after_utc": _utc(begin), "until_utc": _utc(now),
                            "error": f"more than {MOST_UNREADABLE} unreadable events: the rest left out"})
            return items[-most:], skipped


def task_view(info: Any) -> Dict[str, Any]:
    reason = getattr(info, "reason", None)
    return {
        "started_utc": _utc(getattr(info, "startTime", None) or getattr(info, "queueTime", None)),
        "finished_utc": _utc(getattr(info, "completeTime", None)),
        "task": str(getattr(info, "descriptionId", "") or getattr(info, "name", "") or ""),
        "vm": str(getattr(info, "entityName", "") or ""),
        "state": str(getattr(info, "state", "") or ""),
        "error": _fault(getattr(info, "error", None)),
        "by": str(getattr(reason, "userName", "") or type(reason).__name__ if reason is not None else ""),
    }


def event_view(event: Any) -> Dict[str, Any]:
    vm = getattr(getattr(event, "vm", None), "name", "") or ""
    kind = type(event).__name__.split(".")[-1]
    if kind == "EventEx" and getattr(event, "eventTypeId", None):
        kind = str(event.eventTypeId)
    return {
        "time_utc": _utc(getattr(event, "createdTime", None)),
        "event": kind,
        "severity": str(getattr(event, "severity", "") or ""),
        "vm": str(vm),
        "host": str(getattr(getattr(event, "host", None), "name", "") or ""),
        "message": str(getattr(event, "fullFormattedMessage", "") or "").strip()[:1000],
        "by": str(getattr(event, "userName", "") or ""),
    }


def collect(content: Any, since: datetime, *, now: Optional[datetime] = None) -> Dict[str, Any]:
    """The tasks and events since ``since`` of the vCenter (or ESXi) ``content`` is from."""
    from pyVmomi import vim  # noqa: PLC0415

    now = now or datetime.now(timezone.utc)
    tasks = _drain(
        content.taskManager.CreateCollectorForTasks(
            vim.TaskFilterSpec(time=vim.TaskFilterSpec.ByTime(timeType="startedTime", beginTime=since))),
        lambda c, n: c.ReadNextTasks(n))
    events: Dict[int, Any] = {}
    unreadable: List[Dict[str, Any]] = []
    for kind in ({"category": ["warning", "error"]}, {"eventTypeId": list(EVENT_TYPES)}):
        def make(begin: datetime, kind=kind):
            return content.eventManager.CreateCollectorForEvents(
                vim.event.EventFilterSpec(time=vim.event.EventFilterSpec.ByTime(beginTime=begin), **kind))
        found, skipped = _drain_events(make, lambda c, n: c.ReadNextEvents(n), since, now)
        unreadable.extend(skipped)
        for event in found:
            events[int(getattr(event, "key", id(event)))] = event
    found_events = sorted(events.values(), key=lambda e: (getattr(e, "createdTime", None) or since))
    kept, repeated = collapse([event_view(e) for e in found_events])
    return {"since_utc": _utc(since), "tasks": [task_view(t) for t in tasks], "events": kept[-MOST:],
            "repeated": repeated, "tasks_capped": len(tasks) >= MOST, "events_capped": len(found_events) >= MOST,
            "unreadable": unreadable}


def collapse(events: List[Dict[str, Any]]) -> "tuple[List[Dict[str, Any]], List[Dict[str, Any]]]":
    """The events with each one said again and again kept :data:`REPEATS` times, and
    for those, one line each: how often, first and last."""
    seen: Dict[tuple, Dict[str, Any]] = {}
    kept = []
    for event in events:
        key = (event["event"], event["vm"], event["message"])
        count = seen.setdefault(key, {"event": event["event"], "vm": event["vm"], "message": event["message"],
                                      "count": 0, "first_utc": event["time_utc"]})
        count["count"] += 1
        count["last_utc"] = event["time_utc"]
        if count["count"] <= REPEATS:
            kept.append(event)
    repeated = sorted((c for c in seen.values() if c["count"] > REPEATS), key=lambda c: -c["count"])
    return kept, repeated
