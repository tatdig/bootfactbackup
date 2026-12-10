"""A full that holds exactly what the repository already has is not stored again.

Measured 2026-09-21: 36% of the appliance's repository was the same content
twice - a VM whose disk does not change between fulls (a mail server's 45 GiB, a
shut-off guest's every capture) writes the same bytes each cycle, because every
chain begins with a full and retention keeps two chains. The capture has both
digests at the moment it files the new image, so that is when the copy goes: a
hard link to the stored image takes its place under the new run's own name.

Why a hard link is safe here:

* Stored images are never written after they are filed (restore, boot checks,
  verify and the scrub only read them; a boot check works on copies or overlays).
* Retention removes a run's directory; the blocks stay while any run still links
  them, so neither chain can lose data to the other's removal.
* Same digest *and* same size, on the same filesystem, or nothing is linked: a
  share that refuses links (or a repository spread over two) keeps the copy.
* The bytes on disk, not only the recorded digest: a stored copy that has rotted
  since it was written still *records* the digest the fresh full matches, and
  linking would throw the good copy away for the damaged one. So the two files are
  compared where they hold data (their hole maps say where) before a link is made;
  that costs one read of the stored image, only when the digests already agree.

The Proxmox capture has done this since its raw runs (pvecapture.file_disks), the
Docker capture for unchanged images, the Hyper-V intake for its pushes; this is the
same rule for the VMware and libvirt captures.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Callable, Dict, Optional, Sequence, Tuple

#: How much of each file is compared at a time.
CHUNK = 4 << 20

#: disk key -> (stored image, its digest)
Fulls = Dict[str, Tuple[Path, str]]


def newest_fulls(vm_dir: Path, *, exclude: str = "",
                 image_of: Optional[Callable[[Path, str], str]] = None) -> Fulls:
    """Each disk's newest stored full in ``vm_dir``: what an identical new full links to.

    Walks the runs newest first (by ``created_utc``); a disk counts when its entry
    (or, without one, its run) says ``full``, it records a digest, and its image is
    on disk. ``image_of(run_dir, recorded)`` turns a manifest's image field into a
    file name where a capture records something else (a path); default as is.
    """
    runs = []
    for manifest_path in Path(vm_dir).glob("*/manifest.json"):
        if exclude and manifest_path.parent.name == exclude:
            continue
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            runs.append((str(data.get("created_utc") or "") + manifest_path.parent.name, manifest_path.parent, data))
    found: Fulls = {}
    for _, run_dir, data in sorted(runs, key=lambda r: r[0], reverse=True):
        for disk in data.get("disks") or []:
            if not isinstance(disk, dict):
                continue
            key, sha = str(disk.get("key") or ""), str(disk.get("sha256") or "")
            kind = str(disk.get("backup_type") or data.get("backup_type") or "full")
            if not key or not sha or kind != "full" or key in found:
                continue
            recorded = str(disk.get("image") or "")
            name = image_of(run_dir, recorded) if image_of else recorded
            image = run_dir / name if name else None
            if image is not None and image.is_file():
                found[key] = (image, sha)
    return found


def carry_verdict_if_unchanged(run_dir: Path, disks) -> bool:
    """When every disk of a new run is a link of the same stored run, that run's
    boot verdict is about these bytes too: copy it here (vmbackup.siteboot), so it
    is not lost when retention removes the older run. Returns whether one was carried."""
    from . import siteboot  # noqa: PLC0415

    linked = [str((d or {}).get("identical_to") or "") for d in disks or []]
    if not linked or not all(linked) or len({Path(p).parent for p in linked}) != 1:
        return False
    return siteboot.carry_verdict(Path(linked[0]), Path(run_dir))


def same_bytes(new: Path, stored: Path, runs: Optional[Sequence[Tuple[int, int]]] = None) -> Tuple[bool, str]:
    """Whether two images hold the same bytes, and if not, why not.

    ``runs`` are the new image's data runs (start, end); outside them it holds
    zeros. The stored image's recorded map must name the same runs, and the two
    are read and compared over them; without runs, over the whole length.
    """
    from . import holes  # noqa: PLC0415

    if runs is None:
        recorded = holes.read_map(Path(new))
        runs = recorded.runs if recorded is not None else None
    theirs = holes.read_map(Path(stored))
    if runs is not None and theirs is not None and [tuple(r) for r in theirs.runs] != [tuple(r) for r in runs]:
        return False, "its recorded data map differs from the new image's"
    if runs is None:
        runs = [(0, Path(new).stat().st_size)]
    with open(new, "rb") as mine, open(stored, "rb") as other:
        for start, end in runs:
            mine.seek(start)
            other.seek(start)
            position = start
            while position < end:
                size = min(CHUNK, end - position)
                if mine.read(size) != other.read(size):
                    return False, f"its bytes differ from the new image's at offset {position}"
                position += size
    return True, ""


def link_if_identical(image: Path, sha256: str, stored: Optional[Tuple[Path, str]], *,
                      log: Optional[Callable[[str], None]] = None,
                      runs: Optional[Sequence[Tuple[int, int]]] = None) -> Optional[str]:
    """Replace ``image`` by a hard link to ``stored`` when they hold the same bytes.

    Returns the stored image's path when linked, else None. A link that cannot be
    made (another filesystem, a share without links) leaves the copy and says so.
    """
    note = log or (lambda _m: None)
    if not stored or not sha256 or stored[1] != sha256:
        return None
    other = Path(stored[0])
    try:
        mine, theirs = image.stat(), other.stat()
    except OSError:
        return None
    if (mine.st_dev, mine.st_ino) == (theirs.st_dev, theirs.st_ino):
        return str(other)
    if mine.st_size != theirs.st_size or mine.st_dev != theirs.st_dev:
        return None
    try:
        same, why = same_bytes(image, other, runs)
    except OSError as exc:
        same, why = False, f"it could not be read ({exc})"
    if not same:
        # The recorded digest says identical and the disk says otherwise: the stored
        # copy has changed since it was written. Keep the fresh one, and say so.
        note(f"{image.name}: {other.name} records the same digest, but {why}: the stored copy may be "
             "damaged, so the new copy is kept (the scrub will check it)")
        return None
    linked = image.with_name(image.name + ".link")
    try:
        os.link(other, linked)
        os.replace(linked, image)
    except OSError as exc:
        try:
            linked.unlink()
        except OSError:
            pass
        note(f"{image.name}: identical to {other.name}, but no hard link could be made ({exc}); "
             "the copy is kept")
        return None
    note(f"{image.name}: identical to {other.name}, already stored: hard-linked, "
         f"{theirs.st_blocks * 512 / 2**30:.2f} GiB not stored again")
    return str(other)
