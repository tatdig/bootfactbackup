"""A disk's chain of stored images, and the one disk it adds up to.

A run's manifest describes each disk by its image; an incremental also names its
parent's image (``parent_image``) and lists the regions it covers in
``changes-<key>.txt`` beside it. Every kind of agent that files incrementals this
way (KVM, Proxmox, Hyper-V RCT) restores, checks and serves them through the
helpers here, so they live apart from any one hypervisor's code.

Moved out of :mod:`vmbackup.pveprovider` 2026-10-29 (no behaviour change);
that module still offers them under their old names.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

BLOCK = 4096


class ChainError(RuntimeError):
    """A chain is incomplete or inconsistent, or cannot be rebuilt."""


def disk_key(device: str) -> str:
    """The guest-config key of a device: Proxmox's provider hands disks over as
    ``drive-scsi0``; the guest's configuration, and so every restore, says ``scsi0``."""
    device = str(device)
    return device[len("drive-"):] if device.startswith("drive-") else device


def disk_chain(run_dir: Path, disk: Dict[str, Any]) -> List[Path]:
    """A disk's images oldest first: its full, then each incremental up to this run."""
    return [image for image, _record in chain_records(run_dir, disk)]


def chain_records(run_dir: Path, disk: Dict[str, Any]) -> List[Tuple[Path, Dict[str, Any]]]:
    """:func:`disk_chain`, each image with the manifest record that describes it
    (its digest, for one). Every name is a file inside its own run
    (:func:`vmbackup.util.in_run`): a manifest is read from the share."""
    from .util import in_run  # noqa: PLC0415

    images: List[Tuple[Path, Dict[str, Any]]] = []
    current_dir, current = Path(run_dir), disk
    for _ in range(10000):
        try:
            image = in_run(current_dir, current.get("image"))
            parent = str(current.get("parent_image") or "")
            if parent:
                in_run(current_dir, parent)
        except ValueError as exc:
            raise ChainError(f"{current_dir.name}: {exc}") from None
        if not image.is_file():
            raise ChainError(f"{image} is missing: the chain to {Path(run_dir).name} is incomplete")
        images.insert(0, (image, current))
        if not parent:
            return images
        owners = [p for p in Path(run_dir).parent.iterdir() if (p / parent).is_file()]
        if len(owners) != 1:
            raise ChainError(f"{parent} is in {len(owners)} runs; need exactly one")
        current_dir = owners[0]
        data = json.loads((current_dir / "manifest.json").read_text(encoding="utf-8-sig"))
        current = next((d for d in data.get("disks") or [] if d.get("image") == parent), None)
        if current is None:
            raise ChainError(f"{current_dir.name}'s manifest does not describe {parent}")
    raise ChainError(f"the chain to {Path(run_dir).name} does not end")


def _data_regions(image: Path, trusted: Optional[Dict[Path, List[Tuple[int, int]]]] = None) -> List[Tuple[int, int]]:
    from . import holes  # noqa: PLC0415

    if trusted is not None:
        # Only a map the digest was just checked with may skip anything.
        if image in trusted:
            return list(trusted[image])
    else:
        mapping = holes.load_map(image)
        if mapping is not None:
            return list(mapping.runs)
    size = image.stat().st_size
    return [(0, size)] if size else []


def changed_regions(image: Path) -> Optional[List[Tuple[int, int]]]:
    """``(offset, length)`` per region the capture read for this image, or None.

    From ``changes-<key>.txt`` beside it (the disk found in its run's manifest).
    """
    try:
        data = json.loads((image.parent / "manifest.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    disk = next((d for d in data.get("disks") or [] if d.get("image") == image.name), None)
    if disk is None:
        return None
    key = str(disk.get("key") or "")
    from .util import in_run  # noqa: PLC0415

    for name in (f"changes-{key}.txt", f"changes-{disk_key(key)}.txt"):
        try:
            path = in_run(image.parent, name)
        except ValueError:
            return None
        if path.is_file():
            regions = []
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    offset, length = line.split()
                    regions.append((int(offset), int(length)))
            return regions
    return None


def _zero(fd: int, offset: int, length: int) -> None:
    """Make ``[offset, offset+length)`` read as zeros: punch a hole, or write zeros."""
    import ctypes  # noqa: PLC0415
    import ctypes.util  # noqa: PLC0415

    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
        # FALLOC_FL_PUNCH_HOLE | FALLOC_FL_KEEP_SIZE
        if libc.fallocate(fd, 0x02 | 0x01, ctypes.c_longlong(offset), ctypes.c_longlong(length)) == 0:
            return
    except (OSError, AttributeError):
        pass
    zeros = bytes(min(length, 4 * 1024 * 1024))
    done = 0
    while done < length:
        n = os.pwrite(fd, zeros[:min(len(zeros), length - done)], offset + done)
        done += n


def rebuild(images: Iterable[Path], target: Path, size: int, *,
            trusted: Optional[Dict[Path, List[Tuple[int, int]]]] = None) -> int:
    """Write the disk a chain adds up to into ``target`` (sparse); return bytes written.

    Oldest first. ``trusted``, when given, is each image's data regions as its
    digest check vouched for them; an image not in it is read whole. A full writes its non-zero 4 KiB blocks. An incremental first
    clears every region its changes file lists, then writes its non-zero blocks:
    the capture leaves zero blocks out of the file, so without the clearing a
    block the guest overwrote with zeros would keep its old data.
    """
    zero = bytes(BLOCK)
    written = 0
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "wb") as out:
        out.truncate(size)
        for position, image in enumerate(images):
            if position:
                regions = changed_regions(image)
                if regions is None:
                    raise ChainError(f"{image.name} is an incremental with no change list; "
                                     "its zeroed blocks cannot be told from unchanged ones")
                for offset, length in regions:
                    _zero(out.fileno(), offset, min(length, max(0, size - offset)))
            with open(image, "rb") as src:
                for start, end in _data_regions(image, trusted):
                    start -= start % BLOCK
                    offset = start
                    while offset < end:
                        chunk = os.pread(src.fileno(), min(4 * 1024 * 1024, end - offset), offset)
                        if not chunk:
                            break
                        for i in range(0, len(chunk), BLOCK):
                            block = chunk[i:i + BLOCK]
                            if block != zero[:len(block)]:
                                os.pwrite(out.fileno(), block, offset + i)
                                written += len(block)
                        offset += len(chunk)
        out.flush()
        os.fsync(out.fileno())
    return written
