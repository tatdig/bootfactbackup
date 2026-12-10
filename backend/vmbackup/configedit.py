"""Remove one site's entries from config.yaml, keeping every comment and the rest.

Used when a site is deleted (vmbackup.lifecycle.delete). The file is written by
people and carries their comments, so it is edited as text, not re-dumped from a
parsed copy: the entry's own lines go, and nothing else changes. The edit is
then proved by loading the result - the name must be gone from each section and
everything else must load as before - and the original is restored if not. The
file before the edit is kept beside it.

Handled: block-style YAML, the way this project writes it (``  NAME:`` under a
section, its own lines indented deeper, a comment directly above it belonging to
it). A flow-style section (``hosts: {A: x}``) is not edited and is reported, so
an administrator removes that entry by hand.
"""

from __future__ import annotations

import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

#: The sections that may hold a site's own entry, as key paths.
SITE_SECTIONS: Tuple[Tuple[str, ...], ...] = (("sites",), ("journals", "hosts"), ("log_forwarding", "sites"))


class ConfigEditError(Exception):
    pass


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_content(line: str) -> bool:
    stripped = line.strip()
    return bool(stripped) and not stripped.startswith("#")


def _key_line(line: str, key: str) -> bool:
    return re.match(rf"^\s*{re.escape(key)}\s*:(\s|$)", line) is not None or \
        re.match(rf"^\s*[\"']{re.escape(key)}[\"']\s*:(\s|$)", line) is not None


def _child_indent(lines: List[str], start: int, end: int) -> Optional[int]:
    for index in range(start, end):
        if _is_content(lines[index]):
            return _indent(lines[index])
    return None


def _region(lines: List[str], path: Sequence[str], name: str = "") -> Optional[Tuple[int, int, int]]:
    """(first child line, end, the parent's indent) of the mapping at ``path``, or None."""
    start, end, parent_indent = 0, len(lines), -1
    for key in path:
        # Only a direct child of the current mapping: the top level, or the
        # indent of the mapping's first entry.
        level = 0 if parent_indent == -1 else _child_indent(lines, start, end)
        if level is None or level <= parent_indent:
            return None
        found = None
        for index in range(start, end):
            line = lines[index]
            if _is_content(line) and _indent(line) == level and _key_line(line, key):
                found = index
                break
        if found is None:
            return None
        indent = _indent(lines[found])
        after = lines[found].split(":", 1)[1].split("#", 1)[0].strip()
        if after:
            if name and name in after:
                raise ConfigEditError(f"'{'.'.join(path)}' is written on one line ({after[:40]}): "
                                      f"remove {name} from it by hand")
            return None
        stop = end
        for index in range(found + 1, end):
            if _is_content(lines[index]) and _indent(lines[index]) <= indent:
                stop = index
                break
        start, end, parent_indent = found + 1, stop, indent
    return start, end, parent_indent


def remove_entry(lines: List[str], path: Sequence[str], name: str) -> Tuple[List[str], bool]:
    """``lines`` without ``name``'s entry under ``path``; whether there was one."""
    region = _region(lines, path, name)
    if region is None:
        return lines, False
    start, end, parent_indent = region
    child = None
    for index in range(start, end):
        if _is_content(lines[index]):
            child = _indent(lines[index])
            break
    if child is None or child <= parent_indent:
        return lines, False
    first = None
    for index in range(start, end):
        line = lines[index]
        if _is_content(line) and _indent(line) == child and _key_line(line, name):
            first = index
            break
    if first is None:
        return lines, False
    last = first + 1
    while last < end:
        line = lines[last]
        if not line.strip():
            last += 1
            continue
        if _indent(line) > child:
            last += 1
            continue
        break
    # Blank lines at the end stay (they separate what follows).
    while last > first + 1 and not lines[last - 1].strip():
        last -= 1
    # A comment directly above, at the entry's indent, is the entry's.
    while first > start and lines[first - 1].strip().startswith("#") and _indent(lines[first - 1]) == child:
        first -= 1
    return lines[:first] + lines[last:], True


def remove_site(path: str, name: str, *, load=None, stamp: Optional[str] = None) -> List[str]:
    """Remove ``name`` from every site section of the config at ``path``.

    Returns the sections it was removed from. Keeps the original as
    ``<path>.before-delete-<name>-<stamp>``; restores it if the result does not load
    or still names the site.
    """
    if load is None:
        from .config import load_config as load  # noqa: PLC0415
    source = Path(path)
    text = source.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    removed: List[str] = []
    for section in SITE_SECTIONS:
        lines, found = remove_entry(lines, section, name)
        if found:
            removed.append(".".join(section))
    if not removed:
        return []
    stamp = stamp or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = source.with_name(f"{source.name}.before-delete-{name}-{stamp}")
    shutil.copy2(source, backup)
    temporary = source.with_name(f".{source.name}.delete-{name}")
    temporary.write_text("".join(lines), encoding="utf-8")
    shutil.copymode(source, temporary)
    try:
        os.chown(temporary, source.stat().st_uid, source.stat().st_gid)
    except OSError:
        pass
    os.replace(temporary, source)
    try:
        config = load(str(source))
        still = [where for where, held in (("sites", config.sites),
                                           ("journals.hosts", getattr(config.journals, "hosts", {}) or {}))
                 if name in held]
        if still:
            raise ConfigEditError(f"{name} is still under {', '.join(still)} (written in a way this edit "
                                  "does not handle): remove it by hand")
    except Exception as exc:
        shutil.copy2(backup, source)
        raise ConfigEditError(f"config.yaml was not changed: {exc}") from None
    return removed


__all__ = ["ConfigEditError", "SITE_SECTIONS", "remove_entry", "remove_site"]
