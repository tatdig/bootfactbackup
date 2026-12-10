"""Boot checks renewed on a rotation (vmbackup.renewal; TODO P2).

An unchanged image keeps its first verdict; the manager renews the oldest passed
proof per site, once it is older than the renewal age, at most once a day and
never in the site's production hours.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from vmbackup import lifecycle, renewal
from vmbackup.config import SiteConfig
from vmbackup.db import Database
from vmbackup.health import sites_state
from vmbackup.util import utcnow_iso

NOW = datetime(2026, 11, 20, 4, 0, tzinfo=timezone.utc)


def stamp(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def report(site: str, verdicts, kinds=("capture", "bootcheck")) -> dict:
    return {
        "site": site, "agent_version": "0.1.1", "hypervisor": "libvirt", "generated_utc": utcnow_iso(),
        "vms": len(verdicts), "runs": len(verdicts), "last_error": "",
        "repository": {"stored_bytes": 1, "free_bytes": 1, "total_bytes": 2},
        "capabilities": {"job_kinds": list(kinds)},
        "bootchecks": {"passed": len(verdicts), "failed": 0, "never": 0, "inconclusive": 0,
                       "unprovable": 0, "checked": len(verdicts), "unproved_newest": 0, "no_known_good": 0},
        "vms_detail": [{"name": name, "runs": 1, "newest_utc": stamp(1),
                        "bootcheck": {"status": status, "checked_utc": stamp(age), "proves_held_image": held,
                                      "is_newest_run": True, "run": "r"}}
                       for name, status, age, held in verdicts],
    }


@pytest.fixture
def database(tmp_path):
    return Database(str(tmp_path / "m.db"))


def config_for(*names, renew_days=30):
    return SimpleNamespace(scheduler=SimpleNamespace(bootcheck_renew_days=renew_days),
                           sites={n: SiteConfig(name=n, host="h", user="u", id_file="k") for n in names})


def sender(sent):
    def send(database, site, *, kind, vm, params):
        sent.append((site.name, kind, vm, params))
        return {"job": f"job-{len(sent)}"}
    return send


def test_only_old_passed_proofs_of_held_images_are_stale():
    payload = report("S", [("old", "passed", 40, True), ("older", "passed", 90, True),
                           ("fresh", "passed", 5, True), ("failed", "failed", 60, True),
                           ("earlier-image", "passed", 60, False)])
    import json
    stale = renewal.stale_proofs(json.dumps(payload), NOW, 30)
    assert [s["vm"] for s in stale] == ["older", "old"]
    assert renewal.stale_proofs(json.dumps(payload), NOW, 0) == []


def test_one_renewal_per_site_the_oldest_and_not_again_the_same_day(database, monkeypatch):
    monkeypatch.setattr(lifecycle, "declared", lambda db: {})
    database.record_site_report("A", report("A", [("a1", "passed", 40, True), ("a2", "passed", 70, True)]))
    database.record_site_report("B", report("B", [("b1", "passed", 10, True)]))
    sent = []
    renewal.renew(config_for("A", "B"), database, NOW, send=sender(sent))
    assert sent == [("A", "bootcheck", "a2", {})]


def test_a_recent_renewal_holds_the_next_one(database, monkeypatch):
    monkeypatch.setattr(lifecycle, "declared", lambda db: {})
    database.record_site_report("A", report("A", [("a1", "passed", 40, True)]))
    monkeypatch.setattr(database, "recent_dispatch", lambda *a, **k: {"id": "x"})
    sent = []
    renewal.renew(config_for("A"), database, NOW, send=sender(sent))
    assert sent == []


def test_frozen_sites_and_sites_without_boot_checks_get_nothing(database, monkeypatch):
    monkeypatch.setattr(lifecycle, "declared", lambda db: {"A": "frozen"})
    database.record_site_report("A", report("A", [("a1", "passed", 40, True)]))
    database.record_site_report("W", report("W", [("w1", "passed", 40, True)], kinds=("capture",)))
    sent = []
    renewal.renew(config_for("A", "W"), database, NOW, send=sender(sent))
    assert sent == []


def test_production_hours_hold_it(database, monkeypatch):
    monkeypatch.setattr(lifecycle, "declared", lambda db: {})
    database.record_site_report("A", report("A", [("a1", "passed", 40, True)]))
    monkeypatch.setattr(renewal, "in_production", lambda db, site, now: True)
    sent = []
    renewal.renew(config_for("A"), database, NOW, send=sender(sent))
    assert sent == []


def test_any_boot_check_sent_today_takes_the_days_slot(database):
    from vmbackup import dispatch as dispatch_module

    site = SiteConfig(name="A", host="h", user="u", id_file="k")
    original = dispatch_module.deliver
    dispatch_module.deliver = lambda *a, **k: {"accepted": True, "queued_utc": utcnow_iso()}
    try:
        assert database.recent_dispatch("A", "bootcheck", since_utc="2000-01-01T00:00:00Z") is None
        dispatch_module.dispatch(database, site, kind="bootcheck", vm="a1", params={})
        assert database.recent_dispatch("A", "bootcheck", since_utc="2000-01-01T00:00:00Z") is not None
        assert database.recent_dispatch("A", "capture", since_utc="2000-01-01T00:00:00Z") is None
    finally:
        dispatch_module.deliver = original


def test_the_site_health_counts_stale_proofs_and_alarms_when_late(database):
    database.record_site_report("A", report("A", [("a1", "passed", 33, True), ("a2", "passed", 45, True)]))
    state = sites_state(database, configured={"A"}, now_epoch=NOW.timestamp(), config=config_for("A"))
    site = next(s for s in state["sites"] if s["name"] == "A")
    assert site["bootcheck_stale"] == 2 and site["bootcheck_stale_late"] == 1
