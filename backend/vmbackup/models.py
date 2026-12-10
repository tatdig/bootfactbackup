"""Plain data carriers shared across layers.

These are deliberately framework-free dataclasses rather than pydantic models:
the engine, the database layer and the CLI all use them, and only the API layer
converts them into the JSON shapes documented in ``docs/API.md``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional


@dataclass
class DiskInfo:
    """A virtual disk as currently configured on a VM."""

    key: str
    label: str
    capacity_bytes: int
    thin: Optional[bool] = None
    #: The file the virtual device is *currently* backed by (newest in the
    #: chain). After a snapshot is created this is the active delta.
    backing: Optional[str] = None
    #: Full backing chain, oldest first. Length 1 means no snapshot delta.
    chain: List[str] = field(default_factory=list)
    #: vSphere disk mode, e.g. ``persistent`` or ``independent_persistent``.
    #: Independent disks are excluded from snapshots, which is why a backup of
    #: one legitimately has no delta.
    disk_mode: Optional[str] = None


@dataclass
class VmInfo:
    """A VM as reported by vSphere."""

    name: str
    moid: str
    power_state: str
    guest_os: str
    disks: List[DiskInfo] = field(default_factory=list)
    #: Datacenter containing the VM. The UI groups on this first, then on
    #: cluster, because a cluster name is only unique within a datacenter.
    datacenter: Optional[str] = None
    #: vSphere cluster the VM's host belongs to. None when the host is
    #: standalone rather than in a cluster — the UI groups on this.
    cluster: Optional[str] = None
    #: The ESXi host currently running the VM.
    host: Optional[str] = None
    #: Filled in by the API from local history, not by vSphere.
    last_backup_utc: Optional[str] = None
    last_status: Optional[str] = None
    #: Set when a backup of this VM is currently queued or running, so the UI can
    #: refuse to start a second one before the request is even made.
    active_job_id: Optional[str] = None
    active_job_status: Optional[str] = None
    #: Also from the local database, not vSphere. How many chains retention keeps
    #: for this VM: None follows ``backup.retention_keep_last``, 0 keeps
    #: everything for this VM.
    retention_override: Optional[int] = None


@dataclass
class DiskTarget:
    """A resolved disk to be backed up.

    ``source_vmdk`` is the file that nbdkit must serve. After a snapshot is
    created this is the *active delta*, resolved from the VM's storage layout
    rather than guessed from the filename.
    """

    key: str
    label: str
    capacity_bytes: int
    source_vmdk: str
    #: Managed Object Reference of the owning VM. nbdkit's VDDK plugin needs it
    #: to open the disk; the value is the host's ``_moId``.
    moid: Optional[str] = None
    #: Full ordered backing chain, oldest first, for diagnostics.
    chain: List[str] = field(default_factory=list)


@dataclass
class DiskResult:
    """Outcome of converting one disk."""

    key: str
    label: str
    source_vmdk: str
    image_path: Optional[str] = None
    size_bytes: Optional[int] = None
    sha256: Optional[str] = None
    status: str = "pending"
    error: Optional[str] = None
    #: 'full' or 'incremental'. An incremental that had to fall back is recorded
    #: as 'full', because that is what was actually written.
    backup_type: str = "full"
    #: The image this delta must be applied on top of; None for a full.
    parent_image: Optional[str] = None
    #: vSphere changeId of the state captured here — the "from" point for the
    #: next incremental.
    change_id: Optional[str] = None
    #: Bytes covered by the changed-block extents (incremental only).
    changed_bytes: Optional[int] = None
    #: Where the extent list used for this image was written, for diagnostics.
    extents_file: Optional[str] = None
    #: Which algorithm produced `sha256`: "sparse-v1" for the extent-aware digest,
    #: "file" (or None on older rows) for the sequential whole-file digest.
    hash_kind: Optional[str] = None
    #: The stored full this image is a hard link of, when it held the same
    #: bytes; None when it was stored as written.
    identical_to: Optional[str] = None

    def as_dict(self) -> dict:
        return {
            "key": self.key,
            "label": self.label,
            "source_vmdk": self.source_vmdk,
            "image": self.image_path,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "status": self.status,
            "error": self.error,
            "backup_type": self.backup_type,
            "parent_image": self.parent_image,
            "change_id": self.change_id,
            "changed_bytes": self.changed_bytes,
            "hash_kind": self.hash_kind,
            "identical_to": self.identical_to,
        }
