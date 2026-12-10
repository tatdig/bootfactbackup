"""Where backups are stored, and how the appliance gets there.

The repository is a filesystem path, which means the operator's real question —
"put the backups on that 5 TB datastore, not on the appliance's own disk" — is
really a question about *mounting*. There are two ways in (a third, a datastore
picked from vCenter, went with the manager's own backups on 2026-11-01; a target
chosen that way is still read and mounted):

``nfs``
    An NFS location the operator supplies (``server:/export``, or an ``nfs://``
    URI for people who think in those).

``path``
    A share the operator mounted themselves. The appliance mounts nothing; it
    *proves* the path — that it is a mount point, writable and has room — and
    then uses it. A directory that is merely on the appliance's own disk is
    refused with a pointer at ``storage.repository``, which is where a local
    path belongs.

The appliance mounts what it manages under ``storage.mount_root``, so every mount
it owns can be listed and taken down again, and it refuses to mount over a
directory that already holds something — the files underneath would become
invisible and a backup written there would land on the appliance's own disk
while appearing to succeed. The repository itself lives in ``<root>/repository``,
because a vSphere datastore's root holds VM folders and ours should not be mixed
in with them.

Two rules that exist because the alternative loses data quietly:

* A target is only used when its mount point is **actually mounted**
  (``os.path.ismount``). An NFS server that goes away leaves an empty directory
  on the appliance's disk in the same place; writing a backup there fills the
  root filesystem and reports success.
* **Switching the target does not move anything.** Job history keeps the
  absolute paths it recorded, so older backups stay restorable for as long as
  their own storage is reachable, and ``GET /storage`` reports how many images
  live outside the active target so the split is visible rather than discovered
  later.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import nfs as nfs_versions
from .errors import (
    BadRequestError,
    ConflictError,
    UnavailableError,
    VmbackupError,
)
from .logging_setup import LoggerLike, NullLogger
from .util import safe_slug, utcnow_iso

#: How the storage is reached. The order here is the order the UI offers them.
MODE_NFS = "nfs"
MODE_PATH = "path"
MODES = (MODE_NFS, MODE_PATH)
#: A target an older manager chose out of vCenter: an NFS datastore it mounted
#: itself. Still read and mounted; no longer offered (2026-11-01).
MODE_DATASTORE = "datastore"

#: The repository lives under this name inside whatever the operator chose.
REPOSITORY_DIRNAME = "repository"

#: Written into a storage root so the appliance can recognise its own share
#: again, and so an operator looking at the filesystem can tell what it is.
MARKER_NAME = ".vmbackup-storage.json"

#: Mount options the appliance always uses. ``nolock`` because there is no
#: ``rpc.statd`` on this host — ``mount.nfs`` fails without it (see
#: the project's design notes), and nothing here needs NFS locking: the history
#: database is local and the repository has a single writer.
BASE_MOUNT_OPTIONS = ("rw", "nolock")

#: Staging directory created beside ``repository`` inside a managed mount.
STAGING_DIRNAME = "staging"

_SERVER = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,252}\Z")
_OPTION = re.compile(r"\A[A-Za-z0-9_]+(=[A-Za-z0-9_.:-]+)?\Z")
_SLUG = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass(frozen=True)
class StorageTarget:
    """A place the appliance keeps backups, and how it reaches it."""

    mode: str
    #: The directory the share is mounted at, as the appliance sees it.
    mount_point: str
    #: ``<mount_point>/repository`` — what the engine writes into.
    repository: str
    #: The vCenter datastore name, for ``mode == "datastore"``.
    datastore: Optional[str] = None
    server: Optional[str] = None
    export: Optional[str] = None
    #: True when *this appliance* ran the mount, which is what gives it the
    #: right to unmount it again.
    appliance_mounted: bool = False
    set_utc: Optional[str] = None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "mode": self.mode,
            "mount_point": self.mount_point,
            "repository": self.repository,
            "datastore": self.datastore,
            "server": self.server,
            "export": self.export,
            "appliance_mounted": self.appliance_mounted,
            "set_utc": self.set_utc,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "StorageTarget":
        return cls(
            mode=str(data.get("mode") or ""),
            mount_point=str(data.get("mount_point") or ""),
            repository=str(data.get("repository") or ""),
            datastore=data.get("datastore"),
            server=data.get("server"),
            export=data.get("export"),
            appliance_mounted=bool(data.get("appliance_mounted")),
            set_utc=data.get("set_utc"),
        )

    @property
    def source(self) -> str:
        """How the share is named, for logs and for the UI."""
        if self.mode == MODE_DATASTORE:
            return f"datastore '{self.datastore}'"
        if self.mode == MODE_NFS:
            return f"{self.server}:{self.export}"
        return self.mount_point


# ---------------------------------------------------------------------------
# parsing and validation
# ---------------------------------------------------------------------------


def validate_server(value: str) -> str:
    server = (value or "").strip()
    if not _SERVER.match(server):
        raise BadRequestError(
            f"'{value}' is not a usable NFS server. Give a hostname or an IPv4 "
            "address: letters, digits, dot, dash and underscore."
        )
    return server


def validate_export(value: str) -> str:
    export = (value or "").strip()
    if not export.startswith("/"):
        raise BadRequestError(
            f"'{value}' is not an NFS export path; it has to start with '/' "
            "(for example /lab_storage)."
        )
    if any(character.isspace() or ord(character) < 32 for character in export):
        raise BadRequestError("An NFS export path cannot contain whitespace")
    if ":" in export:
        raise BadRequestError(
            "An NFS export path cannot contain ':' — that character separates "
            "the server from the path."
        )
    if ".." in export.split("/"):
        raise BadRequestError("An NFS export path cannot contain '..'")
    return export.rstrip("/") or "/"


def parse_nfs_uri(uri: str) -> Tuple[str, str]:
    """Split ``server:/export`` (or ``nfs://server/export``) into its parts."""
    text = (uri or "").strip()
    if text.lower().startswith("nfs://"):
        # The URI form separates with a slash, not a colon: nfs://host/export.
        rest = text[len("nfs://"):]
        host, _, share = rest.partition("/")
        return validate_server(host), validate_export("/" + share)
    if ":" not in text:
        raise BadRequestError(
            f"'{uri}' does not look like an NFS location. Write it as "
            "server:/export — for example 10.0.0.5:/backups."
        )
    server, _, export = text.partition(":")
    return validate_server(server), validate_export(export)


def validate_nfs_options(text: str) -> str:
    """Check the operator's extra mount options before they reach ``mount``.

    The options come from the root-owned config, never from a request, and they
    are still validated: a comma or a space in the wrong place changes what
    ``mount`` parses, and an option is exactly the wrong place to discover that.
    """
    options = [part.strip() for part in (text or "").split(",") if part.strip()]
    for option in options:
        if not _OPTION.match(option):
            raise BadRequestError(
                f"'{option}' is not a usable NFS mount option. Use comma-separated "
                "key or key=value pairs, for example vers=3,rsize=65536."
            )
    return ",".join(options)


def slug_for(text: str) -> str:
    """A filesystem-safe name for a mount point."""
    slug = _SLUG.sub("-", (text or "").strip()).strip("-.") or "target"
    return slug[:64]


def mount_point_for(config, source: str) -> Path:
    return Path(config.storage.mount_root) / slug_for(source)


def host_mount_prefix() -> List[str]:
    """The command prefix that performs a mount where the *host* can see it.

    The API service is given a private mount namespace by systemd's hardening
    (``ProtectSystem``, ``ProtectHome``, ``PrivateTmp``, ``ReadWritePaths``), and
    a mount made inside that namespace is invisible to the CLI, to ``mount``, and
    to an operator, and is discarded when the service restarts. Worse, the
    service and the CLI then disagree about whether a share is mounted at all.

    Host mounts propagate *into* that namespace (systemd makes it a slave), so
    the appliance mounts in PID 1's namespace instead: the operator sees the
    share, monitoring can measure it, and the service sees it too. When there is
    no separate namespace — the CLI, or a service without that hardening — this
    is empty and the command runs as it always did.
    """
    try:
        ours = os.readlink("/proc/self/ns/mnt")
        host = os.readlink("/proc/1/ns/mnt")
    except OSError:
        return []
    if ours == host:
        return []
    if not shutil.which("nsenter"):
        raise UnavailableError(
            "This mount has to be made in the host's mount namespace, but nsenter "
            "is not installed (it is part of util-linux). Install it, or mount "
            "the share yourself and choose it with the third option."
        )
    return ["nsenter", "--mount=/proc/1/ns/mnt", "--"]


def _wait_for_mount(mount_point: Path, *, timeout: float = 2.0) -> bool:
    """Wait for a propagated mount to appear in this namespace."""
    deadline = time.monotonic() + timeout
    while True:
        if os.path.ismount(mount_point):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def _checked_mount_point(config, path: str) -> Path:
    """A mount point the appliance is allowed to touch.

    Everything it mounts lives under ``storage.mount_root``, so a mistyped record
    can never turn into an ``umount`` of something the host needs.
    """
    root = Path(config.storage.mount_root).resolve()
    candidate = Path(path)
    resolved = candidate.resolve()
    if resolved == root or root not in resolved.parents:
        raise BadRequestError(
            f"'{path}' is outside the appliance's mount root ({root}); it will "
            "not be mounted or unmounted by the appliance."
        )
    return candidate


# ---------------------------------------------------------------------------
# probing
# ---------------------------------------------------------------------------


def probe(target: StorageTarget, *, write: bool = False) -> Dict[str, Any]:
    """What is actually there: mounted, writable, room, and whose it is.

    ``write=False`` only looks. ``write=True`` also creates the repository
    directory and the marker file, which is how a share *becomes* a target — and
    the reason the caller must have mounted and proved it first.
    """
    mount_point = Path(target.mount_point)
    repository = Path(target.repository)

    result: Dict[str, Any] = {
        "mount_point": str(mount_point),
        "repository": str(repository),
        "exists": mount_point.is_dir(),
        "mounted": os.path.ismount(mount_point),
        "readable": False,
        "writable": False,
        "free_bytes": None,
        "total_bytes": None,
        "marker": None,
        "problems": [],
    }

    if not result["exists"]:
        result["problems"].append(f"{mount_point} does not exist")
        return result

    result["readable"] = os.access(mount_point, os.R_OK | os.X_OK)
    if not result["readable"]:
        result["problems"].append(f"{mount_point} is not readable")
        return result

    try:
        usage = shutil.disk_usage(str(mount_point))
        result["free_bytes"] = usage.free
        result["total_bytes"] = usage.total
    except OSError as exc:
        result["problems"].append(f"Could not read the free space: {exc}")

    marker_path = mount_point / MARKER_NAME
    if marker_path.is_file():
        try:
            result["marker"] = json.loads(marker_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            result["marker"] = {"unreadable": True}

    if write:
        if not result["mounted"]:
            result["problems"].append(
                f"{mount_point} is not a mount point, so it is on the appliance's "
                "own disk"
            )
            return result
        try:
            repository.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            result["problems"].append(f"Could not create {repository}: {exc}")
            return result
        probe_file = repository / ".vmbackup-write-probe"
        try:
            probe_file.write_text(utcnow_iso(), encoding="utf-8")
            probe_file.unlink()
            result["writable"] = True
        except OSError as exc:
            result["problems"].append(f"{repository} is not writable: {exc}")
            return result

        marker = {
            "kind": "vmbackup-storage",
            "mode": target.mode,
            "source": target.source,
            "repository": str(repository),
            "created_utc": utcnow_iso(),
            "appliance": os.uname().nodename,
        }
        try:
            marker_path.write_text(
                json.dumps(marker, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
            result["marker"] = marker
        except OSError:
            # The marker is a convenience; the write probe is what proves the
            # share works.
            pass
    else:
        result["writable"] = os.access(mount_point, os.W_OK)

    return result


# ---------------------------------------------------------------------------
# mounting
# ---------------------------------------------------------------------------


def _mount_options(config) -> str:
    extra = validate_nfs_options(getattr(config.storage, "nfs_options", "") or "")
    parts = list(BASE_MOUNT_OPTIONS) + ([extra] if extra else [])
    return ",".join(parts)


def mount(config, target: StorageTarget, *, log: Optional[LoggerLike] = None) -> None:
    """Mount an appliance-managed target. Idempotent."""
    logger = log or NullLogger()
    if target.mode == MODE_PATH:
        raise BadRequestError(
            "This target is a share you mounted yourself, so the appliance will "
            "not mount it."
        )
    if not target.server or not target.export:
        raise UnavailableError(
            f"The stored target ({target.source}) has no NFS endpoint recorded, "
            "so it cannot be mounted. Set the target again."
        )
    if not shutil.which("mount"):
        raise UnavailableError("The mount command is not available on this host")

    mount_point = _checked_mount_point(config, target.mount_point)

    if os.path.ismount(mount_point):
        return

    try:
        mount_point.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise UnavailableError(f"Could not create {mount_point}: {exc}") from exc

    try:
        existing = list(mount_point.iterdir())
    except OSError as exc:
        raise UnavailableError(f"Could not read {mount_point}: {exc}") from exc
    if existing:
        raise UnavailableError(
            f"{mount_point} already holds {len(existing)} entry/entries, so "
            "mounting over it would hide them — and anything written there would "
            "land on the appliance's own disk. Empty it or choose another target."
        )

    source = f"{target.server}:{target.export}"
    options = _mount_options(config)
    # Warn where the operator can still act on it: on the version *they asked
    # for*. A version the kernel negotiated is not warned about, because the
    # kernel already picked the newest both ends offer — this estate's own NAS
    # answers nothing above 4.1, and telling its operator to use 4.2 would be
    # advice they cannot take.
    caution = nfs_versions.caution_for_options(options)
    if caution:
        logger.warning(f"{source}: {caution}")
    # The fault the version warning above used to be blamed for was two hosts
    # sharing one NFSv4 owner string, so the check that would have caught it
    # belongs here, beside the mount, and not in a document. Silent unless this
    # host is one that has no identity of its own.
    hostname, unique_id = nfs_versions.local_identity()
    identity = nfs_versions.identity_caution_for_options(
        options, hostname=hostname, unique_id=unique_id
    )
    if identity:
        logger.warning(f"{source}: {identity}")
    command = host_mount_prefix() + [
        "mount", "-t", "nfs", "-o", options, source, str(mount_point)
    ]
    logger.info(f"Mounting {source} at {mount_point} ({options})")

    try:
        completed = subprocess.run(command, capture_output=True, text=True)
    except OSError as exc:
        raise UnavailableError(f"Could not run mount: {exc}") from exc
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or "unknown error"
        raise UnavailableError(f"Could not mount {source} at {mount_point}: {detail}")

    if not _wait_for_mount(mount_point):
        raise UnavailableError(
            f"mount reported success but {mount_point} is still not a mount point"
        )


def unmount(config, target: StorageTarget, *, log: Optional[LoggerLike] = None) -> bool:
    """Take down a target the appliance mounted. Returns whether it did anything."""
    logger = log or NullLogger()
    if not target.appliance_mounted:
        raise BadRequestError(
            f"{target.mount_point} was mounted outside the appliance, so unmount "
            "it the same way."
        )
    mount_point = _checked_mount_point(config, target.mount_point)
    if not os.path.ismount(mount_point):
        return False

    logger.info(f"Unmounting {mount_point}")
    # Same namespace as the mount: unmounting only this process's copy would
    # leave the share mounted for everybody else.
    completed = subprocess.run(
        host_mount_prefix() + ["umount", str(mount_point)],
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or "unknown error"
        raise UnavailableError(f"Could not unmount {mount_point}: {detail}")
    return True


def ensure_mounted(
    config, target: StorageTarget, *, log: Optional[LoggerLike] = None
) -> bool:
    """Make sure the target is usable *now*, or say why it is not.

    This is the guard that keeps a backup from being written to the appliance's
    own disk: a path that is not a mount point is refused rather than used.

    Returns True when the appliance had to mount it in this call — which is what
    tells a caller that taking it down again is its to do.
    """
    if os.path.ismount(target.mount_point):
        return False
    if target.mode == MODE_PATH:
        raise UnavailableError(
            f"{target.mount_point} is not a mount point any more. Mount the share "
            "again, or choose a different storage target."
        )
    mount(config, target, log=log)
    if not os.path.ismount(target.mount_point):
        raise UnavailableError(
            f"{target.mount_point} is not mounted, so backups cannot be written "
            "there."
        )
    return True


# ---------------------------------------------------------------------------
# building and using a target
# ---------------------------------------------------------------------------


def build_target(
    config,
    *,
    mode: str,
    uri: Optional[str] = None,
    path: Optional[str] = None,
    log: Optional[LoggerLike] = None,
) -> StorageTarget:
    """Turn a request into a target, without mounting or writing anything yet."""
    wanted = (mode or "").strip().lower()

    if wanted == MODE_NFS:
        server, export = parse_nfs_uri(uri or "")
        mount_point = mount_point_for(config, f"{server}{export}")
        return StorageTarget(
            mode=MODE_NFS,
            server=server,
            export=export,
            mount_point=str(mount_point),
            repository=str(mount_point / REPOSITORY_DIRNAME),
            appliance_mounted=True,
            set_utc=utcnow_iso(),
        )

    if wanted == MODE_PATH:
        given = (path or "").strip()
        if not given:
            raise BadRequestError("Give the path the share is mounted at")
        if not os.path.isabs(given):
            raise BadRequestError(f"'{given}' is not an absolute path")
        mount_point = Path(given)
        if not os.path.ismount(mount_point):
            raise BadRequestError(
                f"'{given}' is not a mount point, so it is a directory on the "
                "appliance's own disk — or a path inside a share rather than the "
                "share itself. Mount it (or give its mount point) and try again. "
                "A local directory belongs in storage.repository in config.yaml."
            )
        return StorageTarget(
            mode=MODE_PATH,
            mount_point=str(mount_point),
            repository=str(mount_point / REPOSITORY_DIRNAME),
            appliance_mounted=False,
            set_utc=utcnow_iso(),
        )

    raise BadRequestError(
        f"Unknown storage mode '{mode}'. Use one of: {', '.join(MODES)}."
    )


def apply_target(
    config,
    target: StorageTarget,
    *,
    log: Optional[LoggerLike] = None,
) -> Dict[str, Any]:
    """Mount it, prove it, and report what was found. Nothing is stored here."""
    logger = log or NullLogger()
    mounted_now = ensure_mounted(config, target, log=logger)
    try:
        result = probe(target, write=True)
        if result["problems"]:
            raise UnavailableError(
                f"{target.mount_point} cannot be used for backups: "
                + "; ".join(result["problems"])
            )
    except Exception:
        # A share this call mounted and could not use is taken down again:
        # leaving it mounted would look ready to whoever looks next.
        if mounted_now:
            try:
                unmount(config, target, log=logger)
            except VmbackupError as exc:
                logger.warning(
                    f"Could not unmount {target.mount_point} again: {exc.message}"
                )
        raise
    return result


def active_target(database) -> Optional[StorageTarget]:
    """The stored target, or None when the configured repository is in use."""
    if database is None:
        return None
    stored = database.storage_target()
    if not stored:
        return None
    target = StorageTarget.from_dict(stored)
    if not target.mount_point or not target.repository:
        return None
    return target


def _same_filesystem(first: Path, second: Path) -> bool:
    """Whether two paths are on one filesystem. A path that is not there yet is
    not the same one, which is what sends staging to the share."""
    try:
        return first.stat().st_dev == second.stat().st_dev
    except OSError:
        return False


def staging_root(config, target: StorageTarget) -> str:
    """Where partial images are written while the repository is on ``target``.

    Staging belongs on the same filesystem as the repository it feeds. The engine
    finishes every image with a move, and a move between filesystems is a copy —
    so the default local staging directory beside a share-based repository would
    write each backup twice: once to the appliance's own disk, and then again to
    the share. Sitting beside the repository instead keeps that move a rename.

    A ``storage.staging`` the operator has already placed on the target's own
    filesystem is left exactly where it is.
    """
    configured = Path(config.storage.staging)
    if configured.is_dir() and _same_filesystem(configured, Path(target.repository)):
        return str(configured)
    return str(Path(target.mount_point) / STAGING_DIRNAME)


def effective_config(config, database, *, log: Optional[LoggerLike] = None):
    """``config`` with storage resolved to the active target.

    Both ``storage.repository`` and ``storage.staging`` are resolved here, and on
    the same filesystem, because the engine's final move between them is a rename
    only while they share one. Resolved at the edges — job start, the API, the
    CLI — so everything downstream keeps reading one field and nothing else has
    to know that storage targets exist. Raises :class:`UnavailableError` when a
    target is configured but cannot be reached, rather than quietly falling back
    to local disk.
    """
    target = active_target(database)
    if target is None:
        return config
    return replace(
        config,
        storage=replace(
            config.storage,
            repository=repository_root(config, database, log=log, mount=True),
            staging=staging_root(config, target),
        ),
    )


def repository_root(
    config, database, *, log: Optional[LoggerLike] = None, mount: bool = False
) -> str:
    """Where new backups go.

    ``mount=False`` only answers the question; ``mount=True`` also makes sure the
    share is there, which is what a caller about to write must ask for.
    """
    target = active_target(database)
    if target is None:
        return config.storage.repository
    if mount:
        ensure_mounted(config, target, log=log)
    return target.repository


def status(config, database) -> Dict[str, Any]:
    """Everything the UI, the CLI and ``doctor`` need to describe the storage."""
    target = active_target(database)
    default_repository = config.storage.repository

    if target is None:
        findings = probe(StorageTarget(
            mode=MODE_PATH,
            mount_point=str(Path(default_repository).parent),
            repository=default_repository,
        ))
        return {
            "target": None,
            "mode": None,
            "source": None,
            "mount_point": None,
            "repository": default_repository,
            "default_repository": default_repository,
            "staging": config.storage.staging,
            "appliance_mounted": False,
            "mounted": True,
            "writable": os.access(default_repository, os.W_OK)
            if Path(default_repository).is_dir()
            else False,
            "free_bytes": findings.get("free_bytes"),
            "total_bytes": findings.get("total_bytes"),
            "marker": findings.get("marker"),
            "problems": [],
            "images_outside": count_outside(database, default_repository),
        }

    findings = probe(target)
    problems = list(findings["problems"])
    if not findings["mounted"]:
        problems.append(
            f"{target.mount_point} is not mounted; backups cannot be written there"
        )

    return {
        "target": target.as_dict(),
        "mode": target.mode,
        "source": target.source,
        "mount_point": target.mount_point,
        "repository": target.repository,
        "default_repository": default_repository,
        "staging": staging_root(config, target),
        "appliance_mounted": target.appliance_mounted,
        "mounted": bool(findings["mounted"]),
        "writable": bool(findings["writable"]),
        "free_bytes": findings.get("free_bytes"),
        "total_bytes": findings.get("total_bytes"),
        "marker": findings.get("marker"),
        "problems": problems,
        "images_outside": count_outside(database, target.repository),
    }


def count_outside(database, repository: str) -> int:
    """How many recorded images do not live under ``repository``.

    Not an error: history keeps absolute paths, so backups taken before a target
    change are still where they were. Reporting the number is what makes the
    split visible instead of surprising.
    """
    if database is None:
        return 0
    try:
        return int(database.count_images_outside(repository))
    except Exception:  # noqa: BLE001 - a count must never break a status view
        return 0


# ---------------------------------------------------------------------------
# adoption: re-pointing history after the repository has been copied
# ---------------------------------------------------------------------------


def repository_tail(vm: str, path: str) -> Optional[str]:
    """The part of a recorded path that sits below its repository root.

    A repository is always ``<root>/<vm-slug>/<run-label>/<file>``, so the tail
    is found from the VM's own directory name. That is what makes adoption work
    for *any* old root rather than one the caller has to name — the operator may
    be moving from a local path, from another share, or from a target set weeks
    ago, and none of that has to be spelled out.
    """
    if not vm:
        return None
    marker = "/" + safe_slug(vm) + "/"
    index = path.find(marker)
    if index < 0:
        return None
    return path[index + 1:]


def adopt_plan(config, database) -> Dict[str, Any]:
    """What adopting the active repository would change, and whether it is safe.

    Adoption is the second half of moving the repository: the operator copies the
    files, and this re-points the recorded paths — but only once every one of
    them has been proved to have arrived. A single missing file refuses the whole
    thing, because re-pointing a *part* of the repository would turn restorable
    backups into "missing" ones while the original copy still held them.
    """
    repository = repository_root(config, database).rstrip("/")
    entries: List[Dict[str, Any]] = []

    for row in database.repository_paths():
        path = row["path"]
        if path.startswith(repository + "/"):
            continue  # already where it belongs
        record: Dict[str, Any] = {
            "kind": row["kind"],
            "job_id": row["job_id"],
            "disk_key": row["disk_key"],
            "vm": row["vm"],
            "from": path,
            "to": None,
            "problems": [],
        }
        tail = repository_tail(row["vm"], path)
        if tail is None:
            record["problems"].append(
                f"does not look like a repository path (no '/{safe_slug(row['vm'])}/' in it)"
            )
            entries.append(record)
            continue

        # A path that is already gone from where it was recorded cannot be
        # moved anywhere. It is reported separately rather than counted as a
        # failed copy: refusing on it would block adoption for ever on an
        # appliance whose history already had a gap.
        record["source_present"] = Path(path).is_dir() if row["kind"] == "vm_config" else Path(path).is_file()

        target = Path(repository) / tail
        record["to"] = str(target)
        if not record["source_present"]:
            entries.append(record)
            continue

        if row["kind"] == "vm_config":
            if not target.is_dir():
                record["problems"].append("directory is not there")
            elif not any(target.iterdir()):
                record["problems"].append("directory is empty")
        elif not target.is_file():
            record["problems"].append("file is not there")
        elif row["size_bytes"] and target.stat().st_size != row["size_bytes"]:
            record["problems"].append(
                f"is {target.stat().st_size} bytes, but the backup recorded "
                f"{row['size_bytes']} — the copy is incomplete"
            )
        entries.append(record)

    broken = [entry for entry in entries if entry["problems"]]
    gone = [entry for entry in entries if not entry["source_present"]]
    ready = [
        entry for entry in entries if not entry["problems"] and entry["source_present"]
    ]
    return {
        "repository": repository,
        "default_repository": config.storage.repository,
        "entries": entries,
        "pending": len(entries),
        "ready": len(ready),
        "broken": broken,
        "missing_source": gone,
        # Adoptable means: there is something to move, nothing that arrived is
        # wrong, and every path that is already gone has been acknowledged.
        "adoptable": bool(ready) and not broken,
    }


def adopt(
    config,
    database,
    *,
    dry_run: bool = False,
    allow_missing_source: bool = False,
    log: Optional[LoggerLike] = None,
) -> Dict[str, Any]:
    """Re-point recorded paths at the active repository, after proving them.

    Refuses while a job is queued or running: that job is writing to the storage
    history currently names, and moving the ground under it would leave its own
    rows pointing somewhere it never wrote.
    """
    logger = log or NullLogger()
    active = database.count_active_jobs()
    if active:
        raise ConflictError(
            f"{active} job(s) are queued or running, so history cannot be "
            "re-pointed until the queue is empty."
        )

    plan = adopt_plan(config, database)
    if not plan["entries"]:
        return {**plan, "adopted": 0, "counts": {}}

    # A dry run reports; it does not refuse. Refusing here would hide the full
    # list of what is missing behind the first three, and asking what *would*
    # happen is exactly how an operator checks a half-finished copy.
    if dry_run:
        return {**plan, "adopted": 0, "counts": {}, "dry_run": True}

    unacknowledged = plan["missing_source"] if not allow_missing_source else []
    if plan["broken"] or unacknowledged:
        # Both problems are reported together. Fixing the copy only to be refused
        # again by the gaps would be two round trips for one decision.
        parts = []
        if plan["broken"]:
            shown = "; ".join(
                f"{entry['from']} ({', '.join(entry['problems'])})"
                for entry in plan["broken"][:3]
            )
            more = (
                ""
                if len(plan["broken"]) <= 3
                else f" and {len(plan['broken']) - 3} more"
            )
            parts.append(
                f"{len(plan['broken'])} of {plan['pending']} recorded path(s) are "
                f"not under {plan['repository']} yet: {shown}{more}. Copy the "
                "repository across first"
            )
        if unacknowledged:
            shown = "; ".join(entry["from"] for entry in unacknowledged[:3])
            more = (
                ""
                if len(unacknowledged) <= 3
                else f" and {len(unacknowledged) - 3} more"
            )
            parts.append(
                f"{len(unacknowledged)} are already gone from where they were "
                f"written and cannot be moved ({shown}{more}) — they are gaps in "
                "history rather than a failed copy, so re-run with "
                "allow_missing_source to adopt the rest and leave them as they are"
            )
        raise UnavailableError(". ".join(parts) + ". Nothing has been changed.")

    ready = [
        entry for entry in plan["entries"]
        if entry["source_present"] and not entry["problems"]
    ]
    replacements = {entry["from"]: entry["to"] for entry in ready}
    counts = database.repoint_repository_paths(replacements)
    logger.info(
        f"Adopted {len(replacements)} path(s) into {plan['repository']}: "
        + ", ".join(f"{column}={count}" for column, count in counts.items() if count)
    )

    return {**plan, "adopted": len(replacements), "counts": counts, "dry_run": False}


def clear(config, database, *, log: Optional[LoggerLike] = None) -> bool:
    """Go back to ``storage.repository``, unmounting anything the appliance mounted."""
    logger = log or NullLogger()
    target = active_target(database)
    if target is None:
        return False
    if target.appliance_mounted and os.path.ismount(target.mount_point):
        try:
            unmount(config, target, log=logger)
        except VmbackupError as exc:
            # The record is cleared either way: refusing to forget a target
            # because a busy unmount failed would leave the operator stuck.
            logger.warning(f"Clearing the target, but {exc.message}")
    database.clear_storage_target()
    return True
