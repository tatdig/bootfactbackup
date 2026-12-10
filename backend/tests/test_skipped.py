""""succeeded, but skipped something" is its own state, never plain success.

The agent names what a successful capture left out in its result's
``metrics["skipped"]``; its other warnings are notes, shown and never alarmed.
The manager keeps the metrics with the result, and the newest successful
capture's skips reach the VM's health, /monitor, the daily digest and the weekly
proof report.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from tests.test_agent_schedules import AGENT, VM, a_site, agent_report
from vmbackup import notify
from vmbackup.config import load_config
from vmbackup.db import Database
from vmbackup.dispatch import record_results
from vmbackup.health import health_summary, protection_problems, vm_health
from vmbackup.outcome import MAX_ITEMS, capture_outcome, stored_metrics
from vmbackup.protocol import RESULT, envelope

NOW = datetime(2026, 9, 14, 12, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# reading a result
# ---------------------------------------------------------------------------

def test_skips_come_only_from_the_agents_list_and_warnings_are_notes():
    outcome = capture_outcome({
        "skipped": [{"what": "volume pgdata", "reason": "not on the host"}, "disk scsi0:1 (independent)"],
        "warnings": ["/srv/gitlab/data: files changed while they were read (crash-consistent)",
                     "disk scsi0:1 (independent)"],
        "excluded": 3,      # what site.yaml excluded on purpose is neither
    })
    assert outcome["skipped"] == ["volume pgdata: not on the host", "disk scsi0:1 (independent)"]
    # A warning that repeats a skip is shown once, as the skip.
    assert outcome["notes"] == ["/srv/gitlab/data: files changed while they were read (crash-consistent)"]


@pytest.mark.parametrize("metrics", [None, "", "not json", [], 7, {"skipped": None}, "{}"])
def test_anything_unreadable_is_nothing_said(metrics):
    assert capture_outcome(metrics) == {"skipped": [], "notes": [], "cbt_evidence": []}


def test_an_agent_cannot_flood_the_ledger():
    many = {"warnings": [f"tar: ./file{i}: file changed as we read it " + "x" * 1000 for i in range(500)]}
    outcome = capture_outcome(many)
    assert len(outcome["notes"]) == MAX_ITEMS + 1 and outcome["notes"][-1] == f"(+{500 - MAX_ITEMS} more)"
    assert all(len(note) <= 300 for note in outcome["notes"])
    stored = stored_metrics(many, limit=4096)
    assert len(stored) < 10000 and '"truncated": true' in stored
    assert capture_outcome(stored)["notes"][:2] == outcome["notes"][:2]
    assert stored_metrics({}) == "" and stored_metrics(None) == ""


# ---------------------------------------------------------------------------
# the manager keeps the metrics
# ---------------------------------------------------------------------------

def a_result(job: str, metrics=None) -> dict:
    body = {"job": job, "state": "success", "evidence": f"{VM} captured", "detail": "",
            "finished_utc": "2026-09-14T02:00:00Z"}
    if metrics is not None:
        body["metrics"] = metrics
    return envelope(RESULT, body, sender=AGENT)


def test_a_result_keeps_its_metrics_and_an_older_one_gets_them_from_the_repeat(tmp_path: Path):
    database = Database(str(tmp_path / "manager.db"))
    for job in ("new", "old"):
        database.record_dispatch(job_id=job, agent=AGENT, kind="capture", vm=VM,
                                 created_utc="2026-09-14T01:00:00Z", payload="{}")
    metrics = {"run": "r1", "skipped": ["volume pgdata"], "warnings": []}
    assert record_results(database, a_site(), [a_result("new", metrics)])["stored"] == 1
    assert capture_outcome(database.get_dispatch("new")["metrics"])["skipped"] == ["volume pgdata"]

    # Recorded before P4: no metrics kept. The agent sends the same result again
    # on every fetch, which fills them in once and changes nothing else.
    database.record_result("old", status="success", evidence=f"{VM} captured", detail="",
                           finished_utc="2026-09-14T02:00:00Z")
    assert database.get_dispatch("old")["metrics"] is None
    counts = record_results(database, a_site(), [a_result("old", metrics)])
    assert counts["repeat"] == 1 and counts["stored"] == 0
    assert capture_outcome(database.get_dispatch("old")["metrics"])["skipped"] == ["volume pgdata"]
    database.close()


# ---------------------------------------------------------------------------
# the VM's health, the digest and the proof report
# ---------------------------------------------------------------------------

def captured(database: Database, job: str, finished_utc: str, metrics) -> None:
    database.record_dispatch(job_id=job, agent=AGENT, kind="capture", vm=VM,
                             created_utc=finished_utc, payload="{}")
    database.record_result(job, status="success", evidence=f"{VM} captured", detail="",
                           finished_utc=finished_utc, metrics=stored_metrics(metrics))


@pytest.fixture
def estate(config_path, workspace):
    config = load_config(str(config_path))
    database = Database(str(workspace / "skipped.db"))
    database.upsert_schedule(VM, {"time_of_day": "01:00", "timezone": "UTC", "agent": AGENT,
                                  "created_utc": "2026-09-01T00:00:00Z"})
    report = agent_report("2026-09-14T01:20:00Z")
    report["generated_utc"] = "2026-09-14T03:00:00Z"
    database.record_site_report(AGENT, report)
    yield config, database
    database.close()


def entry(config, database):
    return next(row for row in vm_health(config, database, now_epoch=NOW.timestamp()) if row["name"] == VM)


def test_a_success_that_skipped_something_is_its_own_state_until_a_whole_backup(estate):
    config, database = estate
    captured(database, "j1", "2026-09-14T01:20:00Z",
             {"skipped": ["disk scsi0:1 (independent)"], "warnings": ["a live copy"]})
    row = entry(config, database)
    assert row["skipped_something"] and row["last_skipped"] == ["disk scsi0:1 (independent)"]
    assert row["last_notes"] == ["a live copy"] and row["last_capture_job_id"] == "j1"
    assert not row["last_failed"] and not row["overdue"]          # still a success
    assert health_summary([row])["vms_skipped_something"] == 1
    assert [vm["name"] for vm in protection_problems([row])["skipped"]] == [VM]

    # Notes alone are no alarm.
    captured(database, "j2", "2026-09-14T01:40:00Z", {"warnings": ["files changed while they were read"]})
    row = entry(config, database)
    assert not row["skipped_something"] and row["last_skipped"] == []
    assert row["last_notes"] == ["files changed while they were read"]


def test_the_digest_names_what_was_left_out(estate):
    config, database = estate
    captured(database, "j1", "2026-09-14T01:20:00Z", {"skipped": ["volume pgdata: not on the host"]})
    subject, body, worrying = notify.render_digest(config, database, now=NOW)
    assert worrying and "1 succeeded but skipped something" in subject
    assert "Skipped something  1" in body
    assert f"  {VM}: volume pgdata: not on the host" in body


def test_without_skips_the_digest_says_nothing_about_them(estate):
    config, database = estate
    captured(database, "j1", "2026-09-14T01:20:00Z", {"warnings": ["a live copy"]})
    subject, body, _ = notify.render_digest(config, database, now=NOW)
    assert "skipped" not in subject and "Succeeded, but skipped something" not in body


def test_the_proof_report_says_it_in_words(tmp_path: Path, monkeypatch):
    from vmbackup import desks, proof

    database = Database(str(tmp_path / "manager.db"))
    monkeypatch.setattr(desks, "DESKS_DIR", tmp_path)
    rows = [{"name": VM, "agent": AGENT, "scheduled": True, "never_backed_up": False, "overdue": False,
             "last_failed": False, "last_error": None, "last_success_utc": "2026-10-19T06:00:00Z",
             "skipped_something": True, "last_skipped": ["volume pgdata: not on the host"]}]
    monkeypatch.setattr(proof, "vm_health", lambda config, db, now_epoch=None: rows)
    report = proof.build(None, database, now=NOW)
    _, body = proof.render(report, zone=timezone.utc)
    assert f"{VM} ({AGENT}): its last backup left something out (volume pgdata: not on the host)." in body
    database.close()


# ---------------------------------------------------------------------------
# found reviewing the digest, 2026-10-14
# ---------------------------------------------------------------------------

def scheduled_failure(database: Database, job: str, at: str, detail: str) -> None:
    """A scheduled capture the agent reported as failed, as the ledger holds it."""
    database.record_dispatch(job_id=job, agent=AGENT, kind="capture", vm=VM, created_utc=at, payload="{}")
    database.record_result(job, status="failed", evidence="", detail=detail, finished_utc=at)
    database.record_schedule_run(VM, job_id=job, when=at, status="failed", is_full=True)


def test_a_failed_scheduled_run_says_why_from_the_agents_result(estate):
    """VM 10000, 2026-10-14: the digest said "failed: no reason recorded" although
    the agent had said exactly why."""
    config, database = estate
    scheduled_failure(database, "f1", "2026-09-14T06:00:00Z",
                      "could not reach the node: The handshake operation timed out")
    row = entry(config, database)
    assert row["last_failed"]
    assert row["last_error"] == "could not reach the node: The handshake operation timed out"
    _, body, _ = notify.render_digest(config, database, now=NOW)
    assert "failed: could not reach the node" in body and "no reason recorded" not in body


def test_a_success_after_a_failed_scheduled_run_clears_it(estate):
    """VM 10000 again: captured by hand at 10:04 after the 02:00 run failed, and
    still shown (and alarmed in Zabbix) as last run failed."""
    config, database = estate
    scheduled_failure(database, "f1", "2026-09-14T06:00:00Z", "the node did not answer")
    captured(database, "ok1", "2026-09-14T10:04:00Z", {"skipped": []})
    row = entry(config, database)
    assert not row["last_failed"] and row["last_error"] is None
    assert health_summary([row])["vms_last_failed"] == 0


def test_a_vm_whose_only_job_was_cancelled_is_not_backed_up_without_its_definition():
    """Centos 8: never backed up (its one job was cancelled), yet the digest listed it
    as backed up without its definition."""
    never = {"name": "Centos 8", "scheduled": False, "never_backed_up": True, "awaiting_first_run": False,
             "overdue": False, "last_failed": False, "last_backup_utc": "2026-09-20T01:00:00Z",
             "definition_ok": False, "definition_missing": False, "scrub_problem_images": 0,
             "last_success_age_seconds": None}
    assert health_summary([never])["vms_definition_missing"] == 0
    assert protection_problems([never])["definition_missing"] == []


def test_cbt_evidence_travels_with_the_outcome():
    """2026-10-22: what makes the dashboard offer Reset change tracking."""
    outcome = capture_outcome({"cbt_evidence": ["Disk 3000: vSphere reports the whole thin disk on VMFS allocated"]})
    assert outcome["cbt_evidence"] == ["Disk 3000: vSphere reports the whole thin disk on VMFS allocated"]
    assert capture_outcome({"cbt_evidence": "not a list"})["cbt_evidence"] == ["not a list"]
