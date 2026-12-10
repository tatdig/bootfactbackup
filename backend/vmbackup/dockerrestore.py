"""Restore a Docker project's data beside the running one (the project's design notes, phase 4).

Step 1 of the restore: a project's run comes back as **new** things on the Docker
host, never in place of the old ones - the rule every Bootfact restore keeps:

* each archive is re-read against the digest recorded when it was written, before
  anything is created;
* each volume becomes a **new** Docker volume, ``<new name>_<volume>``, filled from
  its archive (numeric owners, ACLs, xattrs, as captured);
* each bind mount's data, and each database dump, goes into a new folder,
  ``/var/lib/vmbackup/restores/<new name>/``, with the definition (every
  container's ``docker inspect``, the volumes', the images', the Compose files and
  ``.env``) unpacked beside it;
* an image kept by registry digest is pulled by that digest; one saved because no
  registry has it is loaded from its archive;
* ``RESTORED.json`` in that folder maps every original mount to its restored copy.

Step 2, then: every container is **recreated** on those copies from its own saved
``docker inspect`` (one way for Compose projects and standalone containers alike,
whatever Compose the host has), as ``<new name>-<container>``:

* **created, never started**, with restart policy ``no`` (the original's is kept in
  the label ``vmbackup.restart``), so not even a restart of the daemon starts it;
* every volume and bind mount pointed at its restored copy; host plumbing (the
  Docker socket, ``/proc``) is mounted as the original had it; a mount the backup
  does not hold is left out and said;
* the project's own networks are recreated as **new** networks (``<new name>_<net>``),
  with the service's aliases; ``host`` and ``none`` stay as they were;
* ports, environment, command, user, health check, devices, capabilities and
  limits as the original had them. Starting it is a deliberate act: a container
  that publishes the production's ports cannot start while production runs. What
  reaches into the host (privileged mode, devices, added capabilities, security
  options, the host's namespaces) is said in the restore's notes; a restore check,
  which starts its copy by itself, skips a project whose running containers need
  it, and leaves it out of any other.

The running project's volumes, folders and containers are never read or written
here. A restore that fails part-way removes what it created. ``plan`` says all of
this and writes nothing.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .digest import file_digest
from .util import in_run, safe_slug

#: What a restore job may carry here (the protocol's restore parameters).
PARAMETERS = ("vm", "at", "new_vm", "datastore", "folder", "power_on", "network", "plan", "writer")
#: Where a restored project's folder is made.
RESTORES = Path("/var/lib/vmbackup/restores")
#: A Compose project name: lower case, digits, '-' and '_', starting with a letter or digit.
_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")

Runner = Callable[..., Any]
Extractor = Callable[[Path, Path], Tuple[int, str]]


def _refused(detail: str) -> Dict[str, Any]:
    return {"state": "failed", "evidence": "", "detail": detail, "metrics": {"status": "refused"}}


def _skipped(detail: str) -> Dict[str, Any]:
    return {"state": "success", "evidence": "", "detail": detail, "metrics": {"status": "skipped"}}


def _truthy(value: Any) -> bool:
    return value is True or str(value).strip().lower() in ("1", "true", "yes", "on")


def choose_run(root: Path, project: str, at: Optional[str] = None) -> Tuple[Path, Dict[str, Any]]:
    """The project's newest run, or the one ``at`` names (its folder, or a time prefix)."""
    folder = Path(root) / "repository" / safe_slug(project, fallback="project")
    runs = []
    for manifest_path in folder.glob("*/manifest.json"):
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("source") == "docker":
            runs.append((str(data.get("created_utc") or "") + manifest_path.parent.name, manifest_path.parent, data))
    if not runs:
        raise LookupError(f"no backup of '{project}' is stored here")
    runs.sort(key=lambda r: r[0])
    if at:
        chosen = [r for r in runs if r[1].name == at or str(r[2].get("created_utc") or "").startswith(at)]
        if not chosen:
            raise LookupError(f"no backup of '{project}' matches '{at}'")
        return chosen[-1][1], chosen[-1][2]
    return runs[-1][1], runs[-1][2]


def restore_name(project: str, now: Optional[datetime] = None) -> str:
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dt%H%M%Sz")
    base = re.sub(r"[^a-z0-9_-]+", "-", project.lower()).strip("-_") or "project"
    return f"{base[:40]}-restored-{stamp}"


def extract(archive: Path, destination: Path) -> Tuple[int, str]:
    """Unpack one ``.tar.zst`` as captured: numeric owners, ACLs, xattrs."""
    destination.mkdir(parents=True, exist_ok=True)
    unzip = subprocess.Popen(["zstd", "-dc", "--", str(archive)], stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE)
    untar = subprocess.run(["tar", "--extract", "--numeric-owner", "--acls", "--xattrs",
                            "--same-permissions", "--directory", str(destination)],
                           stdin=unzip.stdout, capture_output=True, text=True)
    unzip.stdout.close()
    unzip.wait()
    if unzip.returncode != 0:
        return unzip.returncode, (unzip.stderr.read().decode("utf-8", "replace") if unzip.stderr else "")[-300:]
    return untar.returncode, (untar.stderr or "")[-300:]


def _docker(run: Runner, *argv: str, timeout: int = 600):
    return run(["docker", *argv], capture_output=True, text=True, timeout=timeout)


#: Networks Docker itself provides, used as they are.
_BUILTIN_NETWORKS = ("bridge", "host", "none", "default")


def _duration(nanoseconds: Any) -> str:
    try:
        return f"{int(nanoseconds) // 1_000_000}ms"
    except (TypeError, ValueError):
        return ""


#: Capabilities that act only inside the container's own namespaces: Docker's
#: defaults and a few that services commonly add. Any other (SYS_ADMIN, SYS_MODULE,
#: DAC_READ_SEARCH, ALL...) reaches the host.
_CONTAINED_CAPS = frozenset((
    "AUDIT_WRITE", "CHOWN", "DAC_OVERRIDE", "FOWNER", "FSETID", "KILL", "MKNOD", "NET_BIND_SERVICE",
    "NET_RAW", "SETFCAP", "SETGID", "SETPCAP", "SETUID", "SYS_CHROOT",
    "IPC_LOCK", "NET_ADMIN", "NET_BROADCAST", "SYS_NICE", "SYS_RESOURCE"))


def _contained_cap(value: Any) -> bool:
    return str(value).upper().removeprefix("CAP_") in _CONTAINED_CAPS


def _tightens(option: Any) -> bool:
    return str(option).replace("=", ":") in ("no-new-privileges", "no-new-privileges:true")


def host_reach(inspect: Dict[str, Any]) -> List[Tuple[str, List[str]]]:
    """What a container's saved ``docker inspect`` asks for that reaches past it into
    the host, each in words and as ``docker create`` flags: privileged mode,
    devices, capabilities beyond the contained ones, security options other than
    no-new-privileges, the host's PID/IPC/UTS namespaces. A check started with any
    of it from a backup on the share would be root on the Docker host (2c-restore
    review)."""
    host = inspect.get("HostConfig") or {}
    reach: List[Tuple[str, List[str]]] = []
    for value in host.get("CapAdd") or []:
        if not _contained_cap(value):
            reach.append((f"capability {value}", ["--cap-add", str(value)]))
    for value in host.get("SecurityOpt") or []:
        if not _tightens(value):
            reach.append((f"security option {value}", ["--security-opt", str(value)]))
    for device in host.get("Devices") or []:
        spec = ":".join(str(device.get(k) or "") for k in ("PathOnHost", "PathInContainer", "CgroupPermissions")
                        if device.get(k))
        reach.append((f"device {spec}", ["--device", spec]))
    if host.get("Privileged"):
        reach.append(("privileged mode", ["--privileged"]))
    for flag, key in (("--pid", "PidMode"), ("--ipc", "IpcMode"), ("--uts", "UTSMode")):
        if str(host.get(key) or "") == "host":
            reach.append((f"the host's {flag[2:].upper()} namespace", [flag, "host"]))
    return reach


def _mount_value(path: str) -> bool:
    """Whether a path can stand in ``--mount``'s comma-separated key=value list as
    one value: absolute, with no comma, quote or line break to start another key."""
    return path.startswith("/") and not any(c in path for c in ',"\n\r')


def create_argv(inspect: Dict[str, Any], name: str, *, volumes: Dict[str, str], binds: Dict[str, str],
                networks: Dict[str, str], restored_from: str,
                isolated: bool = False) -> Tuple[List[str], List[Tuple[str, List[str]]], List[str]]:
    """``docker create`` for one container rebuilt from its saved ``docker inspect``.

    ``volumes`` and ``binds`` map an original volume name or host path to its
    restored copy; ``networks`` an original network to its new one. Returns the
    argv, the further networks to connect it to (with aliases), and what could not
    be carried, in words.
    """
    config = inspect.get("Config") or {}
    host = inspect.get("HostConfig") or {}
    notes: List[str] = []
    argv = ["docker", "create", "--name", name, "--restart", "no"]
    labels = {k: v for k, v in (config.get("Labels") or {}).items() if not k.startswith("com.docker.compose.")}
    labels["vmbackup.restored-from"] = restored_from
    labels["vmbackup.restart"] = str((host.get("RestartPolicy") or {}).get("Name") or "no")
    for key, value in sorted(labels.items()):
        argv += ["--label", f"{key}={value}"]
    for env in config.get("Env") or []:
        argv += ["--env", env]
    if config.get("User"):
        argv += ["--user", str(config["User"])]
    if config.get("WorkingDir"):
        argv += ["--workdir", str(config["WorkingDir"])]
    container_id = str(inspect.get("Id") or "")
    hostname = str(config.get("Hostname") or "")
    if hostname and not container_id.startswith(hostname):
        argv += ["--hostname", hostname]
    if config.get("Tty"):
        argv.append("--tty")
    if config.get("OpenStdin"):
        argv.append("--interactive")
    if config.get("StopSignal"):
        argv += ["--stop-signal", str(config["StopSignal"])]
    if config.get("StopTimeout") is not None:
        argv += ["--stop-timeout", str(config["StopTimeout"])]
    for port in sorted(config.get("ExposedPorts") or {}):
        argv += ["--expose", port]
    # A check publishes nothing: its ports would meet production's, and it has no
    # business being reached from outside.
    for port, bindings in ([] if isolated else sorted((host.get("PortBindings") or {}).items())):
        for binding in bindings or [{}]:
            ip, published = str((binding or {}).get("HostIp") or ""), str((binding or {}).get("HostPort") or "")
            # Docker's forms: port, host:port, ip:host:port, and ip::port (any host port on ip).
            argv += ["--publish", f"{ip}:{published}:{port}" if ip else f"{published}:{port}" if published else port]
    health = config.get("Healthcheck") or {}
    test = list(health.get("Test") or [])
    if test and test[0] == "NONE":
        argv.append("--no-healthcheck")
    elif test:
        argv += ["--health-cmd", test[1] if test[0] == "CMD-SHELL" else " ".join(test[1:])]
        for key, flag in (("Interval", "--health-interval"), ("Timeout", "--health-timeout"),
                          ("StartPeriod", "--health-start-period")):
            if health.get(key):
                argv += [flag, _duration(health[key])]
        if health.get("Retries"):
            argv += ["--health-retries", str(health["Retries"])]
    for flag, key in (("--cap-drop", "CapDrop"), ("--dns", "Dns"), ("--add-host", "ExtraHosts"),
                      ("--group-add", "GroupAdd")):
        for value in host.get(key) or []:
            argv += [flag, str(value)]
    # What reaches past the container into the host (host_reach): an ordinary
    # restore carries it as the original had it - it only creates; starting is the
    # operator's act - and says so. A check skips a project whose running containers
    # need it (skip_reason), and leaves it out of any other container. Sysctls stay:
    # Docker takes only namespaced ones.
    for value in host.get("CapAdd") or []:
        if _contained_cap(value):
            argv += ["--cap-add", str(value)]
    for value in host.get("SecurityOpt") or []:
        if _tightens(value):
            argv += ["--security-opt", str(value)]
    reach = host_reach(inspect)
    if reach:
        if not isolated:
            argv += [x for _what, flags in reach for x in flags]
        notes.append(("a check leaves out what reaches the host: " if isolated else
                      "it reaches into the host as the original did, look before starting it: ")
                     + ", ".join(what for what, _flags in reach))
    for limit in host.get("Ulimits") or []:
        argv += ["--ulimit", f"{limit.get('Name')}={limit.get('Soft')}:{limit.get('Hard')}"]
    for key, value in sorted((host.get("Sysctls") or {}).items()):
        argv += ["--sysctl", f"{key}={value}"]
    for path, options in sorted((host.get("Tmpfs") or {}).items()):
        argv += ["--tmpfs", f"{path}:{options}" if options else path]
    log = host.get("LogConfig") or {}
    if log.get("Type"):
        argv += ["--log-driver", str(log["Type"])]
        for key, value in sorted((log.get("Config") or {}).items()):
            argv += ["--log-opt", f"{key}={value}"]
    if host.get("Init"):
        argv.append("--init")
    if host.get("ReadonlyRootfs"):
        argv.append("--read-only")
    if host.get("ShmSize"):
        argv += ["--shm-size", f"{int(host['ShmSize'])}b"]
    if host.get("Memory"):
        argv += ["--memory", f"{int(host['Memory'])}b"]
    if host.get("NanoCpus"):
        argv += ["--cpus", f"{int(host['NanoCpus']) / 1e9:g}"]

    for mount in inspect.get("Mounts") or []:
        kind, target = str(mount.get("Type") or ""), str(mount.get("Destination") or "")
        readonly = ",readonly" if mount.get("RW") is False else ""
        if kind in ("volume", "bind", "tmpfs") and not _mount_value(target):
            # --mount is comma-separated key=value: a target "/x,source=/" would
            # mount the host's root in place of the restored copy.
            notes.append(f"a {kind} mount at {target!r} is not a plain path: left out")
            continue
        if kind == "volume":
            original = str(mount.get("Name") or "")
            if original not in volumes:
                notes.append(f"volume {original} at {target} is not in the backup: left out")
                continue
            argv += ["--mount", f"type=volume,source={volumes[original]},target={target}{readonly}"]
        elif kind == "bind":
            original = str(mount.get("Source") or "")
            source = binds.get(original)
            if source is None:
                from .inventory import _plumbing  # noqa: PLC0415 - the capture's own rule

                if _plumbing(original) and isolated:
                    # A check's copy never gets the host's Docker socket or /proc: a
                    # Portainer or a Watchtower started from a backup would control
                    # the production host.
                    notes.append(f"the host's {original} is not given to a check")
                    continue
                if _plumbing(original) and _mount_value(original):
                    source = original          # the Docker socket, /proc: the host's, as before
                else:
                    notes.append(f"{original} at {target} is not in the backup: left out")
                    continue
            argv += ["--mount", f"type=bind,source={source},target={target}{readonly}"]
        elif kind == "tmpfs":
            argv += ["--mount", f"type=tmpfs,target={target}"]

    mode = str(host.get("NetworkMode") or "")
    extra: List[Tuple[str, List[str]]] = []
    networked = True
    if mode.startswith("container:"):
        notes.append(f"it shares another container's network ({mode}): recreated without it, connect it by hand")
        networked = False
    elif mode == "host" and isolated:
        argv += ["--network", networks["host"]]
    elif mode in ("host", "none"):
        argv += ["--network", mode]
    else:
        attached = list(((inspect.get("NetworkSettings") or {}).get("Networks") or {}).items())
        first, networked = True, bool(attached)
        for network, settings in attached:
            target_network = networks.get(network, network)
            aliases = [a for a in (settings or {}).get("Aliases") or [] if not container_id.startswith(a)]
            if first:
                argv += ["--network", target_network] + [x for a in aliases for x in ("--network-alias", a)]
                first = False
            else:
                extra.append((target_network, aliases))
    if isolated and not networked:
        # With no --network Docker puts it on its own bridge, which reaches outside:
        # a container that shared another's network, or was saved on none.
        argv += ["--network", networks["bridge"]]
    image = str(config.get("Image") or inspect.get("Image") or "")
    if not image or image.startswith("-"):
        # It would read as a flag ("--volume=/:/host"), with Cmd[0] as the image.
        raise RuntimeError(f"{name}: {image!r} in its saved inspect is not an image name")
    entrypoint = list(config.get("Entrypoint") or [])
    command = list(config.get("Cmd") or [])
    if entrypoint:
        argv.append(f"--entrypoint={entrypoint[0]}")
        command = entrypoint[1:] + command
    argv += ["--", image]
    argv += command
    return argv, extra, notes


def recreate_containers(definition: Path, name: str, mapping: List[Dict[str, Any]], restored_from: str,
                        run: Runner, note: Callable[[str], None],
                        made: Dict[str, List[str]], isolated: bool = False) -> Tuple[List[str], List[str]]:
    """Create (never start) every saved container on the restored copies; returns
    the containers made and what could not be carried. ``made`` collects what was
    created, for the caller to remove if anything fails."""
    volumes = {m["original"]: m["restored"] for m in mapping if m["type"] == "volume"}
    binds: Dict[str, str] = {}
    for m in mapping:
        if m["type"] != "bind":
            continue
        restored, original = Path(m["restored"]), m["original"]
        single = restored / Path(original).name
        # A bind-mounted file was archived as that one file inside its folder.
        entries = list(restored.iterdir()) if restored.is_dir() else []
        binds[original] = str(single) if len(entries) == 1 and entries[0] == single and single.is_file() else str(restored)
    inspects = []
    for path in sorted((definition / "containers").glob("*.json")):
        try:
            inspects.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"{path.name} in the definition cannot be read: {exc}") from exc
    networks: Dict[str, str] = {}
    internal = ["--internal"] if isolated else []
    if isolated:
        # Docker's own bridge and the host's network reach outside: a check's
        # containers that used them share one internal network instead.
        alone = f"{name}_isolated"[:120]
        created = _docker(run, "network", "create", "--internal", "--label",
                          f"vmbackup.restored-from={restored_from}", alone)
        if created.returncode != 0:
            raise RuntimeError(f"network {alone} could not be created: {(created.stderr or '').strip()[-200:]}")
        made["networks"].append(alone)
        networks.update({"bridge": alone, "default": alone, "host": alone})
    for inspect in inspects:
        for network in ((inspect.get("NetworkSettings") or {}).get("Networks") or {}):
            if network in _BUILTIN_NETWORKS or network in networks:
                continue
            new = f"{name}_{safe_slug(network, fallback='net')}"[:120]
            created = _docker(run, "network", "create", *internal, "--label", f"vmbackup.restored-from={restored_from}", new)
            if created.returncode != 0:
                raise RuntimeError(f"network {new} could not be created: {(created.stderr or '').strip()[-200:]}")
            made["networks"].append(new)
            networks[network] = new
    created_names, notes = [], []
    for inspect in inspects:
        original = str(inspect.get("Name") or "").lstrip("/")
        new = f"{name}-{safe_slug(original, fallback='container')}"[:120]
        argv, extra, said = create_argv(inspect, new, volumes=volumes, binds=binds, networks=networks,
                                        restored_from=restored_from, isolated=isolated)
        done = run(argv, capture_output=True, text=True, timeout=600)
        if done.returncode != 0:
            raise RuntimeError(f"container {new} could not be created: {(done.stderr or '').strip()[-200:]}")
        made["containers"].append(new)
        for network, aliases in extra:
            joined = _docker(run, "network", "connect", *[x for a in aliases for x in ("--alias", a)], network, new)
            if joined.returncode != 0:
                raise RuntimeError(f"{new} could not join {network}: {(joined.stderr or '').strip()[-200:]}")
        created_names.append(new)
        notes += [f"{new}: {n}" for n in said]
        note(f"container {original} recreated as {new}, not started")
    return created_names, notes


def restore_docker(project: str, params: Dict[str, Any], *, root: Path, run: Optional[Runner] = None,
                   extractor: Optional[Extractor] = None, restores: Path = RESTORES,
                   log: Optional[Callable[[str], None]] = None,
                   now: Optional[datetime] = None, isolated: bool = False) -> Dict[str, Any]:
    """Run one restore job for a Docker project; returns the job-result shape."""
    run = run or subprocess.run
    extractor = extractor or extract
    note = log or (lambda _m: None)
    started = time.time()

    stray = sorted(set(params) - set(PARAMETERS))
    if stray:
        return _refused(f"restore does not take {', '.join(stray)}")
    for key in ("datastore", "folder", "writer"):
        if str(params.get(key) or "").strip():
            return _refused(f"a Docker restore has no {key}: its data comes back as new volumes "
                            f"and a folder under {restores}")
    if _truthy(params.get("power_on")) or _truthy(params.get("network")):
        return _refused("recreating and starting the containers is the restore's next step; this one "
                        "brings back the data and images beside the running project, untouched")
    plan_only = _truthy(params.get("plan"))

    try:
        run_dir, manifest = choose_run(Path(root), project, str(params.get("at") or "") or None)
    except LookupError as exc:
        return _refused(str(exc))
    if manifest.get("kind") == "host":
        return _refused(f"'{project}' is the host's own files: take them from the Operator Desktop")
    original = str(manifest.get("vm") or project)
    name = str(params.get("new_vm") or "").strip() or restore_name(original, now)
    if not _NAME.match(name):
        return _refused(f"'{name}' is not a usable project name (lower case letters, digits, '-' and '_')")
    if name in (original, safe_slug(original, fallback="project")):
        return _refused("the restored project may not carry the original's name: a restore never "
                        "replaces what is running")
    target = Path(restores) / name
    if target.exists():
        return _refused(f"{target} already exists: name the restore differently")

    # What will be made, decided before anything is.
    actions: List[Dict[str, Any]] = []
    for disk in manifest.get("disks") or []:
        try:
            image = in_run(run_dir, disk.get("image"))
        except ValueError as exc:
            return _refused(f"{run_dir.name}: {exc}")
        if not image.is_file():
            return _refused(f"{run_dir.name}: {image.name} is not there")
        key = str(disk.get("key") or "")
        if key == "definition":
            actions.append({"do": "definition", "archive": image, "to": target / "definition"})
        elif key.startswith("volume:"):
            source = str(disk.get("source") or key.split(":", 1)[1])
            actions.append({"do": "volume", "archive": image, "source": source,
                            "destination": disk.get("destination"),
                            "to": f"{name}_{safe_slug(source, fallback='volume')}"[:120]})
        elif key.startswith("bind:"):
            path = str(disk.get("path") or key.split(":", 1)[1])
            actions.append({"do": "bind", "archive": image, "source": path,
                            "destination": disk.get("destination"),
                            "to": target / "binds" / safe_slug(path.strip("/").replace("/", "_"), fallback="bind")})
        elif key.startswith("dump:"):
            actions.append({"do": "dump", "archive": image, "source": key.split(":", 1)[1],
                            "to": target / "dumps" / image.name})
        elif key.startswith("image:"):
            actions.append({"do": "load", "archive": image, "source": key.split(":", 1)[1]})
    for record in manifest.get("images") or []:
        if record.get("kept") == "digest" and record.get("repo_digests"):
            actions.append({"do": "pull", "source": str(record["repo_digests"][0])})

    clashes = [a["to"] for a in actions if a["do"] == "volume" and _docker(run, "volume", "inspect", a["to"]).returncode == 0]
    if clashes:
        return _refused(f"volume(s) {', '.join(clashes)} already exist on this host: name the restore differently")

    def said(action: Dict[str, Any]) -> str:
        if action["do"] == "definition":
            return f"the definition into {action['to']}"
        if action["do"] == "volume":
            return f"volume {action['source']} as new volume {action['to']}"
        if action["do"] == "bind":
            return f"{action['source']} into {action['to']}"
        if action["do"] == "dump":
            return f"the dump of {action['source']} into {action['to']}"
        if action["do"] == "load":
            return f"image {action['source']}, loaded from its archive"
        return f"image {action['source']}, pulled by its digest"

    lines = [said(a) for a in actions]
    if plan_only:
        return {"state": "success",
                "evidence": f"restore of {original} would work: {run_dir.name} beside the running project as '{name}'",
                "detail": ("plan only; nothing written. Each archive is re-read against its digest first, then: "
                           + "; ".join(lines)),
                "metrics": {"run": run_dir.name, "name": name, "plan": True, "actions": len(actions)}}

    # 1. Every archive is what was written, before anything is made from it.
    for action in actions:
        if "archive" not in action:
            continue
        expected = next((str(d.get("sha256") or "") for d in manifest.get("disks") or []
                         if str(d.get("image") or "") == action["archive"].name), "")
        if expected and file_digest(action["archive"]) != expected:
            return _refused(f"{action['archive'].name} does not match the digest recorded when it was "
                            "written: this run is damaged; restore another")
    note(f"{len(actions)} item(s) of {run_dir.name} verified")

    created_volumes: List[str] = []
    made: Dict[str, List[str]] = {"containers": [], "networks": []}
    containers: List[str] = []
    left_out: List[str] = []
    target.mkdir(parents=True, mode=0o700)
    mapping: List[Dict[str, Any]] = []
    try:
        for action in actions:
            if action["do"] in ("definition", "bind"):
                code, err = extractor(action["archive"], action["to"])
                if code != 0:
                    raise RuntimeError(f"{action['archive'].name} could not be unpacked: {err}")
            elif action["do"] == "volume":
                volume = _docker(run, "volume", "create", "--label", f"vmbackup.restored-from={original}/{run_dir.name}",
                                 action["to"])
                if volume.returncode != 0:
                    raise RuntimeError(f"volume {action['to']} could not be created: {(volume.stderr or '').strip()[-200:]}")
                created_volumes.append(action["to"])
                where = _docker(run, "volume", "inspect", "--format", "{{.Mountpoint}}", action["to"])
                mountpoint = (where.stdout or "").strip()
                if where.returncode != 0 or not mountpoint:
                    raise RuntimeError(f"volume {action['to']} has no mount point on this host")
                code, err = extractor(action["archive"], Path(mountpoint))
                if code != 0:
                    raise RuntimeError(f"{action['archive'].name} could not be unpacked into {action['to']}: {err}")
            elif action["do"] == "dump":
                action["to"].parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(action["archive"], action["to"])
            elif action["do"] == "load":
                loaded = run(["sh", "-c", 'zstd -dc -- "$1" | docker load', "load", str(action["archive"])],
                             capture_output=True, text=True, timeout=3600)
                if loaded.returncode != 0:
                    raise RuntimeError(f"image {action['source']} could not be loaded: {(loaded.stderr or '').strip()[-200:]}")
            elif action["do"] == "pull":
                pulled = _docker(run, "pull", action["source"], timeout=3600)
                if pulled.returncode != 0:
                    raise RuntimeError(f"image {action['source']} could not be pulled: {(pulled.stderr or '').strip()[-200:]}")
            note(said(action))
            if action["do"] in ("volume", "bind"):
                mapping.append({"type": action["do"], "original": action["source"],
                                "destination": action.get("destination"), "restored": str(action["to"])})
        # 2. The containers, on those copies: created, never started.
        containers, left_out = recreate_containers(target / "definition", name, mapping,
                                                   f"{original}/{run_dir.name}", run, note, made, isolated=isolated)
        (target / "RESTORED.json").write_text(json.dumps({
            "project": original, "run": run_dir.name, "created_utc": manifest.get("created_utc"),
            "consistency": manifest.get("consistency"), "restored_as": name,
            "mounts": mapping, "dumps": [str(a["to"]) for a in actions if a["do"] == "dump"],
            "definition": str(target / "definition"),
            "containers": containers, "networks": made["networks"], "left_out": left_out,
            "next": ("the containers are created, not started, restart policy 'no' (the original's is in "
                     "their label vmbackup.restart); start them deliberately - one that publishes the "
                     "running project's ports cannot start while it runs"),
        }, indent=2) + "\n")
    except Exception as exc:  # noqa: BLE001 - a failed restore is a job result, and it tidies up
        for container in made["containers"]:
            _docker(run, "rm", "--force", container)
        for network in made["networks"]:
            _docker(run, "network", "rm", network)
        for created in created_volumes:
            _docker(run, "volume", "rm", created)
        shutil.rmtree(target, ignore_errors=True)
        return {"state": "failed", "evidence": "", "metrics": {"run": run_dir.name, "name": name},
                "detail": f"{exc}; what this restore had made was removed, the running project was never touched"}

    seconds = round(time.time() - started, 1)
    return {"state": "success",
            "evidence": f"{original} restored beside the running project as '{name}' from {run_dir.name}",
            "detail": (f"{len(mapping)} mount(s), {sum(1 for a in actions if a['do'] in ('load', 'pull'))} "
                       f"image(s) and {len(containers)} container(s) back in {seconds}s: the containers are "
                       f"created, NOT started, restart policy 'no'; the map is {target / 'RESTORED.json'}. "
                       "The running project was never touched"
                       + (f". Left out: {'; '.join(left_out)}" if left_out else "")),
            "metrics": {"run": run_dir.name, "run_dir": str(run_dir), "name": name, "folder": str(target),
                        "seconds": seconds, "volumes": created_volumes, "containers": containers,
                        "networks": made["networks"], "left_out": left_out}}


# --- phase 5: the restore check -------------------------------------------------------------

#: What a check job may carry (the protocol's bootcheck parameters).
CHECK_PARAMETERS = ("vm", "run", "timeout_seconds", "keep_on_failure", "writer")
#: How long the containers get to be proven.
CHECK_TIMEOUT = 900
#: The probe an ``http://`` check runs from, on the restored copy's own network:
#: for images with no shell or HTTP client of their own (Portainer's has neither).
PROBE_IMAGE = "busybox:1.36"

HEALTH_RULE = ("only containers with a health check are checked: its image's own "
               "HEALTHCHECK, or one in site.yaml under docker: projects: <project>: check: "
               "<service or container>: a command run inside it, or http://:PORT/path")


def checks_for(manifest: Dict[str, Any], checks: Dict[str, str]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Of the containers running at backup time: those a check proves, each with how -
    ``image`` (its own HEALTHCHECK) or the site's check - and those it skips, having
    none (they are started, for the others may need them, but not judged)."""
    required, missing = [], []
    for container in manifest.get("containers") or []:
        if str(container.get("state") or "") != "running":
            continue
        name, service = str(container.get("name") or ""), str(container.get("service") or "")
        spec = str(checks.get(service) or checks.get(name) or "").strip()
        if spec:
            required.append({"name": name, "service": service, "how": spec})
        elif container.get("health"):
            required.append({"name": name, "service": service, "how": "image"})
        else:
            missing.append({"name": name, "service": service})
    return required, missing


def saved_inspects(run_dir: Path, manifest: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Each container's saved ``docker inspect`` in a run's definition archive, by
    name; empty when the run has none or it cannot be read. Only the JSON files are
    read, from the stream: nothing is unpacked."""
    import tarfile  # noqa: PLC0415

    record = next((d for d in manifest.get("disks") or [] if d.get("key") == "definition"), None)
    try:
        archive = in_run(run_dir, (record or {}).get("image"))
    except ValueError:
        return {}
    if not archive.is_file():
        return {}
    found: Dict[str, Dict[str, Any]] = {}
    try:
        unzip = subprocess.Popen(["zstd", "-dc", "--", str(archive)], stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL)
    except OSError:
        return {}
    try:
        with tarfile.open(fileobj=unzip.stdout, mode="r|") as stream:
            for member in stream:
                parts = Path(member.name).parts
                if not (member.isfile() and len(parts) >= 2 and parts[-2] == "containers"
                        and parts[-1].endswith(".json") and member.size <= 4 * 2**20):
                    continue
                handle = stream.extractfile(member)
                inspect = json.loads(handle.read()) if handle is not None else None
                if isinstance(inspect, dict):
                    found[str(inspect.get("Name") or "").lstrip("/")] = inspect
    except (OSError, ValueError, tarfile.TarError):
        return {}
    finally:
        unzip.stdout.close()
        unzip.kill()
        unzip.wait()
    return found


def skip_reason(project: str, manifest: Dict[str, Any], checks: Dict[str, str],
                run_dir: Optional[Path] = None) -> str:
    """Why a restore check of this run would be skipped, or "" when it would judge
    something. The report says the same as the check (2026-11-15: a skipped check
    wrote no verdict, so Boot checks and Repository said *never checked*).

    With ``run_dir``, a project is skipped too when a container the check would
    start (one running at backup time) needs what reaches into the host
    (:func:`host_reach`): the check never gives it, and without it that container
    would fail, proving nothing about the backup (2026-12-04)."""
    required, missing = checks_for(manifest, checks)
    if not required:
        if not missing:
            return "skipped: nothing was running in this project when it was backed up"
        return (f"skipped: no container of {project} has a health check "
                f"({', '.join(c['service'] or c['name'] for c in missing)}). " + HEALTH_RULE)
    if run_dir is None:
        return ""
    inspects = saved_inspects(Path(run_dir), manifest)
    needs = []
    for container in required + missing:
        reach = host_reach(inspects.get(container["name"]) or {})
        if reach:
            needs.append(f"{container['service'] or container['name']} "
                         f"({', '.join(what for what, _flags in reach)})")
    if not needs:
        return ""
    return (f"skipped: {'; '.join(needs)} reach{'es' if len(needs) == 1 else ''} into the host, which a "
            "restore check never gives a container from a backup. Restore the project and start it "
            "deliberately to prove it")


def _states(run: Runner, containers: List[str]) -> Dict[str, Dict[str, Any]]:
    looked = _docker(run, "inspect", *containers)
    try:
        items = json.loads(looked.stdout or "[]")
    except ValueError:
        items = []
    found = {}
    for item in items if isinstance(items, list) else []:
        state = item.get("State") or {}
        found[str(item.get("Name") or "").lstrip("/")] = {
            "status": str(state.get("Status") or ""), "exit": state.get("ExitCode"),
            "health": str((state.get("Health") or {}).get("Status") or ""),
            "networks": list(((item.get("NetworkSettings") or {}).get("Networks") or {}))}
    return found


def _site_check(run: Runner, container: str, spec: str, networks: List[str], probe: str) -> Tuple[bool, str]:
    """One try of a site.yaml check: a command inside the container, or an HTTP GET
    from a probe container on its network."""
    if spec.startswith("http://"):
        rest = spec[len("http://"):]
        address, _, path = rest.partition("/")
        port = address.split(":", 1)[1] if ":" in address else "80"
        if not networks:
            return False, "it is on no network to probe it from"
        done = run(["docker", "run", "--rm", "--network", networks[0], probe, "wget", "-q", "-O", "/dev/null",
                    "-T", "5", f"http://{container}:{port}/{path}"], capture_output=True, text=True, timeout=60)
    else:
        done = run(["docker", "exec", container, "sh", "-c", spec], capture_output=True, text=True, timeout=60)
    said = ((done.stdout or "") + (done.stderr or "")).strip().splitlines()
    return done.returncode == 0, (said[-1][:160] if said else f"exit {done.returncode}")


def check_docker(project: str, params: Dict[str, Any], *, root: Path, run: Optional[Runner] = None,
                 extractor: Optional[Extractor] = None, restores: Path = RESTORES,
                 log: Optional[Callable[[str], None]] = None, now: Optional[datetime] = None,
                 checks: Optional[Dict[str, str]] = None, probe: str = PROBE_IMAGE,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> Dict[str, Any]:
    """Restore a project in isolation, start it, prove its containers, remove it
    (the project's design notes, phase 5).

    Only containers with a health check - their image's own, or the site's
    (``checks``) - are judged: one that only keeps running proves nothing about its
    application (2026-10-28: check those with a health check, skip the others).
    The others that were running at backup time are started too, for the checked
    ones may need them, and named as skipped. A project with none to judge, or one
    of whose running containers needs what reaches into the host (:func:`host_reach`),
    is skipped: nothing is restored and no verdict is written. The restore is the
    ordinary one, isolated: internal networks only, no published ports, none of the
    host's plumbing, devices, privileges or namespaces. **passed** when every judged container is proven within
    ``timeout_seconds``; **failed** otherwise, with what was seen. The verdict is
    written beside the run, as every boot check's.
    """
    run = run or subprocess.run
    note = log or (lambda _m: None)
    checks = {str(k): str(v) for k, v in (checks or {}).items()}
    stray = sorted(set(params) - set(CHECK_PARAMETERS))
    if stray:
        return _refused(f"a restore check does not take {', '.join(stray)}")
    if str(params.get("writer") or "").strip():
        return _refused("a Docker restore check has no writer")
    timeout = int(params.get("timeout_seconds") or CHECK_TIMEOUT)
    keep = _truthy(params.get("keep_on_failure"))
    try:
        run_dir, manifest = choose_run(Path(root), project, str(params.get("run") or "") or None)
    except LookupError as exc:
        return _refused(str(exc))
    required, missing = checks_for(manifest, checks)
    skipped = [c["service"] or c["name"] for c in missing]
    why = skip_reason(project, manifest, checks, run_dir)
    if why:
        return _skipped(why)

    started_utc = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dt%H%M%Sz")
    name = f"check-{re.sub(r'[^a-z0-9_-]+', '-', project.lower()).strip('-_')[:40] or 'project'}-{stamp}"
    restored = restore_docker(project, {"new_vm": name, "at": run_dir.name}, root=root, run=run,
                              extractor=extractor, restores=restores, log=note, now=now, isolated=True)
    if restored["state"] != "success":
        return restored
    metrics = restored["metrics"]
    made = list(metrics["containers"])
    # The restored name of each container to prove, and how.
    plan = {f"{name}-{safe_slug(c['name'], fallback='container')}"[:120]: c for c in required}
    # Started but not judged: running at backup time, with no health check.
    unjudged = [f"{name}-{safe_slug(c['name'], fallback='container')}"[:120] for c in missing]
    began = clock()
    states: Dict[str, Dict[str, Any]] = {}
    proven: Dict[str, str] = {}
    last: Dict[str, str] = {}
    status, why = "failed", ""
    try:
        for container in unjudged:
            if container in made:
                _docker(run, "start", container)
        for container in plan:
            if container not in made:
                status, why = "failed", f"{container} was not recreated"
                break
            started = _docker(run, "start", container)
            if started.returncode != 0:
                status, why = "failed", f"{container} would not start: {(started.stderr or '').strip()[-200:]}"
                break
        else:
            while True:
                states = _states(run, list(plan))
                # Stopped for good: failed now. "unhealthy" is not final - the health check
                # keeps running and a slow starter turns healthy once its setup is done
                # (docker-gitlab, 2026-12-01: unhealthy at minute five, a pass the day
                # before) - so it only fails if it is still not proven at the time limit.
                broken = [f"{n}: {s['status']}" + (f" (exit {s['exit']})" if s["status"] == "exited" else "")
                          for n, s in states.items() if s["status"] in ("exited", "dead", "restarting")]
                if broken:
                    status, why = "failed", "; ".join(broken)
                    break
                for container, wanted in plan.items():
                    if container in proven:
                        continue
                    state = states.get(container) or {}
                    if wanted["how"] == "image":
                        if state.get("health") == "healthy":
                            proven[container] = "its image's health check"
                    else:
                        ok, said = _site_check(run, container, wanted["how"], state.get("networks") or [], probe)
                        if ok:
                            proven[container] = f"the site's check ({wanted['how']})"
                        else:
                            last[container] = said
                if len(proven) == len(plan):
                    status, why = "passed", "; ".join(f"{c}: {how}" for c, how in proven.items())
                    break
                if clock() - began >= timeout:
                    status = "failed"
                    why = f"not proven within {timeout}s: " + "; ".join(
                        f"{c} ({last.get(c) or (states.get(c) or {}).get('health') or 'no answer'})"
                        for c in plan if c not in proven)
                    break
                sleep(5)
        if skipped:
            why += f"; skipped (no health check): {', '.join(skipped)}"
        if status == "failed":
            for container in plan:
                tail = _docker(run, "logs", "--tail", "15", container)
                lines = ((tail.stdout or "") + (tail.stderr or "")).strip().splitlines()[-3:]
                if lines:
                    why += f" | {container}: " + " / ".join(line[:160] for line in lines)
    finally:
        kept = keep and status == "failed"
        if not kept:
            for container in made:
                _docker(run, "rm", "--force", container)
            for network in metrics.get("networks") or []:
                _docker(run, "network", "rm", network)
            for volume in metrics.get("volumes") or []:
                _docker(run, "volume", "rm", volume)
            shutil.rmtree(metrics["folder"], ignore_errors=True)
    seconds = round(clock() - began, 1)
    finished = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    verdict = {"state": "done", "status": status, "run": run_dir.name, "check": "docker-restore",
               "evidence": why[:1500], "started_utc": started_utc, "checked_utc": finished,
               "finished_utc": finished, "seconds": seconds, "kept": kept, "skipped": skipped,
               "containers": [{"name": c, "proven_by": proven.get(c, ""), **{k: v for k, v in (states.get(c) or {}).items()
                                                                            if k != "networks"}} for c in plan]}
    try:
        (run_dir / "bootcheck.json").write_text(json.dumps(verdict, indent=2, sort_keys=True) + "\n")
    except OSError as exc:
        why += f" (the verdict could not be written beside the run: {exc})"
    note(f"restore check of {project} ({run_dir.name}): {status}: {why}")
    return {"state": "failed" if status == "failed" else "success",
            "evidence": f"restore check of {project} from {run_dir.name}: {status}",
            "detail": why + (f"; kept for inspection as {name} (folder {metrics['folder']})" if kept
                             else "; everything it made was removed"),
            "metrics": {"status": status, "run": run_dir.name, "seconds": seconds, "kept": kept}}
