"""The VMs an agent's hypervisor holds: what the agent can be asked to capture.

The manager does not look into anybody's hypervisor. It controls agents, and an
agent knows its own hypervisor, so the agent lists it and the list travels in
its report. The manager offers exactly that list when a schedule names the
agent — never its own vSphere inventory, which would be the manager doing an
agent's work and would be wrong the day an agent sits in another vCenter.

One listing per hypervisor, each through the connection that agent already
uses for its captures and boot checks, with the same credentials and the same
certificate pin:

* **libvirt** — the plain KVM host's libvirt (``libvirt.uri``), ``virsh list
  --all``; ``id`` is the domain's UUID, which survives a rename;
* **docker** — the Docker host's projects and containers (``docker inspect``).

vSphere, Proxmox (``kvm``), Hyper-V and physical computers are listed by
:mod:`vmbackup.inventoryplugins`, plugged in when a build includes it.

Templates and vSphere's own cluster-service VMs (``vCLS-*``) are left out: they
are not machines anyone backs up. A listing that fails is not an empty
hypervisor, so the failure is returned as a sentence beside an empty list,
never instead of the report.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from . import sitekinds


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _result(vms: List[Dict[str, Any]], error: str = "") -> Dict[str, Any]:
    vms = sorted(vms, key=lambda vm: str(vm.get("name") or vm.get("id") or "").lower())
    return {"vms": vms, "count": len(vms), "error": error, "listed_utc": _now()}


def _block(site: Dict[str, Any], key: str) -> Dict[str, Any]:
    block = (site or {}).get(key)
    return block if isinstance(block, dict) else {}


def _epoch_iso(value: Any) -> str:
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(value)))
    except (TypeError, ValueError, OverflowError):
        return ""


# -- libvirt ------------------------------------------------------------------


def libvirt_vms(site: Dict[str, Any], *, virsh=None) -> List[Dict[str, Any]]:
    """The domains on this site's KVM host; ``id`` is the domain's UUID.

    The UUID is what a capture records as ``vm_id``, and it survives a rename,
    so the manager can tell a renamed domain from a new one; a capture
    still takes the name. From name-only lists (one name per line), so a name
    with a space in it cannot shift the columns of ``virsh list``'s table.
    """
    from . import libvirtcapture  # noqa: PLC0415

    block = _block(site, "libvirt")
    virsh = virsh or libvirtcapture.Virsh(str(block.get("uri") or libvirtcapture.DEFAULT_URI), timeout=60)

    def names(*flags: str) -> List[str]:
        return [n.strip() for n in virsh.run("list", "--name", *flags).splitlines() if n.strip()]

    running, paused = set(names("--state-running")), set(names("--state-paused"))
    def uuid(name: str) -> str:
        try:
            return virsh.run("domuuid", name).strip().splitlines()[0].strip() or name
        except Exception:  # noqa: BLE001 - a domain that cannot say keeps its name
            return name

    return [{"name": name, "id": uuid(name),
             "power_state": "running" if name in running else "paused" if name in paused else "shut off",
             "snapshots": _libvirt_snapshots(virsh, name)}
            for name in names("--all")]


def _libvirt_snapshots(virsh, domain: str) -> Optional[List[Dict[str, str]]]:
    """A domain's snapshots with when each was taken; None when unreadable. Not its
    checkpoints: those are what an incremental capture builds on, kept on purpose."""
    import re  # noqa: PLC0415

    try:
        ok, listed = virsh.try_run("snapshot-list", domain, "--name")
        if not ok:
            return None
        found = []
        for name in (n.strip() for n in listed.splitlines()):
            if not name:
                continue
            ok, xml = virsh.try_run("snapshot-dumpxml", domain, name)
            match = re.search(r"<creationTime>(\d+)</creationTime>", xml) if ok else None
            found.append({"name": name, "created_utc": _epoch_iso(match.group(1)) if match else "",
                          "kind": "snapshot"})
        return found
    except Exception:  # noqa: BLE001 - unknown, never "none", and never the VM list's failure
        return None


# -- docker -------------------------------------------------------------------

#: Compose's own labels: which project a container belongs to, and where that
#: project's files live. A container without the first is its own "project".
_PROJECT = "com.docker.compose.project"
#: Compose v2's record of a service's depends_on: "db:service_healthy:false,cache:service_started:false".
#: Compose v1 sets no such label, so its projects carry no order.
_DEPENDS_ON = "com.docker.compose.depends_on"
_WORKING_DIR = "com.docker.compose.project.working_dir"
_CONFIG_FILES = "com.docker.compose.project.config_files"

#: Bind mounts that are plumbing rather than data: never sized, never archived.
_NOT_DATA = ("/var/run/docker.sock", "/run/docker.sock", "/etc/localtime",
             "/etc/timezone", "/proc", "/sys", "/dev")
#: The host itself rather than a container's data: monitoring containers
#: (cAdvisor, node-exporter, Promtail...) bind these read-only, and archiving one
#: would take the host's root filesystem or all of Docker's storage. "/" is
#: matched exactly (as a prefix it would match everything); under Docker's
#: storage, a named volume's own folder stays data.
_HOST_ITSELF = ("/run", "/var/run", "/var/lib/docker")
_VOLUMES_DIR = "/var/lib/docker/volumes/"


def _depends_on(label: str) -> List[Dict[str, str]]:
    """The services a container waits for, and on what condition, from Compose v2's label."""
    wanted = []
    for item in str(label or "").split(","):
        parts = item.strip().split(":")
        if parts and parts[0]:
            wanted.append({"service": parts[0],
                           "condition": parts[1] if len(parts) > 1 and parts[1] else "service_started"})
    return wanted


def _plumbing(path: str) -> bool:
    """Whether a bind's host path is plumbing: never sized, never archived."""
    if path == "/":
        return True
    if path.startswith(_VOLUMES_DIR) and path != _VOLUMES_DIR:
        return False
    return any(path == p or path.startswith(p + "/") for p in _NOT_DATA + _HOST_ITSELF)

#: How long sizing may take in total, and per path. Sizing is advice for the
#: phase-2 decisions, so a slow path is reported as unmeasured, never waited out.
_DU_BUDGET_SECONDS = 300
_DU_PATH_SECONDS = 60


def _docker_json(run, *args: str):

    completed = run(["docker", *args], capture_output=True, text=True, timeout=120)
    if completed.returncode != 0:
        lines = (completed.stderr or completed.stdout or "").strip().splitlines()
        raise RuntimeError(lines[-1] if lines else f"docker {args[0]} failed")
    return json.loads(completed.stdout or "null")


def _du_bytes(run, path: str, deadline: float) -> int:
    """Bytes under ``path``, or -1 when it was not measured."""
    import subprocess  # noqa: PLC0415
    import time  # noqa: PLC0415

    remaining = deadline - time.monotonic()
    if remaining <= 1 or not path:
        return -1
    try:
        completed = run(["du", "-sb", "--", path], capture_output=True, text=True,
                        timeout=min(_DU_PATH_SECONDS, remaining))
        return int((completed.stdout or "").split()[0]) if completed.returncode == 0 else -1
    except (subprocess.SubprocessError, OSError, ValueError, IndexError):
        return -1


def docker_vms(site: Dict[str, Any], *, run=None, measure: bool = True) -> List[Dict[str, Any]]:
    """The host's Compose projects and standalone containers, with their data.

    One entry per project — the unit a capture will take (the project's design notes) —
    carrying the standard ``name``/``id``/``power_state`` every inventory has,
    and the detail the phase-2 decisions are made from: each container's image
    and image digest, state and health, and each mount with what kind it is and
    how big. Read through the ``docker`` CLI, so the agent needs the socket (it
    runs as root) and nothing else.
    """
    import subprocess  # noqa: PLC0415
    import time  # noqa: PLC0415

    run = run or subprocess.run
    listed = run(["docker", "ps", "-aq", "--no-trunc"], capture_output=True, text=True,
                 timeout=120)
    if listed.returncode != 0:
        # A daemon that cannot be asked is not a host without containers.
        lines = (listed.stderr or listed.stdout or "").strip().splitlines()
        raise RuntimeError(lines[-1] if lines else "docker ps failed")
    ids = [line for line in (listed.stdout or "").split() if line]
    containers = _docker_json(run, "inspect", *ids) if ids else []
    # Where each named volume lives on the host, for sizing it.
    volume_names = sorted({
        str(m.get("Name")) for c in containers for m in (c.get("Mounts") or [])
        if m.get("Type") == "volume" and m.get("Name")
    })
    volumes = {
        v.get("Name"): v for v in (_docker_json(run, "volume", "inspect", *volume_names)
                                   if volume_names else [])
    }

    deadline = time.monotonic() + (_DU_BUDGET_SECONDS if measure else 0)
    sized: Dict[str, int] = {}

    def size_of(path: str) -> int:
        if path not in sized:
            sized[path] = _du_bytes(run, path, deadline) if measure else -1
        return sized[path]

    projects: Dict[str, Dict[str, Any]] = {}
    for container in containers:
        config = container.get("Config") or {}
        labels = config.get("Labels") or {}
        if labels.get("vmbackup.restored-from"):
            # A restore's copy (vmbackup.dockerrestore), not something this host
            # runs: never listed, scheduled or counted as unprotected.
            continue
        if labels.get("vmbackup.role"):
            # Bootfact's own containers (the manager and its database, compose.yaml
            # of deploy/container): backup.sh copies the manager, and a restore check
            # would start a second manager - never offered as a project to back up.
            continue
        name = str(container.get("Name") or "").lstrip("/")
        project = labels.get(_PROJECT) or name
        entry = projects.setdefault(project, {
            "name": project, "id": project,
            "kind": "compose" if labels.get(_PROJECT) else "container",
            "working_dir": labels.get(_WORKING_DIR, ""),
            "config_files": [f for f in str(labels.get(_CONFIG_FILES, "")).split(",") if f],
            "containers": [], "mounts": [],
        })
        state = container.get("State") or {}
        entry["containers"].append({
            "name": name,
            "service": labels.get("com.docker.compose.service", ""),
            "image": str(config.get("Image") or ""),
            "image_id": str(container.get("Image") or ""),
            "state": str(state.get("Status") or ""),
            "health": str((state.get("Health") or {}).get("Status") or ""),
            "restart": str(((container.get("HostConfig") or {}).get("RestartPolicy") or {}).get("Name") or ""),
            "labels": {k: v for k, v in labels.items() if k.startswith("vmbackup.")},
            "depends_on": _depends_on(labels.get(_DEPENDS_ON, "")),
        })
        seen = {(m["type"], m["source"]) for m in entry["mounts"]}
        for mount in container.get("Mounts") or []:
            kind = str(mount.get("Type") or "")
            source = str((mount.get("Name") if kind == "volume" else mount.get("Source")) or "")
            if (kind, source) in seen or kind not in ("volume", "bind"):
                continue
            seen.add((kind, source))
            path = (volumes.get(source) or {}).get("Mountpoint", "") if kind == "volume" \
                else str(mount.get("Source") or "")
            plumbing = kind == "bind" and _plumbing(path)
            entry["mounts"].append({
                "type": kind, "source": source, "path": path,
                "destination": str(mount.get("Destination") or ""),
                "read_only": not bool(mount.get("RW", True)),
                "plumbing": plumbing,
                "bytes": -1 if plumbing else size_of(path),
            })

    for entry in projects.values():
        states = {c["state"] for c in entry["containers"]}
        entry["power_state"] = ("running" if states == {"running"}
                                else "stopped" if "running" not in states else "partial")
    listed = list(projects.values())
    # The host's own files a rebuild needs (the project's design notes): one more item,
    # so the manager schedules and reports it like a project.
    from .dockercapture import HOST_FILES, host_paths  # noqa: PLC0415

    if host_paths(site) and HOST_FILES not in projects:
        listed.append({"name": HOST_FILES, "id": HOST_FILES, "kind": "host",
                       "power_state": "running", "containers": [], "mounts": [],
                       "paths": host_paths(site)})
    return listed


# -- the one entry point ------------------------------------------------------

#: Kinds of agent a build may leave out: their listings live in
#: :mod:`vmbackup.inventoryplugins` (the public release is the manager with the
#: libvirt and Docker agents, the project's design notes). Without it a site of such a kind
#: is told so, by name.
PLUGGABLE: Dict[str, str] = sitekinds.PLUGGABLE


def lister_for(hypervisor: str) -> Optional[Callable[..., List[Dict[str, Any]]]]:
    """The listing a kind of agent declares (vmbackup.sitekinds), or None where
    there is none or this build left it out."""
    found = sitekinds.kind(hypervisor)
    return sitekinds.function(found.lister) if found is not None and found.lister else None


def site_inventory(hypervisor: str, site: Optional[Dict[str, Any]], **factories) -> Dict[str, Any]:
    """What this agent's hypervisor holds, for the report. Never raises."""
    lister = lister_for(hypervisor)
    if lister is None:
        kind = str(hypervisor or "").strip().lower()
        if kind in PLUGGABLE:
            return _result([], f"this build has no {PLUGGABLE[kind]} support")
        return _result([], f"no inventory listing for hypervisor '{hypervisor}'")
    try:
        return _result(lister(site or {}, **factories))
    except Exception as exc:  # noqa: BLE001 - a failed listing is reported, not raised
        message = str(getattr(exc, "msg", "") or exc).strip().splitlines()
        return _result([], f"{type(exc).__name__}: {message[0] if message else exc}")


__all__ = ["PLUGGABLE", "docker_vms", "libvirt_vms", "lister_for", "site_inventory"]
