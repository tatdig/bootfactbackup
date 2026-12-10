"""Where the data is inside an image, so reading it costs the data.

An image in the repository is a sparse raw file. On a filesystem that reports
sparseness, the kernel's ``SEEK_DATA``/``SEEK_HOLE`` say which parts hold data,
and everything that reads an image uses them: the digest, chain replay, the
integrity sweep, the boot check. On **NFSv3** they say nothing useful — the client
reports the whole file as data — so every one of those reads the *apparent* size.
Measured on this estate: **1,515 GiB read to touch 157 GiB**, 9.6× amplification,
rising to 54× for a VM whose disk is mostly empty. That is the 2.7-hour nightly
scrub and the 35-minute boot check of a 120 GiB disk holding 5 GiB.

This module records the map once and reads it back, so the cost follows the data.

The map is a *derived cache* of the image and nothing else, and it is treated that
way everywhere:

* It carries the size and allocated byte count it was built for, and is ignored if
  the file no longer matches. A stale map costs a slow read, never a wrong answer.
* Hashing with a map and hashing without one produce **the same digest**, because
  the digest covers a block only when that block holds a non-zero byte and the map
  is a superset of those blocks. A map that omits data changes the digest — so the
  failure is a *mismatch*, which is loud, not a silent pass.
* Chain replay uses a map only when that same map has just been used to verify the
  image's digest in the same run. Replay is where a wrong map could lose data
  silently, so without a verification in front of it the safe path is taken.

The file sits beside the image (``<image>.extents``) inside the run directory, so
retention and deletion remove it with the image and nothing has to remember it.

**Runs are ``(start, end)`` pairs in memory**, matching what the digest walk and
chain replay already speak, and ``start length`` on disk, matching the extent
lists nbdkit reads. The two conventions were briefly mixed while this was written
and the test that caught it was the one asserting that a digest computed through
a map equals a digest computed without one — the mismatch was invisible in every
other test, because a length and an end are the same number for a single block.
"""

from __future__ import annotations

import errno
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator, List, Optional, Sequence, Tuple

from .logging_setup import LoggerLike, NullLogger

#: Suffix of the recorded map, beside the image it describes.
SIDECAR_SUFFIX = ".extents"

#: The grid a map is recorded on. It matches :data:`vmbackup.digest.BLOCK_SIZE`
#: on purpose: the digest hashes whole blocks of this size, so a map on the same
#: grid is exactly the set of blocks the digest would look at.
BLOCK = 64 * 1024

#: Read size. Larger than the block so the kernel and the NFS client can read
#: ahead; the block loop then runs over what was read.
READ_BLOCK = 4 * 1024 * 1024

#: Version marker in the header line.
_HEADER = "# vmbackup-extents v1"

#: A run of data, as ``(start, end)`` — the same units the digest and chain
#: replay use. The file format is ``start length``; the conversion happens in
#: :func:`read_map` and :func:`write_map` and nowhere else.
Run = Tuple[int, int]


@dataclass
class ExtentMap:
    """The runs of an image that hold data, and where the answer came from."""

    runs: List[Run]
    size: int
    allocated: int
    source: str
    path: Optional[Path] = None
    seconds: float = 0.0

    @property
    def data_bytes(self) -> int:
        return sum(end - start for start, end in self.runs)

    @property
    def recorded(self) -> bool:
        """Whether this came from a sidecar we wrote, rather than from the kernel."""
        return self.source == "recorded"


def sidecar_for(image: Path) -> Path:
    return Path(str(image) + SIDECAR_SUFFIX)


def allocated_bytes(path: Path) -> int:
    """What the file occupies, as the *server* reports it.

    ``st_blocks`` is the one sparseness signal NFSv3 answers honestly even when
    its extent queries lie, which is why it is what a map's staleness is judged
    against.
    """
    try:
        return path.stat().st_blocks * 512
    except OSError:
        return -1


#: How much of an image may be holes and still be called dense. A file whose
#: allocated bytes are within this of its size really is dense, and "the whole
#: file is data" is then the honest answer rather than a filesystem that cannot
#: see holes. Expressed as a fraction with a floor, because a fixed percentage of
#: a 120 GiB disk is a lot of holes to wave through.
_DENSE_SLACK_FRACTION = 0.01
_DENSE_SLACK_FLOOR = 1024 * 1024


def extents_look_wrong(runs: Sequence[Run], size: int, allocated: int) -> bool:
    """Whether reported extents contradict what the server says is allocated.

    An NFSv3 client that cannot see holes answers "one run covering the whole
    file". When the file is genuinely dense that is also true, so the allocation
    counter is what distinguishes them: the server reports a sparse file's real
    blocks, even over v3, even when extent queries lie.

    The test is deliberately close to "allocated is the whole file", not "most of
    it". An earlier version accepted the whole-file answer whenever less than
    *half* the file was allocated, which let a half-empty image through: the
    extents were believed, the map was the whole file, and the read cost stayed
    where it was. Being stricter can only cost a slow read, never a wrong one.
    """
    if size <= 0:
        return False
    covered = sum(end - start for start, end in runs)
    slack = max(_DENSE_SLACK_FLOOR, int(size * _DENSE_SLACK_FRACTION))
    return covered >= size and allocated < size - slack


def iter_data_runs(
    path: Path,
    *,
    block: int = BLOCK,
    cancel_event=None,
    on_bytes: Optional[Callable[[int], None]] = None,
) -> Iterator[Run]:
    """Yield ``(start, end)`` for each run of non-zero data in ``path``.

    Adjacent non-zero blocks are merged, so a dense image yields one run and a
    fragmented one yields one per fragment. Reads the whole apparent size, which
    is exactly what a machine with no usable hole map has to do — this is the
    function that *builds* the map, and the fallback for a file whose map is
    missing.

    Zeroes are recognised per ``block``, so a partially-zero block counts as
    data. That errs towards reading a little too much, never towards skipping
    something that is there.
    """
    size = path.stat().st_size
    start: Optional[int] = None
    end = 0

    with path.open("rb", buffering=0) as handle:
        offset = 0
        while offset < size:
            if cancel_event is not None and cancel_event.is_set():
                from .errors import JobCancelled

                raise JobCancelled("Cancelled while scanning for data extents")

            chunk = handle.read(min(READ_BLOCK, size - offset))
            if not chunk:
                break

            for inner in range(0, len(chunk), block):
                piece = chunk[inner : inner + block]
                piece_start = offset + inner
                if piece.count(0) == len(piece):
                    if start is not None:
                        yield (start, end)
                        start = None
                    continue
                if start is None:
                    start = piece_start
                end = piece_start + len(piece)

            offset += len(chunk)
            if on_bytes is not None:
                on_bytes(len(chunk))

    if start is not None:
        yield (start, end)


def scan_runs(path: Path, **kwargs) -> List[Run]:
    """Every data run in ``path``, as a list."""
    return list(iter_data_runs(path, **kwargs))


def write_map(
    image: Path, runs: Sequence[Run], *, log: Optional[LoggerLike] = None
) -> Optional[Path]:
    """Record ``runs`` beside ``image``. Never raises for an unwritable directory.

    A map is a cache of something that can always be recomputed, so failing to
    write one must not fail the backup that just succeeded. It is written to a
    temporary name and renamed, so a reader never sees half a map.
    """
    logger = log or NullLogger()
    target = sidecar_for(image)
    try:
        size = image.stat().st_size
        allocated = allocated_bytes(image)
    except OSError as exc:
        logger.warning(f"Could not record the extent map for {image.name}: {exc}")
        return None

    lines = [
        f"{_HEADER} size={size} allocated={allocated} runs={len(runs)} "
        f"covered={sum(end - start for start, end in runs)}"
    ]
    lines += [f"{start} {end - start}" for start, end in runs]
    temporary = target.with_name(target.name + ".tmp")
    try:
        temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(temporary, target)
    except OSError as exc:
        logger.warning(f"Could not record the extent map for {image.name}: {exc}")
        try:
            temporary.unlink()
        except OSError:
            pass
        return None

    logger.debug(
        f"Recorded {len(runs)} data extent(s) covering "
        f"{sum(end - start for start, end in runs)} bytes of {image.name}"
    )
    return target


def read_map(image: Path, *, log: Optional[LoggerLike] = None) -> Optional[ExtentMap]:
    """The recorded map for ``image``, or None when it is missing or stale.

    Stale is the interesting case: the map records the size and allocated bytes it
    was built for, and a file that no longer matches gets no map rather than a
    wrong one.
    """
    logger = log or NullLogger()
    target = sidecar_for(image)
    try:
        text = target.read_text(encoding="utf-8")
    except OSError:
        return None

    lines = text.splitlines()
    if not lines or not lines[0].startswith(_HEADER):
        logger.warning(f"Ignoring {target.name}: not a vmbackup extent map")
        return None

    header = {}
    for token in lines[0][len(_HEADER) :].split():
        key, _, value = token.partition("=")
        header[key] = value
    try:
        size = int(header["size"])
        allocated = int(header["allocated"])
        declared_runs = int(header["runs"])
        declared_covered = int(header["covered"])
    except (KeyError, ValueError):
        logger.warning(f"Ignoring {target.name}: unreadable header")
        return None

    try:
        actual_size = image.stat().st_size
        actual_allocated = allocated_bytes(image)
    except OSError:
        return None
    if actual_size != size or actual_allocated != allocated:
        # The image was rewritten, copied with its holes filled, or truncated.
        # Its map describes a file that no longer exists.
        logger.debug(
            f"Ignoring {target.name}: it was recorded for {size} bytes "
            f"({allocated} allocated) but the image is {actual_size} "
            f"({actual_allocated} allocated)"
        )
        return None

    runs: List[Run] = []
    try:
        for line in lines[1:]:
            line = line.strip()
            if not line:
                continue
            start_text, _, length_text = line.partition(" ")
            start, length = int(start_text), int(length_text)
            if start < 0 or length <= 0 or start + length > size:
                raise ValueError(f"run {start}+{length} is outside the image")
            runs.append((start, start + length))
    except ValueError as exc:
        logger.warning(f"Ignoring {target.name}: {exc}")
        return None

    # The header states what the body should contain, so a map whose body was
    # truncated after it was written is refused rather than half-believed. That
    # is the failure this cache is most likely to suffer: it is written often,
    # and a reader that took half a map would skip data.
    if len(runs) != declared_runs or sum(e - s for s, e in runs) != declared_covered:
        logger.warning(
            f"Ignoring {target.name}: it declares {declared_runs} run(s) covering "
            f"{declared_covered} bytes but holds {len(runs)} covering "
            f"{sum(e - s for s, e in runs)}"
        )
        return None

    previous_end = 0
    for start, end in runs:
        if start < previous_end:
            logger.warning(f"Ignoring {target.name}: the runs overlap or are unsorted")
            return None
        previous_end = end

    return ExtentMap(
        runs=runs, size=size, allocated=allocated, source="recorded", path=target
    )


def load_map(image: Path, *, log: Optional[LoggerLike] = None) -> Optional[ExtentMap]:
    """The best map available for ``image``, or None if there is none.

    Order: what we recorded, then what the kernel reports (if it agrees with the
    allocation count), then nothing — which means the caller reads the whole
    apparent size, as it did before this module existed.
    """
    logger = log or NullLogger()

    recorded = read_map(image, log=logger)
    if recorded is not None:
        return recorded

    try:
        size = image.stat().st_size
        allocated = allocated_bytes(image)
    except OSError:
        return None

    started = time.monotonic()
    runs: List[Run] = []
    fd = os.open(str(image), os.O_RDONLY)
    try:
        offset = 0
        while offset < size:
            try:
                start = os.lseek(fd, offset, os.SEEK_DATA)
            except OSError as exc:
                if exc.errno == errno.ENXIO:  # nothing further is data
                    break
                return None
            except ValueError:
                return None
            try:
                end = os.lseek(fd, start, os.SEEK_HOLE)
            except OSError:
                end = size
            if end <= start:
                end = size
            runs.append((start, min(end, size)))
            offset = end
    finally:
        os.close(fd)

    if not runs or extents_look_wrong(runs, size, allocated):
        return None

    return ExtentMap(
        runs=runs,
        size=size,
        allocated=allocated,
        source="filesystem",
        seconds=time.monotonic() - started,
    )


class RunCollector:
    """Collects ``(start, end)`` runs from a digest pass, coalescing as it goes.

    Exists so that the units live in one place: :func:`digest.sparse_digest`
    calls it for every block it hashes, and what it collects is exactly what
    :func:`write_map` stores and :func:`scan_runs` would have found.

    Coalescing is not tidiness. ``on_block`` fires once per 64 KiB block, so
    appending each call produced a run *per block*: measured 2026-09-21,
    `dc-kvm`'s 30.1 GiB full came to **493,747 runs and an 8.7 MB sidecar**,
    where the same coverage scans to 2,721 runs and 52.8 KB - 165x, for
    identical information. The bytes read are the same either way; only the
    sidecar's size and the number of read calls differ, and both are paid on
    every verify, restore and boot check for the life of the image.
    """

    def __init__(self) -> None:
        self.runs: List[Run] = []

    def __call__(self, start: int, end: int) -> None:
        if end <= start:
            return
        if self.runs and start <= self.runs[-1][1]:
            # Adjacent or overlapping: extend the run rather than adding one.
            previous_start, previous_end = self.runs[-1]
            if end > previous_end:
                self.runs[-1] = (previous_start, end)
            return
        self.runs.append((start, end))


@dataclass
class Coverage:
    """How much of a set of images has a usable map."""

    images: int = 0
    mapped: int = 0
    apparent_bytes: int = 0
    data_bytes: int = 0
    sources: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "images": self.images,
            "mapped": self.mapped,
            "missing": self.images - self.mapped,
            "apparent_bytes": self.apparent_bytes,
            "data_bytes": self.data_bytes,
            "sources": dict(sorted(self.sources.items())),
        }


def coverage(images: Sequence[Path], *, log: Optional[LoggerLike] = None) -> Coverage:
    """Count how many of ``images`` have a map, and how much that saves."""
    logger = log or NullLogger()
    report = Coverage()
    for image in images:
        report.images += 1
        try:
            report.apparent_bytes += image.stat().st_size
        except OSError:
            continue
        mapping = load_map(image, log=logger)
        if mapping is None:
            continue
        report.mapped += 1
        report.data_bytes += mapping.data_bytes
        report.sources[mapping.source] = report.sources.get(mapping.source, 0) + 1
    return report
