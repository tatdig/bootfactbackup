"""Hand the appliance's own backups over to a site agent, without losing history.

Before the manager/agent split the appliance wrote its vSphere backups into its
own repository. Those images are already on the share a site agent mounts — this
estate's `10.20.30.2:/lab_storage` is mounted by the appliance at
`/mnt/vmupbackup/lab_storage` and by ACME-VMWARE at `/mnt/backup` — so "transferring
ownership" is a rename within one filesystem plus an act of translation, not a
copy of 188 GiB.

Three things make it translation rather than a move:

* **The appliance's manifests name absolute paths.** ``disks[].image`` and
  ``parent_image`` are full paths on the *appliance's* mount. The site resolves
  ``manifest.parent / image``, so an absolute path wins and points at a directory
  that does not exist there. Every path is rewritten to a bare filename inside the
  run directory, which is what a site manifest carries.
* **A site manifest must say things the appliance's never had to.** The site's
  report orders runs by ``created_utc`` (the appliance stores ``run_label`` and
  ``finished_utc``), its verify compares ``sha256`` at the top level (the appliance
  keeps the digest per disk), and it wants ``vm_id``/``hypervisor``/``site``. None
  of that is invented here: ``created_utc`` is parsed from the run label, which is
  the timestamp the run directory is named for, and ``sha256`` is the first disk's
  own recorded digest.
* **Half of these runs are deltas.** 22 of the 31 runs in this estate's repository
  are incrementals whose image is only the changed regions; the appliance restores
  them by applying the chain. A site's boot check today writes *one* image into a
  disk, so a delta is not by itself bootable — so each site manifest carries its
  ``chain`` (the full first, then each delta in order) and a ``chain_sha256``: one
  identity for the ordered chain, which is what a boot verdict is really about.
  ``chain_sha256`` is not an image digest and does not pretend to be: it is a
  SHA-256 over the ordered image digests, so the same chain always has the same
  name and a verdict travels with it.

The original manifest is kept beside the new one as ``manifest.appliance.json``,
and the site manifest names it in ``transferred_from``. Provenance is not
paraphrased away: the appliance's own record of what it wrote is still there,
readable, next to the site's.

The manager's history is reconciled by the caller (``vmbackup transfer``), not
here: this module moves bytes and translates records, and knows nothing about the
database.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from .errors import VmbackupError

#: What a run label looks like: `20260924T060025Z-fc4d8138`.
_RUN_LABEL = re.compile(r"\A(\d{8})T(\d{6})Z\b")

#: The name the appliance's manifest is kept under once a site manifest replaces it.
APPLIANCE_MANIFEST = "manifest.appliance.json"


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def created_utc_from_label(run_label: str, *, fallback: str = "") -> str:
    """``20260924T060025Z-fc4d8138`` -> ``2026-09-24T06:00:25Z``.

    The run directory is named for the moment the run started, so this needs no
    guessing. A label that does not parse (an operator renamed a directory) falls
    back to whatever the caller has — the manifest's ``finished_utc`` — and never
    to the current time, because a made-up timestamp would silently reorder a
    repository.
    """
    match = _RUN_LABEL.match(str(run_label or ""))
    if not match:
        return fallback
    day, clock = match.group(1), match.group(2)
    return f"{day[:4]}-{day[4:6]}-{day[6:8]}T{clock[:2]}:{clock[2:4]}:{clock[4:6]}Z"


def image_name(manifest_dir: Path, value: str) -> str:
    """The bare filename a run directory holds, from a path or a filename.

    Tolerates both because the appliance writes absolute paths while a site
    manifest — and a re-run of this tool — carries names.
    """
    text = str(value or "").strip()
    if not text:
        return ""
    return Path(text).name


def chain_sha256(digests: Iterable[str]) -> str:
    """One identity for an ordered chain of images.

    Over the *recorded digests*, so it can be computed from manifests alone — the
    site never has to read a gigabyte to know which chain it is looking at. An
    empty chain has no identity: ``""``, not the hash of nothing, so "these bytes
    are unnamed" cannot compare equal to a real chain.
    """
    ordered = [str(d or "") for d in digests if str(d or "")]
    if not ordered:
        return ""
    joined = "\n".join(ordered)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


@dataclass
class Run:
    """One appliance run, and what transferring it means."""

    vm: str
    label: str
    source: Path
    manifest: Dict[str, Any]
    chain: List[Path] = field(default_factory=list)
    images: List[str] = field(default_factory=list)

    @property
    def image(self) -> str:
        disks = self.manifest.get("disks") or [{}]
        return image_name(self.source, str(disks[0].get("image") or ""))

    @property
    def image_path(self) -> Path:
        return self.source / self.image

    @property
    def allocated_bytes(self) -> int:
        """What these images really occupy, not their apparent size.

        A sparse image's ``st_size`` is the guest's disk size — 59 GiB for a file
        that occupies a few GiB — so counting it as "on disk" would report this
        migration as 2107 GiB when the share holds 188 GiB, and every estimate
        built on it would be wrong by an order of magnitude. ``st_blocks`` is the
        allocation, the same number the repository's own accounting uses.
        """
        total = 0
        for name in self.images:
            try:
                total += (self.source / name).stat().st_blocks * 512
            except OSError:
                pass
        return total

    @property
    def apparent_bytes(self) -> int:
        """The guest's disk sizes, summed — capacity, not occupancy."""
        return sum(int((d or {}).get("size_bytes") or 0)
                   for d in (self.manifest.get("disks") or []))

    @property
    def is_incremental(self) -> bool:
        disks = self.manifest.get("disks") or [{}]
        return str(disks[0].get("backup_type") or "full") == "incremental"


def read_manifest(path: Path) -> Dict[str, Any]:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except Exception as exc:  # noqa: BLE001 - one bad manifest must not stop a plan
        raise VmbackupError(f"{path} cannot be read as JSON: {exc}") from exc


def _runs_of(vm_dir: Path) -> List[Run]:
    runs = []
    for manifest_path in sorted(Path(vm_dir).glob("*/manifest.json")):
        data = read_manifest(manifest_path)
        vm = str(data.get("vm") or vm_dir.name)
        disks = data.get("disks") or [{}]
        images = [image_name(manifest_path.parent, str(d.get("image") or "")) for d in disks]
        runs.append(Run(
            vm=vm,
            label=manifest_path.parent.name,
            source=manifest_path.parent,
            manifest=data,
            images=[name for name in images if name],
        ))
    return runs


def chain_for(run: Run, runs_by_image: Dict[str, Run]) -> List[Path]:
    """The run directories from the chain's full to this run, in order.

    Walks ``parent_image`` backwards. A parent that cannot be resolved (its run
    was pruned by the appliance's retention, which is the normal fate of an old
    full) ends the walk: the chain is then **partial**, and the caller must say so
    rather than present a delta as if it were complete.
    """
    chain: List[Path] = []
    seen = set()
    current: Optional[Run] = run
    while current is not None and current.label not in seen:
        seen.add(current.label)
        chain.append(current.source)
        parent = ""
        for disk in current.manifest.get("disks") or []:
            parent = image_name(current.source, str(disk.get("parent_image") or ""))
            if parent:
                break
        current = runs_by_image.get(parent) if parent else None
    chain.reverse()
    return chain


def plan(
    source_root: Path, target_root: Path, *, vms: Optional[Iterable[str]] = None,
) -> List[Run]:
    """The runs that would move, with their chains resolved.

    ``source_root`` is the appliance's repository, ``target_root`` the site's. A
    VM with no runs is not a problem: not every directory in a repository holds
    one (a VM whose images were all pruned leaves an empty directory behind).
    """
    source_root = Path(source_root)
    wanted = {str(vm) for vm in vms} if vms else None
    planned: List[Run] = []
    for vm_dir in sorted(source_root.iterdir() if source_root.is_dir() else []):
        if not vm_dir.is_dir():
            continue
        if wanted is not None and vm_dir.name not in wanted:
            continue
        runs = _runs_of(vm_dir)
        if not runs:
            continue
        by_image = {run.image: run for run in runs}
        for run in runs:
            run.chain = chain_for(run, by_image)
            planned.append(run)
    return planned


def site_manifest(
    run: Run, *, site: str, hypervisor: str = "vmware", transferred_at: str = "",
) -> Dict[str, Any]:
    """The appliance's record of a run, as a manifest a site agent understands.

    Pure but for `run.chain`, so the translation can be read and tested without a
    filesystem: what goes in is what the appliance wrote, what comes out is what
    the site's report, verify and boot check read.
    """
    appliance = run.manifest
    disks = list(appliance.get("disks") or [])
    if not disks:
        raise VmbackupError(f"{run.source} has no disks to transfer")

    label = str(appliance.get("run_label") or run.label)
    created = created_utc_from_label(label, fallback=str(appliance.get("finished_utc") or ""))

    # The chain's identity, from the digests of the runs it is made of. The run
    # itself is last, because that is the state a restore or a boot check reaches.
    digests = []
    for directory in run.chain:
        try:
            data = read_manifest(Path(directory) / "manifest.json")
        except VmbackupError:
            continue
        for disk in data.get("disks") or []:
            digests.append(str(disk.get("sha256") or ""))

    out_disks = []
    for disk in disks:
        out_disks.append({
            "key": str(disk.get("key") or ""),
            "label": str(disk.get("label") or ""),
            # Bare names: a site resolves `manifest.parent / image`, so an absolute
            # path would send it looking on a filesystem it does not have.
            "image": image_name(run.source, str(disk.get("image") or "")),
            "format": "raw",
            "size_bytes": int(disk.get("size_bytes") or 0),
            "sha256": str(disk.get("sha256") or ""),
            "hash_kind": str(disk.get("hash_kind") or ""),
            "backup_type": str(disk.get("backup_type") or "full"),
            "parent_image": image_name(run.source, str(disk.get("parent_image") or "")) or None,
        })

    chain_names = []
    for directory in run.chain:
        try:
            data = read_manifest(Path(directory) / "manifest.json")
        except VmbackupError:
            continue
        first = (data.get("disks") or [{}])[0]
        chain_names.append(image_name(Path(directory), str(first.get("image") or "")))

    return {
        "version": "0.1.1",
        "site": site,
        "hypervisor": hypervisor,
        "vm": run.vm,
        "vm_id": str(appliance.get("moid") or ""),
        "created_utc": created,
        "backup_type": str((disks[0] or {}).get("backup_type") or "full"),
        "checkpoint_type": "snapshot",
        "source": "appliance-transfer",
        "sha256": str((disks[0] or {}).get("sha256") or ""),
        # Which algorithm produced `sha256`. The appliance records it per disk; a
        # site's verify reads it at the top level, and "absent" means *legacy
        # whole-file* by this estate's convention — so copying it here is the
        # difference between a verify that compares like with like and one that
        # reports every transferred image as corrupt.
        "hash_kind": str((disks[0] or {}).get("hash_kind") or ""),
        # One identity for the ordered chain, which is what a boot verdict covers.
        # `sha256` above is the *image's* digest and is what verify compares.
        "chain_sha256": chain_sha256(digests),
        "chain": chain_names,
        # The appliance's runs predate the guest-agent record, so nothing is
        # claimed about the guest: "not recorded" is allowed a boot check, whereas
        # a *silent* guest would refuse one (vmbackup.guestagent).
        "guest_agent": None,
        "disks": out_disks,
        "transferred_from": {
            "site": "appliance",
            "tool": str(appliance.get("tool") or ""),
            "manifest": APPLIANCE_MANIFEST,
            "run_label": label,
            "at": transferred_at or utcnow(),
        },
    }


def transfer(
    source_root: Path, target_root: Path, *, site: str, vms: Optional[Iterable[str]] = None,
    dry_run: bool = False, now: str = "",
) -> Dict[str, Any]:
    """Move each planned run into the site's repository and translate its manifest.

    Returns a report rather than printing one, so a caller can record what it did.
    ``dry_run`` resolves everything — chains, targets, collisions — and writes
    nothing, which is the only way to see what a migration *would* do before it
    has done it.
    """
    source_root, target_root = Path(source_root), Path(target_root)
    runs = plan(source_root, target_root, vms=vms)
    moved, skipped, partial = [], [], []

    # Every manifest is built while the source tree is still whole. Building one
    # *during* the moves is a mistake this made once: a delta's chain names and
    # digests are read from its ancestors' directories, and by the time the delta
    # is reached those ancestors have already been renamed into the target — so the
    # chain came out as a single element and `chain_sha256` named one image while
    # claiming to name a chain. The dry run could not show it, because a dry run
    # moves nothing.
    prepared: Dict[str, Dict[str, Any]] = {}
    for run in runs:
        try:
            prepared[run.label] = site_manifest(
                run, site=site, transferred_at=now or utcnow()
            )
        except VmbackupError as exc:
            skipped.append({"vm": run.vm, "run": run.label, "reason": str(exc)})

    for run in runs:
        target_vm = target_root / run.vm
        target_run = target_vm / run.label
        if len(run.chain) < 2 and run.is_incremental:
            partial.append({
                "vm": run.vm, "run": run.label,
                "reason": "the full this delta builds on is not in the repository",
            })
        if run.label in {item["run"] for item in skipped}:
            continue
        if not run.image_path.is_file():
            skipped.append({"vm": run.vm, "run": run.label,
                            "reason": f"{run.image_path.name} is not there"})
            continue
        if target_run.exists():
            skipped.append({"vm": run.vm, "run": run.label,
                            "reason": "already in the site's repository"})
            continue

        record = {
            "vm": run.vm, "run": run.label, "source": str(run.source),
            "target": str(target_run), "image": run.image,
            "chain_length": len(run.chain), "incremental": run.is_incremental,
            "apparent_bytes": run.apparent_bytes,
            "allocated_bytes": run.allocated_bytes,
        }
        if dry_run:
            moved.append(record)
            continue

        target_run.parent.mkdir(parents=True, exist_ok=True)
        original = (run.source / "manifest.json").read_text(encoding="utf-8")
        try:
            # The appliance's manifest becomes the provenance record *before* the
            # directory moves, so neither copy is ever the only one.
            (run.source / APPLIANCE_MANIFEST).write_text(original, encoding="utf-8")
            manifest = prepared[run.label]
            # A rename inside one filesystem: both paths are the same NFS export,
            # so this is server-side metadata, not 188 GiB of copying.
            os.rename(run.source, target_run)
        except OSError as exc:
            skipped.append({"vm": run.vm, "run": run.label, "reason": str(exc)})
            continue
        (target_run / "manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        record["chain_sha256"] = manifest["chain_sha256"]
        record["created_utc"] = manifest["created_utc"]
        moved.append(record)

    return {
        "site": site,
        "source_root": str(source_root),
        "target_root": str(target_root),
        "dry_run": bool(dry_run),
        "runs": len(runs),
        "moved": moved,
        "skipped": skipped,
        "partial_chains": partial,
        "allocated_bytes": sum(item["allocated_bytes"] for item in moved),
        "apparent_bytes": sum(item["apparent_bytes"] for item in moved),
    }


def rewrite_manifests(
    target_root: Path, *, site: str, vms: Optional[Iterable[str]] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Recompute each run's chain and chain digest in a site repository.

    Needed once, for manifests written while their ancestors were already moving:
    the chain of a delta came out as a single element. It is also the honest
    answer to "the repository's records are wrong" in general, because everything
    it needs is *in* the repository — a run's ``parent_image`` names the image it
    builds on, and the manifest of the run holding that image is beside it — so no
    originals, no database and no appliance are required.

    Only the derived fields are rewritten: ``chain`` and ``chain_sha256``. The
    digests, timestamps and provenance are left exactly as they were.
    """
    target_root = Path(target_root)
    wanted = {str(vm) for vm in vms} if vms else None
    rewritten, unchanged, partial = [], [], []

    for vm_dir in sorted(p for p in target_root.iterdir() if p.is_dir()):
        if wanted is not None and vm_dir.name not in wanted:
            continue
        runs = _runs_of(vm_dir)
        if not runs:
            continue
        by_image = {run.image: run for run in runs}
        for run in runs:
            chain = chain_for(run, by_image)
            if len(chain) < 2 and run.is_incremental:
                partial.append({"vm": run.vm, "run": run.label})
            digests = []
            names = []
            for directory in chain:
                try:
                    data = read_manifest(Path(directory) / "manifest.json")
                except VmbackupError:
                    continue
                first = (data.get("disks") or [{}])[0]
                digests.append(str(first.get("sha256") or ""))
                names.append(image_name(Path(directory), str(first.get("image") or "")))
            want = chain_sha256(digests)
            path = Path(run.source) / "manifest.json"
            try:
                current = read_manifest(path)
            except VmbackupError:
                continue
            disks = current.get("disks") or [{}]
            needs_kind = bool((disks[0] or {}).get("hash_kind")) and not current.get("hash_kind")
            if (current.get("chain_sha256") == want
                    and list(current.get("chain") or []) == names
                    and not needs_kind):
                unchanged.append(run.label)
                continue
            rewritten.append({"vm": run.vm, "run": run.label,
                              "chain_length": len(names), "chain_sha256": want[:16]})
            if dry_run:
                continue
            current["chain"] = names
            current["chain_sha256"] = want
            disks = current.get("disks") or [{}]
            disk_kind = str((disks[0] or {}).get("hash_kind") or "")
            if disk_kind and not current.get("hash_kind"):
                current["hash_kind"] = disk_kind
            path.write_text(json.dumps(current, indent=2, sort_keys=True) + "\n",
                            encoding="utf-8")

    return {
        "site": site, "target_root": str(target_root), "dry_run": bool(dry_run),
        "rewritten": rewritten, "unchanged": len(unchanged),
        "partial_chains": partial,
    }


def prune_empty_source_dirs(source_root: Path, *, dry_run: bool = False) -> List[str]:
    """Remove VM directories in the appliance's repository that no run is left in.

    After a transfer the appliance's repository holds empty directories where the
    images were. They are not images and nothing counts them as bytes, but leaving
    them makes the next person ask whether the migration lost something.
    """
    source_root = Path(source_root)
    removed = []
    for vm_dir in sorted(source_root.iterdir() if source_root.is_dir() else []):
        if not vm_dir.is_dir():
            continue
        if any(vm_dir.iterdir()):
            continue
        removed.append(vm_dir.name)
        if not dry_run:
            try:
                vm_dir.rmdir()
            except OSError:
                removed.pop()
    return removed


__all__ = [
    "APPLIANCE_MANIFEST",
    "Run",
    "chain_for",
    "chain_sha256",
    "created_utc_from_label",
    "image_name",
    "plan",
    "prune_empty_source_dirs",
    "read_manifest",
    "rewrite_manifests",
    "site_manifest",
    "transfer",
    "utcnow",
]
