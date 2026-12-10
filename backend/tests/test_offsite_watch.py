"""The manager watching each VM's newest offsite copy (G1; docs/OFFSITE.md).

Only sites in ``offsite.sites`` are expected to have copies. A held VM whose
copy is older than ``offsite.alarm_hours`` (36), or that has none, is late.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from vmbackup import lifecycle
from vmbackup.db import Database
from vmbackup.health import site_problems, sites_state, sites_summary

NOW = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)


def stamp(hours_ago: float) -> str:
    return (NOW - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def report(site: str, vms, copies=None, with_block=True) -> dict:
    body = {"site": site, "generated_utc": stamp(0), "vms": len(vms), "runs": len(vms), "last_error": "",
            "capabilities": {"job_kinds": ["capture", "offsite"]},
            "vms_detail": [{"name": vm, "runs": 1, "newest_utc": stamp(8)} for vm in vms]}
    if with_block:
        body["offsite"] = None if copies is None else {
            vm: {"run": "20261020T040000Z", "copied_utc": stamp(age), "bucket": "b", "prefix": site}
            for vm, age in copies.items()}
    return body


@pytest.fixture
def database(tmp_path):
    return Database(str(tmp_path / "m.db"))


def config(tmp_path, extra=""):
    path = tmp_path / "config.yaml"
    path.write_text(f"offsite:\n  bucket: b\n  sites: [A, B, OLD, F]\n{extra}")
    return SimpleNamespace(path=str(path), sites={}, scheduler=SimpleNamespace(bootcheck_renew_days=30))


def scheduled(database, site, vms):
    """Only a VM with a schedule goes offsite (2026-10-22), so the watched ones have one."""
    for vm in vms:
        database.upsert_schedule(vm, {"agent": site})


def state(database, cfg, names):
    return sites_state(database, configured=set(names), now_epoch=NOW.timestamp(), config=cfg)


def site(result, name):
    return next(s for s in result["sites"] if s["name"] == name)


def test_a_fresh_copy_is_quiet_a_late_or_missing_one_alarms(database, tmp_path):
    database.record_site_report("A", report("A", ["a1", "a2", "a3"], {"a1": 20, "a2": 40}))
    scheduled(database, "A", ["a1", "a2", "a3"])
    result = state(database, config(tmp_path), ["A"])
    a = site(result, "A")
    assert a["offsite_expected"] and a["offsite_late"] == 2
    assert a["offsite_late_vms"] == ["a2", "a3"]
    assert a["offsite_copies"]["vms"]["a1"]["age_seconds"] == 20 * 3600
    assert a["offsite_copies"]["vms"]["a3"]["age_seconds"] == -1
    assert sites_summary(result)["sites_offsite_late"] == 2
    [problem] = [p for p in site_problems(result, today="2026-10-20") if p["kind"] == "offsite"]
    assert "2 VM(s) without an offsite copy in the last 36 hours: a2, a3" in problem["text"]


def test_the_alarm_age_comes_from_the_config(database, tmp_path):
    database.record_site_report("A", report("A", ["a1"], {"a1": 40}))
    assert site(state(database, config(tmp_path, "  alarm_hours: 48\n"), ["A"]), "A")["offsite_late"] == 0


def test_a_site_not_in_offsite_sites_is_not_expected_to_have_copies(database, tmp_path):
    database.record_site_report("Z", report("Z", ["z1"], with_block=False))
    z = site(state(database, config(tmp_path), ["Z"]), "Z")
    assert not z["offsite_expected"] and z["offsite_late"] == 0 and z["offsite_copies"] is None


def test_nothing_copied_yet_is_late_and_an_older_agent_is_unknown(database, tmp_path):
    database.record_site_report("B", report("B", ["b1"], None))
    database.record_site_report("OLD", report("OLD", ["o1"], with_block=False))
    scheduled(database, "B", ["b1"])
    scheduled(database, "OLD", ["o1"])
    result = state(database, config(tmp_path), ["B", "OLD"])
    assert site(result, "B")["offsite_late"] == 1
    assert site(result, "OLD")["offsite_late"] == -1
    assert sites_summary(result)["sites_offsite_late"] == -1


def test_a_frozen_site_does_not_alarm(database, tmp_path, monkeypatch):
    monkeypatch.setattr(lifecycle, "declared", lambda db: {"F": "frozen"})
    database.record_site_report("F", report("F", ["f1"], {"f1": 100}))
    result = state(database, config(tmp_path), ["F"])
    assert site(result, "F")["offsite_late"] == 0
    assert not [p for p in site_problems(result, today="2026-10-20") if p["kind"] == "offsite"]


def test_a_vm_left_out_of_offsite_does_not_alarm(database, tmp_path):
    database.record_site_report("A", report("A", ["a1", "a2", "big vm", "by hand"], {"a1": 2}))
    scheduled(database, "A", ["a1", "a2", "big vm"])
    cfg = config(tmp_path, "  exclude:\n    A: [\"big vm\"]\n  only:\n    A: [a1, \"big vm\"]\n")
    a = site(state(database, cfg, ["A"]), "A")
    assert a["offsite_late"] == 0 and a["offsite_late_vms"] == []
    assert a["offsite_left_out"] == ["a2", "big vm", "by hand"], "a VM with no schedule stays local"
    assert list(a["offsite_copies"]["vms"]) == ["a1"]


# --- what the bucket holds, and whether its lifecycle rule deletes ----------------


def with_bucket(body: dict, oldest_days: float, gib: float = 120.0) -> dict:
    body["offsite_bucket"] = {"versions": 140, "hidden": 6, "bytes": int(gib * 2**30),
                              "oldest_utc": stamp(oldest_days * 24), "newest_utc": stamp(6),
                              "checked_utc": stamp(6), "bucket": "b", "prefix": body["site"]}
    return body


def test_a_bucket_within_its_rule_is_quiet_and_its_figures_are_there(database, tmp_path):
    database.record_site_report("A", with_bucket(report("A", ["a1"], {"a1": 6}), oldest_days=36.5))
    a = site(state(database, config(tmp_path), ["A"]), "A")
    assert a["offsite_not_deleting"] == 0 and a["offsite_bucket_problem"] == ""
    assert a["offsite_bucket_gib"] == 120.0 and a["offsite_oldest_days"] == 36.5


def test_a_copy_past_the_rule_means_the_bucket_is_not_deleting(database, tmp_path):
    """The agent's key cannot delete; only the bucket's lifecycle rule does. A copy
    still there after 36 days + 3 of grace means storage, and the bill, only grow."""
    database.record_site_report("A", with_bucket(report("A", ["a1"], {"a1": 6}), oldest_days=41))
    result = state(database, config(tmp_path), ["A"])
    a = site(result, "A")
    assert a["offsite_not_deleting"] == 1
    assert sites_summary(result)["sites_offsite_not_deleting"] == 1
    [problem] = [p for p in site_problems(result, today="2026-10-20") if p["kind"] == "offsite_bucket"]
    assert "uploaded 41 days ago" in problem["text"] and "120.0 GiB" in problem["text"]


def test_the_rule_comes_from_the_config_and_an_uncounted_bucket_is_unknown(database, tmp_path):
    database.record_site_report("A", with_bucket(report("A", ["a1"], {"a1": 6}), oldest_days=41))
    database.record_site_report("B", report("B", ["b1"], {"b1": 6}))
    result = state(database, config(tmp_path, "  expire_days: 60\n"), ["A", "B"])
    assert site(result, "A")["offsite_not_deleting"] == 0
    b = site(result, "B")
    assert b["offsite_bucket"] is None and b["offsite_bucket_gib"] == -1.0 and b["offsite_not_deleting"] == 0


def test_the_agent_reports_its_bucket_and_zabbix_watches_it():
    from pathlib import Path

    repo = Path(__file__).resolve().parents[2]
    intake = (repo / "deploy/agent/site-intake.py").read_text()
    assert '"offsite_bucket": _offsite_bucket_section(),' in intake
    template = (repo / "deploy/monitoring/zabbix_template.yaml").read_text()
    assert "$.summary.sites_offsite_not_deleting" in template
    assert "vmbackup.site.offsite_not_deleting[{#SITE}])=1" in template
    for field in ("offsite_bucket_gib", "offsite_oldest_days", "offsite_bucket_problem"):
        assert f"].{field}.first()" in template
