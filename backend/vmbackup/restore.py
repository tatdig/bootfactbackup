"""Rebuild a disk from a backup chain.

An incremental backup is only worth having if it can be turned back into a
whole disk. Doing that means applying a full image and then every delta in
order — and doing it *sparsely*: a delta file is the same apparent size as the
disk but holds only the blocks that changed, so reading it end to end and
writing it out would overwrite everything the base just restored with zeros.

The allocated ranges of a sparse file are found with ``SEEK_DATA``/``SEEK_HOLE``,
which the kernel answers from the filesystem's extent map, so only real data is
ever copied. On a filesystem that does not support those (or an image with no
sparse structure) it falls back to a straight copy, which is always correct,
just slower.
"""

from __future__ import annotations

import errno
import hashlib
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import holes
from .db import Database
from .digest import DIGEST_KIND_FILE
from .verify import (
    STATUS_MISSING,
    STATUS_OK,
    STATUS_UNREADABLE,
    digest_status_with_map,
)
from .errors import JobCancelled, NotFoundError, VmbackupError
from .logging_setup import LoggerLike, NullLogger
from .util import safe_slug

#: Read granularity when copying data ranges.
CHUNK = 4 * 1024 * 1024


@dataclass
class RestoreStep:
    """One image in a chain, in the order it must be applied."""

    image: str
    backup_type: str
    job_id: str
    created_utc: Optional[str]
    sha256: Optional[str]
    #: Which algorithm produced `sha256`; None/absent means the legacy
    #: sequential whole-file digest.
    hash_kind: Optional[str] = None
    #: Where the changed-block extent list for this delta was written.
    extents_file: Optional[str] = None
    #: The declared changed ranges, loaded from that file. This, not the image's
    #: allocation map, is the authoritative statement of what a delta contains.
    extents: List[tuple] = field(default_factory=list)
    #: Whether the changed-block set was recorded at all. An *empty* list is a
    #: legitimate answer meaning "nothing changed"; a delta whose extent set is
    #: simply absent is unknown, and applying it as if it were empty would erase
    #: base data. The two must not be conflated.
    extents_recorded: bool = False

    @property
    def exists(self) -> bool:
        return Path(self.image).is_file()


@dataclass
class RestorePlan:
    """Everything needed to rebuild one disk."""

    vm: str
    disk_key: str
    label: str
    size_bytes: int
    steps: List[RestoreStep] = field(default_factory=list)

    @property
    def delta_count(self) -> int:
        return max(0, len(self.steps) - 1)

    def describe(self) -> str:
        return (
            f"disk {self.disk_key} ({self.label}): "
            f"{len(self.steps)} file(s), {self.delta_count} incremental(s), "
            f"{self.size_bytes} bytes"
        )


def build_plan(
    database: Database,
    vm: str,
    *,
    at: Optional[str] = None,
    disk_key: Optional[str] = None,
) -> List[RestorePlan]:
    """Resolve the chain to restore for each disk of a VM.

    ``at`` may be a job id or an ISO timestamp; the newest chain at or before it
    is used. Without it, the newest chain per disk is chosen.
    """
    vm = vm.strip()
    plans: List[RestorePlan] = []

    # Resolve the requested point once, before scanning images.
    point_time, point_rowid = _resolve_point(database, vm, at)

    with database._lock:  # noqa: SLF001 - Database owns its connection
        rows = database._conn.execute(  # noqa: SLF001
            """
            SELECT d.disk_key, d.label, d.image, d.size_bytes, d.backup_type,
                   d.parent_image, j.created_utc, j.id AS job_id,
                   j.rowid AS job_rowid
              FROM job_disks d
              JOIN jobs j ON j.id = d.job_id
             WHERE j.vm = ?
               -- Only backups. A restore also records the image it rebuilt, in
               -- the staging area; without this it becomes the "newest image"
               -- and the chain is resolved against a file that is not in the
               -- repository.
               AND j.kind = 'backup'
               -- And only images that are still there. A removed one keeps its
               -- recorded path, so it would otherwise be chosen and then fail
               -- as a missing chain member.
               AND d.removed_utc IS NULL
               AND d.status = 'success'
               AND d.image IS NOT NULL
             ORDER BY j.created_utc DESC, j.rowid DESC
            """,
            (vm,),
        ).fetchall()

    if not rows:
        # "Never backed up" and "everything was removed" are different answers.
        # The second has an explanation on record, and saying so saves somebody
        # hunting for a backup that retention pruned exactly as configured.
        removed = database.list_images_for_rehash(vm, include_removed=True)
        if removed and all(row.get("removed_utc") for row in removed):
            reasons = sorted(
                {str(row.get("removed_reason") or "no reason recorded") for row in removed}
            )
            raise NotFoundError(
                f"Every stored backup of '{vm}' has been removed "
                f"({', '.join(reasons)}). Nothing is available to restore."
            )
        raise NotFoundError(f"No successful backup images recorded for VM '{vm}'")

    # Newest image per disk, at or before the requested point.
    chosen: dict = {}
    for row in rows:
        key = row["disk_key"]
        if key in chosen:
            continue
        if disk_key is not None and key != disk_key:
            continue
        if not _at_or_before(row, point_time, point_rowid):
            continue
        chosen[key] = row

    if disk_key is not None and disk_key not in chosen:
        raise NotFoundError(
            f"No backup of disk {disk_key} for VM '{vm}'"
            + (f" at or before {at}" if at else "")
        )

    if not chosen:
        raise NotFoundError(
            f"No backup of VM '{vm}' exists at or before {at}"
        )

    for key, row in sorted(chosen.items(), key=lambda item: item[0]):
        chain = database.chain_for_image(row["image"])
        if not chain:
            raise VmbackupError(
                f"The backup chain for disk {key} of '{vm}' is incomplete or broken. "
                "Refusing to restore a partial disk — check that the earlier images "
                "still exist in the repository."
            )

        size = int(row["size_bytes"] or 0)
        plan = RestorePlan(
            vm=vm,
            disk_key=str(key),
            label=str(row["label"] or f"Disk {key}"),
            size_bytes=size,
            steps=[
                RestoreStep(
                    image=str(entry["image"]),
                    backup_type=str(entry.get("backup_type") or "full"),
                    job_id=str(entry.get("job_id") or ""),
                    created_utc=entry.get("created_utc"),
                    sha256=entry.get("sha256"),
                    hash_kind=entry.get("hash_kind"),
                    extents_file=entry.get("extents_file"),
                    extents=_load_extents(entry.get("extents_file")),
                    extents_recorded=_extents_recorded(entry),
                )
                for entry in chain
            ],
        )
        plans.append(plan)

    return plans


def _resolve_point(database: Database, vm: str, at: Optional[str]):
    """Turn ``at`` into a comparable point in time.

    Returns ``(timestamp, job_rowid)``. ``at`` may be a job id or an RFC 3339
    timestamp, or None for "the newest backup". For a job id the job's own
    insertion order is kept as a tiebreaker, because ``created_utc`` only has
    second precision and two jobs can share a second.
    """
    if not at:
        return None, None

    if _looks_like_timestamp(at):
        return at, None

    with database._lock:  # noqa: SLF001 - Database owns its connection
        row = database._conn.execute(  # noqa: SLF001
            "SELECT rowid AS job_rowid, created_utc FROM jobs WHERE id = ? LIMIT 1",
            (at,),
        ).fetchone()

    if row is None:
        raise NotFoundError(f"No such job: {at}")

    return row["created_utc"], int(row["job_rowid"])


def _at_or_before(row, point_time: Optional[str], point_rowid: Optional[int]) -> bool:
    """Whether this image existed at the requested point.

    With no point, everything qualifies. Otherwise the image must not be newer
    than the target; when the target came from a job id, the rowid breaks ties
    within the same second so a delta taken just after it is excluded.
    """
    if point_time is None and point_rowid is None:
        return True

    created = row["created_utc"] or ""

    if point_time is not None:
        if created < point_time:
            return True
        if created > point_time:
            return False

    if point_rowid is None:
        return True

    return int(row["job_rowid"]) <= point_rowid


def _looks_like_timestamp(value: str) -> bool:
    text = (value or "").strip()
    return len(text) >= 10 and text[:4].isdigit() and text[4] == "-" and text[7] == "-"


# ---------------------------------------------------------------------------
# applying a chain
# ---------------------------------------------------------------------------


def copy_allocated(
    source: Path,
    target,
    *,
    cancel_event=None,
    on_bytes: Optional[Callable[[int], None]] = None,
    runs: Optional[List[Tuple[int, int]]] = None,
) -> int:
    """Copy the ranges of ``source`` that hold data into an open binary target.

    ``target`` must already be positioned by this function; it is sought to the
    right offset for each range. Returns the number of bytes copied.

    ``runs`` is the map from :mod:`vmbackup.holes`, when the caller has one it is
    entitled to trust: the image's digest was just verified with that same map, so
    a map that omitted data would have produced a mismatch rather than a hole
    here. Without it the kernel is asked, and a filesystem that cannot answer —
    NFSv3, which reports whole files as data — means reading and writing the
    whole apparent size, holes included. That is what made a 120 GiB disk holding
    5 GiB cost 121 GiB of local staging.
    """
    if runs is not None:
        return _copy_runs(source, target, runs, cancel_event=cancel_event, on_bytes=on_bytes)

    copied = 0
    fd = os.open(str(source), os.O_RDONLY)

    try:
        size = os.fstat(fd).st_size
        offset = 0
        sparseness_supported = True

        while offset < size:
            if cancel_event is not None and cancel_event.is_set():
                raise JobCancelled("Cancelled by operator")

            if sparseness_supported:
                try:
                    data_start = os.lseek(fd, offset, os.SEEK_DATA)
                except OSError as exc:
                    if exc.errno in (errno.ENXIO,):
                        break  # no more data: the rest is a hole
                    # ENOTSUP / EINVAL: this filesystem cannot tell us. Copy the
                    # remainder linearly instead of silently restoring zeros.
                    sparseness_supported = False
                    data_start = offset
                except ValueError:
                    sparseness_supported = False
                    data_start = offset

                if sparseness_supported:
                    try:
                        hole_start = os.lseek(fd, data_start, os.SEEK_HOLE)
                    except OSError:
                        hole_start = size
                else:
                    hole_start = size
            else:
                data_start = offset
                hole_start = size

            os.lseek(fd, data_start, os.SEEK_SET)
            target.seek(data_start)

            remaining = hole_start - data_start
            while remaining > 0:
                # Checked per chunk, not only per region. A region is "one run of
                # allocated bytes", which for a raw image can be tens of
                # gigabytes: a cancel that was only consulted at region
                # boundaries left the operator watching a copy that appeared
                # unstoppable (observed at 43% of a 55 GiB disk).
                if cancel_event is not None and cancel_event.is_set():
                    raise JobCancelled("Cancelled by operator")

                chunk = os.read(fd, min(CHUNK, remaining))
                if not chunk:
                    break
                target.write(chunk)
                remaining -= len(chunk)
                copied += len(chunk)
                if on_bytes is not None:
                    on_bytes(copied)

            offset = hole_start if hole_start > data_start else data_start + 1
    finally:
        os.close(fd)

    return copied


def _extents_recorded(entry: Dict[str, Any]) -> bool:
    """Whether a delta's changed-block set is recorded well enough to apply.

    Two records count as "known":

    * the extent list file, which may legitimately be **empty** (nothing
      changed), and
    * a recorded ``changed_bytes`` of exactly zero, which is the same statement
      made before empty extent lists were written to disk. Consulting it keeps
      existing chains restorable instead of stranding them.

    ``changed_bytes`` of ``None`` means "not recorded", which is *not* zero and
    must not be read as an empty delta.
    """
    if str(entry.get("backup_type") or "") != "incremental":
        return False

    path = entry.get("extents_file")
    if path and Path(str(path)).is_file():
        return True

    changed = entry.get("changed_bytes")
    if changed is None:
        return False

    try:
        return int(changed) == 0
    except (TypeError, ValueError):
        return False


def _load_extents(path: Optional[str]) -> List[tuple]:
    """Read an nbdkit extent list: one "offset length" pair per line."""
    if not path:
        return []

    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return []

    out: List[tuple] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        try:
            offset, length = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        if length > 0 and offset >= 0:
            out.append((offset, length))

    return out


def copy_extents(
    source: Path,
    target,
    extents: List[tuple],
    *,
    cancel_event=None,
    on_bytes: Optional[Callable[[int], None]] = None,
) -> int:
    """Copy exactly the declared ranges from a delta into an open target.

    This is the correct way to apply a delta, and the reason is subtle. A delta
    is a sparse raw image produced by `qemu-img convert -S`, which allocates
    regions it then never writes — *unwritten* extents. Those read as zeros, but
    `SEEK_DATA` still reports them, so copying "the allocated ranges" drags
    zeros over the base and erases data the delta never touched. Measured on a
    real chain: a 79 MB delta holding 16 MiB of declared changes corrupted 40
    blocks, including the very first one.

    The declared extent list is the authoritative statement of what changed, so
    it is what gets copied — zeros and all, because a block that legitimately
    changed *to* zeros must not be skipped.
    """
    copied = 0
    with open(source, "rb") as handle:
        for offset, length in extents:
            if cancel_event is not None and cancel_event.is_set():
                raise JobCancelled("Cancelled by operator")

            handle.seek(offset)
            target.seek(offset)

            remaining = length
            while remaining > 0:
                # Per chunk: a single declared extent can cover most of a disk.
                if cancel_event is not None and cancel_event.is_set():
                    raise JobCancelled("Cancelled by operator")

                chunk = handle.read(min(CHUNK, remaining))
                if not chunk:
                    break
                target.write(chunk)
                remaining -= len(chunk)
                copied += len(chunk)
                if on_bytes is not None:
                    on_bytes(copied)

    return copied


def _copy_runs(
    source: Path,
    target,
    runs: Sequence[Tuple[int, int]],
    *,
    cancel_event=None,
    on_bytes: Optional[Callable[[int], None]] = None,
) -> int:
    """Copy ``(start, end)`` runs from ``source`` into an open binary target."""
    copied = 0
    with source.open("rb") as handle:
        for start, end in runs:
            if cancel_event is not None and cancel_event.is_set():
                raise JobCancelled("Cancelled by operator")
            handle.seek(start)
            target.seek(start)
            remaining = end - start
            while remaining > 0:
                if cancel_event is not None and cancel_event.is_set():
                    raise JobCancelled("Cancelled by operator")
                chunk = handle.read(min(4 * 1024 * 1024, remaining))
                if not chunk:
                    break
                target.write(chunk)
                remaining -= len(chunk)
                copied += len(chunk)
                if on_bytes is not None:
                    on_bytes(copied)
    return copied


def verify_image(
    step: RestoreStep,
    log: LoggerLike,
    *,
    cancel_event=None,
    mapping=None,
) -> bool:
    """Check a chain member against the hash recorded when it was written.

    Returns whether it verified. The separate question a replay has to answer —
    can the map that sped this up be trusted to skip ranges? — is
    :func:`_verify_step`'s second value, and only the replay asks it.

    The algorithm is the one recorded alongside the value. Older images carry no
    kind and were hashed sequentially over the whole apparent size, which for a
    sparse 120 GiB image means reading 120 GiB of holes to check 0.25 MiB of
    data. Newer images use the extent-aware digest and cost what the data costs.

    The comparison itself lives in :mod:`vmbackup.verify`, so that a restore and
    a standalone verification cannot disagree about what counts as a match.

    Returns whether the image verified *and* whether the map that sped it up can
    be trusted for the replay that follows. They are separate answers: through
    :func:`vmbackup.verify.digest_status_with_map`, a mismatching map is retried
    whole, so an image can verify while the map that was used for it is proven
    wrong — and then the replay must not use that map.
    """
    return _verify_step(step, log, cancel_event=cancel_event, mapping=mapping)[0]


def _verify_step(
    step: RestoreStep,
    log: LoggerLike,
    *,
    cancel_event=None,
    mapping=None,
) -> Tuple[bool, bool]:
    """``(verified, map_trustworthy)`` for one chain member.

    Two answers because a replay needs both and they can differ: an image can
    verify while the map used for it is proven wrong (the retry read it whole),
    and then the replay must not use that map.
    """
    if not step.sha256:
        # Nothing recorded to check against, so nothing is known about the map
        # either: the replay takes the safe path.
        return True, False

    if mapping is None:
        mapping = holes.load_map(Path(step.image), log=log)
    status, _, detail = digest_status_with_map(
        Path(step.image),
        step.sha256,
        step.hash_kind,
        cancel_event=cancel_event,
        log=log,
        mapping=mapping,
    )
    if status == STATUS_OK:
        # A legacy whole-file digest is checked without the map, so it vouches
        # for nothing the map says: a stale or planted .map beside such an image
        # would have the replay skip data and write zeros in its place.
        legacy = (step.hash_kind or DIGEST_KIND_FILE) == DIGEST_KIND_FILE
        trustworthy = mapping is not None and not legacy and not (
            detail and "extent map was wrong" in detail
        )
        return True, trustworthy

    name = Path(step.image).name
    if status == STATUS_MISSING:
        log.error(f"{name} is not on disk; the chain is not trustworthy")
    elif status == STATUS_UNREADABLE:
        log.error(f"{name} could not be read for verification: {detail}")
    else:
        log.error(
            f"{name} does not match its recorded SHA-256; "
            "the chain is not trustworthy"
        )
    return False, False


def restore_plan(
    plan: RestorePlan,
    output_dir: Path,
    *,
    log: Optional[LoggerLike] = None,
    verify: bool = True,
    cancel_event=None,
    on_progress: Optional[Callable[[str, int, int], None]] = None,
) -> Path:
    """Apply a chain and return the path of the rebuilt image."""
    logger: LoggerLike = log or NullLogger()
    output_dir.mkdir(parents=True, exist_ok=True)
    target_path = output_dir / f"{safe_slug(plan.vm)}-disk{plan.disk_key}.raw"

    for step in plan.steps:
        if not step.exists:
            raise VmbackupError(
                f"Chain member is missing: {step.image}. Cannot restore."
            )

    #: Maps the verification vouched for, by image path. Replay is where a wrong
    #: map could lose data silently, so only a map that has just been used to
    #: verify that exact image is allowed to skip anything.
    trusted: Dict[str, List[Tuple[int, int]]] = {}
    if verify:
        logger.info(f"Disk {plan.disk_key}: verifying {len(plan.steps)} image(s) first")
        for step in plan.steps:
            if cancel_event is not None and cancel_event.is_set():
                # Checked between images as well as inside the hash, so a
                # cancel during a multi-image chain does not have to wait for
                # the next image to finish hashing.
                raise JobCancelled("Cancelled by operator")
            # The map the replay may use is the one the digest was checked with,
            # not one read again afterwards.
            mapping = holes.load_map(Path(step.image), log=logger)
            verified, map_ok = _verify_step(step, logger, cancel_event=cancel_event, mapping=mapping)
            if not verified:
                raise VmbackupError(
                    f"Refusing to restore disk {plan.disk_key}: "
                    f"{Path(step.image).name} failed its integrity check"
                )
            if map_ok and mapping is not None:
                trusted[str(step.image)] = mapping.runs

    total = sum(Path(step.image).stat().st_size for step in plan.steps)

    try:
        written = _apply_chain(
            target_path, plan, total, logger,
            cancel_event=cancel_event, on_progress=on_progress, trusted=trusted,
        )
    except BaseException:
        # A partial rebuild must not be left behind. The truncate below sizes the
        # target to the disk's full apparent size before any data is copied, so a
        # cancel or an early failure used to leave a file the size of the whole
        # disk sitting in the output directory — not a restore point, and nothing
        # that would ever have removed it.
        try:
            target_path.unlink()
            logger.info(
                f"Removed the partial restore of disk {plan.disk_key} "
                f"({target_path.name})"
            )
        except OSError as exc:
            logger.warning(f"Could not remove the partial restore {target_path}: {exc}")
        raise

    logger.info(
        f"Disk {plan.disk_key}: restored to {target_path} "
        f"({written} bytes of data across {len(plan.steps)} file(s))"
    )
    return target_path


def _apply_chain(
    target_path: Path,
    plan: RestorePlan,
    total: int,
    logger: LoggerLike,
    *,
    cancel_event=None,
    on_progress: Optional[Callable[[str, int, int], None]] = None,
    trusted: Optional[Dict[str, List[Tuple[int, int]]]] = None,
) -> int:
    """Copy a plan's chain into ``target_path`` and return the bytes written."""
    written = 0

    # Truncating to the full size first means a delta applied at a high offset
    # lands in the right place even if the base image is itself sparse.
    with open(target_path, "wb") as target:
        target.truncate(plan.size_bytes or 0)

        for index, step in enumerate(plan.steps, start=1):
            if cancel_event is not None and cancel_event.is_set():
                raise JobCancelled("Cancelled by operator")

            kind = "base full" if step.backup_type == "full" else "incremental"
            logger.info(
                f"Disk {plan.disk_key}: applying {kind} "
                f"{Path(step.image).name} ({index}/{len(plan.steps)})"
            )

            def progress(copied: int, base=written) -> None:
                if on_progress is not None:
                    on_progress(plan.disk_key, base + copied, total)

            if step.backup_type == "full":
                # A full is a complete image: its holes are genuine zeros and
                # the target starts zeroed, so copying the ranges that hold data
                # reproduces it exactly. The map, when verification vouched for
                # it, is what those ranges are.
                copied = copy_allocated(
                    Path(step.image),
                    target,
                    cancel_event=cancel_event,
                    on_bytes=progress,
                    runs=(trusted or {}).get(str(step.image)),
                )
            elif step.extents_recorded:
                # An empty list is valid here: it means nothing changed, so
                # copy_extents writes nothing and the base is left intact.
                copied = copy_extents(
                    Path(step.image),
                    target,
                    step.extents,
                    cancel_event=cancel_event,
                    on_bytes=progress,
                )
            else:
                # Without the extent list we cannot tell an unwritten (zero)
                # extent from a real change to zeros, so copying the allocation
                # map risks erasing base data. Refuse rather than corrupt.
                raise VmbackupError(
                    f"Cannot restore disk {plan.disk_key}: the changed-block extent "
                    f"list for {Path(step.image).name} is missing "
                    f"({step.extents_file or 'not recorded'}). Restoring without it "
                    "could overwrite unchanged data with zeros, so this is refused."
                )

            written += copied
            target.flush()
            os.fsync(target.fileno())
            logger.info(f"Disk {plan.disk_key}: {copied} bytes applied from that file")

    return written


def definition_for_plan(plan: RestorePlan) -> Optional[Path]:
    """The captured VM definition belonging to a plan's restore point.

    The definition is stored per run, next to the images, because the hardware
    configuration can change between runs (more memory, a new NIC) and a restore
    must reproduce the VM as it was at the point being restored — not as it is
    now.
    """
    if not plan.steps:
        return None
    return Path(plan.steps[-1].image).parent / "vm-config"


def restore_definition(
    plan: RestorePlan,
    output_dir: Path,
    *,
    log: Optional[LoggerLike] = None,
) -> Optional[Path]:
    """Copy the captured VM definition into the restore output.

    Disk images alone cannot rebuild a VM: the firmware, disk controller and NIC
    model are choices the guest was installed against. Without this the restore
    produces a *similar* machine, so it travels with the disks.
    """
    logger = log or NullLogger()
    source = definition_for_plan(plan)
    if source is None or not source.is_dir():
        logger.warning(
            f"Disk {plan.disk_key}: no VM definition was captured with this restore "
            "point, so only the disk can be rebuilt"
        )
        return None

    if source.is_symlink():
        logger.warning(f"Disk {plan.disk_key}: the run's vm-config is a symlink; not copied")
        return None

    def not_stored(folder: str, names: List[str]) -> List[str]:
        # Only what the run holds: a symlink in a backup on a share would
        # otherwise bring a host file (or the host's whole tree) into the output.
        skipped = [n for n in names if os.path.islink(os.path.join(folder, n))
                   or not (os.path.isfile(os.path.join(folder, n)) or os.path.isdir(os.path.join(folder, n)))]
        for name in skipped:
            logger.warning(f"VM definition: {name} is not a stored file; not copied")
        return skipped

    destination = output_dir / f"{safe_slug(plan.vm)}-vm-config"
    shutil.copytree(source, destination, dirs_exist_ok=True, ignore=not_stored)
    logger.info(f"VM definition restored to {destination}")
    return destination


def sha256_file(path: Path, block: int = 4 * 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(block)
            if not chunk:
                break
            digest.update(chunk)

    return digest.hexdigest()


def free_bytes_for(path: Path) -> int:
    """Free space on the filesystem that will hold the restored image.

    The directory usually does not exist yet — it is created by the restore —
    so this walks up to the nearest ancestor that does. Stopping at the parent
    reported 0 free for a path several levels below an existing one, which the
    preflight then read as "not enough space" and used to refuse a restore that
    was perfectly possible.
    """
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent

    try:
        return shutil.disk_usage(probe).free
    except OSError:
        return 0
