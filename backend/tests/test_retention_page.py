"""Retention from the manager, per VM, for the agents (TODO P26)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from vmbackup.db import Database
from vmbackup.dispatch import dispatch
from vmbackup.retention import estimate, full_interval_days, page

from test_dispatch import AGENT, a_database, a_site, an_ack, fake_run

GIB = 1 << 30


def report(retention: int = 2, held=None) -> dict:
    caps = {"job_kinds": ["capture"], "retention_default": 2}
    if retention:
        caps["retention"] = retention
    return {"site": AGENT, "generated_utc": "2026-10-21T12:00:00Z", "capabilities": caps,
            "retention": held or {},
            "vms_detail": [{"name": "mail01.lab_", "folder": "mail01.lab_", "runs": 9,
                            "stored_bytes": 60 * GIB, "oldest_utc": "2026-10-14T04:00:00Z",
                            "fulls": [["2026-10-14T04:00:00Z", 27 * GIB], ["2026-10-17T04:00:00Z", 27 * GIB]],
                            "source": ""},
                           {"name": "PC-TEST01", "folder": "PC-TEST01", "runs": 2,
                            "stored_bytes": 24 * GIB, "oldest_utc": "2026-10-10T06:17:33Z",
                            "fulls": [], "source": "wbadmin-iscsi"}]}


def sent_params(database, job_id: str) -> dict:
    payload = json.loads(database.get_dispatch(job_id)["payload"])
    return payload["job"]["params"]


def test_a_capture_carries_the_vms_retention_or_none(config_path: Path):
    database = a_database(config_path)
    try:
        database.record_site_report(AGENT, report())
        run = fake_run(stdout=an_ack().stdout)
        first = dispatch(database, a_site(), kind="capture", vm="mail01.lab_", run=run)
        assert sent_params(database, first["job"])["retention"] is None, "nothing set: back to the agent's own"
        database.set_site_retention(AGENT, "", keep=3)
        database.set_site_retention(AGENT, "mail01.lab_", keep=2, weekly=4, monthly=3)
        second = dispatch(database, a_site(), kind="capture", vm="mail01.lab_", run=run)
        assert sent_params(database, second["job"])["retention"] == {"keep": 2, "weekly": 4, "monthly": 3}
        third = dispatch(database, a_site(), kind="capture", vm="app01", run=run)
        assert sent_params(database, third["job"])["retention"] == {"keep": 3, "weekly": 0, "monthly": 0}
    finally:
        database.close()


def test_an_older_agent_is_never_sent_retention(config_path: Path):
    """It refuses a parameter it does not know, and a refused capture is a lost night."""
    database = a_database(config_path)
    try:
        database.record_site_report(AGENT, report(retention=0))
        database.set_site_retention(AGENT, "", keep=5)
        sent = dispatch(database, a_site(), kind="capture", vm="mail01.lab_",
                        run=fake_run(stdout=an_ack().stdout))
        assert "retention" not in sent_params(database, sent["job"])
    finally:
        database.close()


def test_the_page_says_what_each_vm_keeps_and_what_its_agent_applies(config_path: Path):
    database = a_database(config_path)
    try:
        database.record_site_report(AGENT, report(held={"mail01.lab_": {"keep": 2, "weekly": 4,
                                                                              "monthly": 0}}))
        database.set_site_retention(AGENT, "mail01.lab_", keep=2, weekly=4)
        config = SimpleNamespace(sites={AGENT: object()})
        result = page(database, config, now=1792584000)  # 2026-10-21T12:00Z
        [site] = result["sites"]
        assert site["supported"] and site["agent_default"] == 2 and site["default"] is None
        mail, w11 = site["vms"][0], site["vms"][1]
        assert mail["vm"] == "mail01.lab_" and mail["source"] == "vm" and mail["in_step"]
        assert mail["reach_days_now"] == 7.3 and mail["estimate"]["extra_fulls"] >= 1
        assert w11["unit"] == "records" and w11["effective"]["keep"] == 60 and w11["source"] == "agent"
        assert "unchanged" in result["offsite"]
    finally:
        database.close()


def test_a_setting_not_yet_on_the_agent_is_out_of_step(config_path: Path):
    database = a_database(config_path)
    try:
        database.record_site_report(AGENT, report())
        database.set_site_retention(AGENT, "", keep=4)
        [site] = page(database, SimpleNamespace(sites={AGENT: object()}))["sites"]
        assert site["vms"][0]["source"] == "site" and not site["vms"][0]["in_step"]
    finally:
        database.close()


def test_the_interval_comes_from_the_schedule_then_the_fulls():
    assert full_interval_days({"full_on": "wed,sat"}, []) == 3.5
    assert full_interval_days({"full_every_days": 10}, []) == 10.0
    assert full_interval_days(None, [["2026-10-04T04:00:00Z", 1], ["2026-10-18T04:00:00Z", 1]]) == 14.0
    assert full_interval_days(None, []) == 7.0


def test_the_estimate_follows_the_agents_own_rule():
    plain = estimate({"keep": 2}, interval=7, fulls=[["x", 8 * GIB]] * 2, stored_bytes=16 * GIB, now=1792584000)
    assert 6 <= plain["reach_days_low"] <= 7 <= plain["reach_days_high"] <= 14 and plain["extra_fulls"] == 0
    weekly = estimate({"keep": 2, "weekly": 4}, interval=7, fulls=[["x", 8 * GIB]] * 2,
                      stored_bytes=16 * GIB, now=1792584000)
    assert weekly["extra_fulls"] == 2 and weekly["bytes"] == 32 * GIB and weekly["reach_days_low"] >= 21


def test_the_database_refuses_a_policy_that_is_not_one(tmp_path):
    database = Database(str(tmp_path / "m.db"))
    try:
        from vmbackup.errors import ConfigError

        with pytest.raises(ConfigError):
            database.set_site_retention("A", "", keep=0)
        database.set_site_retention("A", "", keep=2)
        assert database.effective_retention("A", "x") == {"keep": 2, "weekly": 0, "monthly": 0, "source": "site"}
        assert database.clear_site_retention("A", "") and database.effective_retention("A", "x") is None
    finally:
        database.close()


def test_the_agent_records_a_captures_retention_and_forgets_it_on_none(tmp_path, monkeypatch):
    from vmbackup import chains

    from test_dispatch import AGENT_DIR
    import importlib.util

    spec = importlib.util.spec_from_file_location("vmbackup_site_jobs_retention", AGENT_DIR / "site-jobs.py")
    jobs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(jobs)
    args = SimpleNamespace(hypervisor="nothing-here", state=str(tmp_path / "state"))
    job = {"kind": "capture", "params": {"vm": "VMware vCenter Server",
                                         "retention": {"keep": 3, "weekly": 4, "monthly": 0}}}
    jobs.execute(job, args)
    from vmbackup.util import vm_folder

    assert chains.policy_for(vm_folder("VMware vCenter Server"), 2) == chains.Policy(3, 4, 0)
    jobs.execute({"kind": "capture", "params": {"vm": "VMware vCenter Server", "retention": None}}, args)
    assert chains.policy_for(vm_folder("VMware vCenter Server"), 2) == chains.Policy(2)
    jobs.execute({"kind": "capture", "params": {"vm": "w11", "retention": {"keep": 0}}}, args)
    assert chains.policy_for("w11", 2) == chains.Policy(2), "not a policy: noted, nothing recorded"


def test_the_agent_declares_it_and_reports_what_the_page_reads():
    intake = (Path(__file__).resolve().parents[2] / "deploy/agent/site-intake.py").read_text()
    for needle in ('"retention": 2,', '"retention_default": _retention_default(', '"retention": _retention_section(),',
                   '"folder": run_dir.parent.name, "oldest_utc": "", "fulls": []'):
        assert needle in intake, needle



def test_a_capture_says_whether_a_schedule_asked_for_it(config_path: Path):
    database = a_database(config_path)
    try:
        database.record_site_report(AGENT, report())
        run = fake_run(stdout=an_ack().stdout)
        by_hand = dispatch(database, a_site(), kind="capture", vm="w11", run=run)
        scheduled = dispatch(database, a_site(), kind="capture", vm="w11", run=run, scheduled=True)
        assert sent_params(database, by_hand["job"])["trigger"] == "hand"
        assert sent_params(database, scheduled["job"])["trigger"] == "schedule"
        database.record_site_report(AGENT, report(retention=1))
        older = dispatch(database, a_site(), kind="capture", vm="w11", run=run)
        assert "trigger" not in sent_params(database, older["job"]), "an agent at level 1 would refuse it"
    finally:
        database.close()


def test_the_agent_notes_a_by_hand_capture_around_the_job(tmp_path):
    from vmbackup import chains

    from test_dispatch import AGENT_DIR
    import importlib.util

    spec = importlib.util.spec_from_file_location("vmbackup_site_jobs_hand", AGENT_DIR / "site-jobs.py")
    jobs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(jobs)
    args = SimpleNamespace(hypervisor="nothing-here", state=str(tmp_path / "state"))
    jobs.execute({"kind": "capture", "params": {"vm": "w11", "trigger": "hand"}}, args)
    jobs.execute({"kind": "capture", "params": {"vm": "app01", "trigger": "schedule"}}, args)
    windows = json.loads(chains.ON_DEMAND.read_text())
    assert list(windows) == ["w11"] and windows["w11"][0][1], "noted, and closed when the job ended"
