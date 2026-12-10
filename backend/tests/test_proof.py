"""The weekly proof report: per machine, what proves its backup good, and
what is wrong - in words for a reader who does not watch the monitoring."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from vmbackup import desks, notify, proof
from vmbackup.config import ProofConfig
from vmbackup.db import Database

NOW = datetime(2026, 10, 19, 12, 0, tzinfo=timezone.utc)   # a Monday


def vm(name, agent, **overrides):
    row = {"name": name, "agent": agent, "scheduled": True, "never_backed_up": False, "overdue": False,
           "last_failed": False, "last_error": None, "last_success_utc": "2026-10-19T06:00:00Z"}
    row.update(overrides)
    return row


def detail(name, boot="passed", good="20261018T060000Z", proof_kind="boot+clean"):
    return {"name": name, "bootcheck": {"status": boot, "checked_utc": "2026-10-19T07:00:00Z"},
            "last_known_good": {"run": good, "created_utc": "2026-10-18T06:00:00Z" if good else "",
                                "proof": proof_kind}}


@pytest.fixture
def world(tmp_path: Path, monkeypatch):
    database = Database(str(tmp_path / "manager.db"))
    out = tmp_path / "desks"
    out.mkdir()
    monkeypatch.setattr(desks, "DESKS_DIR", out)
    rows = []
    monkeypatch.setattr(proof, "vm_health", lambda config, db, now_epoch=None: rows)

    def site(name, hypervisor, vms_detail, verdicts_utc="2026-10-19T13:00:00Z"):
        database.record_site_report(name, {"site": name, "hypervisor": hypervisor, "generated_utc": "2026-10-19T11:00:00Z",
                                           "vms_detail": vms_detail, "bootchecks": {"verdicts_utc": verdicts_utc},
                                           "scrub": {"finished_utc": "2026-10-19T03:00:00Z", "bad": 0, "runs": 9}})

    def scans(mount_site, verdicts):
        (out / "DESK.json").write_text(json.dumps({
            "desk": "DESK", "mounts": {"m": mount_site},
            "summary": {"verdicts": [{"mount": "m", "vm": vm_name, "run": "r", "verdict": verdict,
                                      "backup_utc": "2026-10-18T06:00:00Z", "scanned_utc": "2026-10-19T13:30:00Z"}
                                     for vm_name, verdict in verdicts.items()]}}))

    yield SimpleNamespace(db=database, rows=rows, site=site, scans=scans)
    database.close()


def test_a_proved_machine_needs_no_attention_and_says_how_it_was_proved(world):
    world.rows.append(vm("game01", "ACME-VMWARE"))
    world.site("ACME-VMWARE", "vmware", [detail("game01")])
    world.scans("ACME-VMWARE", {"game01": "clean"})
    report = proof.build(None, world.db, now=NOW)
    assert report["machines"] == 1 and report["attention"] == 0 and report["proved"] == 1
    subject, body = proof.render(report, zone=timezone.utc)
    assert subject.endswith("1 machine(s), all backed up and proved")
    assert "game01: backed up Mon 19 Oct / started: yes (Mon 19 Oct) / scan: clean (Mon 19 Oct) / " \
           "proved good: Sun 18 Oct (started and scanned clean)" in body
    assert "all 9 intact" in body and "Needs attention" not in body


def test_what_is_wrong_is_said_in_words_at_the_top(world):
    world.rows += [vm("PC-TEST01", "ACME-WINPC", overdue=True, last_failed=True,
                      last_success_utc="2026-10-10T06:17:33Z"),
                   vm("mail01", "ACME-VMWARE"),
                   vm("app01", "ACME-VMWARE")]
    world.site("ACME-WINPC", "windows", [detail("PC-TEST01", boot="never", proof_kind="clean")])
    world.site("ACME-VMWARE", "vmware", [detail("mail01", good=""), detail("app01", boot="failed")])
    world.scans("ACME-VMWARE", {"app01": "infected"})
    report = proof.build(None, world.db, now=NOW)
    subject, body = proof.render(report, zone=timezone.utc)
    assert subject.endswith("3 machine(s), 3 need attention")
    top = body.split("Per machine")[0]
    assert "PC-TEST01 (ACME-WINPC): no backup within its schedule; its last backup failed." in top
    assert "mail01 (ACME-VMWARE): no backup is proved good yet." in top
    assert "app01 (ACME-VMWARE): its backup did not start in the last test; " \
           "malware was found in its newest scanned backup." in top
    assert "scan: MALWARE" in body and "started: NO" in body


def test_an_incomplete_scan_is_said_with_the_desks_reason(world):
    world.rows.append(vm("mail01", "ACME-VMWARE"))
    world.site("ACME-VMWARE", "vmware", [detail("mail01")])
    world.scans("ACME-VMWARE", {"mail01": "incomplete"})
    kept = json.loads((desks.DESKS_DIR / "DESK.json").read_text())
    kept["summary"]["verdicts"][0]["detail"] = "not mounted, so not scanned: /srv/data (PARTUUID=0bad)"
    (desks.DESKS_DIR / "DESK.json").write_text(json.dumps(kept))
    report = proof.build(None, world.db, now=NOW)
    _subject, body = proof.render(report, zone=timezone.utc)
    assert ("mail01 (ACME-VMWARE): its last malware scan could not read everything "
            "(not mounted, so not scanned: /srv/data (PARTUUID=0bad)).") in body


def test_a_failure_followed_by_a_success_is_not_reported(world):
    # ACME-PVE, 2026-10-14: the 06:00 run failed with the node down; a capture sent by
    # hand at 14:04 succeeded. The schedule's last status still says failed.
    world.rows.append(vm("10000", "ACME-PVE", last_failed=True, last_success_utc="2026-10-14T14:04:08Z"))
    world.db.upsert_schedule("10000", {"agent": "ACME-PVE"})
    world.db.record_schedule_run("10000", job_id="j", when="2026-10-14T06:00:00Z", status="failed", is_full=False)
    world.site("ACME-PVE", "kvm", [detail("10000")])
    report = proof.build(None, world.db, now=NOW)
    assert report["attention"] == 0


def test_a_machine_that_cannot_be_proved_is_not_checked_rather_than_failing(world):
    # Docker while its share is not scanned: nothing proves it, and that is said
    # plainly instead of counted as a problem.
    world.rows.append(vm("docker-gitlab", "ACME-DOCKER"))
    world.site("ACME-DOCKER", "docker", [detail("docker-gitlab", boot="never", good="", proof_kind="boot")],
               verdicts_utc="")
    report = proof.build(None, world.db, now=NOW)
    assert report["attention"] == 0
    assert "proved good: not checked" in proof.render(report, zone=timezone.utc)[1]


def test_the_report_is_due_weekly_and_goes_to_its_own_readers(world, monkeypatch):
    config = SimpleNamespace(notify=SimpleNamespace(
        usable=lambda: True, transports=lambda: ["smtp"],
        proof=ProofConfig(enabled=True, days="mon", time_of_day="08:00", timezone="UTC",
                          recipients=("manager@example.com",)),
        smtp=SimpleNamespace(recipients=("ops@example.com",), sender="b@example.com", verify_ssl=True,
                             user="", implicit_tls=False, starttls=False, host="h", port=25,
                             timeout_seconds=5)))
    assert notify.proof_due(config, world.db, now=NOW) == datetime(2026, 10, 19, 8, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(proof, "render", lambda report, zone=None: ("s", "b"))
    assert notify.enqueue_proof(config, world.db, now=NOW) == "2026-10-19T08:00:00Z"
    assert notify.proof_due(config, world.db, now=NOW) is None, "once per slot"

    sent = []

    class Client:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def ehlo(self): pass
        def send_message(self, message, to_addrs): sent.append((message["To"], to_addrs))

    monkeypatch.setattr(notify.smtplib, "SMTP", Client)
    notify.send_smtp(config, subject="s", body="b", event=notify.EVENT_PROOF)
    notify.send_smtp(config, subject="s", body="b", event="failure")
    assert sent == [("manager@example.com", ["manager@example.com"]), ("ops@example.com", ["ops@example.com"])]


def test_a_report_sent_by_hand_takes_the_owed_slot(world, monkeypatch):
    config = SimpleNamespace(notify=SimpleNamespace(
        usable=lambda: True, transports=lambda: ["smtp"],
        proof=ProofConfig(enabled=True, days="mon", time_of_day="08:00", timezone="UTC")))
    monkeypatch.setattr(proof, "render", lambda report, zone=None: ("s", "b"))
    assert notify.enqueue_proof(config, world.db, now=NOW, force=True) == "2026-10-19T08:00:00Z"
    assert notify.enqueue_proof(config, world.db, now=NOW) is None, "the catch-up finds it sent"
    assert notify.enqueue_proof(config, world.db, now=NOW, force=True) == "2026-10-19T12:00:00Z", \
        "nothing owed: a forced send is its own"
