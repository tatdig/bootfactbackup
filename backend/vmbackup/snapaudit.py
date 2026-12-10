"""Old snapshots on any VM, whoever took them.

:mod:`vmbackup.snapshots` looks after the snapshots this tool takes. Nothing
looked at anybody else's: on 2026-10-02 a Bareos leftover on `mail01`
(48 days, a 99 GB delta) and two forgotten manual snapshots (217 days) were found
by hand. A long-lived snapshot is not a backup — the VM runs on a growing delta
and the eventual consolidation gets slower and riskier.

The scan is a live walk of the inventory, so it runs on its own thread once an
hour and its result is kept in the database. The digest and `/monitor` read that
result rather than reaching vSphere themselves: monitoring must answer when
vSphere is the thing that is broken, and in that case it says so — with the age
of the last good scan — instead of reporting "no old snapshots".

Every snapshot is stored with its creation time, not only the old ones, so the
age is computed when it is read and the threshold can change without a rescan.
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from .config import Config
from .db import Database
from .logging_setup import LoggerLike, NullLogger
from .util import age_seconds, utcnow_iso

SETTING_SCAN = "snapshots.audit"

#: How often the inventory is walked.
SCAN_SECONDS = 3600
#: Wait before the first walk, so a restart does not hit vCenter immediately.
FIRST_SCAN_DELAY_SECONDS = 60
#: A last good scan older than this is reported as stale.
STALE_SECONDS = 3 * SCAN_SECONDS

DAY = 86400


def record_scan(
    database: Database,
    *,
    snapshots: List[Dict[str, Any]],
    unreadable: List[str],
    scanned: int,
    when: Optional[str] = None,
) -> None:
    """Keep a completed scan; it replaces the previous one."""
    database.set_setting(
        SETTING_SCAN,
        json.dumps(
            {
                "scanned_utc": when or utcnow_iso(),
                "scanned": int(scanned),
                "unreadable": sorted(unreadable),
                "snapshots": snapshots,
                "error": None,
                "error_utc": None,
            }
        ),
    )


def record_failure(database: Database, error: str, *, when: Optional[str] = None) -> None:
    """Note a failed scan, keeping the last good result and its time."""
    previous = _load(database)
    previous["error"] = error
    previous["error_utc"] = when or utcnow_iso()
    database.set_setting(SETTING_SCAN, json.dumps(previous))


def run_scan(
    config: Config,
    database: Database,
    *,
    session_factory: Optional[Callable[..., Any]] = None,
    log: Optional[LoggerLike] = None,
) -> bool:
    """Walk the inventory once and record the result. True when it worked."""
    logger = log or NullLogger()
    try:
        from . import vcenter  # noqa: PLC0415

        factory = session_factory or vcenter.session
        with factory(config, logger) as session:
            snapshots, unreadable, scanned = vcenter.scan_all_snapshots(session)
    except Exception as exc:  # noqa: BLE001 - recorded and reported, never raised
        message = f"{type(exc).__name__}: {exc}"
        record_failure(database, message)
        logger.warning(f"Snapshot audit could not read the inventory: {message}")
        return False
    record_scan(database, snapshots=snapshots, unreadable=unreadable, scanned=len(scanned))
    logger.debug(f"Snapshot audit: {len(snapshots)} snapshot(s) on {len(scanned)} VM(s)")
    return True


def _load(database: Database) -> Dict[str, Any]:
    raw = database.get_setting(SETTING_SCAN)
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def old_snapshot_state(
    config: Config, database: Database, *, now_epoch: Optional[float] = None
) -> Dict[str, Any]:
    """Old snapshots as the digest and `/monitor` report them.

    ``checked`` is false when there is no usable scan (never ran, or the last
    good one is stale): that is "could not look", never "none".
    """
    moment = time.time() if now_epoch is None else now_epoch
    days = int(getattr(config.notify, "old_snapshot_days", 7) or 0)
    ignore = set(getattr(config.notify, "old_snapshot_ignore", ()) or ())
    stored = _load(database)

    scanned_utc = stored.get("scanned_utc")
    scan_age = age_seconds(scanned_utc, moment)
    has_vcenter = bool(getattr(getattr(config, "vsphere", None), "host", "") or "")
    # No vCenter here (a manager of other sites only): nothing of the manager's own
    # to check, which is not "could not check".
    checked = days > 0 and (not has_vcenter or (scan_age is not None and scan_age <= STALE_SECONDS))

    old: List[Dict[str, Any]] = []
    ignored = 0
    templates = 0
    if days > 0:
        for entry in stored.get("snapshots") or []:
            # Decided 2026-10-21: a template's snapshots are not leftovers.
            # First, so the digest says why: on a template, not by its name.
            if entry.get("template"):
                templates += 1
                continue
            if entry.get("snapshot") in ignore:
                ignored += 1
                continue
            age = age_seconds(entry.get("created_utc"), moment)
            if age is None or age < days * DAY:
                continue
            old.append(
                {
                    "vm": str(entry.get("vm") or ""),
                    "snapshot": str(entry.get("snapshot") or ""),
                    "created_utc": entry.get("created_utc"),
                    "age_seconds": int(age),
                    "age_days": int(age // DAY),
                    "depth": int(entry.get("depth") or 0),
                }
            )
    # The other sites' hypervisors (2026-10-21: the line said "any VM" and saw one
    # vCenter): each agent lists its own snapshots with its inventory.
    site_rows = site_snapshot_sources(config, database) if days > 0 else []
    for row in site_rows:
        for entry in row.pop("entries", []):
            age = age_seconds(entry.get("created_utc"), moment)
            if age is None or age < days * DAY:
                continue
            old.append({"vm": entry["vm"], "snapshot": entry["snapshot"], "site": row["site"],
                        "kind": entry.get("kind") or "snapshot",
                        "created_utc": entry.get("created_utc"), "age_seconds": int(age),
                        "age_days": int(age // DAY), "depth": 0})
    old.sort(key=lambda item: -item["age_seconds"])

    return {
        "enabled": days > 0,
        "threshold_days": days,
        "checked": checked,
        "scanned_utc": scanned_utc,
        "scan_age_seconds": scan_age,
        "vms_scanned": int(stored.get("scanned") or 0),
        "unreadable": list(stored.get("unreadable") or []),
        "error": stored.get("error"),
        "error_utc": stored.get("error_utc"),
        "ignored": ignored,
        "templates": templates,
        "vcenter": str(getattr(getattr(config, "vsphere", None), "host", "") or ""),
        "vcenter_configured": has_vcenter,
        "sites": site_rows,
        "count": len(old),
        "oldest_age_seconds": old[0]["age_seconds"] if old else 0,
        "snapshots": old,
    }


#: Hypervisors whose agent lists its own snapshots; vmware is the manager's own
#: vCenter scan above, and docker and windows have none to check.
SNAPSHOT_HYPERVISORS = ("hyperv", "libvirt", "kvm")


def site_snapshot_sources(config: Config, database: Database) -> List[Dict[str, Any]]:
    """Per configured site, what its report says of its hypervisor's snapshots:
    ``state`` is ``checked`` (``entries`` and ``vms``), ``unreadable`` (an agent that
    could not list them, or one VM it could not read), ``not_reported`` (an agent
    older than this), ``vcenter`` (covered by the manager's scan) or ``none`` (a
    kind with nothing to check)."""
    rows: List[Dict[str, Any]] = []
    for name in sorted(getattr(config, "sites", None) or {}):
        site = database.get_site(name) or {}
        try:
            report = json.loads(site.get("payload") or "{}")
        except (TypeError, ValueError):
            report = {}
        hypervisor = str(site.get("hypervisor") or report.get("hypervisor") or "").lower()
        row: Dict[str, Any] = {"site": name, "hypervisor": hypervisor, "vms": 0, "entries": [],
                               "unreadable": []}
        if hypervisor == "vmware":
            row["state"] = "vcenter"
        elif hypervisor not in SNAPSHOT_HYPERVISORS:
            row["state"] = "none"
        else:
            inventory = report.get("inventory") if isinstance(report.get("inventory"), dict) else {}
            vms = [vm for vm in inventory.get("vms") or [] if isinstance(vm, dict)]
            if inventory.get("error") or not vms and not inventory:
                row["state"] = "unreadable"
            elif vms and all("snapshots" not in vm for vm in vms):
                row["state"] = "not_reported"
            else:
                row["state"] = "checked"
                row["vms"] = len(vms)
                for vm in vms:
                    snaps = vm.get("snapshots")
                    if snaps is None:
                        row["unreadable"].append(str(vm.get("name") or ""))
                        continue
                    for snap in snaps if isinstance(snaps, list) else []:
                        if isinstance(snap, dict):
                            row["entries"].append({"vm": str(vm.get("name") or ""),
                                                   "snapshot": str(snap.get("name") or ""),
                                                   "kind": str(snap.get("kind") or ""),
                                                   "created_utc": str(snap.get("created_utc") or "")})
        rows.append(row)
    return rows


#: Names this tool gives its own: vmbackup.engine.SNAPSHOT_PREFIX (vSphere) and
#: vmbackup.libvirtcapture.CHECKPOINT_PREFIX (libvirt checkpoints).
OUR_PREFIXES = ("vmbackup-", "bootfact-")


def inventory(config: Config, database: Database, *, now_epoch: Optional[float] = None) -> Dict[str, Any]:
    """Every snapshot the manager knows of, whatever its age - the vCenter scan's and
    each site's - for a support bundle (support's G4: the export kept counts and the
    old ones, and "space does not come back" needs the whole list). Each says whose
    it is, how old, and whether the old-snapshot alarm counts it."""
    moment = time.time() if now_epoch is None else now_epoch
    days = int(getattr(config.notify, "old_snapshot_days", 7) or 0)
    ignore = set(getattr(config.notify, "old_snapshot_ignore", ()) or ())
    stored = _load(database)

    def view(entry: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
        age = age_seconds(entry.get("created_utc"), moment)
        name = str(entry.get("snapshot") or "")
        why = ("a template's" if entry.get("template") else "ignored by name" if name in ignore
               else "old" if age is not None and days and age >= days * DAY else "")
        return {**extra, "vm": str(entry.get("vm") or ""), "snapshot": name,
                "created_utc": entry.get("created_utc"), "age_days": int(age // DAY) if age is not None else None,
                "ours": name.startswith(OUR_PREFIXES), "counted": why == "old", "why": why,
                **{k: entry[k] for k in ("kind", "depth", "description") if entry.get(k) not in (None, "")}}

    sites = []
    for row in site_snapshot_sources(config, database):
        entries = row.pop("entries", [])
        sites.append({**row, "snapshots": [view(e) for e in entries]})
    return {
        "threshold_days": days,
        "vcenter": {"scanned_utc": stored.get("scanned_utc"), "vms_scanned": int(stored.get("scanned") or 0),
                    "unreadable": list(stored.get("unreadable") or []), "error": stored.get("error"),
                    "snapshots": [view(e) for e in stored.get("snapshots") or []]},
        "sites": sites,
    }


def old_snapshot_summary(state: Dict[str, Any]) -> Dict[str, int]:
    """One number per alarm, so a trigger never has to iterate."""
    return {
        "old_snapshots": int(state.get("count") or 0),
        "old_snapshots_oldest_days": int((state.get("oldest_age_seconds") or 0) // DAY),
        # Switched on and no recent scan: the count above means nothing.
        "old_snapshots_unchecked": 1 if state.get("enabled") and not state.get("checked") else 0,
    }


def describe(entry: Dict[str, Any]) -> str:
    """One line for a person: VM, snapshot name, age."""
    created = str(entry.get("created_utc") or "")[:10]
    where = f"{entry['site']}: " if entry.get("site") else ""
    kind = f" ({entry['kind']} checkpoint)" if entry.get("kind") not in (None, "", "snapshot") else ""
    return f"{where}{entry['vm']}: \"{entry['snapshot']}\"{kind}, {entry['age_days']} days old (taken {created})"


class SnapshotAuditor:
    """Walks the inventory once an hour on a daemon thread."""

    def __init__(
        self,
        config: Config,
        database: Database,
        log: Optional[LoggerLike] = None,
        *,
        session_factory: Optional[Callable[..., Any]] = None,
    ) -> None:
        self.config = config
        self.db = database
        self.log: LoggerLike = log or NullLogger()
        self._factory = session_factory
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()

    def start(self) -> None:
        if int(getattr(self.config.notify, "old_snapshot_days", 0) or 0) <= 0:
            self.log.info("Snapshot audit is switched off (notify.old_snapshot_days: 0)")
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="vmbackup-snapaudit", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: int = 10) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None

    def _loop(self) -> None:
        if self._stop.wait(FIRST_SCAN_DELAY_SECONDS):
            return
        while not self._stop.is_set():
            run_scan(self.config, self.db, session_factory=self._factory, log=self.log)
            if self._stop.wait(SCAN_SECONDS):
                break
