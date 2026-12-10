"""Deleting a backup on purpose, and recording that it was deliberate.

A backup can stop existing in three ways, and they are not equivalent:

1. **Retention pruned it.** Expected, automatic, and the space was needed.
2. **An operator deleted it.** Deliberate, and somebody should be able to say
   who and when.
3. **It is simply gone.** No record, no reason. This is the only one worth
   investigating, and without a record it is indistinguishable from the other
   two.

This module implements (2) and feeds the same record (1) uses, so anything
looking later can tell the three apart. See :mod:`vmbackup.verify`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from .db import REMOVAL_OPERATOR, Database
from .errors import BadRequestError, ConflictError, NotFoundError, VmbackupError
from .logging_setup import LoggerLike, NullLogger


@dataclass
class RemovalResult:
    job_id: str
    vm: str
    run_directory: Optional[str] = None
    images: List[str] = field(default_factory=list)
    files_deleted: bool = False
    marked: int = 0
    #: Space actually returned to the filesystem (allocated blocks).
    bytes_reclaimed: int = 0
    #: What the images appeared to be, i.e. the size of the guest's disks. Kept
    #: only so the two can be told apart in a message; it is never "reclaimed".
    apparent_bytes: int = 0

    def as_dict(self) -> Dict[str, Any]:
        return {
            "job_id": self.job_id,
            "vm": self.vm,
            "run_directory": self.run_directory,
            "images": self.images,
            "files_deleted": self.files_deleted,
            "images_recorded": self.marked,
            "bytes_reclaimed": self.bytes_reclaimed,
            "apparent_bytes": self.apparent_bytes,
        }


def _image_sizes(images: List[str]) -> Dict[str, int]:
    """Allocated bytes per image path, for the removal record.

    A missing or unreadable file is simply absent from the result, so the row
    records nothing rather than recording a zero it cannot support.
    """
    sizes: Dict[str, int] = {}
    for image in images:
        try:
            info = Path(image).stat()
        except OSError:
            continue
        sizes[str(image)] = info.st_blocks * 512
    return sizes


def _directory_size(directory: Path) -> "tuple":
    """``(bytes on disk, apparent bytes)`` for everything under a directory.

    **On disk means allocated blocks, not apparent size.** Stored images are
    sparse raw files: a 120 GiB disk holding 5 GiB of data is a 120 GiB file with
    5 GiB of blocks. Summing ``st_size`` therefore reported "reclaiming 120 GiB"
    for a deletion that returned 5 GiB to the filesystem — or, for a
    zero-change incremental, nothing at all.

    This is the same distinction the repository listing makes with its "on disk"
    column, and for the same reason: apparent size is what the *guest* sees, and
    it is never the answer to "how much space is this using?".
    """
    on_disk = 0
    apparent = 0
    for entry in directory.rglob("*"):
        try:
            if entry.is_file():
                info = entry.stat()
                on_disk += info.st_blocks * 512
                apparent += info.st_size
        except OSError:
            continue
    return on_disk, apparent


def remove_backup(
    database: Database,
    job_id: str,
    *,
    actor: str = "",
    delete_files: bool = True,
    log: Optional[LoggerLike] = None,
) -> RemovalResult:
    """Delete one backup run, recording that it was deliberate.

    Refuses when a surviving image names one of these as its parent: deleting a
    base makes every delta on top of it unrestorable, and "the backup is still
    listed but will not restore" is the worst outcome this module could cause.
    """
    logger = log or NullLogger()

    job = database.get_job(job_id)
    if job is None:
        raise NotFoundError(f"No such job: {job_id}")
    if job.get("kind") != "backup":
        raise BadRequestError(
            f"Job {job_id} is a {job.get('kind')} job, not a backup"
        )

    images = [
        str(disk["image"]) for disk in job["disks"] if disk.get("image")
    ]
    if not images:
        raise BadRequestError(f"Job {job_id} stored no images to delete")

    already = database.images_removed_for_job(job_id)
    if len(already) == len(images):
        raise ConflictError(
            f"Job {job_id} has already been removed "
            f"({already[0].get('removed_reason')} at {already[0].get('removed_utc')})"
        )

    # Refuse to break a chain.
    dependents = database.images_depending_on(images)
    if dependents:
        # Job id and time, not just "w11 disk 2000": two dependents on the same
        # disk are two different jobs, and naming only the disk makes a normal
        # chain look like a fork.
        listed = ", ".join(
            f"{row['vm']} disk {row['disk_key']} "
            f"(job {str(row['job_id'])[:8]}, {row['created_utc']})"
            for row in dependents[:5]
        )
        if len(dependents) > 5:
            listed += f", and {len(dependents) - 5} more"
        plural = "image is" if len(dependents) == 1 else "images are"
        raise ConflictError(
            f"Refusing to delete job {job_id}: {len(dependents)} later {plural} "
            f"built on it — {listed}. Deleting it would leave "
            f"{'that image' if len(dependents) == 1 else 'those images'} "
            "unrestorable. Delete the newer backups first."
        )

    run_directory = Path(images[0]).parent
    result = RemovalResult(
        job_id=job_id, vm=str(job["vm"]), run_directory=str(run_directory),
        images=images,
    )

    if delete_files:
        # The directory holds only this job's images — run labels are unique per
        # job — but check rather than assume, because getting it wrong deletes
        # somebody else's backup.
        others = [
            str(other["image"])
            for other in database.list_images_for_rehash(job["vm"])
            if str(other["job_id"]) != job_id
            and Path(str(other["image"])).parent == run_directory
        ]
        if others:
            raise ConflictError(
                f"Refusing to remove {run_directory}: it also holds images from "
                f"another backup ({', '.join(Path(o).name for o in others[:3])})"
            )

        if run_directory.is_dir():
            import shutil

            # Measure before deleting: once the files are gone, how much space
            # they occupied is unknowable, and the removal record is the only
            # place that answer can live.
            result.bytes_reclaimed, result.apparent_bytes = _directory_size(
                run_directory
            )
            per_image = _image_sizes(images)
            try:
                shutil.rmtree(run_directory)
                result.files_deleted = True
                logger.info(
                    f"Deleted {run_directory} "
                    f"({result.bytes_reclaimed} bytes on disk, "
                    f"{result.apparent_bytes} apparent)"
                )
            except OSError as exc:
                raise VmbackupError(
                    f"Could not delete {run_directory}: {exc}"
                ) from exc
        else:
            per_image = {}

    result.marked = database.mark_images_removed(
        images=images,
        reason=REMOVAL_OPERATOR,
        actor=actor,
        freed_bytes=per_image if delete_files else None,
    )
    logger.info(
        f"Recorded {result.marked} image(s) of job {job_id} as removed by "
        f"{actor or 'an operator'}"
    )
    return result
