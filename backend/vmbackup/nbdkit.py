"""Starting nbdkit's VDDK plugin, in one place.

Backup reads a disk through this plugin and restore writes one through it. Both
need the same connection arguments, the same "is it listening yet" wait and the
same discipline about stopping the process, so the knowledge lives here instead
of being copied into each caller where the two copies can drift.

The VDDK plugin is the only part of the system that talks to a datastore with
credentials the vSphere API never exposes, so the argument list carries a few
non-obvious requirements, each of which has already caused a real failure:

* ``vm=moref=<id>`` — the literal ``moref=`` prefix is required; a bare id is
  rejected.
* ``password=+<file>`` — the leading ``+`` makes nbdkit read the secret from a
  file, so it never appears in the process list.
* ``server=`` is the endpoint VDDK itself connects to, which may be a vCenter;
  ``thumbprint`` must therefore be *that* server's certificate.
* the plugin resolves a disk from the VM's device list, so a VMDK that is not
  attached to a VM cannot be opened at all — not even read-only.
"""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from .errors import JobCancelled, VmbackupError
from .logging_setup import LoggerLike, NullLogger

#: How often to re-test whether nbdkit has started listening.
POLL_SECONDS = 0.5


@dataclass
class VddkExport:
    """A running nbdkit process serving one disk over NBD."""

    process: subprocess.Popen
    port: int
    captured: List[str] = field(default_factory=list)
    readonly: bool = True
    log: LoggerLike = field(default_factory=NullLogger)
    #: Called after the process stops: a hot-added disk is taken off here.
    release: Optional[Callable[[], None]] = None

    @property
    def url(self) -> str:
        return f"nbd://127.0.0.1:{self.port}"

    def output(self) -> str:
        """The tail of nbdkit's own output, for error messages."""
        return "\n".join(self.captured) or "(no output)"

    def stop(self, *, grace: int = 5) -> None:
        try:
            terminate(self.process, grace=grace)
        finally:
            self.run_release()

    def run_release(self) -> None:
        release, self.release = self.release, None
        if release is not None:
            release()

    def __enter__(self) -> "VddkExport":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.stop()


def build_vddk_command(
    *,
    binary: str,
    port: int,
    endpoint,
    nbd,
    file_path: str,
    moid: Optional[str] = None,
    snapshot: Optional[str] = None,
    extents_path: Optional[Path] = None,
    readonly: bool = True,
) -> List[str]:
    """Assemble the nbdkit command line for one disk.

    ``endpoint`` is the vSphere endpoint (needs ``user``, ``password_file``,
    ``host`` and ``thumbprint``); ``nbd`` is the NBD configuration section.
    """
    command = [
        binary,
        "--foreground",
        "--exit-with-parent",
        "--ipaddr",
        "127.0.0.1",
        "--port",
        str(port),
    ]

    if readonly:
        command.append("--readonly")

    # ``--verbose`` is opt-in: the VDDK plugin emits thousands of debug lines a
    # minute, which would bury the rest of the job log.
    if getattr(nbd, "verbose", False):
        command.append("--verbose")

    # For an incremental, place the changed-block extent list over the disk so
    # that everything not listed reads as a hole. qemu-img then writes only the
    # changed ranges and never reads the rest — verified: data present in a
    # region declared a hole does not reach the output.
    if extents_path is not None:
        command.append("--filter=extentlist")

    command.append("vddk")

    if extents_path is not None:
        command.append(f"extentlist={extents_path}")

    command += [
        f"user={endpoint.user}",
        f"password=+{endpoint.password_file}",
        f"server={endpoint.host}",
        f"thumbprint={endpoint.thumbprint}",
        f"file={file_path}",
    ]

    # Naming the snapshot lets VDDK assemble the right chain from the base file.
    # It is only meaningful for a disk that is actually part of the snapshot: an
    # independent disk is excluded from snapshots entirely, and asking for it
    # inside one is refused.
    if snapshot:
        command.append(f"snapshot={snapshot}")

    if moid:
        command.append(f"vm=moref={moid}")

    if getattr(nbd, "vddk_libdir", ""):
        command.append(f"libdir={nbd.vddk_libdir}")

    if getattr(nbd, "vddk_transports", ""):
        command.append(f"transports={nbd.vddk_transports}")

    return command


def start_vddk_export(
    *,
    file_path: str,
    endpoint,
    nbd,
    moid: Optional[str] = None,
    snapshot: Optional[str] = None,
    extents_path: Optional[Path] = None,
    readonly: bool = True,
    cancel_event=None,
    log: Optional[LoggerLike] = None,
    prefix: str = "nbdkit",
    port: Optional[int] = None,
) -> VddkExport:
    """Start nbdkit for one disk and wait until it is listening.

    Read-only is the default because that is what a backup needs; a restore
    passes ``readonly=False`` to get a writable export.
    """
    logger = log or NullLogger()
    binary = shutil.which("nbdkit")
    if not binary:
        raise VmbackupError("nbdkit was not found in PATH")

    if port is None:
        port = allocate_port(nbd.port)

    command = build_vddk_command(
        binary=binary,
        port=port,
        endpoint=endpoint,
        nbd=nbd,
        file_path=file_path,
        moid=moid,
        snapshot=snapshot,
        extents_path=extents_path,
        readonly=readonly,
    )

    logger.debug("nbdkit command: " + " ".join(str(part) for part in command))

    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
        )
    except OSError as exc:
        raise VmbackupError(f"Could not start nbdkit: {exc}") from exc

    export = VddkExport(process=process, port=port, readonly=readonly, log=logger)

    pump = threading.Thread(
        target=pump_output,
        args=(process.stdout, export.captured, logger, prefix),
        daemon=True,
    )
    pump.start()

    wait_for_port(
        port,
        process,
        export.captured,
        getattr(nbd, "startup_timeout", 30),
        cancel_event=cancel_event,
    )
    return export


def build_file_command(*, binary: str, port: int, path: str, extents_path: Optional[Path] = None,
                       verbose: bool = False) -> List[str]:
    """nbdkit serving a local file or block device read-only (the hot-add reader,
    TODO P25): the same NBD view qemu-img gets from the VDDK plugin, with the same
    ``extentlist`` filter over it for an incremental."""
    command = [binary, "--foreground", "--exit-with-parent", "--ipaddr", "127.0.0.1",
               "--port", str(port), "--readonly"]
    if verbose:
        command.append("--verbose")
    if extents_path is not None:
        command.append("--filter=extentlist")
    command += ["file", f"file={path}"]
    if extents_path is not None:
        command.append(f"extentlist={extents_path}")
    return command


def start_file_export(*, path: str, nbd, extents_path: Optional[Path] = None, cancel_event=None,
                      log: Optional[LoggerLike] = None, prefix: str = "nbdkit",
                      port: Optional[int] = None) -> VddkExport:
    """Start a read-only nbdkit ``file`` export of ``path`` and wait until it listens."""
    logger = log or NullLogger()
    binary = shutil.which("nbdkit")
    if not binary:
        raise VmbackupError("nbdkit was not found in PATH")
    if port is None:
        port = allocate_port(nbd.port)
    command = build_file_command(binary=binary, port=port, path=path, extents_path=extents_path,
                                 verbose=bool(getattr(nbd, "verbose", False)))
    logger.debug("nbdkit command: " + " ".join(command))
    try:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
    except OSError as exc:
        raise VmbackupError(f"Could not start nbdkit: {exc}") from exc
    export = VddkExport(process=process, port=port, readonly=True, log=logger)
    threading.Thread(target=pump_output, args=(process.stdout, export.captured, logger, prefix),
                     daemon=True).start()
    wait_for_port(port, process, export.captured, getattr(nbd, "startup_timeout", 30),
                  cancel_event=cancel_event)
    return export


def wait_for_port(
    port: int,
    process: subprocess.Popen,
    captured: List[str],
    timeout: int,
    *,
    cancel_event=None,
) -> None:
    """Block until nbdkit accepts a connection, or fail with its output."""
    deadline = time.monotonic() + max(1, timeout)

    while time.monotonic() < deadline:
        if cancel_event is not None and cancel_event.is_set():
            terminate(process, grace=2)
            raise JobCancelled("Cancelled while starting nbdkit")

        if process.poll() is not None:
            tail = "\n".join(captured[-20:]) or "(no output)"
            raise VmbackupError(
                f"nbdkit exited immediately with code {process.returncode}:\n{tail}"
            )

        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1.0):
                return
        except OSError:
            time.sleep(POLL_SECONDS)

    terminate(process, grace=2)
    tail = "\n".join(captured[-20:]) or "(no output)"
    raise VmbackupError(
        f"nbdkit did not start listening on port {port} within {timeout}s:\n{tail}"
    )


def pump_output(
    stream,
    sink: List[str],
    log: LoggerLike,
    prefix: str,
) -> None:
    """Forward a subprocess's output stream into the job log.

    Keeping the tail in memory lets a startup failure report *why* it failed
    instead of just an exit code.
    """
    if stream is None:
        return

    try:
        for raw in iter(stream.readline, b""):
            line = raw.decode("utf-8", errors="replace").rstrip()
            if not line:
                continue
            sink.append(line)
            del sink[:-200]
            log.debug(f"{prefix}: {line}")
    except (OSError, ValueError):
        # The pipe closes when the process dies; that is expected.
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


def terminate(process: subprocess.Popen, *, grace: int = 5) -> None:
    """Stop a subprocess politely, escalating to SIGKILL after ``grace``."""
    if process.poll() is not None:
        return

    try:
        process.terminate()
    except OSError:
        return

    try:
        process.wait(timeout=max(1, grace))
    except subprocess.TimeoutExpired:
        try:
            process.kill()
            process.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass


def allocate_port(preferred: int) -> int:
    """Return ``preferred`` when free, otherwise an ephemeral free port.

    Binding to port 0 and reading back the assignment is the standard way to ask
    the OS for a free port. There is an inherent race between closing the socket
    and nbdkit binding it, which is acceptable here because nbdkit binds to
    loopback and the window is tiny.
    """
    for candidate in (preferred, 0):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                probe.bind(("127.0.0.1", candidate))
                return probe.getsockname()[1]
        except OSError:
            continue

    raise VmbackupError("Could not allocate a TCP port for nbdkit")


def export_data_regions(
    url: str,
    *,
    timeout: float = 900.0,
    log: Optional[LoggerLike] = None,
    run=subprocess.run,
) -> Optional[List[Tuple[int, int]]]:
    """Where an export says it holds data, as merged ``(start, end)`` runs.

    Asked with ``qemu-img map`` over NBD block status — the same answers
    ``qemu-img convert`` used to decide what to copy. That is what makes the
    result usable as a digest hint: convert writes into a fresh, sparse file and
    only from regions the source reports as data (everything else reads as zero
    and is left as a hole), so these runs are a superset of the image's non-zero
    blocks, and :func:`vmbackup.digest.sparse_digest` gives the same value for
    any superset. With the ``extentlist`` filter on an incremental, the export
    reports only the changed extents, so the same holds for a delta.

    Returns None — "unknown", never "empty" — when the map cannot be read, so
    the caller falls back to reading the whole image.

    A region counts unless the export promises it reads as zero: ``qemu-img
    convert`` reads and copies a hole that is not known to be zero, so
    ``data: false, zero: false`` must be in the map as much as ``data: true``.
    """
    logger = log or NullLogger()
    qemu_img = shutil.which("qemu-img")
    if not qemu_img:
        logger.warning("qemu-img is not installed; the export's data map cannot be read")
        return None
    try:
        completed = run(
            [qemu_img, "map", "-f", "raw", "--output=json", url],
            capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning(f"Could not read the export's data map: {exc}")
        return None
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip().splitlines()
        logger.warning(
            "Could not read the export's data map: "
            + (detail[-1] if detail else f"qemu-img map exited {completed.returncode}")
        )
        return None
    try:
        entries = json.loads(completed.stdout or "[]")
    except ValueError:
        logger.warning("The export's data map was not JSON; ignoring it")
        return None
    if not isinstance(entries, list):
        return None

    runs: List[Tuple[int, int]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        if entry.get("zero") is True and not entry.get("data"):
            # Promised to read as zero: convert wrote nothing there.
            continue
        try:
            start = int(entry["start"])
            end = start + int(entry["length"])
        except (KeyError, TypeError, ValueError):
            # A map we cannot read in full is not a superset we can trust.
            logger.warning("The export's data map has an unreadable entry; ignoring it")
            return None
        if end <= start:
            continue
        if runs and start <= runs[-1][1]:
            runs[-1] = (runs[-1][0], max(runs[-1][1], end))
        else:
            runs.append((start, end))
    return runs
