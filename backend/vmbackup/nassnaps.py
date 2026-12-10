"""Snapshots on every backup dataset, and an alarm when one is missing or old.

A backup share is mounted read-write by its agent, so a taken-over agent - or a
mistaken delete of the whole tree - can delete or encrypt every run
on it. A ZFS snapshot taken by the NAS itself cannot be removed by an NFS client:
anything lost from the share is recoverable for the snapshot's lifetime. That
protection exists only while the NAS keeps taking them, and a snapshot task that
stops does so silently. This watches it.

Once an hour, for each NAS in ``nas_snapshots.hosts`` (config.yaml), the manager
asks - over HTTPS with the NAS's certificate pinned (or proved by the CA in
``ca_file``, for a certificate renewed automatically), with the API key of a
**read-only** user - two things:

* its periodic snapshot tasks (``pool.snapshottask``): which cover each watched
  dataset, whether enabled, when each last ran and whether that run failed;
* the snapshots that exist for each watched dataset (``zfs.snapshot``): how
  many, and the newest.

A dataset is a problem when no enabled task covers it, its task's last run failed,
its newest snapshot is older than ``max_age_hours`` (26 by default: a daily task
plus slack), or it has none. A NAS that cannot be asked is reported as *not
checked*, never as "no problem". The result is kept in the database like the VM
snapshot audit, and /monitor, the digest and the Storage page read it.

The NAS is asked over TrueNAS SCALE 25.04's WebSocket API (JSON-RPC 2.0): its REST
API refuses a read-only user's key outright. Everything that talks to the NAS is
the :class:`NasClient` below and nothing else.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import socket
import ssl
import struct
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from .config import Config, NasHost
from .db import Database
from .logging_setup import LoggerLike, NullLogger
from .tlspin import PinError
from .util import age_seconds, utcnow_iso

SETTING = "nas.snapshots"
SCAN_SECONDS = 3600
FIRST_SCAN_DELAY_SECONDS = 90
#: A last good check older than this is stale: "not checked", not "fine".
STALE_SECONDS = 3 * SCAN_SECONDS
HOUR = 3600


class NasError(RuntimeError):
    """A NAS could not be asked, said in words."""


class NasClient:
    """The one place that talks to a NAS: its certificate pinned (or, with
    ``ca_file``, issued by that CA for its name), logged in with the read-only
    user's API key, read-only calls only.

    TrueNAS's JSON-RPC 2.0 over a WebSocket (``wss://<NAS>/api/current``). Its REST
    API (``/api/v2.0``) answers 403 to every request made with a key that is not a
    full administrator's, ``core/ping`` included (TrueNAS 25.04.2.6, both NAS,
    measured 2026-11-08); the same key reads over the WebSocket. The standard
    library has no WebSocket client, and the little needed is here: one connection,
    text frames, a reply matched by its id.
    """

    PATH = "/api/current"
    #: A reply larger than this is refused rather than read into memory.
    MAX_MESSAGE = 64 * 2**20

    def __init__(self, host: NasHost, *, connect: Optional[Callable[..., Any]] = None, timeout: float = 20.0):
        self.host = host
        self.timeout = timeout
        #: (hostname, port, fingerprint, timeout) -> a connected socket; pinned TLS when not given.
        self._connect = connect
        self._sock: Any = None
        self._next_id = 0

    def _key(self) -> str:
        try:
            key = open(self.host.key_file, encoding="utf-8").read().strip()
        except OSError as exc:
            raise NasError(f"its API key cannot be read ({self.host.key_file}: {exc.strerror})") from None
        if not key:
            raise NasError(f"its API key file {self.host.key_file} is empty")
        return key

    def call(self, method: str, params: Optional[List[Any]] = None) -> Any:
        """One JSON-RPC call; logs in first on a new connection."""
        try:
            if self._sock is None:
                self._open()
            return self._request(method, list(params or []))
        except NasError:
            self.close()
            raise
        except ssl.SSLCertVerificationError as exc:
            self.close()
            if self.host.ca_file:
                raise NasError(f"its certificate is not one {self.host.ca_file} issued for its name "
                               f"({exc.verify_message})") from None
            raise NasError("its certificate is not the pinned one") from None
        except (OSError, EOFError) as exc:
            self.close()
            if isinstance(exc, PinError):
                raise NasError(f"its certificate is not the pinned one ({exc})") from None
            raise NasError(f"it could not be reached ({getattr(exc, 'reason', None) or exc})") from None

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def __enter__(self) -> "NasClient":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    # -- the connection -----------------------------------------------------

    def _open(self) -> None:
        key = self._key()  # before connecting: no key, no connection
        where = urllib.parse.urlsplit(self.host.url)
        hostname, port = where.hostname or "", where.port or 443
        if self._connect is not None:
            self._sock = self._connect(hostname, port, self.host.fingerprint, self.timeout)
        else:
            from .tlspin import ca_context, pinned_context  # noqa: PLC0415

            if self.host.ca_file:
                try:
                    context = ca_context(self.host.ca_file)
                except (OSError, ssl.SSLError) as exc:
                    raise NasError(f"its CA file {self.host.ca_file} cannot be read "
                                   f"({getattr(exc, 'strerror', None) or exc})") from None
            else:
                context = pinned_context(hostname, port, self.host.fingerprint, self.timeout)
            raw = socket.create_connection((hostname, port), timeout=self.timeout)
            self._sock = context.wrap_socket(raw, server_hostname=hostname)
        nonce = base64.b64encode(os.urandom(16)).decode("ascii")
        authority = hostname if port == 443 else f"{hostname}:{port}"
        if ":" in hostname:
            authority = f"[{hostname}]" + ("" if port == 443 else f":{port}")
        self._sock.sendall((f"GET {self.PATH} HTTP/1.1\r\nHost: {authority}\r\nUpgrade: websocket\r\n"
                            f"Connection: Upgrade\r\nSec-WebSocket-Key: {nonce}\r\n"
                            "Sec-WebSocket-Version: 13\r\n\r\n").encode("ascii"))
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self._sock.recv(1)
            if not chunk:
                raise EOFError("it closed the connection before answering")
            head += chunk
            if len(head) > 16384:
                raise NasError("its answer to the WebSocket request is not HTTP")
        lines = head.decode("latin-1").split("\r\n")
        if len(lines[0].split()) < 2 or lines[0].split()[1] != "101":
            raise NasError(f"it refused the WebSocket connection ({lines[0].strip()[:80]})")
        headers = {k.strip().lower(): v.strip() for k, _, v in (line.partition(":") for line in lines[1:] if line)}
        accept = base64.b64encode(hashlib.sha1((nonce + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11")
                                               .encode("ascii"), usedforsecurity=False).digest()).decode("ascii")
        if headers.get("sec-websocket-accept") != accept:
            raise NasError("its WebSocket answer does not match the request")
        try:
            logged_in = self._request("auth.login_with_api_key", [key])
        except NasError:
            logged_in = False
        if logged_in is not True:
            raise NasError("it refused the API key")

    def _request(self, method: str, params: List[Any]) -> Any:
        self._next_id += 1
        ident = self._next_id
        self._send(json.dumps({"jsonrpc": "2.0", "id": ident, "method": method, "params": params}).encode("utf-8"))
        while True:
            try:
                reply = json.loads(self._receive())
            except ValueError:
                raise NasError(f"its answer to {method} is not JSON") from None
            if isinstance(reply, dict) and reply.get("id") == ident:
                break  # anything else is an event it sends on its own, not this answer
        error = reply.get("error")
        if error is not None:
            data = error.get("data") if isinstance(error, dict) and isinstance(error.get("data"), dict) else {}
            reason = str(data.get("reason") or (error.get("message") if isinstance(error, dict) else error) or "")
            if data.get("errname") in ("EACCES", "EPERM", "ENOTAUTHENTICATED"):
                raise NasError(f"it does not let the read-only user call {method} ({reason[:200]})")
            raise NasError(f"it answered {method} with an error: {reason[:300]}")
        return reply.get("result")

    def _send(self, payload: bytes, opcode: int = 0x1) -> None:
        size = len(payload)
        if size < 126:
            head = bytes([0x80 | opcode, 0x80 | size])
        elif size < 2**16:
            head = bytes([0x80 | opcode, 0x80 | 126]) + struct.pack(">H", size)
        else:
            head = bytes([0x80 | opcode, 0x80 | 127]) + struct.pack(">Q", size)
        mask = os.urandom(4)  # a client masks every frame (RFC 6455)
        self._sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def _exactly(self, count: int) -> bytes:
        data = b""
        while len(data) < count:
            chunk = self._sock.recv(count - len(data))
            if not chunk:
                raise EOFError("it closed the connection")
            data += chunk
        return data

    def _receive(self) -> str:
        """The next whole text message; pings are answered, pongs ignored."""
        message = b""
        while True:
            first, second = self._exactly(2)
            size = second & 0x7F
            if size == 126:
                size = struct.unpack(">H", self._exactly(2))[0]
            elif size == 127:
                size = struct.unpack(">Q", self._exactly(8))[0]
            if len(message) + size > self.MAX_MESSAGE:
                raise NasError(f"its answer is larger than {self.MAX_MESSAGE // 2**20} MiB")
            mask = self._exactly(4) if second & 0x80 else b""
            payload = self._exactly(size)
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            opcode = first & 0x0F
            if opcode == 0x8:
                raise EOFError("it closed the connection")
            if opcode == 0x9:
                self._send(payload, 0xA)
                continue
            if opcode in (0x0, 0x1, 0x2):
                message += payload
                if first & 0x80:
                    return message.decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# reading TrueNAS's answers (defensively: a shape we do not know is "unknown")
# ---------------------------------------------------------------------------

def _epoch(value: Any) -> Optional[float]:
    """A TrueNAS time: {"$date": ms}, epoch seconds (int or string), or ISO text."""
    if isinstance(value, dict):
        if "$date" in value:
            return _epoch(value["$date"] / 1000 if isinstance(value["$date"], (int, float)) else value["$date"])
        for key in ("parsed", "rawvalue", "value"):
            if key in value:
                found = _epoch(value[key])
                if found is not None:
                    return found
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) / (1000 if value > 1e11 else 1)
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if re.fullmatch(r"\d+(\.\d+)?", text):
            return _epoch(float(text))
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()
    return None


def _iso(epoch: Optional[float]) -> Optional[str]:
    return None if epoch is None else datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def covers(task: Dict[str, Any], dataset: str) -> bool:
    """Whether a snapshot task snapshots ``dataset``: its own, or a recursive parent's."""
    own = str(task.get("dataset") or "")
    if own == dataset:
        return True
    excluded = [str(item) for item in task.get("exclude") or []]
    return bool(task.get("recursive")) and dataset.startswith(own + "/") and dataset not in excluded


def task_view(task: Dict[str, Any]) -> Dict[str, Any]:
    state = task.get("state") if isinstance(task.get("state"), dict) else {}
    schedule = task.get("schedule") if isinstance(task.get("schedule"), dict) else {}
    return {
        "id": task.get("id"),
        "dataset": str(task.get("dataset") or ""),
        "recursive": bool(task.get("recursive")),
        "enabled": bool(task.get("enabled", True)),
        "lifetime": f"{task.get('lifetime_value', '?')} {str(task.get('lifetime_unit') or '').lower()}".strip(),
        "schedule": " ".join(str(schedule.get(k, "*")) for k in ("minute", "hour", "dom", "month", "dow")),
        "state": str(state.get("state") or "").upper(),
        "last_run_utc": _iso(_epoch(state.get("datetime"))),
        "error": str(state.get("error") or "")[:300],
    }


def snapshot_epoch(snapshot: Dict[str, Any]) -> Optional[float]:
    """When a snapshot was taken: its ``creation`` property if TrueNAS sent it, else
    the time in an ``auto-YYYY-MM-DD_HH-MM`` name (the NAS's own clock; close enough
    for a 26-hour threshold)."""
    properties = snapshot.get("properties") if isinstance(snapshot.get("properties"), dict) else {}
    found = _epoch(properties.get("creation"))
    if found is not None:
        return found
    name = str(snapshot.get("snapshot_name") or str(snapshot.get("name") or "").split("@")[-1])
    match = re.search(r"(\d{4})-(\d{2})-(\d{2})[_T](\d{2})[-:](\d{2})", name)
    if not match:
        return None
    return datetime(*(int(x) for x in match.groups()), tzinfo=timezone.utc).timestamp()


#: Snapshots of a dataset kept in the stored answer, newest first: a support bundle
#: lists them (support's G4: "the bundle cannot show what the NAS snapshots hold;
#: their age and retained size must be read on the storage system").
LISTED = 500


def _bytes(value: Any) -> Optional[int]:
    """A TrueNAS size property ({"parsed": n} or {"rawvalue": "n"}), or None."""
    if isinstance(value, dict):
        for key in ("parsed", "rawvalue"):
            if key in value:
                return _bytes(value[key])
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def snapshot_view(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """One snapshot for the list: when, and what it holds - ``used`` is what deleting it
    gives back, ``referenced`` what it shows - when TrueNAS sent its properties."""
    properties = snapshot.get("properties") if isinstance(snapshot.get("properties"), dict) else {}
    return {"name": str(snapshot.get("name") or snapshot.get("id") or ""),
            "created_utc": _iso(snapshot_epoch(snapshot)),
            "used_bytes": _bytes(properties.get("used")),
            "referenced_bytes": _bytes(properties.get("referenced"))}


def check_host(label: str, host: NasHost, client: Optional[NasClient] = None) -> Dict[str, Any]:
    """Ask one NAS about its watched datasets. Raises NasError when it cannot be asked."""
    if client is None:
        with NasClient(host) as own:
            return check_host(label, host, own)
    tasks = client.call("pool.snapshottask.query")
    if not isinstance(tasks, list):
        raise NasError("its list of snapshot tasks is not a list")
    datasets = []
    for dataset in host.datasets:
        # The sizes are sent only when asked for by name.
        snapshots = client.call("zfs.snapshot.query", [[["dataset", "=", dataset]],
                                                       {"extra": {"properties": ["creation", "used", "referenced"]}}])
        if not isinstance(snapshots, list):
            raise NasError(f"its list of snapshots of {dataset} is not a list")
        mine = [s for s in snapshots if isinstance(s, dict)
                and str(s.get("dataset") or str(s.get("name") or "").split("@")[0]) == dataset]
        dated = sorted(((snapshot_epoch(s), str(s.get("name") or s.get("id") or "")) for s in mine),
                       key=lambda item: item[0] or 0)
        newest = dated[-1] if dated else (None, "")
        datasets.append({
            "nas": label, "dataset": dataset,
            "tasks": [task_view(t) for t in tasks if isinstance(t, dict) and covers(t, dataset)],
            "snapshots": len(mine),
            "newest": newest[1],
            "newest_utc": _iso(newest[0]),
            "list": sorted((snapshot_view(s) for s in mine), key=lambda v: v["created_utc"] or "",
                           reverse=True)[:LISTED],
        })
    return {"datasets": datasets}


# ---------------------------------------------------------------------------
# the hourly check, kept in the database
# ---------------------------------------------------------------------------

def run_check(config: Config, database: Database, *, log: Optional[LoggerLike] = None,
              client_factory: Optional[Callable[[NasHost], NasClient]] = None) -> Dict[str, Any]:
    """Ask every configured NAS and keep what each said. Never raises."""
    logger = log or NullLogger()
    stored = load(database)
    hosts = getattr(config, "nas_snapshots").hosts
    result: Dict[str, Any] = {"checked_utc": utcnow_iso(), "hosts": {}}
    for label, host in hosts.items():
        client = (client_factory or NasClient)(host)
        try:
            answer = check_host(label, host, client)
            result["hosts"][label] = {"ok": True, "checked_utc": result["checked_utc"], "error": "", **answer}
        except NasError as exc:
            previous = (stored.get("hosts") or {}).get(label) or {}
            # Keep the last good answer and its time; the error is what is new.
            result["hosts"][label] = {**previous, "ok": False, "error": str(exc), "error_utc": result["checked_utc"]}
            logger.warning(f"NAS snapshots: {label} could not be asked: {exc}")
        finally:
            getattr(client, "close", lambda: None)()
    database.set_setting(SETTING, json.dumps(result))
    return result


def load(database: Database) -> Dict[str, Any]:
    raw = database.get_setting(SETTING)
    try:
        value = json.loads(raw) if raw else {}
    except ValueError:
        value = {}
    return value if isinstance(value, dict) else {}


def nas_snapshot_state(config: Config, database: Database, *, now_epoch: Optional[float] = None) -> Dict[str, Any]:
    """Every watched dataset with its problem in words ("" when fine), as /monitor reports it."""
    moment = time.time() if now_epoch is None else now_epoch
    settings = getattr(config, "nas_snapshots")
    limit = int(settings.max_age_hours) * HOUR
    stored = load(database).get("hosts") or {}
    rows: List[Dict[str, Any]] = []
    for label, host in settings.hosts.items():
        answer = stored.get(label) or {}
        good_utc = answer.get("checked_utc")
        good_age = age_seconds(good_utc, moment)
        fresh = bool(answer.get("datasets")) and good_age is not None and good_age <= STALE_SECONDS
        by_name = {d.get("dataset"): d for d in answer.get("datasets") or []}
        for dataset in host.datasets:
            seen = by_name.get(dataset) or {}
            tasks = seen.get("tasks") or []
            enabled = [t for t in tasks if t.get("enabled")]
            newest_age = age_seconds(seen.get("newest_utc"), moment)
            if not fresh:
                why = answer.get("error") or "never checked"
                problem = f"not checked: {label} {why}" if answer.get("error") else f"not checked ({why})"
            elif not tasks:
                problem = "no snapshot task covers it"
            elif not enabled:
                problem = "its snapshot task is disabled"
            elif any(t.get("state") == "ERROR" for t in enabled):
                failed = next(t for t in enabled if t.get("state") == "ERROR")
                problem = "its snapshot task's last run failed" + (f": {failed['error']}" if failed.get("error") else "")
            elif not seen.get("snapshots"):
                problem = "it has no snapshots"
            elif newest_age is None:
                problem = "the time of its newest snapshot cannot be read"
            elif newest_age > limit:
                problem = f"its newest snapshot is {newest_age // HOUR} h old (more than {settings.max_age_hours} h)"
            else:
                problem = ""
            rows.append({
                "nas": label, "dataset": dataset, "checked": fresh, "problem": problem,
                "snapshots": int(seen.get("snapshots") or 0), "newest": str(seen.get("newest") or ""),
                "newest_utc": seen.get("newest_utc"),
                "newest_age_hours": int(newest_age // HOUR) if newest_age is not None else -1,
                "tasks": tasks,
            })
    return {
        "configured": bool(settings.hosts),
        "max_age_hours": int(settings.max_age_hours),
        "datasets": rows,
        "count": len(rows),
        "problems": sum(1 for r in rows if r["problem"] and r["checked"]),
        "unchecked": sum(1 for r in rows if not r["checked"]),
    }


def nas_snapshot_summary(state: Dict[str, Any]) -> Dict[str, int]:
    """One number per alarm, so a trigger never has to iterate."""
    return {
        "nas_datasets": int(state.get("count") or 0),
        "nas_snapshot_problems": int(state.get("problems") or 0),
        "nas_snapshot_unchecked": int(state.get("unchecked") or 0),
    }


class NasSnapshotWatcher:
    """Asks every NAS once an hour on a daemon thread."""

    def __init__(self, config: Config, database: Database, log: Optional[LoggerLike] = None,
                 *, client_factory: Optional[Callable[[NasHost], NasClient]] = None) -> None:
        self.config, self.db = config, database
        self.log: LoggerLike = log or NullLogger()
        self._factory = client_factory
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()

    def start(self) -> None:
        if not getattr(self.config, "nas_snapshots").hosts:
            self.log.info("NAS snapshots: none configured (nas_snapshots.hosts), nothing watched")
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="vmbackup-nassnaps", daemon=True)
        self._thread.start()

    def stop(self, timeout: int = 10) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None

    def _loop(self) -> None:
        if self._stop.wait(FIRST_SCAN_DELAY_SECONDS):
            return
        while not self._stop.is_set():
            run_check(self.config, self.db, log=self.log, client_factory=self._factory)
            if self._stop.wait(SCAN_SECONDS):
                break


__all__ = ["NasClient", "NasError", "NasSnapshotWatcher", "check_host", "covers", "load", "nas_snapshot_state",
           "nas_snapshot_summary", "run_check", "snapshot_epoch", "task_view"]
