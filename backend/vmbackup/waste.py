"""Repository space held by things nobody needs.

Two ways the repository ends up holding bytes that buy nothing:

**A failed run's published images.** A run that dies part-way has already moved
whatever it finished into the repository, and those images stay. Sometimes they
are load-bearing — a later backup can legitimately chain onto an image whose own
run failed afterwards — and sometimes they are pure leftovers: measured here at
**45 GiB twice**, both times removed by hand with `vmbackup delete`. Nothing
reported either case, so the space was invisible until somebody counted.

**The same content stored twice.** Measured on this repository: `mail01`'s
two fulls are byte-identical (45.19 GiB each, and the same recorded digest), and
so are `game01`'s (10.96 GiB each) — **56.14 GiB, 36% of the repository**.
Retention keeps the newest two *chains* and every chain begins with a full, so a
VM whose disk does not change between fulls stores the same bytes again every
cycle. Compression would shrink both copies; not writing the second copy at all
is the cheaper answer, and neither is a decision this module makes. It makes the
waste *visible*, which is what E10 taught this codebase to do before touching
storage.

Everything here is a local read: database rows and a `stat` per image. Nothing is
deleted, and every figure is the bytes actually occupied rather than the apparent
size of the guest's disk.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from .db import Database
from .holes import allocated_bytes
from .logging_setup import LoggerLike, NullLogger


def _stored(path: str) -> int:
    """What an image occupies on the share, or 0 when it is not there."""
    value = allocated_bytes(Path(path))
    return value if value > 0 else 0


@dataclass
class DuplicateGroup:
    """One VM's disk, stored more than once with the same content digest."""

    vm: str
    disk_key: str
    digest: str
    images: List[str] = field(default_factory=list)
    jobs: List[str] = field(default_factory=list)
    backup_type: str = ""
    apparent_bytes: int = 0
    #: What the *extra* copies cost: everything but the first, measured as
    #: occupied bytes rather than apparent size.
    wasted_bytes: int = 0

    def as_dict(self) -> Dict[str, Any]:
        return {
            "vm": self.vm,
            "disk_key": self.disk_key,
            "digest": self.digest,
            "images": list(self.images),
            "jobs": list(self.jobs),
            "backup_type": self.backup_type,
            "apparent_bytes": self.apparent_bytes,
            "wasted_bytes": self.wasted_bytes,
        }


@dataclass
class FailedRun:
    """A run that failed after publishing images, and whether they can go."""

    job_id: str
    vm: str
    status: str
    finished_utc: Optional[str]
    error: str
    images: List[str] = field(default_factory=list)
    disk_keys: List[str] = field(default_factory=list)
    stored_bytes: int = 0
    #: Images that claim one of these as their parent. When there are any, this
    #: space is doing work and must not be tidied away.
    dependents: int = 0

    @property
    def removable(self) -> bool:
        return self.dependents == 0

    def as_dict(self) -> Dict[str, Any]:
        return {
            "job_id": self.job_id,
            "vm": self.vm,
            "status": self.status,
            "finished_utc": self.finished_utc,
            "error": self.error,
            "images": list(self.images),
            "disk_keys": list(self.disk_keys),
            "stored_bytes": self.stored_bytes,
            "dependents": self.dependents,
            "removable": self.removable,
        }


def duplicate_groups(
    database: Database, *, log: Optional[LoggerLike] = None
) -> List[DuplicateGroup]:
    """Live images whose content digest repeats within one VM's disk.

    Grouped on the recorded digest, which covers the non-zero data of an image
    and therefore its content: two rows with the same digest in the same place
    hold the same bytes. Only *live* images count — a removed one is not costing
    anything — and a group of identical empty deltas (no bytes at all) is left
    out, because reporting 0 B as waste is noise.
    """
    logger = log or NullLogger()
    rows = database.live_backup_images()

    groups: Dict[tuple, DuplicateGroup] = {}
    for row in rows:
        key = (row["vm"], row["disk_key"], row["sha256"])
        group = groups.get(key)
        if group is None:
            group = DuplicateGroup(
                vm=str(row["vm"] or ""),
                disk_key=str(row["disk_key"] or ""),
                digest=str(row["sha256"]),
                backup_type=str(row["backup_type"] or ""),
            )
            groups[key] = group
        group.images.append(str(row["image"]))
        group.jobs.append(str(row["job_id"] or ""))
        group.apparent_bytes = max(group.apparent_bytes, int(row["size_bytes"] or 0))

    found: List[DuplicateGroup] = []
    for group in groups.values():
        if len(group.images) < 2:
            continue
        sizes = sorted((_stored(image) for image in group.images), reverse=True)
        group.wasted_bytes = sum(sizes[1:])
        if group.wasted_bytes <= 0:
            logger.debug(
                f"{group.vm} disk {group.disk_key}: {len(group.images)} identical "
                "images, but they occupy nothing"
            )
            continue
        found.append(group)

    found.sort(key=lambda group: group.wasted_bytes, reverse=True)
    return found


def failed_runs(
    database: Database, *, log: Optional[LoggerLike] = None
) -> List[FailedRun]:
    """Failed or cancelled runs that still have images in the repository.

    ``removable`` is the interesting half: an image a later backup built on is
    doing work, and removing it would break that chain — so the report says so
    rather than offering a cleanup that would fail (or worse, succeed).
    """
    logger = log or NullLogger()
    rows = database.failed_run_images()

    runs: Dict[str, FailedRun] = {}
    for row in rows:
        job_id = str(row["job_id"] or "")
        run = runs.get(job_id)
        if run is None:
            run = FailedRun(
                job_id=job_id,
                vm=str(row["vm"] or ""),
                status=str(row["status"] or ""),
                finished_utc=row["finished_utc"],
                error=str(row["error"] or ""),
            )
            runs[job_id] = run
        run.images.append(str(row["image"]))
        run.disk_keys.append(str(row["disk_key"] or ""))
        run.stored_bytes += _stored(str(row["image"]))

    found = list(runs.values())
    for run in found:
        run.dependents = len(database.images_depending_on(run.images))
        if not run.removable:
            logger.debug(
                f"{run.vm}: {run.dependents} later image(s) build on the images of "
                f"failed run {run.job_id[:8]}, so they are not spare"
            )
    return found


def report(
    database: Database, *, log: Optional[LoggerLike] = None
) -> Dict[str, Any]:
    """Both kinds of held space, with the figures a decision needs."""
    logger = log or NullLogger()
    duplicates = duplicate_groups(database, log=logger)
    failures = failed_runs(database, log=logger)

    return {
        "duplicates": {
            "groups": [group.as_dict() for group in duplicates],
            "extra_images": sum(len(group.images) - 1 for group in duplicates),
            "wasted_bytes": sum(group.wasted_bytes for group in duplicates),
        },
        "failed_runs": {
            "jobs": [run.as_dict() for run in failures],
            "images": sum(len(run.images) for run in failures),
            "stored_bytes": sum(run.stored_bytes for run in failures),
            # Only the part nothing depends on: the rest is load-bearing.
            "removable_bytes": sum(
                run.stored_bytes for run in failures if run.removable
            ),
            "removable_jobs": sum(1 for run in failures if run.removable),
        },
    }


def summary(state: Dict[str, Any]) -> Dict[str, int]:
    """Flat counts, so no monitoring trigger has to iterate.

    Always present and always numeric: a JSONPath that finds nothing leaves the
    item on its previous value, which is a lie that persists.
    """
    duplicates = state.get("duplicates") or {}
    failures = state.get("failed_runs") or {}
    return {
        "held_duplicate_groups": len(duplicates.get("groups") or []),
        "held_duplicate_extra_images": int(duplicates.get("extra_images") or 0),
        "held_duplicate_bytes": int(duplicates.get("wasted_bytes") or 0),
        "held_failed_jobs": len(failures.get("jobs") or []),
        "held_failed_bytes": int(failures.get("stored_bytes") or 0),
        "held_failed_removable_bytes": int(failures.get("removable_bytes") or 0),
    }


