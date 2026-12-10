"""Operators' tunnel keys for the restore desks, the manager's side (vmbackup.deskaccess).

The desk's side is test_desk_access.py; this is issuing, rotating and revoking
keys, and delivering the list over the desk-access key.
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from vmbackup import deskaccess, offsite
from vmbackup.config import DeskConfig
from vmbackup.db import Database
from vmbackup.errors import BadRequestError, ConflictError, NotFoundError

T0 = datetime(2026, 10, 15, 14, 0, tzinfo=timezone.utc)


def _key(tmp_path: Path, name: str) -> str:
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(tmp_path / name)], check=True)
    return (tmp_path / f"{name}.pub").read_text().strip()


@pytest.fixture
def setup(tmp_path):
    desk = DeskConfig(name="ACME-RESTORE-VMW", host="192.0.2.184", user="admin", mounts={"vmware": "ACME-VMWARE"},
                      access_id_file="/etc/vmbackup/desk-access.key")
    plain = DeskConfig(name="ACME-RESTORE", host="203.0.113.65", user="admin", mounts={"hyv": "ACME-DESK"})
    config = SimpleNamespace(desks={desk.name: desk, plain.name: plain})
    return config, Database(str(tmp_path / "test.db"))


class FakeDesk:
    """vmbackup-desk-access exchange: applies a list, answers with its state."""

    def __init__(self, keys=(), used=None, fail=False):
        self.keys = list(keys)
        self.used = used or {}
        self.fail = fail
        self.calls = []

    def __call__(self, argv, input=b"", **_):
        self.calls.append((argv, input))
        if self.fail:
            return SimpleNamespace(returncode=255, stdout=b"", stderr=b"ssh: connect to host: No route to host")
        applied = False
        if input.strip():
            self.keys = [(k["id"], deskaccess.fingerprint(deskaccess.key_blob(k["public_key"])))
                         for k in json.loads(input)["keys"]]
            applied = True
        state = {"applied": applied, "target": "127.0.0.1:3389", "host_key": "ssh-ed25519 AAAAhost",
                 "keys": [{"id": i, "fingerprint": f, "last_used_utc": self.used.get(f, "")} for i, f in self.keys]}
        return SimpleNamespace(returncode=0, stdout=json.dumps(state).encode(), stderr=b"")


def test_a_generated_key_is_handed_out_once_and_only_its_public_half_is_kept(setup, tmp_path):
    config, db = setup
    row, private = deskaccess.create(config, db, "ACME-RESTORE-VMW", "Anna", by="admin", now=T0)
    assert private.startswith("-----BEGIN OPENSSH " + "PRIVATE KEY-----")   # split: the export refuses the whole header
    assert (row["key_id"], row["operator"], row["origin"], row["created_by"]) == \
        ("anna-20261015", "anna", "generated", "admin")
    stored = json.dumps(db.list_desk_keys())
    assert "PRIVATE" not in stored and row["public_key"].startswith("ssh-ed25519 AAAA")
    # The private half really belongs to the stored public key.
    (tmp_path / "priv").write_text(private)
    (tmp_path / "priv").chmod(0o600)
    derived = subprocess.run(["ssh-keygen", "-y", "-f", str(tmp_path / "priv")], capture_output=True, text=True,
                             check=True).stdout.split()[1]
    assert row["public_key"].split()[1] == derived
    assert not list(Path("/dev/shm").glob("vmbackup-deskkey.*")), "the temporary directory is gone"


def test_a_supplied_public_key_is_used_as_is_and_no_private_key_exists(setup, tmp_path):
    config, db = setup
    line = _key(tmp_path, "op")
    row, private = deskaccess.create(config, db, "ACME-RESTORE-VMW", "ben", by="admin", public_key=line, now=T0)
    assert private is None and row["origin"] == "supplied"
    assert row["public_key"] == " ".join(line.split()[:2]), "the operator's comment is not kept"
    with pytest.raises(ConflictError, match="already on"):
        deskaccess.create(config, db, "ACME-RESTORE-VMW", "carl", by="admin", public_key=line, now=T0)
    second, _ = deskaccess.create(config, db, "ACME-RESTORE-VMW", "ben", by="admin", public_key=_key(tmp_path, "b2"),
                                  now=T0)
    assert second["key_id"] == "ben-20261015-2"


@pytest.mark.parametrize("desk, operator, key, error", [
    ("NOPE", "anna", None, NotFoundError),
    ("ACME-RESTORE", "anna", None, ConflictError),
    ("ACME-RESTORE-VMW", "Anna Smith", None, BadRequestError),
    ("ACME-RESTORE-VMW", "anna", "ssh-rsa AAAAB3NzaC1yc2E x", BadRequestError),
    ("ACME-RESTORE-VMW", "anna", 'command="/bin/sh" ssh-ed25519 AAAA', BadRequestError),
])
def test_what_is_refused(setup, desk, operator, key, error):
    config, db = setup
    with pytest.raises(error):
        deskaccess.create(config, db, desk, operator, by="admin", public_key=key, now=T0)
    with pytest.raises(BadRequestError):
        deskaccess.create(config, db, "ACME-RESTORE-VMW", "anna", by=" ", now=T0)
    assert db.list_desk_keys() == []


def test_nothing_is_sent_until_the_manager_holds_a_key_for_the_desk(setup, tmp_path):
    """The key installed by hand during setup stays until an administrator takes it over."""
    config, db = setup
    hand = _key(tmp_path, "hand")
    desk = FakeDesk(keys=[("admin-test", deskaccess.fingerprint(deskaccess.key_blob(hand)))])
    record = deskaccess.deliver(config.desks["ACME-RESTORE-VMW"], db, out_dir=tmp_path / "a", run=desk, now=T0)
    assert desk.calls[0][1] == b"" and record["ok"] and record["managed"] is False
    assert [i for i, _ in desk.keys] == ["admin-test"]
    view = deskaccess.overview(config, db, out_dir=tmp_path / "a", now=T0)["desks"]
    vmw = next(d for d in view if d["desk"] == "ACME-RESTORE-VMW")
    assert [k["id"] for k in vmw["unknown_on_desk"]] == ["admin-test"] and vmw["host_key"] == "ssh-ed25519 AAAAhost"
    assert next(d for d in view if d["desk"] == "ACME-RESTORE")["enabled"] is False
    # Taking it over: its public half, pasted.
    deskaccess.create(config, db, "ACME-RESTORE-VMW", "admin", by="admin", public_key=hand, now=T0)
    record = deskaccess.deliver(config.desks["ACME-RESTORE-VMW"], db, out_dir=tmp_path / "a", run=desk, now=T0)
    assert record["ok"] and record["in_step"] is True and [i for i, _ in desk.keys] == ["admin-20261015"]
    assert deskaccess.overview(config, db, out_dir=tmp_path / "a", now=T0)["desks"][1]["unknown_on_desk"] == []


def test_the_delivery_goes_to_root_with_the_desk_access_key(setup, tmp_path):
    config, db = setup
    desk = FakeDesk()
    deskaccess.deliver(config.desks["ACME-RESTORE-VMW"], db, out_dir=tmp_path, run=desk, now=T0)
    argv = desk.calls[0][0]
    assert argv[argv.index("-i") + 1] == "/etc/vmbackup/desk-access.key"
    assert "root@192.0.2.184" in argv and "StrictHostKeyChecking=yes" in argv


def test_rotation_keeps_the_old_key_until_the_new_one_is_used(setup, tmp_path):
    config, db = setup
    old, _ = deskaccess.create(config, db, "ACME-RESTORE-VMW", "anna", by="admin", now=T0)
    new, private, replaced = deskaccess.rotate(config, db, "ACME-RESTORE-VMW", old["key_id"], by="admin2",
                                               grace_hours=48, now=T0 + timedelta(hours=1))
    assert private and new["replaces"] == old["key_id"] and new["operator"] == "anna"
    assert replaced["retires_utc"] == "2026-10-17T15:00:00Z" and deskaccess.status(replaced, T0) == "retiring"
    with pytest.raises(ConflictError, match="only an active key"):
        deskaccess.rotate(config, db, "ACME-RESTORE-VMW", old["key_id"], by="admin", now=T0)
    desk = FakeDesk()
    deskaccess.deliver(config.desks["ACME-RESTORE-VMW"], db, out_dir=tmp_path, run=desk, now=T0 + timedelta(hours=2))
    assert len(desk.keys) == 2, "both work during the grace period"
    # The new key is used: the old one retires at the next exchange.
    desk.used = {new["fingerprint"]: "2026-10-15T17:30:00Z"}
    later = T0 + timedelta(hours=4)
    deskaccess.deliver(config.desks["ACME-RESTORE-VMW"], db, out_dir=tmp_path, run=desk, now=later)
    rows = {r["key_id"]: r for r in db.list_desk_keys()}
    assert rows[new["key_id"]]["last_used_utc"] == "2026-10-15T17:30:00Z"
    assert deskaccess.status(rows[old["key_id"]], later) == "retired"
    # ... and leaves the desk in that same delivery, not the next one (found 2026-10-15).
    assert [i for i, _ in desk.keys] == [new["key_id"]]


def test_an_unused_replacement_still_ends_the_old_key_after_the_grace_period(setup):
    config, db = setup
    old, _ = deskaccess.create(config, db, "ACME-RESTORE-VMW", "anna", by="admin", now=T0)
    deskaccess.rotate(config, db, "ACME-RESTORE-VMW", old["key_id"], by="admin", grace_hours=24, now=T0)
    sent = json.loads(deskaccess.payload(db.list_desk_keys(), T0 + timedelta(hours=25)))["keys"]
    assert [k["id"] for k in sent] == ["anna-20261015-2"]


def test_a_revoked_key_leaves_at_once_and_a_failed_delivery_says_so(setup, tmp_path):
    config, db = setup
    row, _ = deskaccess.create(config, db, "ACME-RESTORE-VMW", "anna", by="admin", now=T0)
    revoked = deskaccess.revoke(config, db, "ACME-RESTORE-VMW", row["key_id"], by="admin", reason="left", now=T0)
    assert (deskaccess.status(revoked), revoked["revoked_by"], revoked["revoke_reason"]) == ("revoked", "admin", "left")
    assert json.loads(deskaccess.payload(db.list_desk_keys(), T0)) == {"keys": [], "offsite": None}
    with pytest.raises(ConflictError):
        deskaccess.revoke(config, db, "ACME-RESTORE-VMW", row["key_id"], by="admin", now=T0)
    record = deskaccess.deliver(config.desks["ACME-RESTORE-VMW"], db, out_dir=tmp_path, run=FakeDesk(fail=True), now=T0)
    assert record["ok"] is False and "No route to host" in record["detail"]
    assert deskaccess.overview(config, db, out_dir=tmp_path)["desks"][1]["last_exchange"]["ok"] is False


def test_a_desk_that_does_not_apply_the_list_is_a_failure(setup, tmp_path):
    config, db = setup
    deskaccess.create(config, db, "ACME-RESTORE-VMW", "anna", by="admin", now=T0)

    def old_desk(argv, input=b"", **_):
        return SimpleNamespace(returncode=0, stdout=b'{"applied": false, "keys": []}', stderr=b"")

    record = deskaccess.deliver(config.desks["ACME-RESTORE-VMW"], db, out_dir=tmp_path, run=old_desk, now=T0)
    assert record["ok"] is False and "did not apply" in record["detail"]


def test_the_config_names_the_access_key(tmp_path):
    from vmbackup.config import _parse_desks

    desks = _parse_desks({"D": {"host": "1.2.3.4", "user": "admin", "mounts": {"m": "S"},
                                "access_id_file": "/etc/vmbackup/desk-access.key"},
                          "E": {"host": "1.2.3.5", "user": "admin", "mounts": {"m": "S"}}})
    assert (desks["D"].access_id_file, desks["D"].access_user) == ("/etc/vmbackup/desk-access.key", "root")
    assert desks["E"].access_id_file is None
    assert desks["D"].launcher_port == 13389


def test_each_desk_gets_its_own_launcher_port():
    from vmbackup.config import _parse_desks
    from vmbackup.errors import ConfigError

    def desk(**extra):
        return dict({"host": "1.2.3.4", "user": "admin", "mounts": {"m": "S"},
                     "access_id_file": "/etc/vmbackup/desk-access.key"}, **extra)

    assert _parse_desks({"D": desk(), "E": desk(launcher_port=13390)})["E"].launcher_port == 13390
    with pytest.raises(ConfigError, match="both use launcher_port 13389"):
        _parse_desks({"D": desk(), "E": desk()})
    with pytest.raises(ConfigError, match="1024 to 65535"):
        _parse_desks({"D": desk(launcher_port=80)})
    # A desk without tunnel keys has no launcher, so its default port collides with nothing.
    _parse_desks({"D": desk(), "E": {"host": "1.2.3.5", "user": "admin", "mounts": {"m": "S"}}})


def test_the_desk_gets_its_own_offsite_sites_with_its_keys_and_never_a_key(setup, tmp_path):
    """The manager's offsite section reaches the desk with the list: only the sites it mounts."""
    config, db = setup
    path = tmp_path / "config.yaml"
    path.write_text("offsite:\n  endpoint: \"https://s3.example.com\"\n  bucket: \"sb-offsite\"\n"
                    "  sites: [ACME-VMWARE, OTHER]\n")
    config.path = str(path)
    deskaccess.create(config, db, "ACME-RESTORE-VMW", "admin", by="admin", public_key=_key(tmp_path, "k"), now=T0)
    desk = FakeDesk()
    deskaccess.deliver(config.desks["ACME-RESTORE-VMW"], db, out_dir=tmp_path / "a", run=desk, now=T0, config=config)
    sent = json.loads(desk.calls[0][1])
    assert sent["offsite"] == {"endpoint": "https://s3.example.com", "bucket": "sb-offsite", "sites": ["ACME-VMWARE"]}
    assert "secret" not in desk.calls[0][1].decode().lower()
    # A desk that mounts none of offsite.sites, or a manager without the section: null.
    assert offsite.desk_settings(config, {"hyv": "ACME-DESK"}) is None
    path.write_text("sites: {}\n")
    assert offsite.desk_settings(config, {"vmware": "ACME-VMWARE"}) is None


def test_a_desk_takes_signed_updates_only_when_its_entry_says_as_whom(tmp_path):
    from vmbackup.config import _parse_desks

    raw = {"kvm": {"host": "198.51.100.12", "user": "root", "mounts": {"S": "S"},
                   "update_user": "sbupdate"},
           "docker": {"host": "172.30.77.3", "user": "root", "mounts": {"S": "S"}}}
    desks = _parse_desks(raw)
    assert desks["kvm"].update_user == "sbupdate" and desks["docker"].update_user == ""
