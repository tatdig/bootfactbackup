"""Who may reach each restore desk's desktop: the operators' tunnel keys (step 2).

An operator reaches a desk's desktop only through an SSH tunnel, with a key the
desk lets do nothing but forward to its own RDP port (vmbackup-desk-access on
the desk). The keys are issued here, by an administrator in the web interface:

- **Create**: the manager generates an ed25519 pair for one operator on one desk,
  keeps the public half and hands the private half out once; or the administrator
  pastes a public key the operator made. Either way only the public key is stored.
- **Rotate**: a new key for the same operator. The old one keeps working for a
  grace period, cut short by the new key's first use.
- **Revoke**: gone from the desk at the next delivery, which is immediate.

Delivery is the manager's desk-access key, which the desk pins to one command as
root, ``vmbackup-desk-access exchange``: the complete list in on stdin, the
desk's state out (each key's fingerprint and when it was last used). The list
replaces the desk's file as a whole. Until the manager holds a key for a desk it
sends nothing, only reads, so the keys installed by hand during setup stay until
an administrator takes them over by pasting their public halves.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import DeskConfig, SiteConfig
from .errors import BadRequestError, ConflictError, NotFoundError, VmbackupError

#: The desks' last exchange, one file each, next to their scan summaries.
ACCESS_DIR = Path("/var/lib/vmbackup/desks/access")
#: How long a rotated key keeps working when its replacement is never used.
DEFAULT_GRACE_HOURS = 168
MAX_GRACE_HOURS = 30 * 24
OPERATOR = re.compile(r"\A[a-z0-9][a-z0-9._-]{0,39}\Z")
STAMP = "%Y-%m-%dT%H:%M:%SZ"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(when: datetime) -> str:
    return when.strftime(STAMP)


def _parse(stamp: Optional[str]) -> Optional[datetime]:
    if not stamp:
        return None
    try:
        return datetime.strptime(stamp, STAMP).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


# -- keys ----------------------------------------------------------------------


def key_blob(public_key: str) -> bytes:
    """The decoded key of an ``ssh-ed25519 AAAA...`` line, or BadRequestError (the desk checks the same)."""
    parts = str(public_key or "").strip().split()
    if len(parts) < 2 or parts[0] != "ssh-ed25519":
        raise BadRequestError("Only an ssh-ed25519 public key is accepted (a line starting 'ssh-ed25519 AAAA')")
    try:
        blob = base64.b64decode(parts[1], validate=True)
        (n,) = struct.unpack(">I", blob[:4])
        (m,) = struct.unpack(">I", blob[4 + n:8 + n])
    except (ValueError, struct.error):
        raise BadRequestError("That is not a readable ssh-ed25519 public key") from None
    if blob[4:4 + n] != b"ssh-ed25519" or m != 32 or len(blob) != 8 + n + m:
        raise BadRequestError("That is not a well-formed ssh-ed25519 public key")
    return blob


def fingerprint(blob: bytes) -> str:
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def generate_keypair(comment: str) -> Tuple[str, str]:
    """A new ed25519 pair: (private key in OpenSSH format, public key line).

    ssh-keygen writes it to a private directory on tmpfs when there is one, which
    is removed before this returns; the private half exists nowhere after that but
    in the caller's hands."""
    base = "/dev/shm" if os.path.isdir("/dev/shm") else None  # noqa: S108 - mkdtemp: private, 0700
    directory = tempfile.mkdtemp(prefix="vmbackup-deskkey.", dir=base)
    try:
        os.chmod(directory, 0o700)
        path = os.path.join(directory, "key")
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", path],
                       check=True, capture_output=True, timeout=30)
        with open(path) as handle:
            private = handle.read()
        with open(path + ".pub") as handle:
            public = handle.read().strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise VmbackupError(f"Could not generate a key: {exc}") from None
    finally:
        shutil.rmtree(directory, ignore_errors=True)
    return private, public


# -- the record ----------------------------------------------------------------


def status(row: Dict[str, Any], now: Optional[datetime] = None) -> str:
    """active, retiring (rotated, in its grace period), retired or revoked."""
    now = now or _now()
    if row.get("revoked_utc"):
        return "revoked"
    retires = _parse(row.get("retires_utc"))
    if retires is None:
        return "active"
    return "retiring" if retires > now else "retired"


def deliverable(rows: List[Dict[str, Any]], now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """The keys a desk is sent: active and retiring ones."""
    return [r for r in rows if status(r, now) in ("active", "retiring")]


def payload(rows: List[Dict[str, Any]], now: Optional[datetime] = None,
            offsite: Optional[Dict[str, Any]] = None) -> bytes:
    """The key list, and the desk's offsite settings (``None`` takes them away):
    the manager's config is their one source, as it is the keys'."""
    return json.dumps({"keys": [{"id": r["key_id"], "public_key": r["public_key"]}
                                for r in deliverable(rows, now)], "offsite": offsite}).encode()


def _desk(config, desk: str) -> DeskConfig:
    found = (getattr(config, "desks", None) or {}).get(desk)
    if found is None:
        raise NotFoundError(f"No restore desk named '{desk}' is configured")
    if not found.access_id_file:
        raise ConflictError(f"'{desk}' has no access_id_file in its desks entry: tunnel keys are not set up "
                            "there (vmbackup-desk-access-setup on the desk, then the config line)")
    return found


def _new_id(database, desk: str, operator: str, now: datetime) -> str:
    taken = {r["key_id"] for r in database.list_desk_keys(desk)}
    base = f"{operator}-{now.strftime('%Y%m%d')}"
    if base not in taken:
        return base
    n = 2
    while f"{base}-{n}" in taken:
        n += 1
    return f"{base}-{n}"


def _issue(database, desk: str, operator: str, public_key: Optional[str], by: str,
           replaces: Optional[str], now: datetime) -> Tuple[Dict[str, Any], Optional[str]]:
    key_id = _new_id(database, desk, operator, now)
    private = None
    if public_key and public_key.strip():
        line, origin = public_key.strip(), "supplied"
    else:
        private, line = generate_keypair(f"bootfact:{desk}:{key_id}")
        origin = "generated"
    blob = key_blob(line)
    print_ = fingerprint(blob)
    for other in database.list_desk_keys(desk):
        if other["fingerprint"] == print_ and status(other, now) in ("active", "retiring"):
            raise ConflictError(f"That key is already on {desk} as {other['key_id']}")
    row = database.add_desk_key({
        "desk": desk, "key_id": key_id, "operator": operator,
        "public_key": "ssh-ed25519 " + base64.b64encode(blob).decode(), "fingerprint": print_,
        "origin": origin, "created_utc": _stamp(now), "created_by": by, "replaces": replaces,
    })
    return row, private


def _who(by: str) -> str:
    by = str(by or "").strip()
    if not by:
        raise BadRequestError("A key change needs the name of who makes it")
    return by


def create(config, database, desk: str, operator: str, *, by: str, public_key: Optional[str] = None,
           now: Optional[datetime] = None) -> Tuple[Dict[str, Any], Optional[str]]:
    """A new key for one operator on one desk: (the row, the private key when generated here)."""
    _desk(config, desk)
    by = _who(by)
    operator = str(operator or "").strip().lower()
    if not OPERATOR.match(operator):
        raise BadRequestError("The operator's name: lowercase letters, digits, dot, dash or underscore, up to 40")
    return _issue(database, desk, operator, public_key, by, None, now or _now())


def _find(database, desk: str, key_id: str) -> Dict[str, Any]:
    for row in database.list_desk_keys(desk):
        if row["key_id"] == key_id:
            return row
    raise NotFoundError(f"No key '{key_id}' on {desk}")


def rotate(config, database, desk: str, key_id: str, *, by: str, public_key: Optional[str] = None,
           grace_hours: int = DEFAULT_GRACE_HOURS,
           now: Optional[datetime] = None) -> Tuple[Dict[str, Any], Optional[str], Dict[str, Any]]:
    """Replace a key: (the new row, its private key when generated here, the old row)."""
    _desk(config, desk)
    by = _who(by)
    now = now or _now()
    if not 0 <= int(grace_hours) <= MAX_GRACE_HOURS:
        raise BadRequestError(f"The grace period is 0 to {MAX_GRACE_HOURS} hours")
    old = _find(database, desk, key_id)
    state = status(old, now)
    if state != "active":
        raise ConflictError(f"{key_id} is {state}; only an active key can be rotated")
    new, private = _issue(database, desk, old["operator"], public_key, by, key_id, now)
    database.update_desk_key(desk, key_id, retires_utc=_stamp(now + timedelta(hours=int(grace_hours))))
    return new, private, _find(database, desk, key_id)


def revoke(config, database, desk: str, key_id: str, *, by: str, reason: Optional[str] = None,
           now: Optional[datetime] = None) -> Dict[str, Any]:
    _desk(config, desk)
    by = _who(by)
    now = now or _now()
    row = _find(database, desk, key_id)
    if status(row, now) in ("revoked", "retired"):
        raise ConflictError(f"{key_id} is already {status(row, now)}")
    database.update_desk_key(desk, key_id, revoked_utc=_stamp(now), revoked_by=by,
                             revoke_reason=(reason or "").strip() or None)
    return _find(database, desk, key_id)


# -- delivery ------------------------------------------------------------------


def _as_site(desk: DeskConfig) -> SiteConfig:
    return SiteConfig(name=desk.name, host=desk.host, user=desk.access_user, id_file=desk.access_id_file,
                      report_path="exchange", port=desk.port, timeout_seconds=desk.timeout_seconds)


def apply_state(database, desk: str, state: Dict[str, Any], now: Optional[datetime] = None) -> None:
    """The desk's answer: each key's last use; a rotated key retires once its replacement is used."""
    now = now or _now()
    used = {k.get("fingerprint"): k.get("last_used_utc") for k in state.get("keys") or [] if k.get("last_used_utc")}
    rows = database.list_desk_keys(desk)
    for row in rows:
        seen = used.get(row["fingerprint"])
        if seen and seen != row.get("last_used_utc") and (_parse(seen) or now) >= (_parse(row["created_utc"]) or now):
            database.update_desk_key(desk, row["key_id"], last_used_utc=seen)
            row["last_used_utc"] = seen
    by_id = {r["key_id"]: r for r in rows}
    for row in rows:
        old = by_id.get(row.get("replaces") or "")
        if old and row.get("last_used_utc") and status(old, now) == "retiring":
            database.update_desk_key(desk, old["key_id"], retires_utc=_stamp(now))


def deliver(desk: DeskConfig, database, *, out_dir: Path = ACCESS_DIR, run=None,
            now: Optional[datetime] = None, config=None) -> Dict[str, Any]:
    """Send one desk its list (or only read its state, while the manager holds no key for it).

    With the key list goes the desk's offsite settings, from ``config``. A desk
    with no key yet gets neither: until an operator has a key nobody reaches it,
    and an empty send stays the status read that desks of every age understand.
    The outcome is kept as ``<out_dir>/<desk>.json`` for the web interface."""
    from .offsite import desk_settings  # noqa: PLC0415
    from .sites import fetch_report  # noqa: PLC0415

    now = now or _now()
    rows = database.list_desk_keys(desk.name)
    managed = bool(rows)
    offsite = desk_settings(config, desk.mounts) if config is not None else None
    send = payload(rows, now, offsite) if managed else b""
    record: Dict[str, Any] = {"desk": desk.name, "checked_utc": _stamp(now), "managed": managed,
                              "sent": [k["id"] for k in json.loads(send)["keys"]] if managed else None}
    try:
        state = fetch_report(_as_site(desk), run=run, send=send)
    except VmbackupError as exc:
        record.update(ok=False, detail=exc.message)
    else:
        if managed and not state.get("applied"):
            record.update(ok=False, detail="the desk did not apply the list", state=state)
        else:
            apply_state(database, desk.name, state, now)
            rows = database.list_desk_keys(desk.name)
            again = payload(rows, now, offsite) if managed else b""
            if managed and again != send:
                # The answer retired a key (its replacement was used): the list just
                # sent still has it, so the desk gets the shorter one now, not in 15 minutes.
                try:
                    state = fetch_report(_as_site(desk), run=run, send=again)
                except VmbackupError as exc:
                    state = {}
                    record.update(detail_resend=exc.message)
                record["sent"] = [k["id"] for k in json.loads(again)["keys"]]
            expected = {r["fingerprint"] for r in deliverable(rows, now)}
            on_desk = {k.get("fingerprint") for k in state.get("keys") or []}
            record.update(ok=True, state=state, in_step=(on_desk == expected) if managed else None,
                          detail=f"{len(on_desk)} key(s) on the desk")
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    target = Path(out_dir) / f"{desk.name}.json"
    temporary = target.with_suffix(".partial")
    temporary.write_text(json.dumps(record))
    temporary.replace(target)
    return record


def deliver_all(config, database, **kwargs) -> List[Dict[str, Any]]:
    """Every desk with tunnel keys set up; one desk's failure stops none other."""
    return [deliver(d, database, config=config, **kwargs)
            for _, d in sorted((getattr(config, "desks", None) or {}).items()) if d.access_id_file]


def operator_host(desk: DeskConfig, state: Optional[Dict[str, Any]] = None) -> str:
    """Where an operator's launcher tunnels to: the desk's configured address for
    operators (a desk in a container, on its Docker host's port), else the address
    the desk reports for them (a KVM desk on the LAN, from DHCP), else its own host."""
    reported = str((state or {}).get("operator_address") or "")
    return desk.operator_host or reported or desk.host


def overview(config, database, *, out_dir: Path = ACCESS_DIR, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Per desk: its keys with their status, the last exchange, and keys the desk has
    that the manager does not (installed by hand, until taken over)."""
    now = now or _now()
    desks = []
    for name, desk in sorted((getattr(config, "desks", None) or {}).items()):
        rows = database.list_desk_keys(name)
        last: Dict[str, Any] = {}
        try:
            last = json.loads((Path(out_dir) / f"{name}.json").read_text())
        except (OSError, ValueError):
            pass
        known = {r["fingerprint"] for r in rows}
        state = last.get("state") or {}
        desks.append({
            "desk": name, "host": desk.host, "launcher_port": desk.launcher_port,
            "operator_host": operator_host(desk, state), "ssh_port": desk.operator_port,
            "enabled": bool(desk.access_id_file), "managed": bool(rows),
            "host_key": state.get("host_key") or "",
            "keys": [dict(r, status=status(r, now)) for r in rows],
            "last_exchange": {k: last.get(k) for k in ("checked_utc", "ok", "detail", "in_step")} if last else None,
            "unknown_on_desk": [k for k in state.get("keys") or [] if k.get("fingerprint") not in known],
        })
    return {"desks": desks, "default_grace_hours": DEFAULT_GRACE_HOURS}
