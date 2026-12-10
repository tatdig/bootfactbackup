"""An agent's pause: its site is frozen on the manager (vmbackup.lifecycle).

The manager stops everything it does with a frozen site, but an agent also works
on its own timers: the local capture schedule (site-schedule.py), the integrity
sweep (``site-jobs.py scrub``) and the boot check (site-bootcheck.py). A
``pause`` job writes one file, ``paused.json`` in the agent's state directory;
each of those entry points reads it first and, while it is there, does nothing
and says why. The job runner refuses every job but ``resume``, which removes it.

Kept running on purpose: the job runner (it must hear the resume) and the
report (it says the agent is paused, so the manager can show it took effect).
The file is the whole state, so a reboot keeps the pause, and an administrator
on the machine can see it with ``cat``.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional, Union

PAUSE_FILE = "paused.json"
DEFAULT_STATE_DIR = "/var/lib/vmbackup"


def _path(state_dir: Union[str, Path]) -> Path:
    return Path(state_dir) / PAUSE_FILE


def read(state_dir: Union[str, Path] = DEFAULT_STATE_DIR) -> Optional[Dict[str, Any]]:
    """The pause in force, or None. An unreadable file still counts as a pause:
    a timer that cannot tell must not go ahead and work."""
    path = _path(state_dir)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"since_utc": "", "job": "", "reason": "", "unreadable": True}
    return data if isinstance(data, dict) else {"since_utc": "", "job": "", "reason": "", "unreadable": True}


def pause(state_dir: Union[str, Path], *, job: str, reason: str, manager: str, now: str) -> Dict[str, Any]:
    """Write the pause (atomically). Pausing a paused agent keeps the first one."""
    held = read(state_dir)
    if held is not None and not held.get("unreadable"):
        return held
    record = {"since_utc": now, "job": job, "reason": reason, "manager": manager}
    directory = Path(state_dir)
    directory.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=str(directory), prefix=".paused.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump(record, out, sort_keys=True)
            out.write("\n")
        os.chmod(temporary, 0o644)
        os.replace(temporary, _path(state_dir))
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return record


def resume(state_dir: Union[str, Path] = DEFAULT_STATE_DIR) -> Optional[Dict[str, Any]]:
    """Remove the pause; returns what it was, or None if there was none."""
    held = read(state_dir)
    _path(state_dir).unlink(missing_ok=True)
    return held


def describe(held: Dict[str, Any]) -> str:
    """One line for a log or a refusal."""
    if held.get("unreadable"):
        return f"paused ({PAUSE_FILE} is unreadable; a resume job removes it)"
    reason = str(held.get("reason") or "").strip()
    return (f"paused since {held.get('since_utc') or '?'} by job {str(held.get('job') or '?')[:12]}"
            + (f" ({reason})" if reason else "") + ": its site is frozen on the manager")


__all__ = ["DEFAULT_STATE_DIR", "PAUSE_FILE", "describe", "pause", "read", "resume"]
