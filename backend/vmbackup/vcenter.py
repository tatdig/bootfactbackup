"""The manager's own vCenter, where a build has it.

The manager's old VMware engine (the capture, restore and boot-check code that
ran on the manager before P27, and the vSphere session it reached vCenter with)
is not in every build: the public release leaves it out. Public code reaches it
only through here:

* :func:`available` - whether this build carries it;
* :func:`session` - a vSphere session, or a sentence saying this build has none;
* :func:`tools` - the vCenter-only commands and doctor sections
  (:mod:`vmbackup.vcentertools`), or None.

What that engine left in the database is read here too, without vSphere, so a
manager on either build reports it: the newest boot check per VM (moved from
:mod:`vmbackup.bootcheck`) and the runs that may have left a VM behind (moved
from :mod:`vmbackup.leftovers`). Moved 2026-11-01, no behaviour change.
"""

from __future__ import annotations

import importlib
import importlib.util
import time
from types import ModuleType
from typing import Any, Dict, List, Optional

from .db import Database
from .errors import UnavailableError
from .util import age_seconds, safe_slug

_SESSION_MODULE = "vmbackup.vsphere"
_TOOLS_MODULE = "vmbackup.vcentertools"

#: Said wherever a build without the engine is asked to reach vCenter.
NOT_IN_THIS_BUILD = (
    "This build of the manager has no vCenter support of its own: VMware is backed "
    "up by a vSphere agent."
)


def available() -> bool:
    """True when this build carries the vSphere session."""
    try:
        return importlib.util.find_spec(_SESSION_MODULE) is not None
    except ImportError:
        return False


def session(config, log):
    """A vSphere session for the configured vCenter (use it with ``with``)."""
    if not available():
        raise UnavailableError(NOT_IN_THIS_BUILD)
    return importlib.import_module(_SESSION_MODULE).VmwareSession(config, log)


def scan_all_snapshots(session):
    """Every snapshot in the inventory, for the snapshot audit (vmbackup.snapaudit)."""
    return importlib.import_module(_SESSION_MODULE).scan_all_snapshots(session)


def tools() -> Optional[ModuleType]:
    """The vCenter-only commands and doctor sections, or None in a build without them."""
    try:
        return importlib.import_module(_TOOLS_MODULE)
    except ModuleNotFoundError as exc:
        if exc.name not in (_TOOLS_MODULE, _SESSION_MODULE):
            raise
        return None


# -- boot checks (moved from vmbackup.bootcheck) ------------------------------

PASSED = "passed"
FAILED = "failed"
INCONCLUSIVE = "inconclusive"
RUNNING = "running"
#: An aborted run is not a verdict. It is recorded so it is not mistaken for a
#: check that came back clean, and kept apart from ``failed`` so that cancelling
#: a check does not raise an alarm — the same distinction the restore path makes.
CANCELLED = "cancelled"


def bootcheck_state(
    config, database: Database, *, now_epoch: Optional[float] = None
) -> Dict[str, Any]:
    """The newest check per VM, for `/monitor`, `doctor` and the page."""
    moment = time.time() if now_epoch is None else now_epoch
    rows = database.latest_bootchecks()

    vms: List[Dict[str, Any]] = []
    counts = {PASSED: 0, FAILED: 0, INCONCLUSIVE: 0, CANCELLED: 0}
    newest: Optional[float] = None
    for row in rows:
        stamp = row.get("finished_utc") or row.get("started_utc")
        status = str(row.get("status") or "")
        if status in counts:
            counts[status] += 1
        age = age_seconds(stamp, moment)
        if age is not None and (newest is None or age < newest):
            newest = age
        vms.append(
            {
                "name": str(row.get("vm") or ""),
                "status": status,
                "at_job": row.get("at_job"),
                "finished_utc": row.get("finished_utc"),
                "age_seconds": int(age or 0),
                "seconds": float(row.get("seconds") or 0.0),
                "evidence": str(row.get("evidence") or ""),
                "kept_vm": str(row.get("kept_vm") or ""),
                "job_id": str(row.get("job_id") or ""),
                "error": str(row.get("error") or ""),
            }
        )

    enabled = 1 if (config.bootcheck.datastore or "").strip() else 0
    no_known_good = database.no_known_good_vms() if enabled else []
    return {
        "enabled": enabled,
        "datastore": config.bootcheck.datastore,
        "folder": config.bootcheck.folder,
        "timeout_seconds": int(config.bootcheck.timeout_seconds),
        "checked": len(vms),
        "passed": counts[PASSED],
        "failed": counts[FAILED],
        "inconclusive": counts[INCONCLUSIVE],
        "cancelled": counts[CANCELLED],
        # VMs whose throwaway was left behind for inspection.
        "kept": sum(1 for row in vms if row["kept_vm"]),
        # Age of the newest check, or -1 when there has never been one. A
        # sentinel rather than null: a JSONPath that finds nothing leaves the
        # last value on the item, which reads as current when it is not.
        "last_check_age_seconds": int(newest) if newest is not None else -1,
        # VMs held here with no backup a boot check passed - retention then
        # has nothing to protect and prunes by count. -1 when boot checks are not
        # set up here: no machinery, so not a fact this appliance can state.
        "no_known_good": len(no_known_good) if enabled else -1,
        "no_known_good_vms": no_known_good if enabled else [],
        "vms": vms,
    }


# -- runs that may have left a VM behind (moved from vmbackup.leftovers) ------


def planned_directory(job: Dict[str, Any]) -> Optional[str]:
    """The datastore directory a job's new VM was written into.

    The restore reuses the target name for the directory unless the request
    named one, which is what makes this derivable from the job alone.
    """
    directory = (job.get("datastore_dir") or "").strip()
    if directory:
        return directory.strip("/")
    target = (job.get("new_vm") or "").strip()
    return safe_slug(target) if target else None


def leftover_state(database: Database) -> Dict[str, Any]:
    """The local, vSphere-free view: which runs are unexamined suspicions.

    Deliberately reads only the database, so `/monitor` stays a local read. It
    cannot say whether a VM is really there — only that a run failed after
    registering one and nobody has looked since. Both kinds of record are
    counted: an interrupted restore, and an interrupted boot check.
    """
    jobs = database.restore_leftovers() + [
        {**row, "kind": "bootcheck"} for row in database.bootcheck_leftovers()
    ]
    return {
        "suspects": len(jobs),
        "jobs": [
            {
                "job_id": str(job.get("job_id") or ""),
                "vm": str(job.get("vm") or ""),
                # A boot check records its throwaway ("throwaway"); a restore
                # records the name it was asked for ("new_vm").
                "target": str(job.get("new_vm") or job.get("throwaway") or ""),
                "datastore": job.get("datastore"),
                "directory": planned_directory(job),
                "kind": str(job.get("kind") or "restore"),
                "status": str(job.get("status") or ""),
                "finished_utc": job.get("finished_utc"),
                "error": str(job.get("error") or ""),
            }
            for job in jobs
        ],
    }
