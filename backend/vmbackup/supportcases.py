"""Support cases: one names key per case, kept on the manager, so support's
answers read back in your own names.

A bundle replaces names with placeholders (:mod:`vmbackup.supportbundle`), and
support answers in those placeholders: "vmname-3 has not been backed up since
...". A case keeps the key that turns them back, for as long as the case lives:

* **one key per case** - every bundle of the case is redacted from the case's key
  (:meth:`Redactor.from_key`), so ``vmname-3`` is the same machine in all of them,
  and a new name is numbered after the last;
* **incoming** - a reply is kept exactly as received and shown translated
  (:func:`translate`): whole placeholders only, and one the key does not hold is
  left as it is and named, never guessed;
* **outgoing** - what the user writes back goes through the case's key and the
  bundle's leak check before it is copied out (:func:`outgoing`);
* **delete** - a case goes with its key, its bundles and its replies, overwritten
  before they are removed.

The manager holds every real name already (it is where the bundle came from), so
the key on it adds nothing an intruder could not read elsewhere on the machine.

Layout, under the bundles' store (``/var/lib/vmbackup/support``, 0700)::

    cases/<number>/case.json       number, title, opened/closed, bundles, replies
    cases/<number>/names.txt       the case's key (the bundles' format)
    cases/<number>/replies/<n>.txt as received
"""

from __future__ import annotations

import json
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import supportbundle as sb

CASES = "cases"
#: A case's number as support gives it (the e-mail subject's): short and plain.
_NUMBER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
#: A placeholder as a bundle writes one: ``vmname-3``, ``ipaddr-12``. Whole tokens
#: only - ``vmname-1`` is never the start of ``vmname-12`` - and a suffix after a
#: dash stays (``vmname-3-restored`` is vmname-3's restore).
_KINDS = ("vm", "site", "host", "datastore", "user", "image", "pool", "bridge")
_PLACEHOLDER = re.compile(r"(?<![A-Za-z0-9_])((?:" + "|".join(_KINDS) + r")name|ipaddr)-(\d+)(?![0-9A-Za-z_])")


class CaseError(ValueError):
    """A case that does not exist, a number already used, a bundle that does not fit."""


def _now(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _cases(store: Path) -> Path:
    return Path(store) / CASES


def _dir(store: Path, number: str) -> Path:
    if not _NUMBER.match(str(number or "")):
        raise CaseError(f"'{number}' is not a support case number")
    folder = _cases(store) / number
    if not (folder / "case.json").is_file():
        raise CaseError(f"there is no support case {number}")
    return folder


def _read(folder: Path) -> Dict[str, Any]:
    return json.loads((folder / "case.json").read_text(encoding="utf-8"))


def _write(folder: Path, record: Dict[str, Any]) -> None:
    temporary = folder / "case.json.tmp"
    temporary.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.chmod(0o600)
    os.replace(temporary, folder / "case.json")


def _write_key(folder: Path, names: Dict[str, str]) -> None:
    redactor = sb.Redactor()
    redactor.names.update(names)
    path = folder / "names.txt"
    path.write_text(redactor.key_text(), encoding="utf-8")
    path.chmod(0o600)


# --------------------------------------------------------------------------- cases


def open_case(store: Path, number: str, title: str = "", *, now: Optional[datetime] = None) -> Dict[str, Any]:
    """A new case, with an empty key: its first bundle fills it."""
    number = str(number or "").strip()
    if not _NUMBER.match(number):
        raise CaseError("a case number is up to 40 letters, digits, dots, dashes and underscores")
    root = _cases(store)
    root.mkdir(parents=True, exist_ok=True)
    Path(store).chmod(0o700)
    folder = root / number
    if folder.exists():
        raise CaseError(f"support case {number} already exists")
    folder.mkdir(mode=0o700)
    (folder / "replies").mkdir(mode=0o700)
    record = {"number": number, "title": str(title or "").strip()[:200], "opened_utc": _now(now),
              "closed_utc": "", "bundles": [], "replies": []}
    _write(folder, record)
    _write_key(folder, {})
    return record


def list_cases(store: Path) -> List[Dict[str, Any]]:
    out = []
    root = _cases(store)
    for folder in sorted(root.iterdir(), reverse=True) if root.is_dir() else []:
        try:
            record = _read(folder)
        except (OSError, ValueError):
            continue
        out.append(dict(record, names=len(case_key(store, record["number"]))))
    return sorted(out, key=lambda r: r.get("opened_utc", ""), reverse=True)


def read_case(store: Path, number: str) -> Dict[str, Any]:
    record = _read(_dir(store, number))
    return dict(record, names=len(case_key(store, number)))


def case_key(store: Path, number: str) -> Dict[str, str]:
    """The case's key, real name -> placeholder."""
    return sb.read_key(_dir(store, number) / "names.txt")


def close_case(store: Path, number: str, *, reopen: bool = False, now: Optional[datetime] = None) -> Dict[str, Any]:
    folder = _dir(store, number)
    record = _read(folder)
    record["closed_utc"] = "" if reopen else (record.get("closed_utc") or _now(now))
    _write(folder, record)
    return record


def case_bundles(store: Path) -> Dict[str, str]:
    """Every bundle a case holds, bundle id -> case number (kept out of the rotation)."""
    held: Dict[str, str] = {}
    for record in list_cases(store):
        for bundle_id in record.get("bundles") or []:
            held[bundle_id] = record["number"]
    return held


def add_bundle(store: Path, number: str, bundle_id: str) -> Dict[str, Any]:
    """Make a prepared bundle part of a case, and its names part of the case's key.

    A bundle prepared from the case's key (the usual way: Prepare on the case) only
    adds names. One prepared on its own fits only if it calls nothing by another
    case placeholder - otherwise vmname-3 would mean two machines - and is refused.
    """
    folder = _dir(store, number)
    bundle_folder = sb._folder(Path(store), bundle_id)
    held = case_bundles(store)
    if held.get(bundle_id) not in (None, number):
        raise CaseError(f"{bundle_id} belongs to support case {held[bundle_id]}")
    _merge_key(store, number, sb.read_key(sb.key_file(bundle_folder)), what=bundle_id,
               advice="prepare it from the case")
    record = _read(folder)
    if bundle_id not in record["bundles"]:
        record["bundles"].append(bundle_id)
    _write(folder, record)
    return record


def _merge_key(store: Path, number: str, incoming: Dict[str, str], *, what: str, advice: str) -> None:
    """Add ``incoming`` (real -> placeholder) to the case's key, unless it calls a
    name by another placeholder of the case's, or a placeholder means two names."""
    folder = _dir(store, number)
    key = case_key(store, number)
    by_placeholder = {placeholder: real for real, placeholder in key.items()}
    clashes = sorted({f"{p} is {by_placeholder[p]} in the case, {real} in {what}"
                      for real, p in incoming.items() if p in by_placeholder and by_placeholder[p] != real}
                     | {f"{real} is {key[real]} in the case, {p} in {what}"
                        for real, p in incoming.items() if real in key and key[real] != p})
    if clashes:
        raise CaseError(f"{what} does not fit case {number}: its names do not match the case's "
                        f"({'; '.join(clashes[:3])}): {advice}")
    key.update(incoming)
    _write_key(folder, key)


def add_key(store: Path, number: str, text: str, *, label: str = "the host bundle") -> Dict[str, Any]:
    """A names key from elsewhere - a KVM host's own bundle (``--support``, made when
    there was no manager yet) - kept beside the case's, so replies about it read back.

    It is kept apart, not merged: a bundle made before the case numbered its names
    from 1 as well, so its vmname-1 is usually another machine. A reply then shows
    both where they differ (:func:`translate`), and guesses nothing.
    """
    folder = _dir(store, number)
    names: Dict[str, str] = {}
    for line in str(text or "").splitlines():
        if line.strip() and not line.startswith("#"):
            parts = line.split(None, 1)
            if len(parts) == 2 and _PLACEHOLDER.fullmatch(parts[0]):
                names[parts[1].strip()] = parts[0]
    if not names:
        raise CaseError("that is not a names key: no 'placeholder name' lines in it")
    label = " ".join(str(label or "the host bundle").split())[:60] or "the host bundle"
    record = _read(folder)
    keys = record.setdefault("keys", [])
    key_id = max((int(k["id"]) for k in keys), default=0) + 1
    (folder / "keys").mkdir(mode=0o700, exist_ok=True)
    redactor = sb.Redactor()
    redactor.names.update(names)
    path = folder / "keys" / f"{key_id}.txt"
    path.write_text(redactor.key_text(), encoding="utf-8")
    path.chmod(0o600)
    keys.append({"id": key_id, "label": label, "names": len(names), "added_utc": _now()})
    _write(folder, record)
    return {"number": number, "id": key_id, "label": label, "names": len(names)}


def other_keys(store: Path, number: str) -> List[Tuple[str, Dict[str, str]]]:
    """The keys kept beside the case's (``add_key``), as (label, real -> placeholder)."""
    folder = _dir(store, number)
    return [(str(k.get("label") or "another bundle"), sb.read_key(folder / "keys" / f"{int(k['id'])}.txt"))
            for k in _read(folder).get("keys") or []]


# --------------------------------------------------------------------------- replies


def add_reply(store: Path, number: str, text: str, *, source: str = "pasted",
              now: Optional[datetime] = None) -> Dict[str, Any]:
    """Keep a reply from support exactly as it came."""
    folder = _dir(store, number)
    text = str(text or "")
    if not text.strip():
        raise CaseError("the reply is empty")
    record = _read(folder)
    reply_id = max((int(r["id"]) for r in record["replies"]), default=0) + 1
    path = folder / "replies" / f"{reply_id}.txt"
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    entry = {"id": reply_id, "received_utc": _now(now), "source": str(source or "pasted")[:40],
             "bytes": len(text.encode("utf-8"))}
    record["replies"].append(entry)
    _write(folder, record)
    return entry


def read_reply(store: Path, number: str, reply_id: int) -> Dict[str, Any]:
    """A reply as received and as read back in the case's names."""
    folder = _dir(store, number)
    path = folder / "replies" / f"{int(reply_id)}.txt"
    if not path.is_file():
        raise CaseError(f"case {number} has no reply {reply_id}")
    received = path.read_text(encoding="utf-8")
    translated, unknown = translate(received, case_key(store, number), other_keys(store, number))
    return {"id": int(reply_id), "received": received, "translated": translated, "unknown": unknown}


def translate(text: str, key: Dict[str, str],
              others: Sequence[Tuple[str, Dict[str, str]]] = ()) -> Tuple[str, List[str]]:
    """``text`` with every placeholder the key holds replaced by its real name, and
    the placeholders no key holds (left as they are).

    ``others`` are keys kept beside the case's (a host's own bundle): a placeholder
    that means something else there is shown with both, one only they hold is
    replaced and marked - never a silent guess between two machines."""
    real = {placeholder: name for name, placeholder in key.items()}
    elsewhere = [(label, {placeholder: name for name, placeholder in names.items()}) for label, names in others]
    unknown: List[str] = []

    def back(match: "re.Match[str]") -> str:
        placeholder = match.group(0)
        alternatives = [(label, names[placeholder]) for label, names in elsewhere
                        if placeholder in names and names[placeholder] != real.get(placeholder)]
        if placeholder in real:
            if not alternatives:
                return real[placeholder]
            return real[placeholder] + " [or " + ", or ".join(f"{name}, in {label}" for label, name in alternatives) + "]"
        if alternatives:
            first, rest = alternatives[0], alternatives[1:]
            return f"{first[1]} [in {first[0]}" + "".join(f"; or {n}, in {l}" for l, n in rest) + "]"
        if placeholder not in unknown:
            unknown.append(placeholder)
        return placeholder

    return _PLACEHOLDER.sub(back, str(text or "")), unknown


def outgoing(store: Path, number: str, text: str, config=None) -> Dict[str, Any]:
    """What the user writes back, in the case's placeholders, checked like a bundle
    before it is copied out. Only names the case's key knows (and anything in a
    domain it knows, and every IPv4 address) can be hidden: a name the bundles never
    held is the user's to leave out."""
    redactor = sb.Redactor.from_key(case_key(store, number))
    if config is not None:
        sb.add_config_secrets(redactor, config)
    redacted = redactor.text(str(text or ""))
    leaks = redactor.leaks(redacted)
    if leaks:
        raise sb.BundleLeak("not ready to send - still in it: " + "; ".join(sorted(set(leaks))[:10]))
    new = sorted(real for real in redactor.names if real not in case_key(store, number))
    if new:
        # A new address or host in the user's words: the case's key learns it, so the
        # next reply that names it reads back.
        key = case_key(store, number)
        key.update({real: redactor.names[real] for real in new})
        _write_key(_dir(store, number), key)
    return {"text": redacted, "new_names": len(new)}


# --------------------------------------------------------------------------- delete


def _shred(path: Path) -> None:
    """Overwrite a file before removing it (best effort: a journaling or copy-on-write
    filesystem may keep older blocks)."""
    try:
        size = path.stat().st_size
        with open(path, "r+b") as handle:
            handle.write(b"\0" * size)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError:
        pass
    path.unlink(missing_ok=True)


def delete_case(store: Path, number: str) -> Dict[str, Any]:
    """The case, its key, its replies and every bundle it holds (folder, bundle, key)."""
    folder = _dir(store, number)
    record = _read(folder)
    for bundle_id in record.get("bundles") or []:
        try:
            bundle_folder = sb._folder(Path(store), bundle_id)
        except sb.StoreError:
            continue
        key = sb.key_file(bundle_folder)
        if key.is_file():
            _shred(key)
        sb.store_delete(Path(store), bundle_id, case_ok=True)
    for path in sorted(p for p in folder.rglob("*") if p.is_file()):
        _shred(path)
    shutil.rmtree(folder, ignore_errors=True)
    return {"number": number, "bundles": len(record.get("bundles") or []),
            "replies": len(record.get("replies") or [])}
