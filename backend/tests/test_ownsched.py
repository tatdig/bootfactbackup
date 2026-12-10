"""TODO P29: an agent captures a slot the manager did not send, from its own copy."""

import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from vmbackup import ownsched
from vmbackup.config import SiteConfig
from vmbackup.db import Database
from vmbackup.dispatch import record_results, send_schedule_copies
from vmbackup.protocol import RESULT, envelope

AGENT = "ACME-VMWARE"
AGENT_DIR = Path(__file__).resolve().parents[2] / "deploy" / "agent"
# 2026-10-22 is a Thursday; the slot is 04:00 UTC.
SLOT = datetime(2026, 10, 22, 4, 0, tzinfo=timezone.utc)


def a_copy(state: Path, *, received="2026-10-21T20:00:00Z", window=None, **entry):
    schedule = {"enabled": 1, "time_of_day": "04:00", "timezone": "UTC",
                "days": "mon,tue,wed,thu,fri,sat,sun", "full_on": "sun", "full_every_days": 0,
                "verify": 1, "disks": [], "own_fulls": False}
    schedule.update(entry)
    ownsched.store(state, {"schedules": {"w11": schedule}, "window": window,
                           "grace_seconds": 6 * 3600, "margin_seconds": 2 * 3600,
                           "sent_utc": received}, received_utc=received)


def a_run(root: Path, vm: str, created: str, *, full: bool):
    run = root / "repository" / vm / created.replace(":", "").replace("-", "")
    run.mkdir(parents=True)
    disk = {"key": "2000", "image": f"{run.name}.raw"}
    if not full:
        disk["parent_image"] = "older.raw"
    (run / "manifest.json").write_text(json.dumps({"vm": vm, "created_utc": created, "disks": [disk]}))


def due(tmp_path, at, **kw):
    return ownsched.due_jobs(tmp_path, tmp_path / "root", agent=AGENT, now=at, **kw)


# --- when the agent acts -------------------------------------------------------

def test_a_slot_the_manager_did_not_send_is_queued_two_hours_after_it(tmp_path):
    a_copy(tmp_path)
    a_run(tmp_path / "root", "w11", "2026-10-18T04:10:00Z", full=True)   # Sunday's full

    assert due(tmp_path, SLOT + timedelta(minutes=110)) == []            # still waiting for the manager
    [message] = due(tmp_path, SLOT + timedelta(hours=2, minutes=1))
    job = message["job"]
    assert job["kind"] == "capture" and job["agent"] == AGENT
    assert job["params"] == {"vm": "w11", "verify": True, "trigger": "schedule",
                             "backup_type": "incremental"}
    assert job["id"] == ownsched.job_id("w11", SLOT) and job["id"].startswith("own-")
    assert job["slot_utc"] == "2026-10-22T04:00:00Z" and job["deadline_utc"] == "2026-10-22T10:00:00Z"
    assert job["origin"] == "own-schedule" and "sent no capture" in job["note"]
    assert due(tmp_path, SLOT + timedelta(hours=6, minutes=1)) == []     # past the grace


def test_a_missed_full_day_is_a_full_from_the_agents_own_runs(tmp_path):
    a_copy(tmp_path)
    a_run(tmp_path / "root", "w11", "2026-10-11T04:10:00Z", full=True)   # a week too old
    [message] = due(tmp_path, SLOT + timedelta(hours=3))
    assert message["job"]["params"]["backup_type"] == "full"


@pytest.mark.parametrize("why", ["manager job", "done job", "run filed", "running", "disabled",
                                 "yesterday's still queued"])
def test_nothing_is_queued_when_the_slot_is_covered(tmp_path, why):
    a_copy(tmp_path, enabled=0 if why == "disabled" else 1)
    jobs = tmp_path / "jobs"
    if why in ("manager job", "done job"):
        where = jobs / ("done" if why == "done job" else "")
        where.mkdir(parents=True)
        (where / "abc.json").write_text(json.dumps({"job": {
            "kind": "capture", "created_utc": "2026-10-22T04:00:20Z", "params": {"vm": "w11"}}}))
        import os
        os.utime(where / "abc.json", ((SLOT.timestamp() + 20),) * 2)   # delivered just after the slot
    if why == "yesterday's still queued":
        jobs.mkdir(parents=True)
        (jobs / "old.json").write_text(json.dumps({"job": {
            "kind": "capture", "created_utc": "2026-10-21T04:00:20Z", "params": {"vm": "w11"}}}))
    if why == "run filed":
        a_run(tmp_path / "root", "w11", "2026-10-22T04:30:00Z", full=False)
    running = {"w11"} if why == "running" else set()
    assert due(tmp_path, SLOT + timedelta(hours=3), running_vms=running) == []


def test_the_sites_production_hours_decide_the_slot(tmp_path):
    # Production 08:00-24:00 (ACME-DESK's shape): the slot is the day's first minute
    # outside it, 00:00, not the schedule's own 04:00 - which at 03:00 is not even due.
    window = {"timezone": "UTC", "production": {d: "08:00-24:00" for d in
                                                ("mon", "tue", "wed", "thu", "fri", "sat", "sun")}}
    a_copy(tmp_path, window=window)
    messages = due(tmp_path, datetime(2026, 10, 22, 3, 0, tzinfo=timezone.utc))
    assert [m["job"]["slot_utc"] for m in messages] == ["2026-10-22T00:00:00Z"]


def test_a_site_that_picks_its_own_fulls_is_sent_no_type_and_a_stale_copy_says_so(tmp_path):
    a_copy(tmp_path, own_fulls=True, received="2026-10-15T20:00:00Z")
    [message] = due(tmp_path, SLOT + timedelta(hours=3))
    assert "backup_type" not in message["job"]["params"]
    assert "more than 3 days old" in message["job"]["note"]


def test_a_slot_from_before_the_schedule_existed_is_not_captured_by_the_agent(tmp_path):
    """The manager no longer sends it (2026-11-15), so the agent must not either."""
    a_copy(tmp_path, created_utc="2026-10-22T05:00:00Z")   # saved an hour after the slot
    assert due(tmp_path, SLOT + timedelta(hours=2, minutes=1)) == []
    [message] = due(tmp_path, SLOT + timedelta(days=1, hours=2, minutes=1))
    assert message["job"]["slot_utc"] == "2026-10-23T04:00:00Z"


def test_no_copy_no_jobs(tmp_path):
    assert due(tmp_path, SLOT + timedelta(hours=3)) == []


# --- the agent's runner --------------------------------------------------------

@pytest.fixture
def jobs_script():
    spec = importlib.util.spec_from_file_location("vmbackup_site_jobs_own", AGENT_DIR / "site-jobs.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_args(tmp_path):
    return type("args", (), {"state": str(tmp_path), "root": str(tmp_path / "root"),
                             "agent": AGENT, "limit": 200})


def test_the_runner_captures_the_missed_slot_once_and_says_whose_it_was(jobs_script, tmp_path,
                                                                          monkeypatch):
    a_copy(tmp_path)
    ran = []

    def capture(job, args, progress=None):
        ran.append(job["params"]["vm"])
        return {"state": "success", "evidence": "w11 captured into r1 (incremental)", "detail": "",
                "metrics": {"backup_type": "incremental", "run": "r1"}}

    monkeypatch.setattr(jobs_script, "execute", capture)
    at = "2026-10-22T06:30:00Z"
    jobs_script.run_once(run_args(tmp_path), now=at)
    jobs_script.run_once(run_args(tmp_path), now="2026-10-22T06:31:00Z")

    assert ran == ["w11"]
    own = ownsched.job_id("w11", SLOT)
    result = json.loads((tmp_path / "results" / f"{own}.json").read_text())["result"]
    assert result["origin"] == "own-schedule" and result["vm"] == "w11"
    assert result["slot_utc"] == "2026-10-22T04:00:00Z" and result["kind"] == "capture"
    assert "sent no capture" in result["detail"]

    # The manager's job for that slot arrives late: answered with the agent's run, not run.
    from vmbackup.protocol import build_job

    late = build_job(job_id="mgr12345", agent=AGENT, kind="capture",
                     params={"vm": "w11", "backup_type": "incremental", "trigger": "schedule"},
                     manager="vmbackup.lab", deadline_utc="2026-10-22T10:00:00Z")
    late["job"]["created_utc"] = "2026-10-22T04:00:15Z"
    (tmp_path / "jobs" / "mgr12345.json").write_text(json.dumps(late))
    jobs_script.run_once(run_args(tmp_path), now="2026-10-22T07:00:00Z")
    assert ran == ["w11"]
    answer = json.loads((tmp_path / "results" / "mgr12345.json").read_text())["result"]
    assert answer["state"] == "success" and "already captured by this agent's own schedule" in answer["evidence"]
    assert answer["metrics"]["backup_type"] == "incremental" and answer["metrics"]["covered_by"] == own


def test_a_paused_agent_queues_nothing_of_its_own(jobs_script, tmp_path, monkeypatch):
    from vmbackup import agentpause

    a_copy(tmp_path)
    monkeypatch.setattr(agentpause, "read", lambda state: {"state": "paused"})
    jobs_script.run_once(run_args(tmp_path), now="2026-10-22T06:30:00Z")
    assert not (tmp_path / "jobs").exists() or not list((tmp_path / "jobs").glob("own-*.json"))


def test_the_schedules_job_keeps_the_copy(jobs_script, tmp_path):
    params = {"schedules": {"w11": {"enabled": 1}}, "window": None, "grace_seconds": 21600,
              "margin_seconds": 7200, "sent_utc": "2026-10-21T21:00:00Z"}
    done = jobs_script._execute({"kind": "schedules", "params": params}, run_args(tmp_path))
    assert done["state"] == "success" and done["metrics"]["schedules"] == 1
    assert ownsched.load(tmp_path)["schedules"] == {"w11": {"enabled": 1}}
    assert done["evidence"] == "kept a copy of its 1 schedule"


def test_the_schedules_job_says_plainly_when_there_is_nothing_to_keep(jobs_script, tmp_path):
    """A new install's first job read "kept a copy of 0 schedule(s)" on the install video."""
    params = {"schedules": {}, "window": None, "grace_seconds": 21600,
              "margin_seconds": 7200, "sent_utc": "2026-10-21T21:00:00Z"}
    done = jobs_script._execute({"kind": "schedules", "params": params}, run_args(tmp_path))
    assert done["state"] == "success" and done["evidence"] == "no schedules yet"
    params["schedules"] = {"w11": {"enabled": 1}, "db": {"enabled": 1}}
    done = jobs_script._execute({"kind": "schedules", "params": params}, run_args(tmp_path))
    assert done["evidence"] == "kept a copy of its 2 schedules"


# --- the manager ---------------------------------------------------------------

def a_site():
    return SiteConfig(name=AGENT, host="10.20.30.170", user="admin", id_file="/k")


@pytest.fixture
def database(tmp_path):
    db = Database(str(tmp_path / "manager.db"))
    db.upsert_schedule("w11", {"time_of_day": "00:00", "agent": AGENT, "full_on": "sun"})
    return db


def own_result(slot, state="success", backup_type="incremental"):
    return envelope(RESULT, {"job": ownsched.job_id("w11", slot), "state": state, "origin": "own-schedule",
                             "kind": "capture", "vm": "w11", "slot_utc": slot.strftime("%Y-%m-%dT%H:%M:%SZ"),
                             "evidence": "w11 captured", "detail": "started by ACME-VMWARE's own schedule",
                             "finished_utc": "2026-10-22T06:40:00Z",
                             "metrics": {"backup_type": backup_type}}, sender=AGENT)


def test_the_manager_records_an_agent_started_capture_and_settles_its_schedule(database):
    counts = record_results(database, a_site(), [own_result(SLOT, backup_type="full")])
    assert counts["stored"] == 1 and counts["unmatched"] == 0
    row = database.get_dispatch(ownsched.job_id("w11", SLOT))
    assert row["state"] == "success" and row["agent"] == AGENT and row["vm"] == "w11"
    schedule = database.get_schedule("w11")
    assert schedule["last_run_utc"] == "2026-10-22T04:00:00Z"
    assert schedule["last_status"] == "success" and schedule["last_full_utc"] == "2026-10-22T06:40:00Z"
    # Read again next round: a repeat, not a second record.
    assert record_results(database, a_site(), [own_result(SLOT, backup_type="full")])["repeat"] == 1


def test_an_older_slot_never_overwrites_a_newer_one(database):
    database.record_schedule_run("w11", job_id="newer", when="2026-10-23T04:00:00Z",
                                 status="dispatched", is_full=False)
    record_results(database, a_site(), [own_result(SLOT)])
    assert database.get_schedule("w11")["last_job_id"] == "newer"


def test_a_result_that_only_claims_to_be_own_is_not_taken(database):
    forged = own_result(SLOT)
    forged["result"]["job"] = "notown123"
    assert record_results(database, a_site(), [forged])["unmatched"] == 1


def declare(database, kinds, hypervisor="vmware"):
    database.record_site_report(AGENT, {"generated_utc": "2026-10-21T20:00:00Z", "hypervisor": hypervisor,
                                        "capabilities": {"job_kinds": kinds, "hypervisor": hypervisor}})


def test_the_copy_is_sent_on_a_change_and_daily_not_every_round(database, monkeypatch):
    from types import SimpleNamespace

    from vmbackup import dispatch as dispatch_module

    sent = []
    monkeypatch.setattr(dispatch_module, "deliver", lambda site, message, **kw: (
        sent.append(message), {"accepted": True, "queued_utc": "2026-10-21T21:00:00Z"})[1])
    config = SimpleNamespace(scheduler=SimpleNamespace(grace_seconds=21600))
    declare(database, ["capture", "schedules"])

    send_schedule_copies(database, config, {AGENT: a_site()})
    assert len(sent) == 1
    params = sent[0]["job"]["params"]
    assert set(params["schedules"]) == {"w11"} and params["grace_seconds"] == 21600
    assert params["schedules"]["w11"]["full_on"] == "sun" and params["margin_seconds"] == 7200
    assert params["schedules"]["w11"]["created_utc"] == database.get_schedule("w11")["created_utc"]

    database.record_result(sent[0]["job"]["id"], status="success", evidence="kept", detail="",
                           finished_utc="2026-10-21T21:00:05Z")
    send_schedule_copies(database, config, {AGENT: a_site()})
    assert len(sent) == 1, "unchanged and sent today: not again"

    database.upsert_schedule("w11", {"time_of_day": "01:00", "agent": AGENT, "full_on": "sun"})
    send_schedule_copies(database, config, {AGENT: a_site()})
    assert len(sent) == 2 and sent[1]["job"]["params"]["schedules"]["w11"]["time_of_day"] == "01:00"


def test_a_schedule_without_a_zone_is_sent_in_the_managers_zone(database, monkeypatch, tmp_path):
    """Found 2026-10-27: an empty zone means the manager's local time (02:00 EDT),
    but the agent read the copy in its own clock (UTC) and captured 02:00 UTC
    itself every night, four hours before the manager's job."""
    from types import SimpleNamespace

    from vmbackup import dispatch as dispatch_module

    database.upsert_schedule("w11", {"time_of_day": "02:00", "agent": AGENT, "full_on": "sun"})
    monkeypatch.setenv("TZ", "America/New_York")
    params = dispatch_module.schedule_copy(database, SimpleNamespace(scheduler=SimpleNamespace(
        grace_seconds=21600)), AGENT, now_utc="2026-10-21T21:00:00Z")
    entry = params["schedules"]["w11"]
    assert entry["timezone"] == "America/New_York"

    # The agent, wherever its clock is, waits for 06:00 UTC and not 02:00 UTC.
    state = tmp_path / "agent"
    a_copy(state, **{k: entry[k] for k in ("time_of_day", "timezone", "days", "full_on")})
    monkeypatch.setenv("TZ", "UTC")
    slot = datetime(2026, 10, 22, 6, 0, tzinfo=timezone.utc)
    assert due(state, datetime(2026, 10, 22, 4, 1, tzinfo=timezone.utc)) == []
    [message] = due(state, slot + timedelta(hours=2, minutes=1))
    assert message["job"]["slot_utc"] == "2026-10-22T06:00:00Z"

    # A zone the schedule names is kept as it is.
    database.upsert_schedule("w11", {"time_of_day": "02:00", "agent": AGENT, "timezone": "UTC"})
    monkeypatch.setenv("TZ", "America/New_York")
    assert dispatch_module.schedule_copy(database, SimpleNamespace(scheduler=SimpleNamespace(
        grace_seconds=1)), AGENT, now_utc="x")["schedules"]["w11"]["timezone"] == "UTC"


def test_the_local_zone_is_read_from_the_localtime_link(tmp_path, monkeypatch):
    from vmbackup.schedulemath import local_zone_name

    monkeypatch.delenv("TZ", raising=False)
    link = tmp_path / "localtime"
    link.symlink_to("/usr/share/zoneinfo/America/New_York")
    assert local_zone_name(str(link)) == "America/New_York"
    assert local_zone_name(str(tmp_path / "missing")) == ""
    monkeypatch.setenv("TZ", "Not/AZone")
    assert local_zone_name(str(link)) == ""


def test_an_agent_that_does_not_keep_a_copy_is_sent_none(database, monkeypatch):
    from types import SimpleNamespace

    from vmbackup import dispatch as dispatch_module

    monkeypatch.setattr(dispatch_module, "deliver", lambda *a, **k: pytest.fail("sent"))
    declare(database, ["capture"])
    assert send_schedule_copies(database, SimpleNamespace(scheduler=SimpleNamespace(grace_seconds=1)),
                                {AGENT: a_site()}) == []


# --- the Sites page's view of the copy -------------------------------------------

def _status(database, config, at, **kw):
    from vmbackup.dispatch import schedule_copy_status

    caps = json.loads(database.get_site(AGENT)["capabilities"])
    return schedule_copy_status(database, config, AGENT, caps, now=at, **kw)


def test_the_copy_status_follows_the_ledger(database, monkeypatch):
    from types import SimpleNamespace

    from vmbackup import dispatch as dispatch_module
    from vmbackup.dispatch import schedule_copy_status

    sent = []
    monkeypatch.setattr(dispatch_module, "deliver", lambda site, message, **kw: (
        sent.append(message), {"accepted": True, "queued_utc": "2026-10-21T21:00:00Z"})[1])
    config = SimpleNamespace(scheduler=SimpleNamespace(grace_seconds=21600))
    at = datetime(2026, 10, 21, 21, 30, tzinfo=timezone.utc)

    declare(database, ["capture"])
    assert schedule_copy_status(database, config, AGENT, {"job_kinds": ["capture"]}, now=at)["state"] \
        == "unsupported", "older agent code keeps no copy, and that is not a problem"

    declare(database, ["capture", "schedules"])
    never = _status(database, config, at)
    assert never["state"] == "never" and never["problem"] and never["schedules"] == -1
    assert _status(database, config, at, frozen=True)["state"] == "frozen"

    send_schedule_copies(database, config, {AGENT: a_site()})
    assert _status(database, config, at)["state"] == "sending"

    database.record_result(sent[0]["job"]["id"], status="success", evidence="kept", detail="",
                           finished_utc="2026-10-21T21:00:05Z")
    current = _status(database, config, at)
    assert current["state"] == "current" and current["problem"] == ""
    assert current["schedules"] == 1 and current["received_utc"] == "2026-10-21T21:00:05Z"
    assert _status(database, config, at + timedelta(hours=27))["state"] == "late"
    stale = _status(database, config, at + timedelta(days=4))
    assert "4 days old" in stale["problem"]

    database.upsert_schedule("w11", {"time_of_day": "01:00", "agent": AGENT, "full_on": "sun"})
    assert _status(database, config, at)["state"] == "changed"

    send_schedule_copies(database, config, {AGENT: a_site()})
    database.record_result(sent[1]["job"]["id"], status="failed", evidence="", detail="refused: no",
                           finished_utc="2026-10-21T21:20:00Z")
    failed = _status(database, config, at)
    assert failed["state"] == "failed" and "not taken" in failed["problem"]
    assert failed["received_utc"] == "2026-10-21T21:00:05Z", "the agent still holds the older copy"


def test_captures_the_agent_started_itself_are_counted_for_a_week(database):
    from vmbackup.dispatch import schedule_copy_status

    declare(database, ["capture", "schedules"])
    for job, slot in (("own-a", "2026-10-20T04:00:00Z"), ("own-b", "2026-10-10T04:00:00Z")):
        database.record_own_capture(AGENT, "w11", job_id=job, slot_utc=slot, status="success",
                                    full_utc="", payload="{}")
    at = datetime(2026, 10, 21, 21, 30, tzinfo=timezone.utc)
    status = schedule_copy_status(database, None, AGENT, {"job_kinds": ["capture"]}, now=at)
    assert status["own_captures"] == 1 and status["own_capture_days"] == 7
