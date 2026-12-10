"""Capture a guest on a plain libvirt/KVM host, fulls and incrementals.

The agent is a VM on the host it backs up and reaches that host through libvirt
alone, measured on acme-kvm (Rocky 9.8, libvirt 11.10, QEMU 10.1) 2026-10-17:

* **Control** is ``virsh -c qemu+ssh://...``: the agent's key on the host opens
  libvirt's own RPC, nothing else.
* **Disk data** comes over NBD. ``virsh backup-begin`` in *pull* mode serves a
  point-in-time view of every disk on a TCP port bound to the host's address on
  the private agent network (``bootfact``, 10.255.77.0/24 there), so only the
  agent can reach it. A full reads the export; an incremental reads only the
  extents in the export's dirty-bitmap context.
* **Incrementals** use libvirt checkpoints, which are QEMU persistent dirty
  bitmaps inside the qcow2. A checkpoint is created with each backup; the run
  records its name, and the next backup starts from it. One checkpoint per guest
  is kept: older ones are deleted once the new run is filed.
* **The NVRAM** of a UEFI guest is a file on the host. It is read with
  ``vol-download`` from a storage pool over the NVRAM directory
  (``bootfact-nvram``) and kept in the run beside the disks, because a restore
  without it boots with none of the guest's own boot entries.

What the checks on acme-kvm settled, and so what this does:

* A **shut-off** guest cannot be backed up (``backup-begin`` and
  ``checkpoint-create`` both refuse an inactive domain). It is started *paused*,
  backed up, and destroyed again: its CPU never runs, and the bitmaps survive
  the destroy (measured: c11 present on both disks after it).
* A **crash** (QEMU killed) loses the newest bitmap; the incremental is then
  refused with "checkpoint inconsistent". That is not a failed backup: the broken
  checkpoint is dropped from libvirt's records (``--metadata``; a plain delete
  fails) and the backup is taken as a full.
* A disk added since the last backup has no bitmap for that checkpoint: it is
  backed up full in the same job (``backupmode='full'`` on that disk), the others
  incrementally.
* The guest's filesystems are frozen through its agent around ``backup-begin``
  only (0.22 s measured): the point in time is fixed when the job starts, so the
  copy runs after the thaw. A guest whose agent does not answer is backed up
  crash-consistent, and the run says so.

A run is filed in the same shape as the Proxmox provider's, so chains, retention,
the sweep, verify and the rebuild for a restore (:mod:`vmbackup.diskchain`) work
as they are::

    repository/<domain>/<stamp>-<id>/{<domain>-<target>-<stamp>.raw,
                                      changes-<target>.txt (incrementals),
                                      domain.xml, nvram.fd (UEFI), manifest.json}

Nothing here decides *when* to capture. A capture is a job the manager sends.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from .util import vm_dir as repo_vm_dir

SOURCE = "libvirt"
HYPERVISOR = "libvirt"
CONFIG_NAME = "domain.xml"
NVRAM_NAME = "nvram.fd"
BLOCK = 4096

#: Checkpoints this agent makes are named so; it never touches any other.
CHECKPOINT_PREFIX = "bootfact-"
#: A checkpoint named before 2026-10-23: the prefix and a stamp, no site.
_LEGACY_CHECKPOINT = re.compile(r"^bootfact-\d{8}T\d{6}Z$")


def checkpoint_prefix(site: str) -> str:
    """This site's checkpoints: ``bootfact-<site>-``, so two sites' agents on one
    host (found 2026-10-23: the KVM release's walk-through beside ACME-KVM, both
    backing up a1-test) never take each other's. Before, every agent dropped
    every ``bootfact-*`` checkpoint but its newest, so each site deleted the
    other's base and both fell back to a full every night."""
    tag = re.sub(r"[^a-z0-9]+", "-", (site or "").lower()).strip("-")
    return f"{CHECKPOINT_PREFIX}{tag}-" if tag else CHECKPOINT_PREFIX


def _ours(name: str, prefix: str, recorded: Iterable[str]) -> bool:
    """Whether a checkpoint is this site's: named with its prefix, or an older
    unnamed one that this site's own runs record (before checkpoints carried the
    site). Another site's checkpoints, and anybody else's, are never touched."""
    if prefix != CHECKPOINT_PREFIX:
        return name.startswith(prefix) or (bool(_LEGACY_CHECKPOINT.match(name)) and name in recorded)
    return name.startswith(CHECKPOINT_PREFIX)

#: Where libvirt's host side lives, as acme-kvm was set up (deploy/libvirt/host-setup.sh).
DEFAULT_URI = "qemu+ssh://bootfact@10.255.77.1/system?keyfile=/root/.ssh/bootfact_libvirt"
DEFAULT_NBD_HOST = "10.255.77.1"
DEFAULT_NBD_PORT = 10809
DEFAULT_NBD_PORTS = 10
DEFAULT_SCRATCH_DIR = "/var/lib/libvirt/images/bootfact-scratch"
DEFAULT_NVRAM_POOL = "bootfact-nvram"
DEFAULT_FULL_EVERY = 7

#: The guest agent's channel, as virt-install and libvirt name it.
GUEST_AGENT_CHANNEL = "org.qemu.guest_agent.0"

#: How libvirt words a checkpoint whose bitmap is gone (a crash, a disk copied
#: outside libvirt): the incremental is then retaken as a full.
_BROKEN_CHECKPOINT = ("checkpoint inconsistent", "missing or broken bitmap", "not found in backing chain")

_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$")


class LibvirtError(RuntimeError):
    """libvirt refused, or the capture could not go on."""


def utc_stamp(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")


# --------------------------------------------------------------------------- virsh


class Virsh:
    """``virsh`` against one connection URI. ``runner`` is injectable for tests."""

    def __init__(self, uri: str, *, runner: Optional[Callable[..., Any]] = None,
                 timeout: float = 300.0) -> None:
        self.uri = uri
        self.timeout = timeout
        self._runner = runner or subprocess.run

    def run(self, *args: str, check: bool = True) -> str:
        command = ["virsh", "-q", "-c", self.uri, *args]
        done = self._runner(command, capture_output=True, text=True, timeout=self.timeout)
        if check and done.returncode != 0:
            message = (done.stderr or done.stdout or "").strip().replace("\n", " ")
            raise LibvirtError(f"virsh {args[0]}: {message or f'exit {done.returncode}'}")
        return done.stdout or ""

    def try_run(self, *args: str) -> Tuple[bool, str]:
        """``(ok, stdout or the error)``, never raising."""
        try:
            return True, self.run(*args)
        except LibvirtError as exc:
            return False, str(exc)


# --------------------------------------------------------------------------- domain


@dataclass
class Disk:
    target: str
    device: str
    kind: str
    source: str
    fmt: str

    @property
    def backed_up(self) -> bool:
        return self.device == "disk"

    @property
    def checkpointable(self) -> bool:
        """A persistent bitmap lives in a qcow2 only."""
        return self.backed_up and self.fmt == "qcow2"


def domain_disks(xml_text: str) -> List[Disk]:
    root = ET.fromstring(xml_text)
    disks = []
    for disk in root.findall("./devices/disk"):
        target = disk.find("target")
        if target is None or not target.get("dev"):
            continue
        source = disk.find("source")
        driver = disk.find("driver")
        path = ""
        if source is not None:
            path = source.get("file") or source.get("dev") or source.get("name") or ""
        disks.append(Disk(target=target.get("dev", ""), device=disk.get("device", "disk"),
                          kind=disk.get("type", "file"), source=path,
                          fmt=(driver.get("type") if driver is not None else "") or "raw"))
    return disks


def nvram_path(xml_text: str) -> str:
    node = ET.fromstring(xml_text).find("./os/nvram")
    return (node.text or "").strip() if node is not None and node.text else ""


def has_guest_agent_channel(xml_text: str) -> bool:
    for channel in ET.fromstring(xml_text).findall("./devices/channel"):
        target = channel.find("target")
        if target is not None and target.get("name") == GUEST_AGENT_CHANNEL:
            return True
    return False


def domain_uuid(xml_text: str) -> str:
    node = ET.fromstring(xml_text).find("uuid")
    return (node.text or "").strip() if node is not None else ""


def domain_state(virsh: Virsh, name: str) -> str:
    """``running``, ``paused``, ``shut off``... as virsh words it."""
    return virsh.run("domstate", name).strip().splitlines()[0].strip() if name else ""


# --------------------------------------------------------------------------- XML


def backup_xml(disks: Sequence[Disk], *, host: str, port: int, scratch_dir: str, vm: str,
               stamp: str, incremental: Dict[str, str], skip: Sequence[str] = ()) -> str:
    """A pull-mode backup of every backed-up disk; ``incremental`` maps target to checkpoint."""
    lines = ["<domainbackup mode='pull'>",
             f"  <server transport='tcp' name='{host}' port='{int(port)}'/>",
             "  <disks>"]
    for disk in disks:
        if not disk.backed_up or disk.target in skip:
            lines.append(f"    <disk name='{disk.target}' backup='no'/>")
            continue
        mode = (f" backupmode='incremental' incremental='{incremental[disk.target]}'"
                if disk.target in incremental else " backupmode='full'")
        lines.append(f"    <disk name='{disk.target}' backup='yes' type='file'{mode}>"
                     f"<scratch file='{scratch_dir}/{vm}-{disk.target}-{stamp}.qcow2'/></disk>")
    lines += ["  </disks>", "</domainbackup>"]
    return "\n".join(lines) + "\n"


def checkpoint_xml(disks: Sequence[Disk], name: str, skip: Sequence[str] = ()) -> str:
    lines = [f"<domaincheckpoint><name>{name}</name>", "  <disks>"]
    for disk in disks:
        mode = "bitmap" if disk.checkpointable and disk.target not in skip else "no"
        lines.append(f"    <disk name='{disk.target}' checkpoint='{mode}'/>")
    lines += ["  </disks>", "</domaincheckpoint>"]
    return "\n".join(lines) + "\n"


def checkpoint_disks(xml_text: str) -> List[str]:
    """The targets a checkpoint holds a bitmap for."""
    return [d.get("name", "") for d in ET.fromstring(xml_text).findall("./disks/disk")
            if d.get("checkpoint") == "bitmap"]


def backup_exports(xml_text: str) -> Dict[str, Dict[str, str]]:
    """``target -> {export, bitmap}`` from ``backup-dumpxml``: what libvirt actually served."""
    out = {}
    for disk in ET.fromstring(xml_text).findall("./disks/disk"):
        if disk.get("backup") == "yes":
            out[disk.get("name", "")] = {"export": disk.get("exportname") or disk.get("name", ""),
                                         "bitmap": disk.get("exportbitmap") or ""}
    return out


# --------------------------------------------------------------------------- NBD


def _nbd_module():
    """libnbd's Python binding. Ubuntu ships it as python3-libnbd, outside the agent's
    venv; the venv's interpreter is the system's, so its dist-packages can be used."""
    try:
        import nbd  # noqa: PLC0415
        return nbd
    except ImportError:
        pass
    for directory in ("/usr/lib/python3/dist-packages",
                      f"/usr/lib64/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"):
        if os.path.isdir(directory) and directory not in sys.path:
            sys.path.append(directory)
    import nbd  # noqa: PLC0415
    return nbd


class NbdReader:
    """Reads one export. ``copy_all`` with nbdcopy (sparse, multi-connection);
    ``copy_dirty`` with libnbd, extent by extent from the bitmap context."""

    def __init__(self, *, runner: Optional[Callable[..., Any]] = None) -> None:
        self._runner = runner or subprocess.run

    def copy_all(self, uri: str, dest: Path) -> int:
        done = self._runner(["nbdcopy", uri, str(dest)], capture_output=True, text=True)
        if done.returncode != 0:
            raise LibvirtError(f"nbdcopy {uri}: {(done.stderr or '').strip()}")
        return dest.stat().st_size

    def copy_dirty(self, uri: str, context: str, dest: Path) -> Tuple[int, List[Tuple[int, int]], int]:
        """Write the extents ``context`` marks into ``dest`` (made the export's size).

        Returns ``(size, regions, bytes read)``. All-zero blocks are left as holes;
        the regions list is what a rebuild clears first, so a block the guest
        zeroed is not mistaken for an unchanged one.
        """
        nbd = _nbd_module()
        handle = nbd.NBD()
        handle.add_meta_context(context)
        handle.connect_uri(uri)
        try:
            size = handle.get_size()
            regions: List[Tuple[int, int]] = []
            position = [0]

            def on_extents(meta, _offset, entries, _err):
                if meta != context:
                    return 0
                for i in range(0, len(entries), 2):
                    if entries[i + 1] & 1:
                        if regions and regions[-1][0] + regions[-1][1] == position[0]:
                            regions[-1] = (regions[-1][0], regions[-1][1] + entries[i])
                        else:
                            regions.append((position[0], entries[i]))
                    position[0] += entries[i]
                return 0

            offset = 0
            while offset < size:
                position[0] = offset
                handle.block_status(min(size - offset, 1 << 30), offset, on_extents)
                if position[0] <= offset:
                    raise LibvirtError(f"{uri}: block status made no progress at {offset}")
                offset = position[0]
            zero = bytes(BLOCK)
            read = 0
            with open(dest, "wb") as out:
                out.truncate(size)
                for start, length in regions:
                    done = 0
                    while done < length:
                        count = min(length - done, 32 << 20)
                        chunk = handle.pread(count, start + done)
                        for i in range(0, len(chunk), BLOCK):
                            block = chunk[i:i + BLOCK]
                            if block != zero[:len(block)]:
                                os.pwrite(out.fileno(), block, start + done + i)
                        read += len(chunk)
                        done += count
                out.flush()
                os.fsync(out.fileno())
            return size, regions, read
        finally:
            handle.shutdown()


# --------------------------------------------------------------------------- runs


def stored_runs(root: Path, vm: str) -> List[Tuple[Path, Dict[str, Any]]]:
    """This agent's runs of ``vm``, oldest first."""
    out = []
    for manifest in repo_vm_dir(root, vm).glob("*/manifest.json"):
        try:
            data = json.loads(manifest.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if data.get("source") == SOURCE:
            out.append((manifest.parent, data))
    return sorted(out, key=lambda item: (str(item[1].get("created_utc") or ""), item[0].name))


def chain_length(runs: Sequence[Tuple[Path, Dict[str, Any]]]) -> int:
    """Runs in the newest run's chain (its full and the incrementals on it)."""
    if not runs:
        return 0
    by_name = {path.name: data for path, data in runs}
    length, current = 0, runs[-1][0].name
    while current in by_name and length <= len(by_name):
        length += 1
        current = (by_name[current].get("libvirt") or {}).get("parent_run")
    return length


@dataclass
class Plan:
    """What this backup is: which disks start from which checkpoint."""
    base_run: Optional[Tuple[Path, Dict[str, Any]]] = None
    base_checkpoint: str = ""
    incremental: Dict[str, str] = field(default_factory=dict)
    reasons: List[str] = field(default_factory=list)


def plan_backup(virsh: Virsh, vm: str, disks: Sequence[Disk], runs: Sequence[Tuple[Path, Dict[str, Any]]],
                *, full_every: int, skip: Sequence[str] = (), full: bool = False) -> Plan:
    plan = Plan()
    if not runs:
        plan.reasons.append("no earlier run: a full")
        return plan
    if full:
        # The manager's schedule asked for one (its full_on days): full_every is
        # only the backstop for captures sent without a type.
        plan.reasons.append("a full was asked for")
        return plan
    newest_dir, newest = runs[-1]
    checkpoint = str((newest.get("libvirt") or {}).get("checkpoint") or "")
    if not checkpoint:
        plan.reasons.append(f"{newest_dir.name} records no checkpoint: a full")
        return plan
    if full_every > 0 and chain_length(runs) >= full_every:
        plan.reasons.append(f"the newest chain holds {chain_length(runs)} run(s) (limit {full_every}): a full")
        return plan
    ok, listed = virsh.try_run("checkpoint-list", vm, "--name")
    if not ok or checkpoint not in listed.split():
        plan.reasons.append(f"checkpoint {checkpoint} is not on the domain any more: a full")
        return plan
    ok, xml_text = virsh.try_run("checkpoint-dumpxml", vm, checkpoint)
    covered = set(checkpoint_disks(xml_text)) if ok else set()
    parent_keys = {str(d.get("key") or "") for d in newest.get("disks") or []}
    for disk in disks:
        if not disk.backed_up or disk.target in skip:
            continue
        if disk.target in covered and disk.target in parent_keys:
            plan.incremental[disk.target] = checkpoint
        else:
            plan.reasons.append(f"{disk.target} has no bitmap for {checkpoint} or no image in "
                                f"{newest_dir.name}: that disk is a full")
    if plan.incremental:
        plan.base_run, plan.base_checkpoint = runs[-1], checkpoint
    return plan


def _excluded(vm: str, target: str, not_backed_up: Sequence[str]) -> bool:
    return any(item in (target, f"{vm}:{target}") for item in not_backed_up)


# --------------------------------------------------------------------------- capture


def _result(state: str, detail: str, evidence: str = "", **metrics) -> Dict[str, Any]:
    return {"state": state, "evidence": evidence, "detail": detail, "metrics": metrics}


class _ByUuid:
    """A :class:`Virsh` that addresses the domain by its UUID (TODO P28).

    virsh takes a UUID wherever it takes a domain name, so every command that
    names the old name gets the recorded UUID instead, and everything else - the
    runs' folder, the manifest - keeps the old name until the rename is followed.
    """

    def __init__(self, inner, name: str, uuid: str) -> None:
        self._inner, self._name, self._uuid = inner, name, uuid

    def _swap(self, args):
        return tuple(self._uuid if a == self._name else a for a in args)

    def run(self, *args: str, **kwargs) -> str:
        return self._inner.run(*self._swap(args), **kwargs)

    def try_run(self, *args: str):
        return self._inner.try_run(*self._swap(args))

    def __getattr__(self, attr):
        return getattr(self._inner, attr)


def _by_recorded_uuid(virsh, vm: str, root: Path):
    """``(virsh, renamed_to, refusal)``: when the host has no domain called ``vm``
    but the UUID its runs recorded is now called something else, address it by
    that UUID. Otherwise the virsh it was given, unchanged."""
    ok, _ = virsh.try_run("domstate", vm)
    if ok:
        return virsh, "", ""
    from .renames import _newest_id  # noqa: PLC0415
    from .util import vm_dir  # noqa: PLC0415

    recorded = _newest_id(vm_dir(root, vm))
    if not recorded:
        return virsh, "", ""
    ok, said = virsh.try_run("domname", recorded)
    current = said.strip().splitlines()[0].strip() if ok and said.strip() else ""
    if not current or current == vm:
        return virsh, "", ""
    if vm_dir(root, current).exists():
        return virsh, current, (f"there is no domain called {vm}; its recorded UUID {recorded} is now "
                                f"'{current}', which has backups of its own here, so it was not "
                                f"captured under '{vm}' too")
    return _ByUuid(virsh, vm, recorded), current, ""


def capture_domain(
    vm: str,
    *,
    root: str,
    virsh: Virsh,
    reader: Optional[NbdReader] = None,
    nbd_host: str = DEFAULT_NBD_HOST,
    nbd_port: int = DEFAULT_NBD_PORT,
    nbd_ports: int = DEFAULT_NBD_PORTS,
    scratch_dir: str = DEFAULT_SCRATCH_DIR,
    nvram_pool: str = DEFAULT_NVRAM_POOL,
    keep: int = 2,
    full_every: int = DEFAULT_FULL_EVERY,
    full: bool = False,
    not_backed_up: Sequence[str] = (),
    site: str = "",
    log: Optional[Callable[[str], None]] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Back one domain up and file it as a run. Returns the job-result shape."""
    note = log or (lambda _m: None)
    reader = reader or NbdReader()
    if not _SAFE_NAME.match(vm or ""):
        return _result("failed", f"'{vm}' is not a domain name this agent files runs under "
                                 "(letters, digits, . _ + -)")
    root_path = Path(root)
    virsh, renamed_to, refusal = _by_recorded_uuid(virsh, vm, root_path)
    if refusal:
        return _result("failed", refusal, status="renamed")
    if renamed_to:
        note(f"there is no domain called {vm}; its recorded UUID is now '{renamed_to}': "
             f"capturing it into {vm}'s backups (follow the rename on the Agents page)")
    try:
        state = domain_state(virsh, vm)
        live_xml = virsh.run("dumpxml", vm)
        ok, inactive = virsh.try_run("dumpxml", "--inactive", vm)
        definition = inactive if ok and inactive.strip() else live_xml
    except LibvirtError as exc:
        return _result("failed", str(exc))
    disks = domain_disks(live_xml)
    skip = [d.target for d in disks if d.backed_up and _excluded(vm, d.target, not_backed_up)]
    wanted = [d for d in disks if d.backed_up and d.target not in skip]
    if not wanted:
        return _result("failed", f"{vm} has no disk to back up")
    note(f"{vm} is {state}; disks {', '.join(d.target + '(' + d.fmt + ')' for d in wanted)}"
         + (f"; left out on purpose: {', '.join(skip)}" if skip else ""))

    from . import guestagent  # noqa: PLC0415

    started_paused = False
    if state == "shut off":
        # libvirt backs up only a running domain. Paused, its CPU never runs.
        virsh.run("start", "--paused", vm)
        started_paused = True
        note(f"{vm} was shut off: started paused for the backup, destroyed after")
        agent = guestagent.record(answering=False, asked=False, source="qemu-guest-agent",
                                  detail="the guest was not running, so no agent could answer")
    elif state != "running":
        agent = guestagent.record(answering=False, asked=False, source="qemu-guest-agent",
                                  detail=f"the guest was {state}, so its agent was not asked")
    elif not has_guest_agent_channel(live_xml):
        agent = guestagent.record(answering=False, asked=True, source="qemu-guest-agent",
                                  detail="the domain has no guest agent channel")
    else:
        ok, said = virsh.try_run("qemu-agent-command", vm, '{"execute":"guest-ping"}')
        agent = guestagent.record(answering=ok, asked=True, source="qemu-guest-agent",
                                  detail="the agent answered a ping" if ok else f"agent ping failed: {said}")

    stamp = utc_stamp(now)
    prefix = checkpoint_prefix(site)
    new_checkpoint = f"{prefix}{stamp}"
    runs = stored_runs(root_path, vm)
    recorded = {str((run.get("libvirt") or {}).get("checkpoint") or "") for _d, run in runs}
    try:
        # A job left by an agent that died mid-capture holds the port and the
        # scratch files. It is ended only when it is provably ours: the job made a
        # checkpoint of this site's that no run of ours records. Anything else is
        # another site's agent (or a person) backing the domain up right now, and
        # aborting it would fail their backup - so this one fails instead, in words.
        ok, info = virsh.try_run("domjobinfo", vm)
        if ok and re.search(r"Operation:\s+Backup", info):
            ok, listed = virsh.try_run("checkpoint-list", vm, "--name")
            dead_ours = [n for n in (listed.split() if ok else [])
                         if _ours(n, prefix, recorded) and n not in recorded]
            if not dead_ours:
                return _result("failed", f"{vm} is being backed up by something else right now (a backup "
                                         "job is open that this site did not start: another site's agent "
                                         "on the same host, or a person); try again when it has finished")
            note(f"{vm} had a backup job open (an earlier capture that did not finish): aborted")
            virsh.try_run("domjobabort", vm)
        plan = plan_backup(virsh, vm, wanted, runs, full_every=full_every, skip=skip, full=full)
        for reason in plan.reasons:
            note(reason)
        try:
            port, frozen = _begin(virsh, vm, disks, plan, host=nbd_host, port=nbd_port, ports=nbd_ports,
                                  scratch_dir=scratch_dir, stamp=stamp, checkpoint=new_checkpoint,
                                  skip=skip, freeze=agent.get("answering") and not started_paused,
                                  log=note)
        except LibvirtError as exc:
            if not plan.incremental or not any(m in str(exc) for m in _BROKEN_CHECKPOINT):
                raise
            note(f"the incremental was refused ({exc}); checkpoint {plan.base_checkpoint} is "
                 "broken (a crash loses the newest bitmap): dropped, and this backup is a full")
            virsh.try_run("checkpoint-delete", vm, plan.base_checkpoint, "--metadata")
            plan = Plan(reasons=["the base checkpoint was broken: a full"])
            port, frozen = _begin(virsh, vm, disks, plan, host=nbd_host, port=nbd_port, ports=nbd_ports,
                                  scratch_dir=scratch_dir, stamp=stamp, checkpoint=new_checkpoint,
                                  skip=skip, freeze=agent.get("answering") and not started_paused,
                                  log=note)
        try:
            exports = backup_exports(virsh.run("backup-dumpxml", vm))
            filed = _file_run(vm, root_path, stamp=stamp, disks=wanted, exports=exports, plan=plan,
                              host=nbd_host, port=port, reader=reader, virsh=virsh,
                              definition=definition, nvram_pool=nvram_pool, checkpoint=new_checkpoint,
                              agent=agent, frozen=frozen, started_paused=started_paused,
                              skip=skip, site=site, log=note)
        except Exception:
            virsh.try_run("domjobabort", vm)
            # The new checkpoint has no run: drop it, so the old one stays the base.
            virsh.try_run("checkpoint-delete", vm, new_checkpoint)
            raise
        virsh.try_run("domjobabort", vm)
        # Only now is the new checkpoint the base; the older ones of ours can go.
        # Before a paused start is destroyed: libvirt deletes a checkpoint only
        # on a running domain (measured: "cannot delete checkpoint for inactive
        # domain"), and dropping just the record would leave its bitmap in the
        # qcow2, tracking every write for nothing.
        _drop_older_checkpoints(virsh, vm, new_checkpoint, note, prefix=prefix, recorded=recorded)
    except LibvirtError as exc:
        return _result("failed", str(exc))
    except Exception as exc:  # noqa: BLE001 - one job's failure must be its report
        return _result("failed", f"{type(exc).__name__}: {exc}")
    finally:
        if started_paused:
            virsh.try_run("destroy", vm)

    from .chains import prune  # noqa: PLC0415

    prune(root_path, keep, log=note)
    if renamed_to:
        filed = dict(filed, renamed_to=renamed_to)
    return {
        "state": "success",
        "evidence": (f"{vm} {filed['sha256'][:16]}… (run {filed['run']}, {filed['backup_type']}, "
                     f"{filed['disks']} disk(s){', NVRAM' if filed['nvram'] else ''})"
                     + (f"; found by its recorded UUID - the host now calls it '{renamed_to}': "
                        "follow the rename on the Agents page" if renamed_to else "")),
        "detail": (f"captured {vm} ({'shut off' if started_paused else 'frozen' if frozen else 'crash-consistent'}): "
                   f"{filed['bytes_read'] / 2**20:.1f} MiB read, "
                   f"{(filed['bytes_stored'] - filed.get('bytes_linked', 0)) / 2**20:.1f} MiB stored"
                   + (f", {filed['bytes_linked'] / 2**20:.1f} MiB unchanged since an earlier full (hard-linked)"
                      if filed.get("bytes_linked") else "")
                   + f", into {filed['run']}"
                   + (f"; left out on purpose: {', '.join(skip)}" if skip else "")),
        "metrics": filed,
    }


def _drop_older_checkpoints(virsh: Virsh, vm: str, keep: str, log: Callable[[str], None], *,
                            prefix: str = CHECKPOINT_PREFIX, recorded: Iterable[str] = ()) -> None:
    ok, listed = virsh.try_run("checkpoint-list", vm, "--name")
    for name in (listed.split() if ok else []):
        if _ours(name, prefix, recorded) and name != keep:
            gone, said = virsh.try_run("checkpoint-delete", vm, name)
            if gone:
                continue
            if any(marker in said for marker in _BROKEN_CHECKPOINT):
                # Its bitmap is already gone: only the record is left to drop.
                virsh.try_run("checkpoint-delete", vm, name, "--metadata")
            else:
                log(f"checkpoint {name} could not be deleted ({said}); the next capture tries again")


def _begin(virsh: Virsh, vm: str, disks: Sequence[Disk], plan: Plan, *, host: str, port: int, ports: int,
           scratch_dir: str, stamp: str, checkpoint: str, skip: Sequence[str], freeze: bool,
           log: Callable[[str], None]) -> Tuple[int, bool]:
    """Start the pull-mode job (with the new checkpoint), frozen around the start
    when the agent answers. Tries the next port when one is taken."""
    from tempfile import NamedTemporaryFile  # noqa: PLC0415

    with NamedTemporaryFile("w", suffix=".xml", delete=False) as handle:
        handle.write(checkpoint_xml(disks, checkpoint, skip))
        checkpoint_file = handle.name
    try:
        last = ""
        for attempt in range(max(1, ports)):
            candidate = port + attempt
            with NamedTemporaryFile("w", suffix=".xml", delete=False) as handle:
                handle.write(backup_xml(disks, host=host, port=candidate, scratch_dir=scratch_dir, vm=vm,
                                        stamp=stamp, incremental=plan.incremental, skip=skip))
                backup_file = handle.name
            frozen = False
            try:
                if freeze:
                    frozen, said = virsh.try_run("domfsfreeze", vm)
                    log("filesystems frozen through the guest agent" if frozen
                        else f"freeze failed, so this run is crash-consistent: {said}")
                started = time.monotonic()
                ok, said = virsh.try_run("backup-begin", vm, backup_file, checkpoint_file)
            finally:
                if frozen:
                    thawed, why = virsh.try_run("domfsthaw", vm)
                    log(f"thawed after {time.monotonic() - started:.2f} s" if thawed
                        else f"THAW FAILED: {why}")
                os.unlink(backup_file)
            if ok:
                log(f"backup job started on {host}:{candidate} with checkpoint {checkpoint}"
                    + (f", incremental from {plan.base_checkpoint} for {', '.join(sorted(plan.incremental))}"
                       if plan.incremental else ", full"))
                return candidate, frozen
            last = said
            if "in use" not in said.lower():
                raise LibvirtError(said)
            log(f"port {candidate} is taken; trying the next")
        raise LibvirtError(f"no free NBD port in {port}-{port + ports - 1}: {last}")
    finally:
        os.unlink(checkpoint_file)


def _file_run(vm: str, root: Path, *, stamp: str, disks: Sequence[Disk], exports: Dict[str, Dict[str, str]],
              plan: Plan, host: str, port: int, reader: NbdReader, virsh: Virsh, definition: str,
              nvram_pool: str, checkpoint: str, agent: Dict[str, Any], frozen: bool, started_paused: bool,
              skip: Sequence[str], site: str, log: Callable[[str], None]) -> Dict[str, Any]:
    from . import digest, holes, samefull  # noqa: PLC0415
    from .dockercapture import combined_digest  # noqa: PLC0415

    # Each disk's newest stored full - an identical new full (a shut-off
    # guest's, every night) becomes a hard link to it, not a second copy.
    fulls = samefull.newest_fulls(repo_vm_dir(root, vm))
    run_dir = repo_vm_dir(root, vm) / f"{stamp}-{os.urandom(4).hex()}"
    run_dir.mkdir(parents=True, exist_ok=False)
    try:
        filed = []
        for disk in disks:
            served = exports.get(disk.target)
            if served is None:
                raise LibvirtError(f"libvirt is not serving {disk.target}")
            uri = f"nbd://{host}:{port}/{served['export']}"
            image = f"{vm}-{disk.target}-{stamp}.raw"
            target = run_dir / image
            parent_image = None
            started = time.monotonic()
            if disk.target in plan.incremental:
                if not served["bitmap"]:
                    raise LibvirtError(f"{disk.target} was asked incremental but has no bitmap export")
                size, regions, read = reader.copy_dirty(uri, f"qemu:dirty-bitmap:{served['bitmap']}", target)
                (run_dir / f"changes-{disk.target}.txt").write_text(
                    "".join(f"{o} {n}\n" for o, n in regions), encoding="utf-8")
                parent = next(d for d in plan.base_run[1].get("disks") or [] if d.get("key") == disk.target)
                parent_image = str(parent["image"])
            else:
                size = reader.copy_all(uri, target)
                regions, read = [], 0
            collector = holes.RunCollector()
            sha = digest.sparse_digest(target, on_block=collector)
            holes.write_map(target, collector.runs)
            stored = sum(end - start for start, end in collector.runs)
            identical_to = None
            if not parent_image:
                read = stored
                identical_to = samefull.link_if_identical(target, sha, fulls.get(disk.target),
                                                          log=lambda m, t=disk.target: log(f"{t}: {m}"))
            log(f"{disk.target}: {'incremental' if parent_image else 'full'}, {read / 2**20:.1f} MiB read"
                + (f" in {len(regions)} extent(s)" if parent_image else "")
                + f", {stored / 2**20:.1f} MiB stored, {time.monotonic() - started:.0f} s")
            filed.append({
                "key": disk.target, "format": "raw", "image": image, "size": int(size),
                "sha256": sha, "hash_kind": digest.DIGEST_KIND_SPARSE,
                "backup_type": "incremental" if parent_image else "full",
                "parent_image": parent_image, "source_format": disk.fmt, "source": disk.source,
                "bytes_read": int(read), "bytes_stored": int(stored), "identical_to": identical_to,
            })
        (run_dir / CONFIG_NAME).write_text(definition, encoding="utf-8")
        configs = [CONFIG_NAME]
        nvram = _save_nvram(virsh, definition, nvram_pool, run_dir, log)
        if nvram:
            configs.append(NVRAM_NAME)
        name_node = ET.fromstring(definition).find("name")
        incremental = any(d["parent_image"] for d in filed)
        created = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        manifest = {
            "version": "0.2.0", "site": site or os.uname().nodename, "hypervisor": HYPERVISOR,
            "vm": vm, "vm_id": domain_uuid(definition),
            "guest_name": (name_node.text or vm) if name_node is not None else vm,
            "created_utc": created.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "backup_type": "incremental" if incremental else "full",
            "checkpoint": checkpoint, "checkpoint_type": "bitmap", "guest_agent": agent,
            "consistency": ("shut-off" if started_paused else
                            "filesystems-frozen" if frozen else "crash-consistent"),
            "source": SOURCE, "sha256": combined_digest(filed),
            "hash_kind": digest.DIGEST_KIND_SPARSE, "config": CONFIG_NAME, "configs": configs,
            "nvram": nvram,
            "libvirt": {"checkpoint": checkpoint, "parent_checkpoint": plan.base_checkpoint or None,
                        "parent_run": plan.base_run[0].name if plan.base_run else None,
                        "uri": virsh.uri, "started_paused": started_paused},
            "left_out": [{"key": target, "reason": "not_backed_up"} for target in skip],
            "disks": filed,
        }
        (run_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    except Exception:
        shutil.rmtree(run_dir, ignore_errors=True)
        raise
    if samefull.carry_verdict_if_unchanged(run_dir, filed):
        log("unchanged since an earlier full: its boot verdict carried forward")
    log(f"filed as {run_dir.name} ({manifest['backup_type']})")
    return {"run": run_dir.name, "backup_type": manifest["backup_type"], "sha256": manifest["sha256"],
            "images": [str(run_dir / d["image"]) for d in filed], "disks": len(filed),
            "nvram": bool(nvram), "checkpoint": checkpoint,
            "bytes_read": sum(d["bytes_read"] for d in filed),
            "bytes_stored": sum(d["bytes_stored"] for d in filed),
            # Of those, already stored by an earlier full (hard-linked).
            "bytes_linked": sum(d["bytes_stored"] for d in filed if d.get("identical_to"))}


def _save_nvram(virsh: Virsh, definition: str, pool: str, run_dir: Path,
                log: Callable[[str], None]) -> Optional[Dict[str, Any]]:
    """Copy a UEFI guest's NVRAM into the run, through the pool over its directory."""
    import hashlib  # noqa: PLC0415

    path = nvram_path(definition)
    if not path:
        return None
    ok, pool_xml = virsh.try_run("pool-dumpxml", pool)
    directory = ET.fromstring(pool_xml).findtext("./target/path", "") if ok else ""
    if not ok or os.path.dirname(path) != directory.rstrip("/"):
        raise LibvirtError(f"the NVRAM {path} is not in the storage pool '{pool}' "
                           f"({'its directory is ' + directory if ok else 'no such pool'}); "
                           "see deploy/libvirt/host-setup.sh")
    dest = run_dir / NVRAM_NAME
    virsh.run("pool-refresh", pool)
    virsh.run("vol-download", "--pool", pool, os.path.basename(path), str(dest))
    sha = hashlib.sha256(dest.read_bytes()).hexdigest()
    log(f"NVRAM {os.path.basename(path)}: {dest.stat().st_size} bytes kept")
    return {"file": NVRAM_NAME, "sha256": sha, "source": path, "size": dest.stat().st_size}


__all__ = [
    "CHECKPOINT_PREFIX", "CONFIG_NAME", "DEFAULT_FULL_EVERY", "DEFAULT_NBD_HOST", "DEFAULT_NBD_PORT",
    "DEFAULT_NVRAM_POOL", "DEFAULT_SCRATCH_DIR", "DEFAULT_URI", "Disk", "HYPERVISOR", "LibvirtError",
    "NVRAM_NAME", "NbdReader", "Plan", "SOURCE", "Virsh", "backup_exports", "backup_xml",
    "capture_domain", "chain_length", "checkpoint_disks", "checkpoint_xml", "domain_disks",
    "has_guest_agent_channel", "nvram_path", "plan_backup", "stored_runs",
]
