"""A site repository's directories, closed to everyone but the agent.

The backups hold the machines' secrets: password hashes, private keys, a
Proxmox node's configuration database, whole disks. On the NAS every file is
owned by the user each agent's root is mapped to (65534 here), and so are the
directories; the restore desk's root is mapped to the same user, its ordinary
users are not. A directory at 0700 therefore admits the agent and the desk's
tools (which run as root) and nobody else, whatever mode a file inside has.

Only the directories the agent alone writes are closed: ``repository``,
``staging`` and a windows agent's ``luns``. The hand-over directories a Proxmox
node writes into itself (``dump``, ``bootfact``, ``import``) are left as they
are: the node writes as its own mapped user, and nothing stays there.

:func:`secure` runs at every report (every 15 minutes), so the state heals
itself after a manual ``mkdir`` or a restored dataset.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Dict, List

PRIVATE = ("repository", "staging", "luns")
MODE = 0o700


def secure(root: Path) -> Dict[str, object]:
    """Close the agent-only directories under ``root``; say what was changed and what is open."""
    changed: List[str] = []
    problems: List[str] = []
    for name in PRIVATE:
        path = Path(root) / name
        try:
            current = stat.S_IMODE(path.stat().st_mode)
        except FileNotFoundError:
            continue
        except OSError as exc:
            problems.append(f"{path}: {exc}")
            continue
        if current != MODE:
            try:
                os.chmod(path, MODE)
                changed.append(f"{path} {oct(current)} -> {oct(MODE)}")
            except OSError as exc:
                problems.append(f"{path} is {oct(current)} and could not be closed: {exc}")
    return {"private": not problems, "changed": changed, "problems": problems}


__all__ = ["MODE", "PRIVATE", "secure"]
