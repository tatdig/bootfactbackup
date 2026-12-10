"""Follow a VM renamed on its hypervisor (TODO P28): the agent's half.

A VM's runs live in ``<root>/repository/<vm_folder(name)>`` and each run's
manifest records the name (``vm``) and the hypervisor's stable ID (``vm_id``: the
vSphere MoRef, the Hyper-V VM Id, the libvirt UUID). Renamed on the hypervisor,
the VM keeps its ID and loses its name, so every capture by the new name would
start again from a full in a new folder while the old one sat unpruned.

Following the rename moves the folder to the new name's and rewrites ``vm`` in
each run's manifest. Nothing else changes: images keep their file names (a chain
links runs by bare image name), so every chain, every change-tracking base (CBT
changeIds and RCT reference IDs are in the runs) and every boot verdict (kept in
the folder) carries on, and the next capture is an incremental. The per-VM
retention and on-demand entries, which are keyed by folder, move with it.

What makes it safe to run unattended:

* **The hypervisor is asked again, now.** The manager's evidence is a report up
  to fifteen minutes old; the move happens only if the live listing has the
  recorded ID under the new name and nothing under the old one.
* **The runs must be that VM's.** The newest manifest's ``vm_id`` has to be the
  one the job names.
* **Two histories are never joined.** If the new name already has backups (it
  was captured under that name in between), nothing is moved.
* **It can be run again.** Interrupted after the folder moved, a second run finds
  the folder under the new name and finishes the manifests.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from .util import vm_dir, vm_folder


class RenameError(Exception):
    """The rename was refused; the message says why, in the operator's terms."""


def _manifests(folder: Path) -> List[Path]:
    return sorted(folder.glob("*/manifest.json"))


def _read(path: Path) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _newest_id(folder: Path) -> str:
    """The ``vm_id`` the newest readable run recorded."""
    for path in reversed(_manifests(folder)):
        data = _read(path)
        if data is not None and str(data.get("vm_id") or ""):
            return str(data["vm_id"])
    return ""


def _write_json(path: Path, data: Dict[str, Any]) -> None:
    """Replace ``path`` atomically, keeping its permissions."""
    tmp = path.with_name(path.name + ".rename-tmp")
    mode = path.stat().st_mode & 0o7777 if path.exists() else 0o644
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def _move_key(path: Path, old: str, new: str) -> bool:
    """Move ``old`` to ``new`` in a JSON object file keyed by folder; True when moved."""
    data = _read(path) if path.exists() else None
    if not data or old not in data or new in data:
        return False
    data[new] = data.pop(old)
    _write_json(path, data)
    return True


def check_listing(listing: Dict[str, Any], *, old: str, new: str, vm_id: str) -> None:
    """Refuse unless the hypervisor, asked now, calls ``vm_id`` ``new`` and has no ``old``."""
    if not isinstance(listing, dict) or listing.get("error"):
        raise RenameError("the hypervisor could not be listed just now "
                          f"({(listing or {}).get('error') or 'no listing'}); nothing was moved")
    vms = [vm for vm in listing.get("vms") or [] if isinstance(vm, dict)]
    if any(str(vm.get("name") or "") == old for vm in vms):
        raise RenameError(f"the hypervisor still has a VM called '{old}'; nothing was moved")
    named = [str(vm.get("name") or "") for vm in vms if str(vm.get("id") or "") == vm_id]
    if named != [new]:
        now = f"'{named[0]}'" if named else "nothing"
        raise RenameError(f"the hypervisor calls {vm_id} {now}, not '{new}'; nothing was moved")


def follow(root: Path, *, old: str, new: str, vm_id: str,
           listing: Optional[Callable[[], Dict[str, Any]]] = None,
           retention_path: Optional[Path] = None,
           on_demand_path: Optional[Path] = None) -> Dict[str, Any]:
    """Move ``old``'s runs to ``new``. Returns what was done; raises RenameError."""
    from . import chains  # noqa: PLC0415

    root = Path(root)
    source, target = vm_dir(root, old), vm_dir(root, new)
    old_folder, new_folder = vm_folder(old), vm_folder(new)
    if source == target:
        raise RenameError(f"'{old}' and '{new}' share the folder {new_folder}; nothing to move")

    resumed = False
    if source.is_dir():
        if target.exists():
            raise RenameError(
                f"'{new}' already has backups here ({target}); joining two histories "
                "is not done automatically, so nothing was moved")
        held = _newest_id(source)
        if held != vm_id:
            raise RenameError(f"the runs under '{old}' recorded {held or 'no ID'}, not {vm_id}; "
                              "nothing was moved")
        if listing is not None:
            check_listing(listing(), old=old, new=new, vm_id=vm_id)
        os.rename(source, target)
    elif target.is_dir() and any((_read(p) or {}).get("vm") == old for p in _manifests(target)):
        # An earlier run of this job moved the folder and stopped: finish it.
        if _newest_id(target) != vm_id:
            raise RenameError(f"the runs under '{new}' are not {vm_id}'s; nothing was changed")
        resumed = True
    else:
        raise RenameError(f"nothing is held under '{old}' ({source} does not exist)")

    rewritten = 0
    for path in _manifests(target):
        data = _read(path)
        if data is None or data.get("vm") != old:
            continue
        data["vm"] = new
        _write_json(path, data)
        rewritten += 1

    moved = []
    if _move_key(Path(retention_path or chains.RETENTION), old_folder, new_folder):
        moved.append("retention")
    if _move_key(Path(on_demand_path or chains.ON_DEMAND), old_folder, new_folder):
        moved.append("on-demand windows")
    return {"old": old, "new": new, "vm_id": vm_id, "from": str(source), "to": str(target),
            "runs": len(_manifests(target)), "rewritten": rewritten, "moved": moved,
            "resumed": resumed}


def describe(done: Dict[str, Any]) -> str:
    """The job's evidence line."""
    extra = f"; moved its {' and '.join(done['moved'])}" if done.get("moved") else ""
    again = " (finishing an interrupted rename)" if done.get("resumed") else ""
    return (f"'{done['old']}' is now '{done['new']}'{again}: {done['runs']} run(s) under "
            f"{done['to']}, {done['rewritten']} manifest(s) renamed{extra}; the chain is "
            "intact, so the next capture is an incremental")


__all__: Iterable[str] = ["RenameError", "check_listing", "describe", "follow"]
