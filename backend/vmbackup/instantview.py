"""A stored run's disk, served read-only to its KVM host (TODO P30, instant recovery).

Instant recovery starts a VM from its backup and moves it to real storage while it
runs. The first half is here: the agent serves one disk of a run - its full and
every incremental up to that run - as **one read-only disk** over NBD, on the
private network it shares with the host. The host then starts the new VM on a
local qcow2 overlay backed by that export (its writes never reach the backup) and
copies it to its own storage live (``virsh blockcopy --pivot``).

The disk is the operator desks' chain view (``vmbackup-chainview.py``, an nbdkit
Python plugin), so a served disk follows the restore's own rule: every byte comes
from the newest layer that *declares* it - the full declares the whole disk, an
incremental the areas in its ``changes-<disk>.txt`` - zeros included (TODO P23).
An incremental with no changes list is refused: its zeroed blocks could not be told
from unchanged ones.

nbdkit listens on one address (the agent's own on the private network) and one
port, and nothing else is served. To *run* a VM from it, the export is writable
through nbdkit's ``cow`` filter: the VM's writes go to a scratch file in the
repository's staging on the share (``TMPDIR``; the agent's own disk is too small for
a VM's writes), the backup's files are only ever read, and the scratch goes when the
export stops - after the host has copied the disk to its own storage
(``virsh blockcopy --pivot``). So the host needs no overlay file of its own: the new
VM's disk is an NBD network disk (:func:`instant_xml`).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

#: Where an agent build installs the chain view plugin (from the desk's own file).
PLUGIN = "/usr/local/lib/vmbackup/chainview.py"


class InstantViewError(Exception):
    pass


def layers_for(run_dir: Path, target: str) -> Tuple[List[Path], List[Optional[Path]], int]:
    """One disk of a run as the chain view takes it: its images oldest first (the
    full, then each incremental), each incremental's changes list, and the size."""
    from .diskchain import ChainError, disk_chain  # noqa: PLC0415

    run_dir = Path(run_dir)
    try:
        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise InstantViewError(f"{run_dir.name} has no readable manifest: {exc}") from exc
    disk = next((d for d in manifest.get("disks") or [] if str(d.get("key")) == target), None)
    if disk is None:
        keys = ", ".join(str(d.get("key")) for d in manifest.get("disks") or []) or "none"
        raise InstantViewError(f"{run_dir.name} holds no disk {target} (it holds {keys})")
    try:
        images = disk_chain(run_dir, disk)
    except ChainError as exc:
        raise InstantViewError(str(exc)) from exc
    changes: List[Optional[Path]] = [None]
    for image in images[1:]:
        listed = image.parent / f"changes-{target}.txt"
        if not listed.is_file():
            raise InstantViewError(f"{image.name} is an incremental with no {listed.name}: its zeroed "
                                   "blocks cannot be told from unchanged ones, so it is not served")
        changes.append(listed)
    size = int(disk.get("size") or 0)
    if size <= 0:
        raise InstantViewError(f"{run_dir.name} records no size for disk {target}")
    return images, changes, size


def nbdkit_argv(images: List[Path], changes: List[Optional[Path]], size: int, *, address: str, port: int,
                plugin: str = PLUGIN, pidfile: Optional[Path] = None, cow: bool = False) -> List[str]:
    """The nbdkit command that serves the chain on one address and one port:
    read-only, or (``cow``) writable with every write kept in nbdkit's scratch."""
    argv = ["nbdkit", "--foreground", "--ipaddr", address, "--port", str(int(port))]
    if cow:
        # The chain view itself cannot write; the filter takes the writes.
        argv += ["--filter=cow"]
    else:
        argv.insert(1, "--readonly")
    if pidfile is not None:
        argv += ["--pidfile", str(pidfile)]
    argv += ["python", plugin]
    for image, listed in zip(images, changes):
        argv.append(f"layer={image}")
        if listed is not None:
            argv.append(f"changes={listed}")
    argv.append(f"size={int(size)}")
    return argv


def serve(run_dir: Path, target: str, *, address: str, port: int, plugin: str = PLUGIN,
          popen=subprocess.Popen, cow: bool = False, scratch: Optional[Path] = None) -> Dict[str, Any]:
    """Start serving one disk of a run; returns the process and what it serves.

    The caller stops it (``process.terminate()``) once the host has copied the disk
    to its own storage: until then the running VM reads from it.
    """
    images, changes, size = layers_for(run_dir, target)
    argv = nbdkit_argv(images, changes, size, address=address, port=port, plugin=plugin, cow=cow)
    env = None
    if cow:
        import os  # noqa: PLC0415

        # The cow filter's scratch: on the share, in the repository's staging
        # (<root>/staging/instant), never beside the backup's own files - a running
        # VM can write as much as its whole disk, more than the agent's own disk holds.
        scratch = Path(scratch or Path(run_dir).resolve().parents[2] / "staging" / "instant")
        scratch.mkdir(parents=True, exist_ok=True, mode=0o700)
        env = dict(os.environ, TMPDIR=str(scratch))
    process = popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env)
    return {"process": process, "uri": f"nbd://{address}:{int(port)}", "size": size,
            "layers": [str(i) for i in images], "argv": argv}


def instant_xml(definition: str, *, name: str, exports: Dict[str, Tuple[str, int]], nvram: str,
                connected: bool, description: str) -> str:
    """The run's domain as a new guest whose disks are the agent's NBD exports.

    Every rule of a restored guest holds (vmbackup.libvirtrestore.restored_xml): a new
    name, no UUID or generation ID, new MAC addresses, its network link down unless
    asked; a disk not in ``exports`` (a CD-ROM, one the backup left out) is left
    behind. Only the disks differ: each is ``type='network'``, protocol ``nbd``, raw,
    at ``exports[target]`` - until ``virsh blockcopy --pivot`` moves it to the host.
    """
    import xml.etree.ElementTree as ET  # noqa: PLC0415

    from .libvirtrestore import restored_xml  # noqa: PLC0415

    marker = "instant-export:"
    text = restored_xml(definition, name=name, volumes={dev: marker + dev for dev in exports}, nvram=nvram,
                        connected=connected, interfaces=True, description=description)
    root = ET.fromstring(text)
    for disk in root.findall("./devices/disk"):
        source = disk.find("source")
        if source is None or not str(source.get("file") or "").startswith(marker):
            continue
        host, port = exports[source.get("file")[len(marker):]]
        index = list(disk).index(source)
        disk.remove(source)
        disk.set("type", "network")
        network = ET.Element("source", protocol="nbd")
        ET.SubElement(network, "host", name=host, port=str(int(port)))
        disk.insert(index, network)
        driver = disk.find("driver")
        if driver is not None:
            driver.set("type", "raw")
    return ET.tostring(root, encoding="unicode")


# --------------------------------------------------------------------------- starting from a backup

#: The first port an instant start serves on; one per disk, as many as the host's
#: fence lets in (deploy/libvirt/host-setup.sh: 10809-10818).
FIRST_PORT = 10809
MAX_DISKS = 10
#: What an instant start may be asked: the restore's parameters, plus the flag.
#: It always starts the guest (power_on is refused unless true); it connects the
#: network only when asked *and* :func:`network_problems` finds nothing.
PARAMETERS = ("vm", "at", "new_vm", "datastore", "folder", "power_on", "network", "plan", "instant")
#: A blockcopy reads the whole disk over NBD; this bounds one disk's copy.
COPY_TIMEOUT = 6 * 3600.0


def own_address(host: str, runner=subprocess.run) -> str:
    """The agent's address on the network it shares with the host: the source the
    kernel picks to reach ``host`` (``ip route get``), so no subnet is assumed."""
    done = runner(["ip", "-4", "route", "get", host], capture_output=True, text=True, timeout=10)
    words = (done.stdout or "").split()
    if done.returncode != 0 or "src" not in words or words.index("src") + 1 >= len(words):
        raise InstantViewError(f"no route from this agent to the host {host}: {(done.stderr or '').strip()}")
    return words[words.index("src") + 1]


#: Domain states in which the original counts as alive (``virsh domstate``).
ALIVE = ("running", "paused", "in shutdown", "pmsuspended", "blocked")


def network_problems(virsh, definition: str) -> Tuple[List[str], List[str]]:
    """Why a twin of this guest may not start connected on this host, and what was
    checked (2026-10-28: start connected when that is safe).

    The danger is a twin of a live machine on the same network - its addresses,
    its name, its work done twice. So: the original (found by name and by UUID,
    so a renamed one counts) must not be alive on this host; every network its
    interfaces use must exist here and be active. The copy's MAC addresses are
    always new (the restore's rules). A guest that runs on another host cannot be
    seen from here, which the evidence says.
    """
    import xml.etree.ElementTree as ET  # noqa: PLC0415

    root = ET.fromstring(definition)
    name, uuid = root.findtext("name", "").strip(), root.findtext("uuid", "").strip()
    problems, checked = [], []
    seen = set()
    for key in (name, uuid):
        if not key:
            continue
        ok, state = virsh.try_run("domstate", key)
        if not ok:
            continue
        found = virsh.try_run("domname", key)[1].strip() if key == uuid else key
        if found in seen:
            continue
        seen.add(found)
        state = state.strip()
        if state in ALIVE:
            problems.append(f"the original '{found}' is {state} on this host: its twin would clash with it "
                            "on the network")
        else:
            checked.append(f"the original '{found}' is {state or 'not running'}")
    if not seen:
        checked.append(f"the original '{name}' is not on this host (a guest running on another host "
                       "cannot be seen from here)")
    for interface in root.findall("./devices/interface"):
        source = interface.find("source")
        kind = interface.get("type")
        if kind == "network" and source is not None and source.get("network"):
            network = source.get("network")
            ok, info = virsh.try_run("net-info", network)
            if not ok:
                problems.append(f"network '{network}' does not exist on this host")
            elif not any(line.split(":", 1)[0].strip() == "Active" and line.split(":", 1)[1].strip() == "yes"
                         for line in info.splitlines() if ":" in line):
                problems.append(f"network '{network}' is not active on this host")
            else:
                checked.append(f"network '{network}' is active")
        elif kind == "bridge" and source is not None and source.get("bridge"):
            checked.append(f"bridge '{source.get('bridge')}' (the host's own)")
        else:
            problems.append(f"an interface of type '{kind}' cannot be checked from here")
    return problems, checked


def _stop(processes: List[Any]) -> None:
    for process in processes:
        if process.poll() is None:
            process.terminate()
    for process in processes:
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()


def start_from_backup(vm: str, params: Dict[str, Any], *, root: Path, virsh, copier, nvram_pool: str,
                      address: str, log=None, popen=subprocess.Popen, now=None, settle=None) -> Dict[str, Any]:
    """Instant recovery (TODO P30, slice 3): a restore job with ``instant``.

    The run - the newest proved to boot, or the one named ``at`` if it is - is
    served from the repository (:func:`serve`, writes to a scratch on the share),
    the new guest defined by the restore's rules with its network link down and
    started at once from it; then each disk is copied live to the pool
    (``virsh blockcopy --pivot``) and the exports stop. libvirt rewrites the saved
    definition itself at the pivot (proven on acme-kvm, libvirt 11.10); it is checked
    all the same. Anything failing before every disk has moved removes the new
    guest - the backup is only ever read. The finished state is a restore's: a new
    guest on the host's storage, running, disconnected.
    """
    import time  # noqa: PLC0415
    import xml.etree.ElementTree as ET  # noqa: PLC0415

    from . import chains  # noqa: PLC0415
    from .libvirtrestore import (  # noqa: PLC0415
        _NAME, Builder, LibvirtError, _define, _exists, _read_run, _refused, _truthy, host_reach,
        choose_pool, choose_run, live_interfaces, pool_path, restore_name)
    from .util import vm_dir  # noqa: PLC0415

    note = log or (lambda _m: None)
    settle = settle or time.sleep
    began = time.time()
    stray = sorted(set(params) - set(PARAMETERS))
    if stray:
        return _refused(f"an instant start does not take {', '.join(stray)}")
    if "power_on" in params and not _truthy(params["power_on"]):
        return _refused("an instant start always starts the new guest: that is what it is for")
    connected = _truthy(params.get("network", False))
    if str(params.get("folder") or "").strip():
        return _refused("a libvirt host has no folders; name a storage pool as the datastore")
    try:
        pool = choose_pool(virsh, str(params.get("datastore") or ""))
    except LibvirtError as exc:
        return _refused(str(exc))
    folder = vm_dir(root, vm)
    proven = chains.boot_proven(chains.load(folder)) if folder.is_dir() else set()
    at = str(params.get("at") or "").strip()
    try:
        if at:
            run_dir, manifest = choose_run(Path(root), vm, at)
            if run_dir.name not in proven:
                return _refused(f"{run_dir.name} has not passed a boot check: an instant start runs only a "
                                "backup seen to boot" + (f" (the newest that has: {max(proven)})" if proven else ""))
        else:
            entries = [e for e in chains.load(folder) if e.managed and e.label in proven] if folder.is_dir() else []
            if not entries:
                return _refused(f"no backup of '{vm}' has passed a boot check: an instant start runs only a "
                                "backup seen to boot. Restore it instead, or boot-check one first.")
            run_dir, manifest = entries[0].run, entries[0].manifest
        definition, disks = _read_run(run_dir, manifest)
        # Started at once from the share: it goes without what reaches the host.
        left_out = host_reach(definition, disks)
    except LibvirtError as exc:
        return _refused(str(exc))
    except ET.ParseError as exc:
        return _refused(f"{run_dir.name}: its domain definition cannot be read: {exc}")
    without = (f"; started without what reaches the host: {'; '.join(left_out)}") if left_out else ""
    if len(disks) > MAX_DISKS:
        return _refused(f"{run_dir.name} has {len(disks)} disks; an instant start serves at most {MAX_DISKS}")
    original = ET.fromstring(definition).findtext("name", "") or vm
    name = str(params.get("new_vm") or "").strip() or restore_name(original, now)
    if not _NAME.match(name):
        return _refused(f"'{name}' is not a valid name for the new guest (letters, digits, '-' and '.')")
    if name.casefold() in (original.casefold(), str(vm).casefold()):
        return _refused("the new guest may not carry the original's name: a restore never replaces the original")
    checked: List[str] = []
    try:
        if _exists(virsh, name):
            return _refused(f"a guest named '{name}' already exists")
        if connected:
            problems, checked = network_problems(virsh, definition)
            if problems:
                return _refused("not started connected: " + "; ".join(problems)
                                + ". Start it with its network disconnected, or deal with that first.")
        directory, free = pool_path(virsh, pool)
        stored = sum(int(d.get("bytes_stored") or 0) for d in disks)
        if free and free < stored:
            return _refused(f"pool '{pool}' has {free // 2**30} GiB free; the disks hold {stored // 2**30} GiB of data")
        virsh.try_run("pool-refresh", pool)
        copies = {str(d["key"]): f"{name}-{d['key']}.qcow2" for d in disks}
        taken = [v for v in copies.values() if virsh.try_run("vol-info", "--pool", pool, v)[0]]
        if taken:
            return _refused(f"pool '{pool}' already holds {', '.join(taken)}")
    except LibvirtError as exc:
        return _refused(str(exc))
    if _truthy(params.get("plan", False)):
        return {"state": "success",
                "evidence": f"an instant start of {vm} would work: {len(disks)} disk(s) of {run_dir.name} "
                            f"(proved to boot) served from {address}, '{name}' moved to pool {pool}, "
                            f"network {'connected' if connected else 'disconnected'}"
                            + (f" ({'; '.join(checked)})" if checked else ""),
                "detail": "plan only; nothing served, defined or written" + without,
                "metrics": {"status": "plan", "run": run_dir.name, "new_vm": name}}

    builder = Builder(virsh, root=Path(root), pool=pool, nvram_pool=nvram_pool, name=name, log=note)
    exports: List[Any] = []
    defined, moved, running, is_running = False, [], 0.0, False
    try:
        served: Dict[str, Tuple[str, int]] = {}
        for index, disk in enumerate(disks):
            key, port = str(disk["key"]), FIRST_PORT + index
            exports.append(serve(run_dir, key, address=address, port=port, cow=True, popen=popen)["process"])
            served[key] = (address, port)
        settle(2)
        for process in exports:
            if process.poll() is not None:
                said = process.stderr.read().decode("utf-8", "replace")[-300:] if process.stderr else ""
                raise InstantViewError(f"nbdkit stopped at once: {said.strip() or 'no message'}")
        nvram = builder.nvram(run_dir, manifest)
        xml_text = instant_xml(definition, name=name, exports=served, nvram=nvram, connected=connected,
                               description=f"Started by Bootfact Backup from {vm} run {run_dir.name} "
                                           "(instant recovery).")
        _define(virsh, xml_text, builder)
        defined = True
        saved_xml = virsh.run("dumpxml", "--inactive", name)
        if not connected and live_interfaces(saved_xml):
            raise InstantViewError("an interface came out connected")
        old_macs = {m.get("address", "").lower() for m in ET.fromstring(definition).findall("./devices/interface/mac")}
        if old_macs & {m.get("address", "").lower() for m in ET.fromstring(saved_xml).findall("./devices/interface/mac")}:
            raise InstantViewError("the new guest kept a MAC address of the original")
        virsh.run("start", name)
        is_running = True
        running = round(time.time() - began, 1)
        note(f"'{name}' running from {run_dir.name} after {running}s; moving its disks to pool {pool}")
        for key, volume in copies.items():
            builder.volumes.append((pool, volume))
            copier.run("blockcopy", name, key, f"{directory}/{volume}", "--format", "qcow2",
                       "--transient-job", "--wait", "--pivot")
            moved.append(key)
            note(f"{key} moved to {volume}")
        saved = ET.fromstring(virsh.run("dumpxml", "--inactive", name))
        for disk in saved.findall("./devices/disk"):
            target = (disk.find("target").get("dev") if disk.find("target") is not None else "")
            source = disk.find("source")
            if target in copies and (disk.get("type") != "file" or source is None
                                     or source.get("file") != f"{directory}/{copies[target]}"):
                raise InstantViewError(f"after the move the saved definition still has {target} "
                                       f"on {disk.get('type')}, not {copies[target]}")
    except Exception as exc:  # noqa: BLE001 - a failed start is a result, and is cleaned up
        _stop(exports)
        virsh.try_run("pool-refresh", pool)
        builder.remove(domain=defined)
        lost = " Anything it wrote while running is gone with it." if is_running else ""
        return {"state": "failed", "evidence": "",
                "detail": f"{exc} (the new guest was removed; the backup is untouched).{lost}",
                "metrics": {"status": "failed", "run": run_dir.name, "moved": moved,
                            "seconds": round(time.time() - began, 1)}}
    _stop(exports)
    virsh.try_run("pool-refresh", pool)
    shutil_rm = Path(root) / "restore-staging" / name
    if shutil_rm.is_dir():
        import shutil  # noqa: PLC0415

        shutil.rmtree(shutil_rm, ignore_errors=True)
    seconds = round(time.time() - began, 1)
    evidence = (f"{vm} started from {run_dir.name} as '{name}' in {running}s and moved to pool {pool} "
                f"while running ({seconds}s in all); network "
                + ("connected (" + "; ".join(checked) + ")" if connected else "disconnected"))
    note(evidence)
    return {"state": "success", "evidence": evidence,
            "detail": f"{len(disks)} disk(s){', NVRAM' if nvram else ''}; the backup was only read" + without,
            "metrics": {"status": "instant", "run": run_dir.name, "new_vm": name, "running_seconds": running,
                        "seconds": seconds}}
