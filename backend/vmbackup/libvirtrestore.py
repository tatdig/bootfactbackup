"""Restore a domain from a libvirt agent's repository, and prove a run boots.

Both build a guest from a run the same way, through libvirt only (the agent has
no shell on the host; see :mod:`vmbackup.libvirtcapture`):

    1. each disk's chain is rebuilt into one raw image (diskchain.rebuild; a
       chain of one full is used as it is) and converted to qcow2 here, so the
       guest can be backed up incrementally again;
    2. the qcow2 is sent to the host's storage pool: an empty volume, then
       ``vol-upload --sparse`` (measured on acme-kvm: libvirt then probes it as
       qcow2 with the right capacity, and ``qemu-img compare`` finds it identical);
    3. a UEFI guest's NVRAM goes back the same way, into ``bootfact-nvram``;
    4. the run's domain XML is defined under a new name, with no UUID and no MAC
       (libvirt makes new ones), CD-ROMs left behind, the disks pointed at the
       new volumes, and every interface ``<link state='down'/>``. What reaches
       into the host (:func:`host_reach`: passthrough devices, host folders,
       serial ports to files, firmware outside /usr/share...) a boot check and an
       instant start leave out and say so; a restore keeps it as the original had
       it, says so, and refuses to start such a guest itself.

**Restore** follows the Proxmox agent's policy (:mod:`vmbackup.pverestore`):
never in place, a new name (``<name>-restored-<stamp>`` unless the job gives
one, never the original's), off the wire and not started by default, and
started *and* connected in one job is refused. ``plan`` checks everything and
writes nothing. A guest half-made by a restore that then fails is removed, with
its volumes and NVRAM.

The **boot check** builds a throwaway the same way but with **no network device
at all** (the stronger form, as on Proxmox), starts it, and judges what it does:
the guest agent answering a ping passes; a guest that powers itself off, or that
read too little from its disk to have reached a kernel, fails; one that booted
but could not be asked is inconclusive. The throwaway is always removed. The
verdict is filed beside the run (``bootcheck.json``), where the report reads it.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import checklock, guestagent
from .libvirtcapture import (
    CONFIG_NAME,
    DEFAULT_NVRAM_POOL,
    GUEST_AGENT_CHANNEL,
    NVRAM_NAME,
    SOURCE,
    LibvirtError,
    Virsh,
    stored_runs,
)
from .util import in_run

#: Parameters a restore job may carry: the protocol's closed set for restore.
#: ``datastore`` names the storage pool the disks go to; libvirt has no folders.
PARAMETERS = ("vm", "at", "new_vm", "datastore", "folder", "power_on", "network", "plan")
DEFAULT_POOL = "default"
#: The pool host-setup.sh makes for restores and boot checks, used when none is set
#: and the host has no "default": installing libvirt makes none (Debian 13), only
#: virt-install or virt-manager do, the first time they are used. Every boot check
#: on such a host failed (acme-kvm, 2026-11-16).
FALLBACK_POOL = "bootfact-restore"
DEFAULT_TIMEOUT = 900.0
DEFAULT_POLL = 5.0

#: As on Proxmox: a guest stuck in firmware reads about a megabyte, one that
#: reaches a kernel reads hundreds. Below this, "booted" is not claimed.
BOOTED_BYTES = 64 * 1024 * 1024

#: A disk's key is its target device (vda, sdb, nvme0n1).
_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")

#: A restored name is a DNS name, as on Proxmox: it may become a hostname.
_NAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,61}[A-Za-z0-9])?$")


def _truthy(value: Any) -> bool:
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def utc_stamp(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")


def restore_name(base: str, now: Optional[datetime] = None) -> str:
    slug = re.sub(r"[^A-Za-z0-9.-]+", "-", base).strip("-.") or "vm"
    stamp = utc_stamp(now).lower()
    return f"{slug[:63 - len(stamp) - 10]}-restored-{stamp}"


def throwaway_name(vm: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9.-]+", "-", vm).strip("-.") or "vm"
    return f"{slug[:50]}-bootcheck"


def choose_run(root: Path, vm: str, at: Optional[str] = None) -> Tuple[Path, Dict[str, Any]]:
    """The newest run, the one named ``at``, or the newest at or before ``at``."""
    runs = stored_runs(root, vm)
    if not runs:
        raise LibvirtError(f"no run of '{vm}' is stored in this site's repository")
    if not at:
        return runs[-1]
    named = [r for r in runs if r[0].name == at]
    if named:
        return named[-1]
    earlier = [r for r in runs if str(r[1].get("created_utc") or "") <= at]
    if not earlier:
        raise LibvirtError(f"no run of '{vm}' is named {at} or was taken at or before it")
    return earlier[-1]


# --------------------------------------------------------------------------- the domain


def restored_xml(definition: str, *, name: str, volumes: Dict[str, str], nvram: str,
                 connected: bool, interfaces: bool, description: str, confined: bool = True) -> str:
    """The run's domain, as a new guest: see the module docstring, step 4.

    ``volumes`` maps each restored disk's target to its new path; a disk device not
    in it (a CD-ROM, a disk left out of the backup) is left behind. Without
    ``interfaces`` every network device is removed (the boot check's throwaway).
    ``confined`` (a boot check, an instant start) leaves out what reaches the host
    (:func:`confine`); an ordinary restore keeps it as the original had it.
    """
    root = ET.fromstring(definition)
    root.find("name").text = name
    for tag in ("uuid", "genid"):
        node = root.find(tag)
        if node is not None:
            root.remove(node)
    old = root.find("description")
    if old is not None:
        root.remove(old)
    described = ET.Element("description")
    described.text = description
    root.insert(2, described)
    os_node = root.find("os")
    nv = os_node.find("nvram") if os_node is not None else None
    if nv is not None:
        if nvram:
            nv.text = nvram
        else:
            os_node.remove(nv)
    devices = root.find("devices")
    for disk in list(devices.findall("disk")):
        target = disk.find("target")
        dev = target.get("dev") if target is not None else ""
        if disk.get("device", "disk") != "disk" or dev not in volumes:
            devices.remove(disk)
            continue
        disk.set("type", "file")
        for child in list(disk):
            if child.tag in ("source", "backingStore"):
                disk.remove(child)
        driver = disk.find("driver")
        if driver is None:
            driver = ET.SubElement(disk, "driver", name="qemu")
        driver.set("type", "qcow2")
        source = ET.Element("source", file=volumes[dev])
        disk.insert(1, source)
    for nic in list(devices.findall("interface")):
        if not interfaces:
            devices.remove(nic)
            continue
        mac = nic.find("mac")
        if mac is not None:
            nic.remove(mac)
        for gone in ("target", "alias"):
            node = nic.find(gone)
            if node is not None:
                nic.remove(node)
        link = nic.find("link")
        if link is None:
            link = ET.SubElement(nic, "link")
        link.set("state", "up" if connected else "down")
    if confined:
        confine(root)
    return ET.tostring(root, encoding="unicode")


def host_reach(definition: str, disks: Sequence[Dict[str, Any]]) -> List[str]:
    """What of a run's domain reaches into the host, in words: what :func:`confine`
    leaves out of it as a restored guest. An ordinary restore keeps it and says so
    (and is not started by the job); a boot check and an instant start go without."""
    text = restored_xml(definition, name="host-reach", volumes={str(d.get("key")): "/host-reach" for d in disks},
                        nvram="/host-reach", connected=False, interfaces=True, description="", confined=False)
    return confine(ET.fromstring(text))


#: What a guest started from a run keeps of its definition: the guest's own
#: hardware. The definition comes from the share, and the rest can reach the host -
#: a <hostdev>, a <filesystem> sharing a host folder, a serial port writing a host
#: file, an interface's script run as root, an <emulator> or a <qemu:commandline>
#: of the backup's choosing, a kernel or a firmware blob from a host path - so a
#: boot check and an instant start leave it behind (2c-restore review). An ordinary
#: restore keeps it, says so, and is never started by the job (2026-12-04).
_DOMAIN_KEEP = {"name", "title", "description", "metadata", "memory", "currentMemory", "maxMemory", "vcpu",
                "vcpus", "iothreads", "cputune", "numatune", "cpu", "os", "features", "clock", "on_poweroff",
                "on_reboot", "on_crash", "on_lockfailure", "pm", "memoryBacking", "devices", "sysinfo"}
_OS_KEEP = {"type", "loader", "nvram", "boot", "bootmenu", "smbios", "bios", "firmware"}
_DEVICE_KEEP = {"disk", "controller", "interface", "input", "graphics", "video", "sound", "channel", "console",
                "serial", "memballoon", "rng", "watchdog", "tpm", "panic", "hub", "iommu"}
_DISK_KEEP = {"driver", "source", "target", "boot", "address", "serial", "wwn", "vendor", "product", "blockio",
              "iotune", "geometry", "readonly", "shareable", "transient"}
_NIC_TYPES = {"network", "bridge", "direct", "user"}
_NIC_KEEP = {"source", "model", "link", "driver", "address", "boot", "mtu", "vlan", "virtualport", "bandwidth",
             "filterref", "coalesce", "tune", "ip", "route", "portForward"}
#: Character devices whose other end libvirt makes itself (a unix one without a path).
_CHANNEL_TYPES = {"unix", "spicevmc", "pty", "qemu-vdagent"}
_SERIAL_TYPES = {"pty", "null", "vc", "spicevmc"}
_RNG_SOURCES = {"/dev/urandom", "/dev/random", "/dev/hwrng"}
#: Firmware the host's own packages install (OVMF, edk2, SeaBIOS).
_FIRMWARE = "/usr/share/"


def _firmware(path: Optional[str]) -> bool:
    text = str(path or "").strip()
    return text.startswith(_FIRMWARE) and ".." not in text


#: Where a console listening is only this host's business.
_LOOPBACK = {"127.0.0.1", "::1", "localhost"}
#: Left out, but not worth saying: what every guest has or libvirt makes itself.
_STOCK_EMULATOR = re.compile(r"^/usr/(?:bin|libexec)/(?:qemu-system-[\w-]+|qemu-kvm|kvm)$")
_LIBVIRT_OWN = ("/var/lib/libvirt/", "/run/libvirt/")
#: Where libvirt keeps guests' logs; the KVM install's VMs log their console there.
_LIBVIRT_LOGS = "/var/log/libvirt/"


def _stock(node: ET.Element) -> bool:
    """Whether leaving this out takes nothing from the guest worth a word: the host's
    own QEMU, a SPICE client's redirection or sound, libvirt's own cgroup, a console
    logged to libvirt's log folder (found on acme-kvm 2026-12-04: every VM the KVM
    install makes has one)."""
    if node.tag in ("serial", "console") and node.get("type") == "file":
        path = str((node.find("source") if node.find("source") is not None else node).get("path") or "")
        return path.startswith(_LIBVIRT_LOGS) and ".." not in path
    if node.tag == "emulator":
        return bool(_STOCK_EMULATOR.match((node.text or "").strip()))
    if node.tag in ("redirdev", "audio", "smartcard"):
        return node.get("type") in ("spicevmc", "spice", "none")
    if node.tag == "resource":
        return [c.tag for c in node] == ["partition"] and (node.findtext("partition") or "").strip() == "/machine"
    return False


def _described(node: ET.Element, within: str = "") -> str:
    """An element in words: its tag, its type and the host path or address it names."""
    words = [within] if within else []
    words.append(node.tag.rsplit("}", 1)[-1])
    if node.get("type"):
        words.append(str(node.get("type")))
    where = (node.text or "").strip()
    if not where:
        where = next((str(n.get(a)) for n in node.iter() for a in ("path", "file", "dir", "dev", "template")
                      if n.get(a)), "")
    if where:
        words.append(where[:120])
    return " ".join(words)


def _keep_children(node: ET.Element, keep, left: Optional[List[str]] = None, within: str = "") -> None:
    for child in list(node):
        if child.tag not in keep:
            node.remove(child)
            if left is not None and not _stock(child):
                left.append(_described(child, within))


def confine(root: ET.Element) -> List[str]:
    """Strip a domain definition down to what cannot reach the host (see above).
    Returns what was left out, in words, once each."""
    left: List[str] = []
    for parent in list(root.iter()):
        for child in list(parent):
            if child.tag == "seclabel":         # e.g. type='none': no sVirt confinement
                parent.remove(child)
                if child.get("type", "dynamic") != "dynamic":
                    left.append(f"security label {child.get('type')}")
    _keep_children(root, _DOMAIN_KEEP, left)
    sysinfo = root.find("sysinfo")
    if sysinfo is not None and sysinfo.get("type", "smbios") != "smbios":
        root.remove(sysinfo)                    # fw_cfg entries can name host files
        left.append(_described(sysinfo))
    os_node = root.find("os")
    if os_node is not None:
        _keep_children(os_node, _OS_KEEP, left)
        for loader in os_node.findall("loader"):
            if (loader.text or "").strip() and not _firmware(loader.text):
                os_node.remove(loader)
                left.append(f"firmware {(loader.text or '').strip()[:120]}")
        for nv in os_node.findall("nvram"):
            for attribute in ("template", "templateFormat"):
                if nv.get(attribute) is not None and not _firmware(nv.get(attribute)):
                    if attribute == "template":
                        left.append(f"NVRAM template {nv.get(attribute)[:120]}")
                    del nv.attrib[attribute]
            _keep_children(nv, (), left, "NVRAM")
    devices = root.find("devices")
    if devices is None:
        return list(dict.fromkeys(left))
    _keep_children(devices, _DEVICE_KEEP, left)
    for device in list(devices):
        kind, tag = device.get("type", ""), device.tag
        gone = False
        if tag == "disk":
            # Its source is the restored volume; the rest is how the guest sees it.
            _keep_children(device, _DISK_KEEP)
        elif tag == "interface":
            gone = kind not in _NIC_TYPES
            if not gone:
                _keep_children(device, _NIC_KEEP, left, f"interface {kind}")
        elif tag == "input":
            gone = kind in ("passthrough", "evdev")
        elif tag == "graphics":
            gone = kind not in ("vnc", "spice")
            heard = [device.get("listen"), device.get("socket")] + [
                c.get("address") or c.get("socket") or c.get("network") for c in device.findall("listen")]
            wide = [str(h) for h in dict.fromkeys(heard) if h and str(h) not in _LOOPBACK]
            if wide and not gone:
                left.append(f"graphics {kind} listening on {', '.join(wide)}")
            for attribute in ("listen", "socket", "port", "tlsPort", "websocket"):
                device.attrib.pop(attribute, None)
            device.set("autoport", "yes")       # listening where the host's qemu.conf says
            for child in list(device):
                if child.tag in ("listen", "gl"):
                    device.remove(child)
                    if child.tag == "gl":
                        left.append(_described(child, f"graphics {kind}"))
        elif tag == "sound":
            for child in device.findall("audio"):
                device.remove(child)            # names an <audio> backend, left out above
        elif tag == "channel":
            gone = kind not in _CHANNEL_TYPES
            if not gone:
                for child in list(device):
                    if child.tag == "log" or (child.tag == "source" and child.get("path")
                                              and not str(child.get("path")).startswith(_LIBVIRT_OWN)):
                        left.append(_described(child, f"channel {kind}"))
                    if child.tag in ("source", "log"):
                        device.remove(child)
        elif tag in ("serial", "console"):
            gone = kind not in _SERIAL_TYPES
            if not gone:
                for child in list(device):
                    if child.tag in ("source", "log", "protocol"):
                        device.remove(child)
                        left.append(_described(child, f"{tag} {kind}"))
        elif tag == "rng":
            backend = device.find("backend")
            gone = backend is None or backend.get("model") not in ("random", "builtin") or (
                backend.get("model") == "random" and (backend.text or "/dev/urandom").strip() not in _RNG_SOURCES)
        elif tag == "tpm":
            backend = device.find("backend")
            gone = backend is None or backend.get("type") != "emulator"
        if gone:
            devices.remove(device)
            if not _stock(device):
                left.append(_described(device) if tag not in ("rng", "tpm") else
                            f"{tag} {_described(device.find('backend'))}" if device.find("backend") is not None
                            else tag)
    return list(dict.fromkeys(left))


def ensure_agent_channel(xml_text: str) -> str:
    """Give the throwaway a guest agent channel when the definition has none, so a
    guest that runs an agent can answer."""
    root = ET.fromstring(xml_text)
    devices = root.find("devices")
    for channel in devices.findall("channel"):
        target = channel.find("target")
        if target is not None and target.get("name") == GUEST_AGENT_CHANNEL:
            return xml_text
    channel = ET.SubElement(devices, "channel", type="unix")
    ET.SubElement(channel, "target", type="virtio", name=GUEST_AGENT_CHANNEL)
    return ET.tostring(root, encoding="unicode")


def live_interfaces(xml_text: str) -> List[str]:
    """Interfaces of a defined guest that are not link-down."""
    out = []
    for nic in ET.fromstring(xml_text).findall("./devices/interface"):
        link = nic.find("link")
        if link is None or link.get("state") != "down":
            mac = nic.find("mac")
            out.append(mac.get("address", "?") if mac is not None else "?")
    return out


def choose_pool(virsh: Virsh, pool: str = "") -> str:
    """The storage pool a restore or a boot check puts its disks in.

    The one named, if any; else "default", where the host has one, so a host that
    always had it keeps it; else host-setup.sh's own. A named "default" counts as
    none: vmbackup-agent-init wrote it into every libvirt agent's site.yaml until
    2026-11-16, so an agent installed before then finds the fallback too.
    """
    named = str(pool or "").strip()
    if named and named != DEFAULT_POOL:
        return named
    for candidate in (DEFAULT_POOL, FALLBACK_POOL):
        if virsh.try_run("pool-info", candidate)[0]:
            return candidate
    raise LibvirtError(f"this host has no storage pool for the disks: neither '{DEFAULT_POOL}' nor "
                       f"'{FALLBACK_POOL}' (run host-setup.sh on the host again, or set restore_pool)")


def pool_path(virsh: Virsh, pool: str) -> Tuple[str, int]:
    """The pool's directory and its free bytes."""
    xml_text = virsh.run("pool-dumpxml", pool)
    root = ET.fromstring(xml_text)
    if root.get("type") not in ("dir", "fs", "netfs"):
        raise LibvirtError(f"storage pool '{pool}' is of type {root.get('type')}; "
                           "a restore writes qcow2 files, so it needs a directory pool")
    path = root.findtext("./target/path", "").rstrip("/")
    available = root.find("available")
    return path, int(available.text) if available is not None and available.text else 0


# --------------------------------------------------------------------------- building


class Builder:
    """Puts a run's disks and NVRAM on the host as new volumes, and removes them again."""

    def __init__(self, virsh: Virsh, *, root: Path, pool: str, nvram_pool: str, name: str,
                 log: Callable[[str], None], runner: Optional[Callable[..., Any]] = None) -> None:
        self.virsh, self.root, self.pool, self.nvram_pool, self.name = virsh, root, pool, nvram_pool, name
        self.log = log
        self.runner = runner or subprocess.run
        self.volumes: List[Tuple[str, str]] = []  # (pool, volume) made, for the cleanup

    def stage_dir(self) -> Path:
        directory = self.root / "restore-staging" / self.name
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def qcow2(self, run_dir: Path, disk: Dict[str, Any]) -> Path:
        """The disk this run stands for, as a local qcow2."""
        from .diskchain import rebuild  # noqa: PLC0415

        chain, trusted = verified_chain(run_dir, disk, self.log)
        stage = self.stage_dir()
        source = chain[0]
        if len(chain) > 1:
            source = stage / f"{disk['key']}.raw"
            written = rebuild(chain, source, int(disk["size"]), trusted=trusted)
            self.log(f"{disk['key']}: rebuilt from {len(chain)} image(s), {written / 2**20:.1f} MiB")
        out = stage / f"{disk['key']}.qcow2"
        done = self.runner(["qemu-img", "convert", "-q", "-f", "raw", "-O", "qcow2", str(source), str(out)],
                           capture_output=True, text=True)
        if done.returncode != 0:
            raise LibvirtError(f"qemu-img convert {disk['key']}: {(done.stderr or '').strip()}")
        if source != chain[0]:
            source.unlink(missing_ok=True)
        return out

    def upload(self, pool: str, volume: str, path: Path, fmt: str) -> None:
        self.virsh.run("vol-create-as", pool, volume, "0", "--format", "raw")
        self.volumes.append((pool, volume))
        self.virsh.run("vol-upload", "--pool", pool, volume, str(path), "--sparse")
        self.log(f"sent {volume} to pool {pool} ({path.stat().st_size / 2**20:.1f} MiB, {fmt})")

    def disks(self, run_dir: Path, disks: Sequence[Dict[str, Any]], directory: str) -> Dict[str, str]:
        volumes = {}
        for disk in disks:
            local = self.qcow2(run_dir, disk)
            volume = f"{self.name}-{disk['key']}.qcow2"
            self.upload(self.pool, volume, local, "qcow2")
            local.unlink(missing_ok=True)
            volumes[str(disk["key"])] = f"{directory}/{volume}"
        self.virsh.run("pool-refresh", self.pool)
        return volumes

    def nvram(self, run_dir: Path, manifest: Dict[str, Any]) -> str:
        if not manifest.get("nvram"):
            return ""
        try:
            # A symlink on the share would send a host file into the guest's NVRAM.
            stored = in_run(run_dir, NVRAM_NAME)
        except ValueError as exc:
            raise LibvirtError(f"{run_dir.name}: {exc}") from None
        if not stored.is_file():
            return ""
        directory, _free = pool_path(self.virsh, self.nvram_pool)
        volume = f"{self.name}_VARS.fd"
        self.upload(self.nvram_pool, volume, stored, "NVRAM")
        return f"{directory}/{volume}"

    def remove(self, *, domain: bool) -> None:
        if domain:
            self.virsh.try_run("destroy", self.name)
            ok, _ = self.virsh.try_run("undefine", self.name, "--nvram")
            if not ok:
                self.virsh.try_run("undefine", self.name)
        for pool, volume in reversed(self.volumes):
            self.virsh.try_run("vol-delete", "--pool", pool, volume)
        self.volumes = []
        shutil.rmtree(self.root / "restore-staging" / self.name, ignore_errors=True)


class IntegrityError(LibvirtError):
    """A stored image is not what was written: a verdict on the run, not scaffolding."""


def verified_chain(run_dir: Path, disk: Dict[str, Any],
                   log: Callable[[str], None]) -> Tuple[List[Path], Dict[Path, List[Tuple[int, int]]]]:
    """A disk's chain, each image checked against the digest its capture recorded,
    and the data regions each check vouched for (the rebuild skips nothing else).

    A damaged or replaced image must not be restored as if it were the backup, nor
    boot a throwaway that then files "passed" for the run (2c-restore review).
    """
    from . import holes  # noqa: PLC0415
    from .diskchain import ChainError, chain_records  # noqa: PLC0415
    from .digest import DIGEST_KIND_FILE  # noqa: PLC0415
    from .verify import STATUS_OK, digest_status_with_map  # noqa: PLC0415

    try:
        records = chain_records(run_dir, disk)
    except ChainError as exc:
        raise LibvirtError(str(exc)) from None
    trusted: Dict[Path, List[Tuple[int, int]]] = {}
    for image, record in records:
        expected, kind = str(record.get("sha256") or ""), record.get("hash_kind")
        if not expected:
            raise IntegrityError(f"{image.parent.name}/{image.name} has no recorded digest to check it against")
        mapping = holes.load_map(image)
        status, _actual, detail = digest_status_with_map(image, expected, kind, mapping=mapping)
        if status != STATUS_OK:
            raise IntegrityError(f"{image.parent.name}/{image.name} does not match the digest recorded when "
                                 f"it was written ({status}{': ' + detail if detail else ''}): this run is damaged")
        if (mapping is not None and (kind or DIGEST_KIND_FILE) != DIGEST_KIND_FILE
                and not (detail and "extent map was wrong" in detail)):
            trusted[image] = list(mapping.runs)
    log(f"{disk.get('key')}: {len(records)} image(s) match their recorded digests")
    return [image for image, _record in records], trusted


def _exists(virsh: Virsh, name: str) -> bool:
    ok, listed = virsh.try_run("list", "--all", "--name")
    return ok and name.casefold() in {n.strip().casefold() for n in listed.splitlines() if n.strip()}


def _read_run(run_dir: Path, manifest: Dict[str, Any]) -> Tuple[str, List[Dict[str, Any]]]:
    if manifest.get("source") != SOURCE:
        raise LibvirtError(f"{run_dir.name} is not a libvirt run (source {manifest.get('source')!r})")
    try:
        config = in_run(run_dir, manifest.get("config") or CONFIG_NAME)
    except ValueError as exc:
        raise LibvirtError(f"{run_dir.name}: {exc}") from None
    if not config.is_file():
        raise LibvirtError(f"{run_dir.name} holds no {config.name} to rebuild the guest from")
    disks = list(manifest.get("disks") or [])
    if not disks:
        raise LibvirtError(f"{run_dir.name} names no disk")
    from .diskchain import ChainError, disk_chain  # noqa: PLC0415

    for disk in disks:
        # A key names staging files and volumes: a device name, never a path.
        if not _KEY.match(str(disk.get("key") or "")):
            raise LibvirtError(f"{run_dir.name}: {str(disk.get('key'))!r} is not a disk device name")
        try:
            disk_chain(run_dir, disk)
        except ChainError as exc:
            raise LibvirtError(str(exc)) from None
    return config.read_text(encoding="utf-8"), disks


# --------------------------------------------------------------------------- restore


def _refused(detail: str) -> Dict[str, Any]:
    return {"state": "failed", "evidence": "", "detail": detail, "metrics": {"status": "refused"}}


def restore_domain(vm: str, params: Dict[str, Any], *, root: Path, virsh: Virsh,
                   nvram_pool: str = DEFAULT_NVRAM_POOL, log: Optional[Callable[[str], None]] = None,
                   now: Optional[datetime] = None, runner: Optional[Callable[..., Any]] = None) -> Dict[str, Any]:
    """Run one restore job; returns the job-result shape the runner records."""
    note = log or (lambda _m: None)
    started = time.time()
    stray = sorted(set(params) - set(PARAMETERS))
    if stray:
        return _refused(f"restore does not take {', '.join(stray)}")
    if str(params.get("folder") or "").strip():
        return _refused("a libvirt host has no folders; name a storage pool as the datastore")
    power_on = _truthy(params.get("power_on", False))
    connected = _truthy(params.get("network", False))
    if power_on and connected:
        return _refused("starting *and* connecting the network in one job is refused: the restored "
                        "guest is a twin of a production machine. Restore it with its link down, "
                        "check it, and connect it on the host deliberately.")
    plan_only = _truthy(params.get("plan", False))
    try:
        pool = choose_pool(virsh, str(params.get("datastore") or ""))
        run_dir, manifest = choose_run(Path(root), vm, str(params.get("at") or "") or None)
        definition, disks = _read_run(run_dir, manifest)
        reach = host_reach(definition, disks)
    except LibvirtError as exc:
        return _refused(str(exc))
    except ET.ParseError as exc:
        return _refused(f"{run_dir.name}: its domain definition cannot be read: {exc}")
    if reach and power_on:
        return _refused(f"it reaches into the host as the original did ({'; '.join(reach)}): a restore "
                        "job never starts such a guest. Restore it without starting it, look at its "
                        "definition, and start it on the host deliberately.")
    reached = (f"; it reaches into the host as the original did, look before starting it: "
               f"{'; '.join(reach)}") if reach else ""
    original = ET.fromstring(definition).findtext("name", "") or vm
    name = str(params.get("new_vm") or "").strip() or restore_name(original, now)
    if not _NAME.match(name):
        return _refused(f"'{name}' is not a valid name for the restored guest (letters, digits, '-' and '.')")
    if name.casefold() in (original.casefold(), str(vm).casefold()):
        return _refused("the new guest may not carry the original's name: a restore never replaces the original")

    builder = Builder(virsh, root=Path(root), pool=pool, nvram_pool=nvram_pool, name=name, log=note,
                      runner=runner)
    defined = False
    try:
        if _exists(virsh, name):
            return _refused(f"a guest named '{name}' already exists")
        directory, free = pool_path(virsh, pool)
        need = sum(int(d.get("size") or 0) for d in disks)
        if manifest.get("nvram"):
            pool_path(virsh, nvram_pool)
        state = ("network connected" if connected else "network disconnected (link down)") + \
                (", started" if power_on else ", not started")
        if free and free < need:
            # qcow2 is sparse, so the virtual size is the worst case, not the cost:
            # said, not refused, unless even the stored data would not fit.
            stored = sum(int(d.get("bytes_stored") or 0) for d in disks)
            if free < stored:
                return _refused(f"pool '{pool}' has {free // 2**30} GiB free; the disks hold "
                                f"{stored // 2**30} GiB of data")
            note(f"pool '{pool}' has {free // 2**30} GiB free, less than the disks' "
                 f"{need // 2**30} GiB virtual size (they are sparse)")
        if plan_only:
            return {"state": "success",
                    "evidence": f"restore of {vm} would work: {len(disks)} disk(s) from {run_dir.name} "
                                f"into '{name}' on pool {pool} ({state})",
                    "detail": "plan only; nothing written" + reached,
                    "metrics": {"status": "plan", "run": run_dir.name, "new_vm": name, "bytes": need}}
        note(f"restoring {vm} ({run_dir.name}) as '{name}' on pool {pool}")
        volumes = builder.disks(run_dir, disks, directory)
        nvram = builder.nvram(run_dir, manifest)
        xml_text = restored_xml(definition, name=name, volumes=volumes, nvram=nvram,
                                connected=connected, interfaces=True, confined=False,
                                description=f"Restored by Bootfact Backup from {vm} run {run_dir.name}.")
        _define(virsh, xml_text, builder)
        defined = True
        # Checked on the guest as defined, not trusted from the XML sent.
        live = live_interfaces(virsh.run("dumpxml", "--inactive", name))
        if not connected and live:
            raise LibvirtError(f"interface(s) {live} came out connected; the restored guest is removed")
        if power_on:
            virsh.run("start", name)
    except Exception as exc:  # noqa: BLE001 - a failed restore is a result, and is cleaned up
        builder.remove(domain=defined)
        return {"state": "failed", "evidence": "",
                "detail": f"{exc}" + (" (the half-made guest was removed)" if defined else ""),
                "metrics": {"status": "failed", "seconds": round(time.time() - started, 1)}}
    shutil.rmtree(Path(root) / "restore-staging" / name, ignore_errors=True)
    seconds = round(time.time() - started, 1)
    evidence = f"{vm} restored as '{name}' on pool {pool} ({state})"
    note(evidence + reached)
    return {"state": "success", "evidence": evidence,
            "detail": f"run {run_dir.name}, {len(disks)} disk(s){', NVRAM' if nvram else ''}, {seconds}s"
                      + reached,
            "metrics": {"status": "restored", "run": run_dir.name, "new_vm": name, "seconds": seconds}}


def _define(virsh: Virsh, xml_text: str, builder: Builder) -> None:
    from tempfile import NamedTemporaryFile  # noqa: PLC0415

    with NamedTemporaryFile("w", suffix=".xml", delete=False) as handle:
        handle.write(xml_text)
        path = handle.name
    try:
        virsh.run("define", path)
    finally:
        os.unlink(path)


# --------------------------------------------------------------------------- boot check


def write_verdict(run_dir: Path, verdict: Dict[str, Any]) -> None:
    (Path(run_dir) / "bootcheck.json").write_text(json.dumps(verdict, indent=2, sort_keys=True) + "\n",
                                                  encoding="utf-8")


@checklock.one_at_a_time(throwaway_name)
def boot_check(vm: str, *, root: str, virsh: Virsh, pool: str = "",
               nvram_pool: str = DEFAULT_NVRAM_POOL, timeout: float = DEFAULT_TIMEOUT,
               poll: float = DEFAULT_POLL, run: str = "", log: Optional[Callable[[str], None]] = None,
               runner: Optional[Callable[..., Any]] = None, sleep: Callable[[float], None] = time.sleep,
               clock: Callable[[], float] = time.monotonic) -> Dict[str, Any]:
    """Build a throwaway from the newest run (or ``run``), boot it with no network, judge it.

    One check of a VM at a time (vmbackup.checklock): the timer's and the manager's
    checks share the throwaway's name, and each removes one it finds under it.
    """
    note = log or (lambda _m: None)
    started = time.time()
    started_utc = _utcnow()
    root_path = Path(root)
    try:
        run_dir, manifest = choose_run(root_path, vm, run or None)
        definition, disks = _read_run(run_dir, manifest)
        pool = choose_pool(virsh, pool)
    except LibvirtError as exc:
        return _result("failed", str(exc), None, "", started_utc, started, note, judged=False)
    refusal = guestagent.refusal(manifest)
    if refusal:
        note(f"REFUSED: {refusal}")
        return {"state": "failed", "evidence": "", "detail": f"boot check refused: {refusal}",
                "metrics": {"status": "refused", "seconds": round(time.time() - started, 1)}}
    name = throwaway_name(vm)
    builder = Builder(virsh, root=root_path, pool=pool, nvram_pool=nvram_pool, name=name, log=note,
                      runner=runner)
    images = ", ".join(str(d.get("image")) for d in disks)
    verdict, evidence, judged = "failed", "the check did not finish", False
    left_out: List[str] = []
    try:
        if _exists(virsh, name):
            # Left by a check that died: it is ours by its name, and only ever a throwaway.
            note(f"removing a throwaway {name} left by an earlier check")
            Builder(virsh, root=root_path, pool=pool, nvram_pool=nvram_pool, name=name, log=note).remove(domain=True)
            for disk in disks:
                virsh.try_run("vol-delete", "--pool", pool, f"{name}-{disk['key']}.qcow2")
            virsh.try_run("vol-delete", "--pool", nvram_pool, f"{name}_VARS.fd")
        directory, _free = pool_path(virsh, pool)
        note(f"checking {vm}: building a throwaway from {run_dir.name} ({len(disks)} disk(s))")
        volumes = builder.disks(run_dir, disks, directory)
        nvram = builder.nvram(run_dir, manifest)
        left_out = host_reach(definition, disks)
        if left_out:
            note(f"a check leaves out what reaches the host: {'; '.join(left_out)}")
        xml_text = ensure_agent_channel(restored_xml(
            definition, name=name, volumes=volumes, nvram=nvram, connected=False, interfaces=False,
            description=f"Bootfact Backup boot check of {vm} run {run_dir.name}; removed after."))
        _define(virsh, xml_text, builder)
        if ET.fromstring(virsh.run("dumpxml", "--inactive", name)).findall("./devices/interface"):
            raise LibvirtError("the throwaway has a network device; not starting it")
        verdict, evidence = _start_and_judge(virsh, name, [str(d["key"]) for d in disks], timeout=timeout,
                                             poll=poll, sleep=sleep, clock=clock)
        judged = True
        if left_out:
            evidence += f" (started without what reaches the host: {'; '.join(left_out)})"
    except IntegrityError as exc:
        # A damaged image is: the run is filed as failed, never left as it was.
        verdict, evidence, judged = "failed", str(exc), True
    except Exception as exc:  # noqa: BLE001 - scaffolding failing is not a verdict on the image
        verdict, evidence, judged = "failed", f"{type(exc).__name__}: {exc}" if not isinstance(
            exc, LibvirtError) else str(exc), False
    finally:
        builder.remove(domain=True)
    return _result(verdict, evidence, run_dir, images, started_utc, started, note, judged=judged)


def _read_bytes(virsh: Virsh, name: str, targets: Sequence[str]) -> int:
    total = 0
    for target in targets:
        ok, out = virsh.try_run("domblkstat", name, target)
        match = re.search(r"rd_bytes\s+(\d+)", out) if ok else None
        total += int(match.group(1)) if match else 0
    return total


def _start_and_judge(virsh: Virsh, name: str, targets: Sequence[str], *, timeout: float, poll: float,
                     sleep: Callable[[float], None], clock: Callable[[], float]) -> Tuple[str, str]:
    virsh.run("start", name)
    deadline = clock() + max(0.0, timeout)
    answered = stopped = False
    read = 0
    while clock() < deadline:
        sleep(max(0.5, poll))
        state = virsh.try_run("domstate", name)[1].strip()
        if state.startswith("shut off") or state.startswith("crashed"):
            stopped = True
            break
        read = max(read, _read_bytes(virsh, name, targets))
        if virsh.try_run("qemu-agent-command", name, '{"execute":"guest-ping"}')[0]:
            answered = True
            break
    if answered:
        return "passed", "the guest answered: its agent replied to a ping"
    if stopped:
        return "failed", "the guest powered itself off as soon as it booted"
    read = max(read, _read_bytes(virsh, name, targets))
    if read >= BOOTED_BYTES:
        return "inconclusive", (f"the guest booted — it read {read // 2**20} MiB from its disk — but "
                                "nothing inside could be asked (no guest agent answered)")
    return "failed", (f"nothing answered within {int(timeout)}s and the guest read only "
                      f"{read // 2**20} MiB from its disk, so it did not reach a kernel")


def _result(verdict: str, evidence: str, run_dir: Optional[Path], image: str, started_utc: str,
            started: float, note, *, judged: bool = True) -> Dict[str, Any]:
    seconds = round(time.time() - started, 1)
    if judged and run_dir is not None:
        write_verdict(Path(run_dir), {
            "vm": Path(run_dir).parent.name, "run": Path(run_dir).name, "image": image, "state": "done",
            "status": verdict, "evidence": evidence, "seconds": seconds, "started_utc": started_utc,
            "finished_utc": _utcnow(), "kept": False, "check": "libvirt-restore",
        })
    note(f"{verdict.upper()}: {evidence} ({seconds}s)")
    return {"state": "success" if verdict == "passed" else "failed",
            "evidence": evidence if verdict == "passed" else "",
            "detail": f"boot check {verdict}: {evidence}",
            "metrics": {"status": verdict, "seconds": seconds}}


def _utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


__all__ = ["BOOTED_BYTES", "DEFAULT_POOL", "DEFAULT_TIMEOUT", "FALLBACK_POOL", "PARAMETERS", "boot_check",
           "choose_pool", "choose_run", "confine", "ensure_agent_channel", "host_reach", "live_interfaces", "restore_domain", "restore_name", "restored_xml",
           "throwaway_name", "write_verdict"]
