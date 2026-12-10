"""A machine's network, name resolution, mounts and firewall, as facts (support's G2).

The DNS, MTU, link and soft-mount questions of an incident were answered by
inference: no bundle held a nameserver, an MTU, a link's error counters, a
mount's options or a firewall rule (support's review of 2026-10-31). The manager
cannot ask an agent for them - each of its keys there runs one forced command -
so every agent describes itself in its report (``host.facts``, beside
:mod:`vmbackup.hosthealth`), and the support bundle takes the manager's own the
same way.

Facts, not verdicts: nothing here is judged or alarmed on. Compact, as a report is
fetched every 15 minutes: counters and settings, not command output. :func:`collect`
never raises; a part that cannot be read says why and the rest still goes.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

#: Filesystems worth naming: those that hold data, local or over the network. The
#: rest of findmnt (cgroup, proc, overlay layers) says nothing of an incident.
REAL_FSTYPES = ("xfs", "ext4", "ext3", "btrfs", "zfs", "vfat", "ntfs3", "nfs", "nfs4", "cifs", "smb3",
                "fuse.sshfs")
NETWORK_FSTYPES = ("nfs", "nfs4", "cifs", "smb3", "fuse.sshfs")
#: A link's counters that say whether it carries traffic cleanly.
LINK_COUNTERS = ("rx_bytes", "tx_bytes", "rx_errors", "tx_errors", "rx_dropped", "tx_dropped",
                 "rx_crc_errors", "rx_frame_errors", "collisions")
#: At most this many of a list (routes, mounts, chains): a report stays small.
MOST = 50


def _run(argv: List[str], timeout: int = 10) -> Optional[str]:
    """Its output, or None when it is not installed or fails."""
    if shutil.which(argv[0]) is None:
        return None
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def _read(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def _number(text: Optional[str]) -> Optional[int]:
    try:
        return int(text) if text is not None else None
    except ValueError:
        return None


def links(net: Path = Path("/sys/class/net")) -> List[Dict[str, Any]]:
    """Each network interface but the loopback: state, MTU, speed and its counters."""
    found = []
    for path in sorted(net.iterdir()) if net.is_dir() else []:
        if path.name == "lo":
            continue
        driver = path / "device" / "driver"
        link: Dict[str, Any] = {
            "name": path.name, "state": _read(path / "operstate"), "mtu": _number(_read(path / "mtu")),
            # Reading speed on a link that is down is EINVAL: None, as for a virtual one.
            "speed_mbps": _number(_read(path / "speed")), "duplex": _read(path / "duplex"),
            "carrier_changes": _number(_read(path / "carrier_changes")),
            "driver": os.path.basename(os.readlink(driver)) if driver.is_symlink() else None,
            "counters": {name: _number(_read(path / "statistics" / name)) for name in LINK_COUNTERS},
        }
        if link["speed_mbps"] is not None and link["speed_mbps"] < 0:
            link["speed_mbps"] = None
        found.append(link)
    return found[:MOST]


def addresses() -> Optional[Dict[str, List[str]]]:
    text = _run(["ip", "-j", "addr"])
    if text is None:
        return None
    found: Dict[str, List[str]] = {}
    for item in json.loads(text or "[]"):
        if item.get("ifname") == "lo":
            continue
        found[str(item.get("ifname"))] = [f"{a.get('local')}/{a.get('prefixlen')}"
                                          for a in item.get("addr_info") or [] if a.get("local")]
    return found


def routes() -> Optional[List[str]]:
    found: List[str] = []
    for family in ("-4", "-6"):
        text = _run(["ip", "-j", family, "route"])
        if text is None:
            return None
        for item in json.loads(text or "[]"):
            words = [str(item.get("dst"))]
            for key in ("gateway", "dev", "metric", "mtu"):
                if item.get(key) is not None:
                    words += ["via" if key == "gateway" else key, str(item[key])]
            found.append(" ".join(words))
    return found[:MOST]


def dns(resolv: Path = Path("/etc/resolv.conf")) -> Dict[str, Any]:
    """resolv.conf's servers, search and options; behind systemd-resolved's stub, the
    servers it forwards to (``resolvectl dns``)."""
    block: Dict[str, Any] = {"nameservers": [], "search": [], "options": []}
    text = _read(resolv)
    if text is None:
        return {"problem": f"{resolv} cannot be read"}
    for line in text.splitlines():
        words = line.split("#", 1)[0].split()
        if len(words) < 2:
            continue
        if words[0] == "nameserver":
            block["nameservers"].append(words[1])
        elif words[0] in ("search", "domain"):
            block["search"] += words[1:]
        elif words[0] == "options":
            block["options"] += words[1:]
    if any(server.startswith("127.0.0.53") for server in block["nameservers"]):
        forwarded = _run(["resolvectl", "dns"])
        if forwarded is not None:
            block["resolved"] = [line.strip() for line in forwarded.splitlines() if line.strip()][:MOST]
    return block


def mounts() -> Optional[List[Dict[str, Any]]]:
    """Each filesystem that holds data: source, type, options, and its inodes."""
    text = _run(["findmnt", "-J", "-l", "-o", "TARGET,SOURCE,FSTYPE,OPTIONS", "-t", ",".join(REAL_FSTYPES)])
    if text is None:
        return None
    found = []
    for item in (json.loads(text or "{}").get("filesystems") or [])[:MOST]:
        entry = {key: item.get(key) for key in ("target", "source", "fstype", "options")}
        try:
            stat = os.statvfs(str(item.get("target")))
            entry["inodes"], entry["inodes_free"] = stat.f_files, stat.f_ffree
        except OSError:
            pass
        found.append(entry)
    return found


def peers(found_mounts: Optional[List[Dict[str, Any]]]) -> Dict[str, Any]:
    """What each network share's server name resolves to here: the peer whose name
    an incident hangs on ("Temporary failure in name resolution" or "no such host")."""
    names = set()
    for entry in found_mounts or []:
        if entry.get("fstype") not in NETWORK_FSTYPES:
            continue
        source = str(entry.get("source") or "")
        host = source.split(":", 1)[0] if ":" in source else source.lstrip("/").split("/", 1)[0]
        host = host.split("@")[-1].strip("[]")
        if host and not re.fullmatch(r"[\d.]+|[0-9a-fA-F:]+", host):
            names.add(host)
    resolved: Dict[str, Any] = {}
    for name in sorted(names)[:MOST]:
        try:
            resolved[name] = sorted({info[4][0] for info in socket.getaddrinfo(name, None)})
        except OSError as exc:
            resolved[name] = f"unresolved: {exc}"
    return resolved


def sockets(proc: Path = Path("/proc")) -> Dict[str, Dict[str, int]]:
    """/proc/net/sockstat as numbers (what ``ss -s`` sums up)."""
    found: Dict[str, Dict[str, int]] = {}
    for line in (_read(proc / "net" / "sockstat") or "").splitlines():
        kind, _, rest = line.partition(":")
        words = rest.split()
        found[kind.strip()] = {words[i]: int(words[i + 1]) for i in range(0, len(words) - 1, 2)
                               if words[i + 1].isdigit()}
    return found


def firewall() -> Dict[str, Any]:
    """nftables' chains, with their hook, policy and rule count, and a digest of the
    whole ruleset (one rule changed shows as another digest)."""
    text = _run(["nft", "-j", "list", "ruleset"])
    if text is None:
        return {"problem": "nft is not installed or could not list the ruleset"}
    chains: Dict[tuple, Dict[str, Any]] = {}
    for item in json.loads(text or "{}").get("nftables") or []:
        if "chain" in item:
            chain = item["chain"]
            chains[(chain.get("family"), chain.get("table"), chain.get("name"))] = {
                "chain": f"{chain.get('family')} {chain.get('table')} {chain.get('name')}",
                "hook": chain.get("hook"), "policy": chain.get("policy"), "rules": 0}
        elif "rule" in item:
            rule = item["rule"]
            key = (rule.get("family"), rule.get("table"), rule.get("chain"))
            if key in chains:
                chains[key]["rules"] += 1
    listed = list(chains.values())
    return {"digest": hashlib.sha256(text.encode()).hexdigest()[:16], "chains": len(listed),
            "rules": sum(c["rules"] for c in listed),
            # Hooked chains first: they are where traffic is accepted or dropped.
            "hooked": [c for c in listed if c["hook"]][:MOST]}


def deleted_open(proc: Path = Path("/proc"), *, largest: int = 10) -> Dict[str, Any]:
    """Files deleted but still held open (what ``lsof +L1`` lists): their space comes
    back only when the process lets go, so "deleted, and df did not move" is one of
    them or a snapshot (support's G4). Each file once, however many hold it."""
    seen: Dict[tuple, Dict[str, Any]] = {}
    unreadable = 0
    for pid in proc.iterdir() if proc.is_dir() else []:
        if not pid.name.isdigit():
            continue
        try:
            fds = list((pid / "fd").iterdir())
        except OSError:
            unreadable += 1
            continue
        for fd in fds:
            try:
                target = os.readlink(fd)
                if not target.endswith(" (deleted)") or not target.startswith("/") or target.startswith(
                        ("/memfd:", "/dev/")):
                    continue
                stat = os.stat(fd)
            except OSError:
                continue
            key = (stat.st_dev, stat.st_ino)
            if key not in seen:
                seen[key] = {"path": target[: -len(" (deleted)")], "bytes": stat.st_size,
                             "process": _read(pid / "comm"), "pid": int(pid.name)}
    files = sorted(seen.values(), key=lambda f: -f["bytes"])
    return {"files": len(files), "bytes": sum(f["bytes"] for f in files), "largest": files[:largest],
            "processes_unreadable": unreadable}


_OFFSET = re.compile(r"^\s*Offset:\s*([+-]?[\d.]+)\s*(ns|us|µs|ms|s|min)\b", re.M)
_UNITS = {"ns": 1e-9, "us": 1e-6, "µs": 1e-6, "ms": 1e-3, "s": 1.0, "min": 60.0}


def _timesyncd_offset(text: Optional[str]) -> Optional[float]:
    """``Offset: +1.234ms`` of ``timedatectl timesync-status``, in seconds."""
    found = _OFFSET.search(text or "")
    return float(found[1]) * _UNITS[found[2]] if found else None


def clock(proc: Path = Path("/proc")) -> Dict[str, Any]:
    """The machine's timezone, chrony's offset and when it booted: what places its log
    lines on another machine's timeline."""
    block: Dict[str, Any] = {}
    zone = _run(["timedatectl", "show", "-p", "Timezone", "--value"])
    block["timezone"] = zone.strip() if zone else None
    block["utc_offset"] = time.strftime("%z")
    # chronyc -c tracking: CSV, the fifth field is how far the system clock is off (s).
    tracking = _run(["chronyc", "-c", "tracking"])
    try:
        block["chrony_offset_seconds"] = float(tracking.split(",")[4]) if tracking else None
    except (IndexError, ValueError):
        block["chrony_offset_seconds"] = None
    # Without chrony (Ubuntu's agents), systemd-timesyncd's last measured offset.
    block["clock_offset_seconds"] = block["chrony_offset_seconds"]
    if block["clock_offset_seconds"] is None:
        block["clock_offset_seconds"] = _timesyncd_offset(_run(["timedatectl", "timesync-status"]))
    for line in (_read(proc / "stat") or "").splitlines():
        if line.startswith("btime "):
            block["boot_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(line.split()[1])))
    return block


def collect() -> Dict[str, Any]:
    """This machine's facts. Never raises."""
    block: Dict[str, Any] = {"version": 1}
    found_mounts = None
    for name, part in (("links", links), ("addresses", addresses), ("routes", routes), ("dns", dns),
                       ("mounts", mounts), ("sockets", sockets), ("firewall", firewall), ("clock", clock),
                       ("deleted_open", deleted_open)):
        try:
            block[name] = part()
        except Exception as exc:  # noqa: BLE001 - a report must not die of this
            block[name] = {"problem": f"could not be read: {exc}"}
        if name == "mounts" and isinstance(block[name], list):
            found_mounts = block[name]
    try:
        block["peers"] = peers(found_mounts)
    except Exception as exc:  # noqa: BLE001
        block["peers"] = {"problem": f"could not be read: {exc}"}
    return block
