"""Can a VM actually be restored, and does anybody hear when a site goes wrong?

Two gaps measured in a past incident: two VMs showed "success" while
their newest backups pointed at deleted parents, and all three remote sites were
stale for a week without a word outside the Sites page.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from vmbackup import notify
from vmbackup.db import Database
from vmbackup.health import health_summary, protection_problems, site_problems

from test_notify import a_config, make_db

NOW = datetime(2026, 10, 2, 12, 0, tzinfo=timezone.utc)


# --- restorability, from what is on disk ------------------------------------

def _backup(db: Database, repo: Path, job: str, created: str, *, kind: str = "full",
            parent: str = "", write: bool = True) -> Path:
    image = repo / f"w11-{job}.raw"
    if write:
        image.write_bytes(b"x")
    db.create_job(job_id=job, vm="w11", moid="vm-29", status="success", verify=True,
                  backup_type=kind)
    db.update_job(job, created_utc=created)
    db.upsert_disk(job, disk_key="2000", label="Hard disk 1", status="success",
                   image=str(image), size_bytes=1, backup_type=kind,
                   parent_image=parent or None, change_id=f"cid/{job}")
    return image


def test_an_intact_newest_backup_is_restorable(tmp_path: Path):
    db = Database(str(tmp_path / "r.db"))
    try:
        full = _backup(db, tmp_path, "f1", "2026-09-30T05:00:00Z")
        _backup(db, tmp_path, "i1", "2026-10-01T05:00:00Z", kind="incremental", parent=str(full))
        r = db.restorability("w11")
        assert r["restorable"] is True and r["problem"] == ""
        assert r["restorable_job_id"] == "i1" == r["newest_job_id"]
    finally:
        db.close()


def test_a_missing_parent_makes_the_newest_unrestorable_and_finds_none_older(tmp_path: Path):
    """The 2026-10-01 case: the incremental exists, its full does not."""
    db = Database(str(tmp_path / "r.db"))
    try:
        full = _backup(db, tmp_path, "f1", "2026-09-30T05:00:00Z")
        _backup(db, tmp_path, "i1", "2026-10-01T05:00:00Z", kind="incremental", parent=str(full))
        full.unlink()
        r = db.restorability("w11")
        assert r["restorable"] is False
        assert "missing on disk" in r["problem"] and "w11-f1.raw" in r["problem"]
        assert r["restorable_point_utc"] is None
    finally:
        db.close()


def test_the_newest_restorable_point_is_named_when_the_newest_is_broken(tmp_path: Path):
    db = Database(str(tmp_path / "r.db"))
    try:
        _backup(db, tmp_path, "f1", "2026-09-29T05:00:00Z")
        full2 = _backup(db, tmp_path, "f2", "2026-09-30T05:00:00Z")
        _backup(db, tmp_path, "i2", "2026-10-01T05:00:00Z", kind="incremental", parent=str(full2))
        full2.unlink()
        r = db.restorability("w11")
        assert r["restorable"] is False
        assert r["restorable_job_id"] == "f1"
        assert r["restorable_point_utc"].startswith("2026-09-29")
    finally:
        db.close()


def test_never_backed_up_and_handed_to_a_site_are_not_alarms(tmp_path: Path):
    db = Database(str(tmp_path / "r.db"))
    try:
        assert db.restorability("w11")["restorable"] is None  # never backed up
        image = _backup(db, tmp_path, "f1", "2026-09-30T05:00:00Z")
        db.mark_images_removed(reason="transfer", images=[str(image)])
        assert db.restorability("w11")["restorable"] is None  # a site holds it
    finally:
        db.close()


def test_everything_removed_is_an_alarm(tmp_path: Path):
    db = Database(str(tmp_path / "r.db"))
    try:
        image = _backup(db, tmp_path, "f1", "2026-09-30T05:00:00Z")
        db.mark_images_removed(reason="lost", images=[str(image)])
        r = db.restorability("w11")
        assert r["restorable"] is False and "no backup is held" in r["problem"]
    finally:
        db.close()


def test_only_scheduled_vms_count_as_unrestorable_problems():
    vms = [
        {"name": "a", "no_restorable_backup": True, "overdue": False, "never_backed_up": False,
         "scheduled": True, "awaiting_first_run": False, "last_failed": False,
         "last_backup_utc": "x", "definition_ok": True, "scrub_problem_images": 0,
         "last_success_age_seconds": 1},
        {"name": "b", "no_restorable_backup": False, "overdue": False, "never_backed_up": False,
         "scheduled": False, "awaiting_first_run": False, "last_failed": False,
         "last_backup_utc": "x", "definition_ok": True, "scrub_problem_images": 0,
         "last_success_age_seconds": 1},
    ]
    assert [vm["name"] for vm in protection_problems(vms)["unrestorable"]] == ["a"]
    assert health_summary(vms)["vms_unrestorable"] == 1


# --- site problems and their keys --------------------------------------------

def _site(**over):
    base = {"name": "ACME-X", "admitted": True, "reported": True, "stale": False,
            "last_report_utc": "2026-09-24T04:46:00Z", "last_report_age_seconds": 700000,
            "last_error": "", "share_problem": "", "bootcheck_failed": 0, "vms_overdue": 0}
    base.update(over)
    return base


def test_each_kind_of_site_problem_and_how_often_it_is_sent():
    state = {"sites": [
        _site(stale=True, last_error="disk full", share_problem="3 NFS RPC(s) had to be retransmitted",
              bootcheck_failed=1, vms_overdue=2),
        _site(name="ACME-PENDING", admitted=False, stale=True),
        _site(name="ACME-OK"),
    ]}
    found = {p["kind"]: p for p in site_problems(state, today="2026-10-02")}
    assert set(found) == {"stale", "error", "share", "bootcheck", "overdue"}
    assert found["stale"]["key"] == "2026-09-24T04:46:00Z"      # once per silence
    assert "8 day(s)" in found["stale"]["text"]
    assert len(found["error"]["key"]) == 12                     # once per distinct error
    assert found["share"]["key"] == found["overdue"]["key"] == "2026-10-02"  # once a day
    assert all(p["site"] == "ACME-X" for p in site_problems(state, today="2026-10-02"))


# --- the alerts: sent once, not every tick ----------------------------------

def test_a_stale_site_is_announced_once_per_silence(config_path: Path, workspace: Path, monkeypatch):
    config = a_config(workspace)
    config = replace(config, sites={"ACME-X": None})
    db = make_db(workspace)
    monkeypatch.setattr(notify, "sites_state", lambda *a, **k: {"sites": [_site(stale=True)]})

    assert len(notify.ingest_sites(config, db, now=NOW)) == 1
    assert notify.ingest_sites(config, db, now=NOW) == []          # next tick: nothing new
    rows = db.recent_notifications(10)
    assert rows[0]["event"] == notify.EVENT_SITE_PROBLEM
    assert "ACME-X" in rows[0]["subject"] and "has not reported" in rows[0]["subject"]

    off = replace(config, notify=replace(config.notify, on_site_problems=False))
    monkeypatch.setattr(notify, "sites_state", lambda *a, **k: {"sites": [_site(stale=True, last_report_utc="later")]})
    assert notify.ingest_sites(off, db, now=NOW) == []


def test_an_unrestorable_vm_is_announced_once_per_newest_backup(config_path: Path, workspace: Path):
    config = a_config(workspace)
    db = make_db(workspace)
    vm = {"name": "mail01", "no_restorable_backup": True, "newest_held_job_id": "j1",
          "restore_problem": "disk 3000: 1 image(s) of its chain are missing on disk (x.raw)",
          "restorable_point_utc": None}

    assert notify.ingest_unrestorable(config, db, now=NOW, vms=[vm]) == ["mail01:j1"]
    assert notify.ingest_unrestorable(config, db, now=NOW, vms=[vm]) == []
    assert notify.ingest_unrestorable(config, db, now=NOW,
                                      vms=[dict(vm, newest_held_job_id="j2")]) == ["mail01:j2"]
    row = db.recent_notifications(10)[0]
    assert row["event"] == notify.EVENT_UNRESTORABLE and "no restorable backup" in row["subject"]

    off = replace(config, notify=replace(config.notify, on_unrestorable=False))
    assert notify.ingest_unrestorable(off, db, now=NOW, vms=[dict(vm, newest_held_job_id="j3")]) == []


def test_the_digest_reports_remote_sites(config_path: Path, workspace: Path, monkeypatch):
    config = replace(a_config(workspace), sites={"ACME-X": None, "ACME-OK": None})
    db = make_db(workspace)
    monkeypatch.setattr(notify, "sites_state",
                        lambda *a, **k: {"sites": [_site(stale=True), _site(name="ACME-OK")]})
    subject, body, worrying = notify.render_digest(config, db, now=NOW)
    assert worrying and "1 site problem(s)" in subject
    assert "Remote sites" in body and "ACME-X: has not reported" in body

    monkeypatch.setattr(notify, "sites_state", lambda *a, **k: {"sites": [_site(name="ACME-OK")]})
    _, body, _ = notify.render_digest(config, db, now=NOW)
    assert "All 2 site(s) reporting, no problems." in body
