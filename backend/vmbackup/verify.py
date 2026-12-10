"""Proving that a stored image still matches what was recorded when it was written.

Every image is hashed as it is written and its digest is stored beside it. Until
now that digest was only ever checked *during a restore*, which meant the only
way to find out whether a backup was any good was to try to use it.

This re-reads the stored images and compares. It writes nothing.

Why every image, and not just the newest chain. With retention disabled — the
default — every stored image is a restore point that ``--at`` can select, so all
of them have to be intact, not only the newest. ``build_plan`` resolves the
*newest* chain, which is a smaller set, and checking only that would leave most
of a retention-free repository unverified.

One caveat worth knowing before trusting a "missing" result, and it is about
restores rather than about retention: a *live* appliance records the reason when
it prunes or deletes an image, so those rows come back as ``removed`` and are not
problems. A history *restored from an appliance bundle* is a snapshot of the day
it was taken, so any image pruned since then is still listed as present and will
be reported here as missing. That is expected after restoring an older bundle —
see the ``README.restore.md`` inside it — and it is the one case where a
"missing" line is not the unexplained disappearance this report exists to catch.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import holes
from .db import Database
from .digest import DIGEST_KIND_FILE, DigestError, digest_for_kind
from .errors import JobCancelled
from .logging_setup import LoggerLike, NullLogger

#: The image is present and hashes to its recorded digest.
STATUS_OK = "ok"
#: The image is present but hashes to something else.
STATUS_MISMATCH = "mismatch"
#: The recorded file is not on disk, and nothing recorded removing it. This is
#: the only "gone" that means somebody should look: every other disappearance
#: has an explanation attached.
STATUS_MISSING = "missing"
#: Deliberately removed — pruned by retention, or deleted by an operator. The
#: removal is recorded, so the absence is expected.
STATUS_REMOVED = "removed"
#: No digest was recorded, so there is nothing to compare against. Not a fault:
#: it means the image predates digest recording, or was written without
#: verification enabled.
STATUS_NO_DIGEST = "no_digest"
#: The file is there but could not be read.
STATUS_UNREADABLE = "unreadable"

#: Statuses that mean "this image cannot be relied on".
PROBLEM_STATUSES = frozenset({STATUS_MISMATCH, STATUS_MISSING, STATUS_UNREADABLE})


@dataclass
class ImageCheck:
    """The result for one stored image."""

    vm: str
    disk_key: str
    job_id: str
    image: str
    kind: str
    status: str
    expected: Optional[str] = None
    actual: Optional[str] = None
    seconds: float = 0.0
    detail: Optional[str] = None
    #: Set when the image was deliberately removed, so a report can say by whom
    #: and when rather than only that it is absent.
    removed_utc: Optional[str] = None
    removed_reason: Optional[str] = None
    removed_by: Optional[str] = None
    #: Where the read hint came from: "recorded" (a map we wrote), "filesystem"
    #: (the kernel reports holes correctly here), "none" (nothing to go on, so
    #: the apparent size was read), or "discarded" (a recorded map was used and
    #: then proven wrong).
    extent_source: str = "none"
    #: The bytes the digest actually covered, when that is known. ``None`` means
    #: "not known" — a legacy whole-file digest, or an image with no map — and is
    #: deliberately not ``0``: an image with an *empty* map reads nothing, and
    #: that is a different answer from "nobody counted". Collapsing the two cost
    #: three empty deltas their apparent size (60 GiB each) in the first live run.
    read_bytes: Optional[int] = None

    @property
    def ok(self) -> bool:
        return self.status == STATUS_OK

    @property
    def problem(self) -> bool:
        return self.status in PROBLEM_STATUSES

    def as_dict(self) -> Dict[str, Any]:
        return {
            "vm": self.vm,
            "disk_key": self.disk_key,
            "job_id": self.job_id,
            "image": self.image,
            "kind": self.kind,
            "status": self.status,
            "expected": self.expected,
            "actual": self.actual,
            "seconds": round(self.seconds, 3),
            "detail": self.detail,
            "removed_utc": self.removed_utc,
            "removed_reason": self.removed_reason,
            "removed_by": self.removed_by,
            "extent_source": self.extent_source,
            "read_bytes": self.read_bytes,
        }


@dataclass
class VerifyReport:
    checks: List[ImageCheck] = field(default_factory=list)

    @property
    def counts(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for check in self.checks:
            counts[check.status] = counts.get(check.status, 0) + 1
        return counts

    @property
    def problems(self) -> List[ImageCheck]:
        return [check for check in self.checks if check.problem]

    @property
    def ok(self) -> bool:
        return not self.problems

    @property
    def bytes_hashed(self) -> int:
        """How many bytes the sweep actually read.

        Reported per check when the read hint makes it known, so this is
        the real volume rather than the apparent size it used to be. A legacy
        whole-file digest reads every byte including holes, and a check with no
        hint at all falls back to the apparent size, which is what its
        `read_bytes` is set to.
        """
        total = 0
        for check in self.checks:
            if not check.ok:
                continue
            if check.read_bytes is not None:
                total += check.read_bytes
                continue
            try:
                total += Path(check.image).stat().st_size
            except OSError:
                continue
        return total

    @property
    def mapped(self) -> int:
        """Checks that read the data rather than the apparent size."""
        return sum(
            1
            for check in self.checks
            if check.ok and check.extent_source in ("recorded", "filesystem")
        )

    @property
    def maps_discarded(self) -> int:
        return sum(1 for check in self.checks if check.extent_source == "discarded")

    def as_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "checked": len(self.checks),
            "counts": self.counts,
            "problems": [check.as_dict() for check in self.problems],
            "bytes_hashed": self.bytes_hashed,
            "mapped": self.mapped,
            "maps_discarded": self.maps_discarded,
            "images": [check.as_dict() for check in self.checks],
        }


def digest_status(
    path: Path,
    expected: Optional[str],
    kind: Optional[str],
    *,
    cancel_event=None,
    regions: Optional[List[Tuple[int, int]]] = None,
    on_block=None,
) -> Tuple[str, Optional[str], Optional[str]]:
    """Compare a file against its recorded digest.

    Returns ``(status, actual_digest, detail)``. The single implementation of
    this comparison: :func:`vmbackup.restore.verify_image` delegates here, so a
    restore and a verification cannot disagree about what "matches" means.

    ``regions`` is the read hint from :mod:`vmbackup.holes` — where the data may
    be — and ``on_block`` collects the blocks the digest actually covered, so a
    caller that has to read the file anyway can record its map. Neither changes
    the comparison: the digest covers a block only when it holds a non-zero byte,
    so any superset of those blocks gives the same value.

    A cancellation is **not** one of the statuses. ``cancel_event`` propagates
    :class:`~vmbackup.errors.JobCancelled` out of this function rather than
    reporting the image as unreadable: "the operator stopped us" and "this file
    is damaged" call for opposite responses.
    """
    try:
        if not path.is_file():
            return STATUS_MISSING, None, "the image file is not on disk"
    except OSError as exc:
        return STATUS_UNREADABLE, None, str(exc)

    if not expected:
        return STATUS_NO_DIGEST, None, "no digest was recorded for this image"

    try:
        actual = digest_for_kind(
            path,
            kind or DIGEST_KIND_FILE,
            cancel_event=cancel_event,
            regions=regions,
            on_block=on_block,
        )
    except DigestError as exc:
        return STATUS_UNREADABLE, None, str(exc)
    except OSError as exc:
        return STATUS_UNREADABLE, None, str(exc)

    if actual != expected:
        return (
            STATUS_MISMATCH,
            actual,
            "the bytes on disk do not match the digest recorded when this image "
            "was written",
        )

    return STATUS_OK, actual, None


#: Distinguishes "no map was supplied, find one" from "read the whole image".
#: They were the same value once, and `verify --no-map` quietly used the map
#: anyway: switching off the fast path has to be *possible*.
_UNSET = object()


def digest_status_with_map(
    path: Path,
    expected: Optional[str],
    kind: Optional[str],
    *,
    cancel_event=None,
    log: Optional[LoggerLike] = None,
    mapping=None,
    on_block=None,
) -> Tuple[str, Optional[str], Optional[str]]:
    """``digest_status``, sped up by the recorded map — and never misled by it.

    Omit ``mapping`` and one is looked for; pass ``mapping=None`` and the whole
    image is read, which is what `verify --no-map` asks for.

    A map that is wrong in the direction that matters (it claims data is a hole)
    changes the digest, so the first check fails. When that happens and a
    *recorded* map was in use, the file is re-read whole: **the map is on trial,
    not the image.**

    That ordering is the whole safety argument for E21. The worst a corrupt map
    can do is cost a slow read and be repaired; it can never turn a healthy image
    into a corruption report, and never let a damaged one pass. A legacy
    whole-file digest has no map to use — it covers the holes too — so it is
    never given one.
    """
    logger = log or NullLogger()
    if mapping is _UNSET:
        mapping = holes.load_map(path, log=logger)

    legacy = (kind or DIGEST_KIND_FILE) == DIGEST_KIND_FILE
    if legacy or mapping is None:
        status, actual, detail = digest_status(
            path, expected, kind, cancel_event=cancel_event, on_block=on_block
        )
        return status, actual, detail

    # `on_block` narrates *this* read only. The whole-file re-check below is a
    # different read of the same bytes, and feeding both into one progress
    # counter would report more read than the image holds.
    status, actual, detail = digest_status(
        path, expected, kind, cancel_event=cancel_event, regions=mapping.runs,
        on_block=on_block,
    )
    if status != STATUS_MISMATCH or not mapping.recorded:
        return status, actual, detail

    # A recorded map produced a mismatch. Read the file whole and find out which
    # of the two is wrong.
    logger.warning(
        f"{path.name}: its recorded extent map does not agree with its digest; "
        "re-reading the whole image to find out which is wrong"
    )
    collector = holes.RunCollector()
    retry_status, retry_actual, retry_detail = digest_status(
        path, expected, kind, cancel_event=cancel_event, on_block=collector
    )
    if retry_status != STATUS_OK:
        return status, actual, detail

    repaired = holes.write_map(path, collector.runs, log=logger)
    logger.warning(
        f"{path.name}: the image is intact and its extent map was wrong; "
        + ("rewrote the map" if repaired is not None else "ignoring the map from now on")
    )
    return STATUS_OK, retry_actual, "the recorded extent map was wrong and is ignored"



def _extent_source(mapping, detail: Optional[str], kind: Optional[str]) -> str:
    """Where the read hint came from — and whether it was actually used.

    A legacy whole-file digest covers the holes too, so a map beside that image
    changed nothing about the read and saying "recorded" would overstate it.
    """
    if detail and "extent map was wrong" in detail:
        return "discarded"
    if mapping is None or (kind or DIGEST_KIND_FILE) == DIGEST_KIND_FILE:
        return "none"
    return mapping.source


def _read_bytes(path: Path, mapping, kind: Optional[str]) -> Optional[int]:
    """What this check actually read, as far as it can be known.

    A legacy whole-file digest reads every byte, and so does a check with no map
    at all: both report the apparent size, which is the honest number and also
    the one worth watching come down. A map that lists nothing reports **zero**,
    because that is what was read — not the apparent size, and not "unknown".
    """
    try:
        apparent = path.stat().st_size
    except OSError:
        return None
    legacy = (kind or DIGEST_KIND_FILE) == DIGEST_KIND_FILE
    if mapping is None or legacy:
        return apparent
    return mapping.data_bytes


def verify_repository(
    database: Database,
    *,
    use_maps: bool = True,
    vm: Optional[str] = None,
    limit: Optional[int] = None,
    log: Optional[LoggerLike] = None,
    on_result: Optional[Callable[[ImageCheck], None]] = None,
    cancel_event=None,
) -> VerifyReport:
    """Verify every stored image, newest first.

    ``limit`` checks only the newest N images, which is enough for a quick
    daily smoke test on a repository too large to re-read in full.

    ``use_maps`` is the read hint. Turning it off reads every image at its
    apparent size, which is what the appliance had to do before the maps existed
    and what an operator reaches for when they want the slow, dumb check — the
    two must give the same verdict.
    """
    logger = log or NullLogger()

    # Removed rows are included on purpose: telling "pruned as planned" from
    # "gone and nobody knows why" is the whole point of asking.
    rows = database.list_images_for_rehash(vm, include_removed=True)
    # Newest first, so --limit means "the most recent backups".
    rows.sort(key=lambda row: str(row.get("created_utc") or ""), reverse=True)
    if limit is not None and limit > 0:
        rows = rows[:limit]

    report = VerifyReport()
    if not rows:
        logger.warning(
            f"No stored images to verify{f' for {vm!r}' if vm else ''}"
        )
        return report

    for row in rows:
        if cancel_event is not None and cancel_event.is_set():
            # JobCancelled, the codebase's one control-flow signal for this. It
            # used to raise KeyboardInterrupt, so two modules expressed the same
            # event two ways and every caller had to know both.
            raise JobCancelled("Cancelled while verifying")

        path = Path(str(row["image"]))
        mapping = None

        removal = row.get("removed_utc")
        reason = row.get("removed_reason")
        if removal or reason:
            # A recorded removal is an explanation, not a problem. Reading the
            # file would only confirm what the record already says.
            #
            # A *reason with no timestamp* counts too, and exists for the rows
            # that predate the removal-provenance columns: an image that went
            # before anybody could write down when is still gone by record rather
            # than by mystery, and marking it `missing` for ever would be an alarm
            # nobody can ever clear. The reason is printed as it stands, so
            # "unrecorded" reads as what it is instead of looking like a date.
            status, actual, elapsed = STATUS_REMOVED, None, 0.0
            who = row.get("removed_by") or "unknown"
            detail = f"removed by {reason or 'unknown'} ({who})"
            if removal:
                detail += f" at {removal}"
        else:
            mapping = holes.load_map(path, log=logger) if use_maps else None
            started = time.monotonic()
            status, actual, detail = digest_status_with_map(
                path,
                row.get("sha256"),
                row.get("hash_kind"),
                cancel_event=cancel_event,
                log=logger,
                mapping=mapping,
            )
            elapsed = time.monotonic() - started

        check = ImageCheck(
            vm=str(row.get("vm") or ""),
            disk_key=str(row.get("disk_key") or ""),
            job_id=str(row.get("job_id") or ""),
            image=str(path),
            kind=str(row.get("hash_kind") or ""),
            status=status,
            expected=row.get("sha256"),
            actual=actual,
            seconds=elapsed,
            detail=detail,
            extent_source=_extent_source(mapping, detail, row.get("hash_kind")),
            read_bytes=_read_bytes(path, mapping, row.get("hash_kind")),
            removed_utc=removal,
            removed_reason=row.get("removed_reason"),
            removed_by=row.get("removed_by"),
        )
        report.checks.append(check)

        if on_result is not None:
            on_result(check)

    return report
