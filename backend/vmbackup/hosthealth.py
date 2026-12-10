"""The agent machine's own health, carried in its report (TODO P11).

Every other part of a report is about what the agent backs up; nothing said
whether the machine doing it is well. A sealed agent cannot be given a Zabbix
agent without widening what a signed update may install, and the manager
already fetches each report every 15 minutes — so the machine describes itself
there, and the manager judges it like every other section:

* its own filesystems (``/``, and ``/var``, ``/boot``, ``/tmp`` when they are
  separate): a full root disk stops the journal, the job runner and the report;
* memory available, swap, load against its CPUs;
* systemd units in the *failed* state — the timers that run captures, scrubs
  and reports are units, and a failed one is a backup that silently stops;
* whether the clock is synchronised: run stamps, retention and certificate
  checks all assume it is;
* uptime and whether the OS asks for a reboot, for the record (not alarms);
* its network, name resolution, mounts and firewall (``facts``,
  :mod:`vmbackup.hostfacts`), for a support bundle, never judged.

:func:`collect` runs on the agent and never raises. :func:`assess` runs on the
manager. An agent older than this section says nothing, and nothing is *not
checked* — never "fine" and never a fault.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

#: Filesystems looked at besides ``/``, each only when it is a separate one.
MOUNTS = ("/", "/var", "/boot", "/tmp")  # noqa: S108 - filesystems looked at, nothing written

#: Below this share free, a filesystem is a problem. A share, not a size: an
#: absolute floor that suits a 20 GiB root flags a 1 GiB /boot that is half empty.
FREE_MIN_PERCENT = 10.0

#: Memory available (``MemAvailable``) below this share of the total is a problem.
MEM_MIN_PERCENT = 5.0

#: How long a clock may be unsynchronised after boot before it counts: chrony
#: or timesyncd needs a moment, and a fresh boot is not a fault.
CLOCK_GRACE_SECONDS = 15 * 60


def _run(argv: List[str], timeout: int = 10) -> str:
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout if done.returncode == 0 else ""


def _filesystems() -> List[Dict[str, Any]]:
    seen, found = set(), []
    for path in MOUNTS:
        try:
            device = os.stat(path).st_dev
            usage = shutil.disk_usage(path)
        except OSError:
            continue
        if device in seen:
            continue
        seen.add(device)
        found.append({"path": path, "total_bytes": usage.total, "free_bytes": usage.free})
    return found


def _meminfo(text: str) -> Dict[str, int]:
    values = {}
    for line in text.splitlines():
        name, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            values[name.strip()] = int(parts[0]) * 1024
    return values


def _failed_units() -> Optional[List[str]]:
    if shutil.which("systemctl") is None:
        return None
    text = _run(["systemctl", "list-units", "--failed", "--plain", "--no-legend", "--no-pager"])
    return sorted({line.split()[0] for line in text.splitlines() if line.split()})


def _clock_synced() -> Optional[bool]:
    if shutil.which("timedatectl") is None:
        return None
    value = _run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"]).strip().lower()
    return {"yes": True, "no": False}.get(value)


def collect(*, proc: Path = Path("/proc"), reboot_flag: Path = Path("/var/run/reboot-required")) -> Dict[str, Any]:
    """This machine, as the report carries it. Never raises: a part that cannot be
    read is left out, and the rest still goes."""
    block: Dict[str, Any] = {"version": 1}
    try:
        block["filesystems"] = _filesystems()
    except Exception:  # noqa: BLE001 - a report must not die of this
        pass
    try:
        memory = _meminfo((proc / "meminfo").read_text())
        block["memory"] = {"total_bytes": memory.get("MemTotal", 0),
                           "available_bytes": memory.get("MemAvailable", 0),
                           "swap_total_bytes": memory.get("SwapTotal", 0),
                           "swap_free_bytes": memory.get("SwapFree", 0)}
    except (OSError, ValueError):
        pass
    try:
        block["load"] = [float(x) for x in (proc / "loadavg").read_text().split()[:3]]
        block["cpus"] = os.cpu_count() or 0
    except (OSError, ValueError):
        pass
    try:
        block["uptime_seconds"] = int(float((proc / "uptime").read_text().split()[0]))
    except (OSError, ValueError, IndexError):
        pass
    try:
        block["failed_units"] = _failed_units()
        block["clock_synced"] = _clock_synced()
    except Exception:  # noqa: BLE001
        pass
    block["reboot_required"] = reboot_flag.exists()
    # Its network, name resolution, mounts and firewall, for a support bundle; never
    # judged here (vmbackup.hostfacts, support's G2).
    try:
        from . import hostfacts  # noqa: PLC0415

        block["facts"] = hostfacts.collect()
    except Exception as exc:  # noqa: BLE001
        block["facts"] = {"problem": f"could not be read: {exc}"}
    block["collected_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return block


def from_report(report: Any) -> Optional[Dict[str, Any]]:
    """The ``host`` section of a parsed report, or ``None`` when it has none."""
    block = report.get("host") if isinstance(report, dict) else None
    return block if isinstance(block, dict) else None


def _size(value: float) -> str:
    return f"{value / 2**30:.1f} GiB"


def assess(block: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The manager's verdict on one agent machine.

    ``checked`` is False when the agent did not say (older code); ``problem`` is
    one sentence, empty when nothing is wrong. The figures beside it are what a
    graph wants: the fullest filesystem's free share, memory available, uptime.
    """
    if not isinstance(block, dict):
        return {"checked": False, "problem": "", "fs_free_percent": -1.0,
                "mem_available_percent": -1.0, "uptime_seconds": -1, "reboot_required": False}
    problems: List[str] = []
    lowest = None
    for fs in block.get("filesystems") or []:
        try:
            total, free = int(fs.get("total_bytes") or 0), int(fs.get("free_bytes") or 0)
        except (TypeError, ValueError):
            continue
        if total <= 0:
            continue
        share = 100.0 * free / total
        lowest = share if lowest is None else min(lowest, share)
        if share < FREE_MIN_PERCENT:
            problems.append(f"{fs.get('path')} has {_size(free)} free of {_size(total)} ({share:.0f}%)")
    memory = block.get("memory") if isinstance(block.get("memory"), dict) else {}
    mem_share = -1.0
    if int(memory.get("total_bytes") or 0) > 0:
        mem_share = 100.0 * int(memory.get("available_bytes") or 0) / int(memory["total_bytes"])
        if mem_share < MEM_MIN_PERCENT:
            problems.append(f"only {mem_share:.0f}% of memory is available "
                            f"({_size(int(memory.get('available_bytes') or 0))})")
    failed = block.get("failed_units")
    if isinstance(failed, list) and failed:
        shown = ", ".join(str(unit) for unit in failed[:5])
        problems.append(f"failed unit(s): {shown}" + (f" (+{len(failed) - 5} more)" if len(failed) > 5 else ""))
    try:
        uptime = int(block.get("uptime_seconds"))
    except (TypeError, ValueError):
        uptime = -1
    if block.get("clock_synced") is False and (uptime < 0 or uptime > CLOCK_GRACE_SECONDS):
        problems.append("its clock is not synchronised")
    return {"checked": True, "problem": "; ".join(problems),
            "fs_free_percent": round(lowest, 1) if lowest is not None else -1.0,
            "mem_available_percent": round(mem_share, 1),
            "uptime_seconds": uptime,
            "reboot_required": bool(block.get("reboot_required"))}


__all__ = ["CLOCK_GRACE_SECONDS", "FREE_MIN_PERCENT", "MEM_MIN_PERCENT",
           "assess", "collect", "from_report"]
