"""A vSphere backup chain, served read-only as one disk (the project's design notes E25).

A vSphere run is a chain: a full image plus incrementals, each a sparse raw file
at the disk's full size that holds only the blocks Changed Block Tracking
reported. Opened alone an incremental has no filesystem. This presents the
chain as the disk it adds up to, without copying anything, so the restore
workstation can browse it in place like any other image.

It is an nbdkit Python plugin (`nbdkit -r python vmbackup-chainview.py
layer=FULL layer=DELTA1 … size=BYTES`) and, for the tests, an ordinary module.

**The rule is the restore's own** (restore.copy_extents): every byte comes from
the newest layer that *declares* it - a delta declares the areas in its
changed-block list (`changes=FILE` after its `layer=`, from the run's
`extents-disk<key>.txt` or `changes-<key>.txt`), the full declares the whole
disk - and that layer supplies it as it holds it, **zeros included**. Until
2026-10-19 this took a block from the newest layer holding a non-zero byte in
it, the rule the VMware boot check also used; a block the guest had changed *to*
zeros then showed its older data (dc-kvm.lab_'s boot copies came up with ext4
errors, TODO P23). A delta with no list is refused: its zeroed blocks cannot be
told from unchanged ones.

Where a layer holds data (what is read; the rest of a declared area is zeros)
comes from its recorded extent map (`<image>.extents`) when the map describes a
file of this size and is internally consistent, and otherwise from the
filesystem (SEEK_DATA). (The map's recorded allocation is not compared: a
repository copied to another share keeps its maps but not its allocation
figures.)
"""

from __future__ import annotations

import bisect
import builtins
import errno
import os
from typing import List, Optional, Tuple

BLOCK = 4096
HEADER = "# vmbackup-extents v1"


def map_regions(image: str, size: int) -> Optional[List[Tuple[int, int]]]:
    """The recorded map's runs as (start, end), or None if it cannot be trusted."""
    try:
        # builtins.open: nbdkit needs this module to define its own `open`.
        with builtins.open(image + ".extents", encoding="utf-8") as stream:
            lines = stream.read().splitlines()
    except OSError:
        return None
    if not lines or not lines[0].startswith(HEADER):
        return None
    header = dict(token.split("=", 1) for token in lines[0][len(HEADER):].split() if "=" in token)
    try:
        if int(header["size"]) != size:
            return None
        runs = []
        for line in lines[1:]:
            if line.strip():
                start, length = (int(x) for x in line.split())
                if start < 0 or length <= 0 or start + length > size:
                    return None
                runs.append((start, start + length))
        if len(runs) != int(header["runs"]) or sum(e - s for s, e in runs) != int(header["covered"]):
            return None
    except (KeyError, ValueError):
        return None
    if any(runs[i][0] < runs[i - 1][1] for i in range(1, len(runs))):
        return None
    return runs


def seek_regions(fd: int, size: int) -> List[Tuple[int, int]]:
    """Where the filesystem says the data is; the whole file if it cannot say."""
    if not hasattr(os, "SEEK_DATA"):
        return [(0, size)] if size else []
    runs, offset = [], 0
    while offset < size:
        try:
            start = os.lseek(fd, offset, os.SEEK_DATA)
        except OSError as exc:
            if exc.errno == errno.ENXIO:
                break
            return [(0, size)] if size else []
        end = os.lseek(fd, start, os.SEEK_HOLE)
        runs.append((start, min(end, size)))
        offset = end
    return runs


def read_changes(path: str, size: int) -> List[Tuple[int, int]]:
    """A changed-block list ("offset length" per line) as sorted, merged (start, end)."""
    ranges = []
    with builtins.open(path, encoding="utf-8") as stream:
        for line in stream:
            parts = line.split()
            if len(parts) >= 2:
                start, length = int(parts[0]), int(parts[1])
                if start < 0 or length < 0 or start + length > size:
                    raise ValueError(f"{path}: {start}+{length} is outside the {size}-byte disk")
                if length:
                    ranges.append((start, start + length))
    return merge(ranges)


def merge(ranges: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    out: List[List[int]] = []
    for start, end in sorted(ranges):
        if out and start <= out[-1][1]:
            out[-1][1] = max(out[-1][1], end)
        else:
            out.append([start, end])
    return [(a, b) for a, b in out]


def intersect(a: List[Tuple[int, int]], b: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    """Two sorted, disjoint range lists' common part."""
    out, i, j = [], 0, 0
    while i < len(a) and j < len(b):
        lo, hi = max(a[i][0], b[j][0]), min(a[i][1], b[j][1])
        if lo < hi:
            out.append((lo, hi))
        if a[i][1] < b[j][1]:
            i += 1
        else:
            j += 1
    return out


def subtract(a: List[Tuple[int, int]], b: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    """``a`` without ``b`` (both sorted and disjoint)."""
    out = []
    for lo, hi in a:
        cursor = lo
        for blo, bhi in b:
            if bhi <= cursor or blo >= hi:
                continue
            if blo > cursor:
                out.append((cursor, blo))
            cursor = max(cursor, bhi)
            if cursor >= hi:
                break
        if cursor < hi:
            out.append((cursor, hi))
    return out


class Layer:
    def __init__(self, path: str, size: int, changes: Optional[str] = None, full: bool = False):
        self.path = path
        self.fd = os.open(path, os.O_RDONLY)
        actual = os.fstat(self.fd).st_size
        if actual != size:
            os.close(self.fd)
            raise ValueError(f"{path} is {actual} bytes; the chain's disk is {size}")
        recorded = map_regions(path, size)
        self.source = "map" if recorded is not None else "filesystem"
        self.runs = recorded if recorded is not None else seek_regions(self.fd, size)
        self.starts = [s for s, _ in self.runs]
        if full:
            self.declared = [(0, size)]
        elif changes is None:
            os.close(self.fd)
            raise ValueError(f"{path} is a delta with no changed-block list: its zeroed blocks "
                             "cannot be told from unchanged ones, so it is not shown")
        else:
            self.declared = read_changes(changes, size)

    def overlapping(self, lo: int, hi: int):
        index = max(0, bisect.bisect_right(self.starts, lo) - 1)
        while index < len(self.runs) and self.runs[index][0] < hi:
            start, end = self.runs[index]
            if end > lo:
                yield max(start, lo), min(end, hi)
            index += 1


class Chain:
    """Layers oldest first (the full, then each delta); reads resolve newest first.

    ``changes`` gives each layer's changed-block list file; the first layer is
    the full and needs none."""

    def __init__(self, layers: List[str], size: int, changes: Optional[List[Optional[str]]] = None):
        if not layers:
            raise ValueError("a chain needs at least its full")
        if size <= 0 or size % BLOCK:
            raise ValueError(f"the disk size {size} is not a positive multiple of {BLOCK}")
        changes = list(changes or []) + [None] * (len(layers) - len(changes or []))
        self.size = size
        self.layers = [Layer(path, size, changes[i], full=(i == 0)) for i, path in enumerate(layers)]

    def read(self, offset: int, count: int) -> bytes:
        if offset < 0 or offset + count > self.size:
            raise ValueError("read past the end of the disk")
        out = bytearray(count)                    # what no data covers is zeros
        pending = [(offset, offset + count)]
        for layer in reversed(self.layers):
            if not pending:
                break
            mine = intersect(pending, layer.declared)
            for lo, hi in mine:
                for start, end in layer.overlapping(lo, hi):
                    data = os.pread(layer.fd, end - start, start)
                    out[start - offset:start - offset + len(data)] = data
            pending = subtract(pending, mine)
        return bytes(out)


# --------------------------------------------------------------------------- nbdkit

API_VERSION = 2
_layers: List[str] = []
_changes: List[Optional[str]] = []
_size = 0
_chain: Optional[Chain] = None


def config(key, value):
    global _size
    if key == "layer":
        _layers.append(value)
        _changes.append(None)
    elif key == "changes":                        # the list of the layer just named
        if not _layers:
            raise RuntimeError("changes= must follow its layer=")
        _changes[-1] = value
    elif key == "size":
        _size = int(value)
    else:
        raise RuntimeError(f"unknown parameter {key}")


def config_complete():
    global _chain
    _chain = Chain(_layers, _size, _changes)


def thread_model():
    import nbdkit  # noqa: PLC0415 - only exists inside nbdkit

    return nbdkit.THREAD_MODEL_SERIALIZE_ALL_REQUESTS


def open(readonly):  # noqa: A001 - the name nbdkit calls
    return 1


def get_size(handle):
    return _chain.size


def can_write(handle):
    return False


def pread(handle, buf, offset, flags):
    buf[:] = _chain.read(offset, len(buf))
