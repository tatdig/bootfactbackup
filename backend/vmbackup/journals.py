"""Keep three months of every agent's and desk's journal on the manager.

Each machine's journald keeps at most 1 GB (a drop-in written by
vmbackup-agent-init and deploy-workstation); the manager pulls the files journald
has *rotated out* - archived, never written again - before they age out there, and
keeps them zstd-compressed for ``keep_days``. An incident on a machine that has
since been rebooted, rebuilt or lost can then still be traced (decided
2026-10-14, after tracing ACME-PVE's Proxmox node outage needed the agent's log
from before its reboot).

The machines are listed in the configuration (``journals.hosts``): the list is
the allow-list. Read a pulled file with
``zstdcat FILE.journal.zst > /tmp/x.journal && journalctl --file /tmp/x.journal``.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

#: An archived journal file as ``find -printf '%P'`` names it under
#: /var/log/journal: the machine id, then a rotated file (``system@...journal``).
#: Anything else is ignored - the name is passed back to the remote side, so it
#: must not be able to carry anything but a file name.
_ARCHIVED = re.compile(r"^[0-9a-f]{32}/[A-Za-z0-9._-]+@[A-Za-z0-9._:-]+\.journal$")

#: The journal key's forced command on each machine (deploy/journals/vmbackup-journal-share)
#: takes these two words and nothing else; it reads through the systemd-journal group.
LIST_COMMAND = "list"


def _ssh(key: str, target: str, command: str) -> List[str]:
    return ["ssh", "-i", key, "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", target, command]


def remote_archived(target: str, key: str, run=subprocess.run) -> List[Dict[str, Any]]:
    """The archived journal files a machine holds: path, size, mtime."""
    done = run(_ssh(key, target, LIST_COMMAND), capture_output=True, text=True, timeout=120)
    if done.returncode != 0:
        raise RuntimeError((done.stderr or done.stdout).strip()[-300:] or f"ssh exited {done.returncode}")
    files = []
    for line in done.stdout.splitlines():
        parts = line.split()
        if len(parts) != 3 or not _ARCHIVED.match(parts[0]):
            continue
        try:
            files.append({"path": parts[0], "bytes": int(parts[1]), "mtime": float(parts[2])})
        except ValueError:
            continue
    return files


def pull_host(name: str, target: str, key: str, out_dir: Path, *, run=subprocess.run,
              popen: Callable = subprocess.Popen, keep_days: Optional[int] = None,
              now: Optional[float] = None) -> Dict[str, Any]:
    """Fetch the archived files not yet kept, compressed; returns what happened.

    A file already past ``keep_days`` is not fetched: the prune would delete it
    again, and the next pull fetch it again (docker01.lab held 2.6 GB of such files,
    2026-10-16, which an hourly pull would have copied every hour).
    """
    host_dir = Path(out_dir) / name
    pulled, skipped, problems = 0, 0, []
    cutoff = ((time.time() if now is None else now) - keep_days * 86400) if keep_days else None
    for entry in remote_archived(target, key, run=run):
        if cutoff is not None and entry["mtime"] < cutoff:
            continue
        local = host_dir / (entry["path"] + ".zst")
        if local.is_file():
            skipped += 1
            continue
        local.parent.mkdir(parents=True, exist_ok=True)
        partial = local.with_suffix(".zst.partial")
        with open(partial, "wb") as sink:
            reader = popen(_ssh(key, target, f"cat {entry['path']}"),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            zstd = popen(["zstd", "-q", "-6", "-c"], stdin=reader.stdout, stdout=sink)
            reader.stdout.close()
            zstd_code = zstd.wait()
            reader_code = reader.wait()
        if reader_code != 0 or zstd_code != 0:
            partial.unlink(missing_ok=True)
            problems.append(f"{entry['path']}: copy failed (ssh {reader_code}, zstd {zstd_code})")
            continue
        partial.replace(local)
        os.utime(local, (entry["mtime"], entry["mtime"]))   # its age is the journal's, not the pull's
        pulled += 1
    return {"host": name, "pulled": pulled, "kept_already": skipped, "problems": problems}


def prune(out_dir: Path, keep_days: int, now: Optional[float] = None) -> int:
    """Delete pulled files older than ``keep_days``; returns how many."""
    cutoff = (time.time() if now is None else now) - keep_days * 86400
    removed = 0
    for path in Path(out_dir).glob("*/*/*.journal.zst"):
        if path.stat().st_mtime < cutoff:
            path.unlink()
            removed += 1
    return removed


def pull_all(hosts: Dict[str, str], key: str, out_dir: Path, keep_days: int, *, run=subprocess.run,
             popen: Callable = subprocess.Popen, log=print) -> List[Dict[str, Any]]:
    """Every configured machine, one failure stopping no other; then the prune."""
    outcomes = []
    for name, target in sorted(hosts.items()):
        try:
            outcome = pull_host(name, target, key, out_dir, run=run, popen=popen, keep_days=keep_days)
        except Exception as exc:  # noqa: BLE001 - one machine must not stop the others
            outcome = {"host": name, "pulled": 0, "kept_already": 0, "problems": [str(exc)[:300]]}
        log(f"journals {name}: {outcome['pulled']} pulled, {outcome['kept_already']} already kept"
            + (f"; {'; '.join(outcome['problems'])}" if outcome["problems"] else ""))
        outcomes.append(outcome)
    removed = prune(out_dir, keep_days)
    if removed:
        log(f"journals: {removed} file(s) older than {keep_days} days removed")
    return outcomes


__all__ = ["prune", "pull_all", "pull_host", "remote_archived"]
