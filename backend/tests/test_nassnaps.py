"""Every backup dataset's NAS snapshots, and an alarm when one is missing or old.

The NAS is asked with a fake client here; the shapes are TrueNAS SCALE 25.04's answers
(pool.snapshottask.query, zfs.snapshot.query), read defensively. The client itself is
tested against a fake NAS that speaks WebSocket and JSON-RPC.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import struct
from datetime import datetime, timezone

import pytest

from vmbackup import nassnaps, notify
from vmbackup.config import ConfigError, NasHost, load_config
from vmbackup.db import Database
from vmbackup.nassnaps import (NasClient, NasError, check_host, covers, nas_snapshot_state, nas_snapshot_summary,
                               run_check, snapshot_epoch, task_view)

NOW = datetime(2026, 10, 15, 14, 0, tzinfo=timezone.utc).timestamp()
HOST = NasHost(url="https://10.20.30.10", key_file="/nonexistent", fingerprint="aa" * 32,
               datasets=("tank/vmbackup", "tank/vmbackup-vmware"))


def a_task(dataset="tank/vmbackup", *, enabled=True, state="FINISHED", ran_ms=1792069200000, recursive=False,
           error=None, exclude=()):
    return {"id": 1, "dataset": dataset, "recursive": recursive, "exclude": list(exclude), "enabled": enabled,
            "lifetime_value": 2, "lifetime_unit": "WEEK",
            "schedule": {"minute": "0", "hour": "9", "dom": "*", "month": "*", "dow": "*"},
            "state": {"state": state, "datetime": {"$date": ran_ms}, "error": error}}


def a_snapshot(dataset, name, created=None):
    snap = {"id": f"{dataset}@{name}", "name": f"{dataset}@{name}", "dataset": dataset, "snapshot_name": name}
    if created is not None:
        snap["properties"] = {"creation": {"rawvalue": str(int(created)), "value": "Wed Oct 15 9:00 2026"}}
    return snap


class FakeClient:
    def __init__(self, tasks, snapshots, fail=None):
        self.tasks, self.snapshots, self.fail, self.asked = tasks, snapshots, fail, []

    def call(self, method, params=None):
        self.asked.append((method, params))
        if self.fail:
            raise NasError(self.fail)
        if method == "pool.snapshottask.query":
            return self.tasks
        (_, _, dataset), = params[0]
        return [s for s in self.snapshots if s["dataset"] == dataset]


# ---------------------------------------------------------------------------
# reading TrueNAS
# ---------------------------------------------------------------------------

def test_a_task_covers_its_dataset_and_a_recursive_parents_children():
    assert covers(a_task("tank/vmbackup"), "tank/vmbackup")
    assert covers(a_task("tank", recursive=True), "tank/vmbackup-vmware")
    assert not covers(a_task("tank"), "tank/vmbackup-vmware"), "not recursive"
    assert not covers(a_task("tank", recursive=True, exclude=["tank/vmbackup"]), "tank/vmbackup")
    assert not covers(a_task("tank/vmbackup"), "tank/vmbackup-vmware"), "a prefix is not a parent"


def test_a_task_is_described_in_words():
    view = task_view(a_task())
    assert view["schedule"] == "0 9 * * *" and view["lifetime"] == "2 week"
    assert view["state"] == "FINISHED" and view["last_run_utc"] == "2026-10-15T13:00:00Z"


def test_a_snapshots_time_comes_from_its_creation_property_or_its_name():
    assert snapshot_epoch(a_snapshot("d", "manual", created=1792069200)) == 1792069200
    named = snapshot_epoch(a_snapshot("d", "auto-2026-10-15_09-00"))
    assert datetime.fromtimestamp(named, timezone.utc) == datetime(2026, 10, 15, 9, 0, tzinfo=timezone.utc)
    assert snapshot_epoch(a_snapshot("d", "before-upgrade")) is None


def test_check_host_reports_each_watched_dataset():
    client = FakeClient([a_task("tank", recursive=True)], [
        a_snapshot("tank/vmbackup", "auto-2026-10-14_09-00", 1791982800),
        a_snapshot("tank/vmbackup", "auto-2026-10-15_09-00", 1792069200),
        a_snapshot("tank/other", "auto-2026-10-15_09-00", 1792069200)])
    answer = check_host("vmw", HOST, client)
    first, second = answer["datasets"]
    assert first["snapshots"] == 2 and first["newest"].endswith("2026-10-15_09-00")
    assert first["newest_utc"] == "2026-10-15T13:00:00Z" and len(first["tasks"]) == 1
    assert second["snapshots"] == 0
    assert ("zfs.snapshot.query", [[["dataset", "=", "tank/vmbackup-vmware"]],
                                   {"extra": {"properties": ["creation", "used", "referenced"]}}]) in client.asked


# ---------------------------------------------------------------------------
# the state: a problem in words, or "not checked" - never a silent "fine"
# ---------------------------------------------------------------------------

NAS_SECTION = """
nas_snapshots:
  max_age_hours: 26
  hosts:
    vmw:
{entry}
"""

GOOD_ENTRY = """      url: https://10.20.30.10
      key_file: {key}
      fingerprint: "{pin}"
      datasets: [tank/vmbackup, tank/vmbackup-vmware]"""


def config_with(config_path, workspace, entry=None):
    entry = entry if entry is not None else GOOD_ENTRY.format(key=workspace / "vmw.key", pin="aa" * 32)
    config_path.write_text(config_path.read_text() + NAS_SECTION.format(entry=entry))
    return load_config(str(config_path))


@pytest.fixture
def world(config_path, workspace, monkeypatch):
    config = config_with(config_path, workspace)
    database = Database(config.api.database)
    monkeypatch.setattr(nassnaps, "utcnow_iso", lambda: "2026-10-15T13:30:00Z")
    yield config, database
    database.close()


def state_after(config, database, client):
    run_check(config, database, client_factory=lambda host: client)
    return {row["dataset"]: row for row in nas_snapshot_state(config, database, now_epoch=NOW)["datasets"]}


FRESH = 1792069200          # 2026-10-15 13:00 UTC, an hour before NOW
STALE = FRESH - 2 * 86400


@pytest.mark.parametrize("tasks, snaps, says", [
    ([a_task("tank", recursive=True)], [("tank/vmbackup", FRESH)], ""),
    ([], [("tank/vmbackup", FRESH)], "no snapshot task covers it"),
    ([a_task(enabled=False)], [("tank/vmbackup", FRESH)], "its snapshot task is disabled"),
    ([a_task(state="ERROR", error="dataset is busy")], [("tank/vmbackup", FRESH)],
     "its snapshot task's last run failed: dataset is busy"),
    ([a_task()], [], "it has no snapshots"),
    ([a_task()], [("tank/vmbackup", STALE)], "its newest snapshot is 49 h old (more than 26 h)"),
])
def test_each_way_a_dataset_can_lose_its_protection_is_said(world, tasks, snaps, says):
    config, database = world
    client = FakeClient(tasks, [a_snapshot(d, "auto-x", created=t) for d, t in snaps])
    row = state_after(config, database, client)["tank/vmbackup"]
    assert row["checked"] and row["problem"] == says


def test_a_nas_that_cannot_be_asked_is_not_checked_never_fine(world):
    config, database = world
    rows = state_after(config, database, FakeClient([], [], fail="it refused the API key"))
    assert all(not r["checked"] for r in rows.values())
    assert "it refused the API key" in rows["tank/vmbackup"]["problem"]
    state = nas_snapshot_state(config, database, now_epoch=NOW)
    assert nas_snapshot_summary(state) == {"nas_datasets": 2, "nas_snapshot_problems": 0, "nas_snapshot_unchecked": 2}


def test_a_failed_check_keeps_the_last_good_answer_and_says_what_is_new(world):
    config, database = world
    good = FakeClient([a_task("tank", recursive=True)],
                      [a_snapshot("tank/vmbackup", "a", FRESH), a_snapshot("tank/vmbackup-vmware", "a", FRESH)])
    run_check(config, database, client_factory=lambda host: good)
    run_check(config, database, client_factory=lambda host: FakeClient([], [], fail="it could not be reached"))
    stored = nassnaps.load(database)["hosts"]["vmw"]
    assert stored["ok"] is False and stored["error"] == "it could not be reached"
    assert stored["datasets"] and stored["checked_utc"] == "2026-10-15T13:30:00Z"
    # Within three hours of the last good answer it still counts.
    rows = {r["dataset"]: r for r in nas_snapshot_state(config, database, now_epoch=NOW)["datasets"]}
    assert rows["tank/vmbackup"]["checked"] and rows["tank/vmbackup"]["problem"] == ""
    later = nas_snapshot_state(config, database, now_epoch=NOW + 4 * 3600)
    assert later["unchecked"] == 2, "a last good answer older than three hours is not a check"


def test_the_digest_names_each_dataset_and_why(world, monkeypatch):
    config, database = world
    state_after(config, database, FakeClient([a_task()], [a_snapshot("tank/vmbackup", "a", STALE)]))
    monkeypatch.setattr(notify, "utcnow", lambda: datetime.fromtimestamp(NOW, timezone.utc))
    subject, body, worrying = notify.render_digest(config, database, now=datetime.fromtimestamp(NOW, timezone.utc))
    assert worrying and "2 backup dataset(s) without a recent NAS snapshot" in subject
    assert "vmw tank/vmbackup: its newest snapshot is 49 h old" in body
    assert "vmw tank/vmbackup-vmware: no snapshot task covers it" in body


def test_nothing_configured_says_so_and_alarms_nothing(config_path):
    config = load_config(str(config_path))
    database = Database(config.api.database)
    state = nas_snapshot_state(config, database)
    assert state["configured"] is False and state["count"] == 0
    assert nas_snapshot_summary(state)["nas_snapshot_problems"] == 0
    database.close()


# ---------------------------------------------------------------------------
# configuration and the client
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("entry, says", [
    ("      url: http://10.20.30.10\n      fingerprint: ab\n      datasets: [a/b]", "https"),
    ("      url: https://10.20.30.10\n      datasets: [a/b]", "fingerprint"),
    ("      url: https://nas\n      fingerprint: ab\n      ca_file: /etc/ca.pem\n      datasets: [a/b]", "not both"),
    ("      url: https://nas\n      ca_file: ca.pem\n      datasets: [a/b]", "absolute"),
    ("      url: https://10.20.30.10\n      fingerprint: ab\n      datasets: []", "datasets"),
    ("      url: https://10.20.30.10\n      fingerprint: ab\n      datasets: ['a b']", "datasets"),
])
def test_a_nas_entry_that_cannot_be_used_safely_is_refused(config_path, workspace, entry, says):
    with pytest.raises(ConfigError, match=says):
        config_with(config_path, workspace, entry)


class FakeNas:
    """A socket to a NAS that speaks just enough WebSocket and JSON-RPC: it checks the
    handshake and the client's masking, and answers each method from ``answers``."""

    def __init__(self, answers, *, key="1-abcdef", status="101 Switching Protocols", before=()):
        self.answers, self.key, self.status, self.before = answers, key, status, list(before)
        self.sent, self.out, self.calls, self.closed, self.handshake = b"", b"", [], False, None

    @staticmethod
    def frame(payload, opcode=0x1, fin=True):
        size = len(payload)
        head = bytes([(0x80 if fin else 0) | opcode])
        head += (bytes([size]) if size < 126 else bytes([126]) + struct.pack(">H", size) if size < 2**16
                 else bytes([127]) + struct.pack(">Q", size))
        return head + payload

    def sendall(self, data):
        self.sent += data
        if self.handshake is None:
            if b"\r\n\r\n" in self.sent:
                head, self.sent = self.sent.split(b"\r\n\r\n", 1)
                self.handshake = head.decode()
                nonce = next(l.split(": ", 1)[1] for l in self.handshake.split("\r\n")
                             if l.lower().startswith("sec-websocket-key"))
                accept = base64.b64encode(hashlib.sha1((nonce + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11")
                                                       .encode()).digest()).decode()
                self.out += f"HTTP/1.1 {self.status}\r\nUpgrade: websocket\r\nSec-WebSocket-Accept: {accept}\r\n\r\n".encode()
            return
        while len(self.sent) >= 2:
            first, second = self.sent[0], self.sent[1]
            assert second & 0x80, "a client frame is masked"
            size, at = second & 0x7F, 2
            if size == 126:
                size, at = struct.unpack(">H", self.sent[2:4])[0], 4
            elif size == 127:
                size, at = struct.unpack(">Q", self.sent[2:10])[0], 10
            if len(self.sent) < at + 4 + size:
                return
            mask, body = self.sent[at:at + 4], self.sent[at + 4:at + 4 + size]
            self.sent = self.sent[at + 4 + size:]
            body = bytes(b ^ mask[i % 4] for i, b in enumerate(body))
            if first & 0x0F == 0xA:
                self.calls.append(("pong", body))
                continue
            request = json.loads(body)
            self.calls.append((request["method"], request["params"]))
            if request["method"] == "auth.login_with_api_key":
                reply = {"result": request["params"] == [self.key]}
            else:
                reply = self.answers[request["method"]]
            for extra in self.before:
                self.out += extra
            self.before = []
            self.out += self.frame(json.dumps({"jsonrpc": "2.0", "id": request["id"], **reply}).encode())

    def recv(self, count):
        data, self.out = self.out[:count], self.out[count:]
        return data

    def close(self):
        self.closed = True


def nas_host(tmp_path, key="1-abcdef\n"):
    path = tmp_path / "vmw.key"
    path.write_text(key)
    return NasHost(url="https://nas", key_file=str(path), fingerprint="aa" * 32, datasets=("p/d",))


def test_the_client_logs_in_with_the_key_and_reads_over_one_connection(tmp_path):
    nas = FakeNas({"pool.snapshottask.query": {"result": [{"id": 1}]}, "zfs.snapshot.query": {"result": []}},
                  before=[FakeNas.frame(json.dumps({"msg": "event"}).encode()), FakeNas.frame(b"hi", opcode=0x9)])
    opened = []
    client = NasClient(nas_host(tmp_path), connect=lambda *args: opened.append(args) or nas)
    assert client.call("pool.snapshottask.query") == [{"id": 1}]
    assert client.call("zfs.snapshot.query", [[["dataset", "=", "p/d"]]]) == []
    assert opened == [("nas", 443, "aa" * 32, 20.0)], "one connection, to the pinned NAS"
    assert nas.handshake.startswith("GET /api/current HTTP/1.1\r\nHost: nas\r\n")
    # The event and the ping came before the login's answer: skipped, and answered.
    assert nas.calls == [("auth.login_with_api_key", ["1-abcdef"]), ("pong", b"hi"),
                         ("pool.snapshottask.query", []), ("zfs.snapshot.query", [[["dataset", "=", "p/d"]]])]
    client.close()
    assert nas.closed


def test_the_client_reads_a_long_answer_and_one_in_pieces(tmp_path):
    big = [{"name": "p/d@" + "x" * 100}] * 700  # over 64 KiB: the 8-byte length
    nas = FakeNas({"zfs.snapshot.query": {"result": big}})
    assert NasClient(nas_host(tmp_path), connect=lambda *a: nas).call("zfs.snapshot.query") == big

    class Split(FakeNas):
        def frame(self, payload, opcode=0x1, fin=True):
            if opcode != 0x1:
                return FakeNas.frame(payload, opcode, fin)
            half = len(payload) // 2
            return FakeNas.frame(payload[:half], 0x1, False) + FakeNas.frame(payload[half:], 0x0, True)

    nas = Split({"pool.snapshottask.query": {"result": [{"id": 7}]}})
    assert NasClient(nas_host(tmp_path), connect=lambda *a: nas).call("pool.snapshottask.query") == [{"id": 7}]


@pytest.mark.parametrize("nas, says", [
    (FakeNas({}, key="1-other"), "it refused the API key"),
    (FakeNas({"pool.snapshottask.query": {"error": {"code": -32001, "message": "Method call error",
                                                    "data": {"errname": "EACCES", "reason": "Not authorized"}}}}),
     "does not let the read-only user call pool.snapshottask.query (Not authorized)"),
    (FakeNas({"pool.snapshottask.query": {"error": {"code": -32001, "data": {"reason": "pool is offline"}}}}),
     "answered pool.snapshottask.query with an error: pool is offline"),
    (FakeNas({}, status="403 Forbidden"), "refused the WebSocket connection (HTTP/1.1 403 Forbidden)"),
])
def test_the_client_says_why_it_failed_in_words(tmp_path, nas, says):
    client = NasClient(nas_host(tmp_path), connect=lambda *a: nas)
    with pytest.raises(NasError, match=re.escape(says)):
        client.call("pool.snapshottask.query")
    assert nas.closed


def test_without_a_key_the_client_never_connects(tmp_path):
    host = NasHost(url="https://nas", key_file=str(tmp_path / "none"), fingerprint="aa", datasets=())
    with pytest.raises(NasError, match="cannot be read"):
        NasClient(host, connect=lambda *a: pytest.fail("connected without a key")).call("x")


def test_a_nas_that_cannot_be_reached_or_shows_another_certificate_is_said(tmp_path):
    from vmbackup.tlspin import PinError

    def unreachable(*args):
        raise ConnectionRefusedError(111, "Connection refused")

    def another(*args):
        raise PinError("certificate fingerprint mismatch")

    with pytest.raises(NasError, match="could not be reached"):
        NasClient(nas_host(tmp_path), connect=unreachable).call("x")
    with pytest.raises(NasError, match="not the pinned one"):
        NasClient(nas_host(tmp_path), connect=another).call("x")


def test_without_an_injected_connection_every_one_is_pinned(monkeypatch, tmp_path):
    built = {}
    nas = FakeNas({"x": {"result": 1}})

    class Context:
        def wrap_socket(self, raw, server_hostname):
            built["name"] = server_hostname
            return nas

    def pinned(host, port, fingerprint, timeout):
        built["pin"] = (host, port, fingerprint)
        return Context()

    monkeypatch.setattr("vmbackup.tlspin.pinned_context", pinned)
    monkeypatch.setattr(nassnaps.socket, "create_connection", lambda where, timeout: object())
    host = NasHost(url="https://nas:8443", key_file=nas_host(tmp_path).key_file, fingerprint="ab" * 32, datasets=())
    assert NasClient(host).call("x") == 1
    assert built == {"pin": ("nas", 8443, "ab" * 32), "name": "nas"}
    assert "Host: nas:8443\r\n" in nas.handshake


def test_a_nas_with_a_ca_file_is_proved_by_that_ca_for_its_name(monkeypatch, tmp_path, config_path, workspace):
    entry = (f"      url: https://nas.example:8443\n      key_file: {workspace / 'vmw.key'}\n"
             "      ca_file: /etc/vmbackup/nas/ca.pem\n      datasets: [a/b]")
    host = config_with(config_path, workspace, entry).nas_snapshots.hosts["vmw"]
    assert (host.ca_file, host.fingerprint) == ("/etc/vmbackup/nas/ca.pem", "")

    built = {}
    nas = FakeNas({"x": {"result": 1}})

    class Context:
        def wrap_socket(self, raw, server_hostname):
            built["name"] = server_hostname
            return nas

    def by_ca(ca_file):
        built["ca"] = ca_file
        return Context()

    def never(*args):
        raise AssertionError("a host with a CA file is not pinned")

    monkeypatch.setattr("vmbackup.tlspin.ca_context", by_ca)
    monkeypatch.setattr("vmbackup.tlspin.pinned_context", never)
    monkeypatch.setattr(nassnaps.socket, "create_connection", lambda where, timeout: object())
    host = NasHost(url=host.url, key_file=nas_host(tmp_path).key_file, fingerprint="", datasets=(),
                   ca_file=host.ca_file)
    assert NasClient(host).call("x") == 1
    assert built == {"ca": "/etc/vmbackup/nas/ca.pem", "name": "nas.example"}


def test_a_ca_that_did_not_issue_the_certificate_or_cannot_be_read_is_said(monkeypatch, tmp_path):
    import ssl

    host = NasHost(url="https://nas", key_file=nas_host(tmp_path).key_file, fingerprint="", datasets=(),
                   ca_file=str(tmp_path / "missing.pem"))
    with pytest.raises(NasError, match="CA file .*missing.pem cannot be read"):
        NasClient(host).call("x")

    class Refusing:
        def wrap_socket(self, raw, server_hostname):
            error = ssl.SSLCertVerificationError("certificate verify failed")
            error.verify_message = "unable to get local issuer certificate"
            raise error

    monkeypatch.setattr("vmbackup.tlspin.ca_context", lambda ca_file: Refusing())
    monkeypatch.setattr(nassnaps.socket, "create_connection", lambda where, timeout: object())
    with pytest.raises(NasError, match="not one .*missing.pem issued for its name .*local issuer"):
        NasClient(host).call("x")


def test_run_check_closes_each_connection(world):
    config, database = world
    client = FakeClient([], [])
    client.close = lambda: client.asked.append("closed")
    run_check(config, database, client_factory=lambda host: client)
    assert client.asked[-1] == "closed"


def test_the_api_serves_the_state_the_storage_page_shows(config_path, workspace, token, monkeypatch):
    from fastapi.testclient import TestClient

    import vmbackup.api as api_module
    from tests.test_agent_schedules import NoVsphere

    config_with(config_path, workspace)
    monkeypatch.setattr("vmbackup.vcenter.session", NoVsphere)
    with TestClient(api_module.create_app(str(config_path))) as client:
        body = client.get("/api/v1/nas-snapshots", headers={"X-API-Token": token}).json()
    assert body["configured"] and body["count"] == 2 and body["unchecked"] == 2
    assert body["datasets"][0]["problem"].startswith("not checked")


def test_the_stored_answer_lists_each_snapshot_with_what_it_holds_newest_first():
    """Support's G4: what the NAS snapshots hold, their age and retained size."""
    snaps = [a_snapshot("tank/vmbackup", "auto-2026-10-14_09-00", NOW - 29 * 3600),
             a_snapshot("tank/vmbackup", "auto-2026-10-15_09-00", NOW - 5 * 3600),
             a_snapshot("tank/vmbackup-vmware", "manual")]
    snaps[0]["properties"].update({"used": {"parsed": 99 * 2**30, "rawvalue": str(99 * 2**30)},
                                   "referenced": {"rawvalue": str(400 * 2**30)}})
    answer = check_host("nas", HOST, FakeClient([a_task()], snaps))
    first, second = answer["datasets"]
    assert [s["name"] for s in first["list"]] == ["tank/vmbackup@auto-2026-10-15_09-00",
                                                  "tank/vmbackup@auto-2026-10-14_09-00"]
    assert first["list"][1]["used_bytes"] == 99 * 2**30 and first["list"][1]["referenced_bytes"] == 400 * 2**30
    assert first["list"][0]["used_bytes"] is None, "no properties sent: unknown, never 0"
    assert second["list"] == [{"name": "tank/vmbackup-vmware@manual", "created_utc": None,
                               "used_bytes": None, "referenced_bytes": None}]
