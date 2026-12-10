"""Schedules the manager keeps and an agent carries out.

The manager stops backing anything up itself: a schedule names the agent that
captures its VM, and when it comes due the scheduler dispatches a `capture` to
that agent instead of queueing a local job — with the same full/incremental rule
and the same one-at-a-time rule. The agent's result settles the schedule's
status, and the VM's protection is judged from the agent's report rather than
from this appliance's history. None of it touches this appliance's vSphere.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from vmbackup import dispatch as dispatch_module
from vmbackup.config import SiteConfig, load_config
from vmbackup.db import Database
from vmbackup.dispatch import DispatchError, record_results
from vmbackup.health import vm_health
from vmbackup.protocol import RESULT, envelope
from vmbackup.scheduler import Scheduler
from vmbackup.util import utcnow_iso

API = "/api/v1"
AGENT = "ACME-VMWARE"
VM = "mail01.lab_"
# 2026-09-14 is a Monday.
MONDAY_0105 = datetime(2026, 9, 14, 1, 5, tzinfo=timezone.utc)
TUESDAY_0105 = datetime(2026, 9, 15, 1, 5, tzinfo=timezone.utc)


def a_site() -> SiteConfig:
    return SiteConfig(name=AGENT, host="10.20.30.170", user="admin",
                      id_file="/etc/vmbackup/site-fetch.key")


def scheduler_for(database: Database, sites=None) -> Scheduler:
    config = SimpleNamespace(
        scheduler=SimpleNamespace(grace_seconds=6 * 3600, poll_seconds=30),
        sites={AGENT: a_site()} if sites is None else sites,
    )
    scheduler = Scheduler(config, database)

    def no_vsphere(vms):  # an agent's schedule must never reach this
        raise AssertionError(f"looked up {vms} in this appliance's vSphere")

    scheduler._resolve_moids = no_vsphere
    return scheduler


def schedule(database: Database, **overrides) -> None:
    fields = {"time_of_day": "01:00", "days": "mon,tue,wed,thu,fri,sat,sun",
              "full_on": "mon", "timezone": "UTC", "verify": True, "agent": AGENT,
              # Before the tests' clock: no slot before a schedule existed is owed.
              "created_utc": "2026-09-01T00:00:00Z"}
    fields.update(overrides)
    database.upsert_schedule(VM, fields)


@pytest.fixture
def database(tmp_path: Path) -> Database:
    return Database(str(tmp_path / "manager.db"))


@pytest.fixture
def delivered(monkeypatch):
    """Every delivery accepted; the jobs that were handed over, in order."""
    sent = []

    def deliver(site, message, **kwargs):
        sent.append(message)
        return {"accepted": True, "queued_utc": utcnow_iso()}

    monkeypatch.setattr(dispatch_module, "deliver", deliver)
    return sent


def a_result(job: str, state: str = "success") -> dict:
    return envelope(RESULT, {"job": job, "state": state,
                             "evidence": f"{VM} captured", "detail": "",
                             "finished_utc": utcnow_iso()}, sender=AGENT)


# ---------------------------------------------------------------------------
# the scheduler
# ---------------------------------------------------------------------------


def test_a_due_schedule_dispatches_a_capture_to_its_agent(database, delivered):
    schedule(database)

    started = scheduler_for(database).tick(MONDAY_0105)

    assert len(started) == 1 and len(delivered) == 1
    params = delivered[0]["job"]["params"]
    assert delivered[0]["job"]["kind"] == "capture"
    assert params == {"vm": VM, "backup_type": "full", "verify": True}
    row = database.get_dispatch(started[0])
    assert row["agent"] == AGENT and row["kind"] == "capture" and row["vm"] == VM
    stored = database.get_schedule(VM)
    assert stored["last_job_id"] == started[0]
    assert stored["last_status"] == "dispatched"
    # The full is counted when the agent says it finished, not when it is sent.
    assert stored["last_full_utc"] is None


def test_the_next_day_is_an_incremental_once_the_full_has_settled(database, delivered):
    schedule(database)
    scheduler = scheduler_for(database)
    first = scheduler.tick(MONDAY_0105)
    record_results(database, a_site(), [a_result(first[0])])

    scheduler.tick(TUESDAY_0105)

    assert [m["job"]["params"]["backup_type"] for m in delivered] == ["full", "incremental"]


def test_one_capture_of_a_vm_at_a_time(database, delivered):
    schedule(database)
    scheduler = scheduler_for(database)
    scheduler.tick(MONDAY_0105)  # never settled: the agent is still on it

    assert scheduler.tick(TUESDAY_0105) == []
    assert len(delivered) == 1


def test_disks_are_named_only_when_the_schedule_names_them(database, delivered):
    schedule(database, disks="2000,2001")
    scheduler_for(database).tick(MONDAY_0105)
    assert delivered[0]["job"]["params"]["disks"] == ["2000", "2001"]


def test_a_failed_delivery_is_recorded_and_not_resent_every_tick(database, monkeypatch):
    def unreachable(site, message, **kwargs):
        raise DispatchError("ssh: connect to host 10.20.30.170 port 22: No route to host")

    monkeypatch.setattr(dispatch_module, "deliver", unreachable)
    schedule(database)
    scheduler = scheduler_for(database)

    started = scheduler.tick(MONDAY_0105)

    assert len(started) == 1
    assert database.get_dispatch(started[0])["state"] == "queued"
    assert database.get_schedule(VM)["last_status"] == "queued"
    # The slot is marked fired: the site fetch re-offers the job, the scheduler
    # does not send another one thirty seconds later.
    assert scheduler.tick(MONDAY_0105.replace(minute=6)) == []


def test_an_agent_that_is_not_configured_is_not_sent_anything(database, delivered):
    schedule(database, agent="NOBODY")
    assert scheduler_for(database).tick(MONDAY_0105) == []
    assert delivered == []
    assert database.get_schedule(VM)["last_run_utc"] is None


def test_the_agents_result_settles_the_schedule_and_a_manual_one_does_not(
    database, delivered
):
    schedule(database)
    job = scheduler_for(database).tick(MONDAY_0105)[0]

    record_results(database, a_site(), [a_result(job, "failed")])
    assert database.get_schedule(VM)["last_status"] == "failed"

    manual = dispatch_module.dispatch(database, a_site(), kind="capture", vm=VM,
                                      params={"backup_type": "full"})
    record_results(database, a_site(), [a_result(manual["job"])])
    assert database.get_schedule(VM)["last_status"] == "failed"


# ---------------------------------------------------------------------------
# a site that picks its own fulls (wbadmin: TODO P21)
# ---------------------------------------------------------------------------


def a_windows_site(database: Database) -> None:
    database.record_site_report(AGENT, dict(agent_report("2026-09-13T01:20:00Z"), hypervisor="windows"))


def a_result_of(job: str, backup_type: str, finished: str) -> dict:
    return envelope(RESULT, {"job": job, "state": "success", "evidence": f"{VM} imaged",
                             "detail": "", "finished_utc": finished,
                             "metrics": {"run": "r", "backup_type": backup_type}}, sender=AGENT)


def test_a_site_that_picks_its_own_fulls_is_sent_no_type_and_no_full_is_counted(database, delivered):
    a_windows_site(database)
    schedule(database)  # full_on mon, and Monday is due: still not a full for it

    started = scheduler_for(database).tick(MONDAY_0105)

    assert delivered[0]["job"]["params"] == {"vm": VM, "verify": True}
    assert database.get_schedule(VM)["last_full_utc"] is None
    assert started


def test_the_runs_own_word_sets_the_last_full(database, delivered):
    a_windows_site(database)
    schedule(database)
    scheduler = scheduler_for(database)
    first = scheduler.tick(MONDAY_0105)[0]
    record_results(database, a_site(), [a_result_of(first, "full", "2026-09-14T01:40:00Z")])
    assert database.get_schedule(VM)["last_full_utc"] == "2026-09-14T01:40:00Z"

    second = scheduler.tick(TUESDAY_0105)[0]
    record_results(database, a_site(), [a_result_of(second, "incremental", "2026-09-15T01:30:00Z")])
    stored = database.get_schedule(VM)
    assert stored["last_full_utc"] == "2026-09-14T01:40:00Z" and stored["last_status"] == "success"


def test_a_schedule_of_such_a_site_says_the_fulls_are_the_agents():
    from vmbackup.schedulemath import agent_chooses_full, describe

    row = {"time_of_day": "02:00", "days": "mon,tue,wed,thu,fri,sat,sun", "full_on": ""}
    assert describe(dict(row, agent_chooses_full=True)) == "02:00 on daily (fulls: the agent's)"
    assert describe(dict(row, full_on="sun")) == "02:00 on daily (full on sun)"
    assert agent_chooses_full("Windows") and not agent_chooses_full("libvirt")


# ---------------------------------------------------------------------------
# protection, judged from the agent's report
# ---------------------------------------------------------------------------


def agent_report(newest_utc: str) -> dict:
    return {
        "site": AGENT, "agent_version": "0.1.1", "hypervisor": "vmware",
        "generated_utc": utcnow_iso(), "vms": 1, "runs": 1, "last_error": "",
        "repository": {"stored_bytes": 1, "free_bytes": 1, "total_bytes": 2},
        "vms_detail": [{"name": VM, "runs": 1, "stored_bytes": 1,
                        "newest_utc": newest_utc, "newest_digest": "abc",
                        "bootcheck": {}, "schedule": {}}],
    }


def test_an_agent_vm_is_protected_by_what_the_agent_holds(config_path, workspace):
    config = load_config(str(config_path))
    database = Database(str(workspace / "health.db"))
    database.upsert_schedule(VM, {"time_of_day": "01:00", "timezone": "UTC",
                                  "agent": AGENT,
                                  "created_utc": "2026-09-01T00:00:00Z"})
    database.record_site_report(AGENT, agent_report("2026-09-14T01:20:00Z"))

    def entry(now):
        rows = vm_health(config, database, now_epoch=now.timestamp())
        return next(row for row in rows if row["name"] == VM)

    fresh = entry(datetime(2026, 9, 14, 12, 0, tzinfo=timezone.utc))
    assert fresh["agent"] == AGENT
    assert fresh["last_success_utc"] == "2026-09-14T01:20:00Z"
    assert not fresh["never_backed_up"] and not fresh["overdue"]
    assert not fresh["unprotected"] and not fresh["definition_missing"]
    # Restorability is the agent's to prove; the manager claims nothing either way.
    assert fresh["restorable"] is None and not fresh["no_restorable_backup"]

    # The agent stops capturing: the manager, which keeps the schedule, notices.
    late = entry(datetime(2026, 9, 20, 12, 0, tzinfo=timezone.utc))
    assert late["overdue"]


def finished_capture(database, *, finished_utc: str, state: str = "success") -> str:
    """A capture this manager sent and the agent settled, as the ledger holds it."""
    job = f"job-{finished_utc}-{state}"
    database.record_dispatch(job_id=job, agent=AGENT, kind="capture", vm=VM,
                             created_utc=finished_utc, payload="{}")
    database.record_result(job, status=state, evidence=f"{VM} captured", detail="",
                           finished_utc=finished_utc)
    return job


def test_a_capture_newer_than_the_agents_report_counts_until_the_next_report(
    config_path, workspace
):
    """Moving a schedule raised overdue/never_backed_up for ~13 min (2026-10-03):
    the agent's capture had succeeded, but its report predated it."""
    config = load_config(str(config_path))
    database = Database(str(workspace / "health.db"))
    database.upsert_schedule(VM, {"time_of_day": "01:00", "timezone": "UTC",
                                  "agent": AGENT,
                                  "created_utc": "2026-09-01T00:00:00Z"})
    report = agent_report("2026-09-14T01:20:00Z")
    report["vms_detail"] = []                     # written before the capture
    report["generated_utc"] = "2026-09-14T02:00:00Z"
    database.record_site_report(AGENT, report)
    finished_capture(database, finished_utc="2026-09-14T02:30:00Z")
    finished_capture(database, finished_utc="2026-09-14T03:00:00Z", state="failed")

    def entry():
        rows = vm_health(config, database,
                         now_epoch=datetime(2026, 9, 14, 12, 0, tzinfo=timezone.utc).timestamp())
        return next(row for row in rows if row["name"] == VM)

    row = entry()
    assert row["last_success_utc"] == "2026-09-14T02:30:00Z"  # the success, not the failure
    assert not row["never_backed_up"] and not row["overdue"]

    # A report written after the capture that does not hold the run is the truth.
    later = agent_report("2026-09-14T01:20:00Z")
    later["vms_detail"] = []
    later["generated_utc"] = "2026-09-14T04:00:00Z"
    database.record_site_report(AGENT, later)
    assert entry()["never_backed_up"]


def test_an_agent_vm_the_agent_has_never_captured_is_unprotected(config_path, workspace):
    config = load_config(str(config_path))
    database = Database(str(workspace / "health.db"))
    database.upsert_schedule(VM, {"time_of_day": "01:00", "timezone": "UTC",
                                  "agent": AGENT,
                                  "created_utc": "2026-09-01T00:00:00Z"})

    rows = vm_health(config, database,
                     now_epoch=datetime(2026, 9, 14, 12, 0, tzinfo=timezone.utc).timestamp())
    row = next(row for row in rows if row["name"] == VM)
    assert row["never_backed_up"] and row["unprotected"]


# ---------------------------------------------------------------------------
# the API
# ---------------------------------------------------------------------------


class NoVsphere:
    """The manager's vSphere session; an agent's schedule must never open one."""

    def __init__(self, *args, **kwargs):
        raise AssertionError("an agent's schedule opened this appliance's vSphere")


@pytest.fixture
def agent_client(config_path: Path, token: str, monkeypatch):
    import vmbackup.api as api_module

    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + f'sites:\n  {AGENT}:\n    host: "10.20.30.170"\n    user: "admin"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr("vmbackup.vcenter.session", NoVsphere)
    app = api_module.create_app(str(config_path))
    with TestClient(app) as client:
        client.headers.update({"X-API-Token": token})
        yield client, app


def declare(app, kinds, blocked=""):
    database = app.state.context.require_database()
    report = agent_report("2026-09-14T01:20:00Z")
    report["capabilities"] = {"job_kinds": kinds, "hypervisor": "vmware",
                              "capture_blocked_by": blocked}
    database.record_site_report(AGENT, report)


def test_a_schedule_can_be_given_to_an_agent_that_captures(agent_client):
    client, app = agent_client
    declare(app, ["capture", "verify"])

    response = client.post(f"{API}/schedules/{VM}",
                           json={"agent": AGENT, "time_of_day": "01:00", "full_on": ["wed"]})

    assert response.status_code == 200, response.text
    assert response.json()["agent"] == AGENT
    assert client.get(f"{API}/schedules/{VM}").json()["agent"] == AGENT


def test_a_schedule_for_a_site_that_picks_its_own_fulls_keeps_no_full_days(agent_client):
    client, app = agent_client
    database = app.state.context.require_database()
    report = dict(agent_report("2026-09-14T01:20:00Z"), hypervisor="windows")
    report["capabilities"] = {"job_kinds": ["capture"], "hypervisor": "windows"}
    database.record_site_report(AGENT, report)

    response = client.post(f"{API}/schedules/{VM}",
                           json={"agent": AGENT, "full_on": ["sun"], "full_every_days": 3})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["agent_chooses_full"] is True
    assert body["full_on"] == [] and body["full_every_days"] == 0


def test_an_agent_that_cannot_capture_is_refused_with_its_own_reason(agent_client):
    client, app = agent_client
    declare(app, ["verify"], blocked="no vmware.thumbprint is configured")

    response = client.post(f"{API}/schedules/{VM}", json={"agent": AGENT})

    assert response.status_code == 400
    assert "no vmware.thumbprint is configured" in response.text


def test_an_unknown_agent_is_refused(agent_client):
    client, _ = agent_client
    response = client.post(f"{API}/schedules/{VM}", json={"agent": "NOBODY"})
    assert response.status_code == 400 and AGENT in response.text


# ---------------------------------------------------------------------------
# schedules an agent keeps itself
# ---------------------------------------------------------------------------


def test_a_schedule_the_agent_keeps_itself_is_listed_as_it_reports_it():
    """ACME-DESK fires its own Hyper-V push; that schedule exists nowhere else, so
    the Schedules page lists it from the report (2026-10-03: overdue 7.5 days,
    unseen there)."""
    from vmbackup.health import site_vm_schedules

    payload = json.dumps({"vms_detail": [
        {"name": "linux-hv01", "schedule": {
            "scheduled": True, "enabled": True, "days": "mon,tue , wed",
            "time_of_day": "23:00", "timezone": "", "overdue": True, "never": False,
            "next_due_utc": "2026-10-03T23:00:00Z",
            "last_success_utc": "2026-09-24T18:29:30Z",
            "last_attempt_state": "failed",
            "last_attempt_detail": "registry key marked for deletion ",
        }},
        {"name": "10000", "schedule": {"scheduled": False}},
        {"name": "no-schedule-block"},
    ]})

    entries = site_vm_schedules(payload)

    assert [e["vm"] for e in entries] == ["linux-hv01"]
    assert entries[0]["days"] == ["mon", "tue", "wed"]
    assert entries[0]["overdue"] and entries[0]["last_attempt_state"] == "failed"
    assert entries[0]["last_attempt_detail"] == "registry key marked for deletion"
    assert site_vm_schedules("") == [] and site_vm_schedules("not json") == []


# ---------------------------------------------------------------------------
# retrying a machine that did not answer (a laptop asleep at the scheduled time)
# ---------------------------------------------------------------------------


def a_failure(job: str, detail: str) -> dict:
    return envelope(RESULT, {"job": job, "state": "failed", "evidence": "", "detail": detail,
                             "finished_utc": utcnow_iso()}, sender=AGENT)


def at(hhmm: str) -> datetime:
    hour, minute = (int(x) for x in hhmm.split(":"))
    return MONDAY_0105.replace(hour=hour, minute=minute)


def test_an_unreachable_machine_is_tried_again_every_half_hour_within_the_grace(database, delivered):
    schedule(database)
    scheduler = scheduler_for(database)
    first = scheduler.tick(MONDAY_0105)[0]
    record_results(database, a_site(), [a_failure(first, f"{VM} is unreachable: ConnectTimeout")])

    assert scheduler.tick(at("01:20")) == []          # not yet: 15 minutes
    again = scheduler.tick(at("01:36"))               # 31 minutes after the first attempt
    assert len(again) == 1 and len(delivered) == 2
    assert database.get_schedule(VM)["last_job_id"] == again[0]
    record_results(database, a_site(), [a_failure(again[0], f"{VM} is unreachable: timed out")])
    assert scheduler.tick(at("01:50")) == []          # 14 minutes after the retry
    assert len(scheduler.tick(at("02:07"))) == 1

    # Past the six-hour grace, today's slot is given up; tomorrow's runs as usual.
    record_results(database, a_site(), [a_failure(delivered[-1]["job"]["id"], f"{VM} is unreachable: x")])
    assert scheduler.tick(at("07:10")) == []
    assert len(scheduler.tick(TUESDAY_0105)) == 1


def test_any_other_failure_is_not_repeated(database, delivered):
    schedule(database)
    scheduler = scheduler_for(database)
    first = scheduler.tick(MONDAY_0105)[0]
    record_results(database, a_site(), [a_failure(first, f"{VM}: wbadmin ended with exit code 5")])
    assert scheduler.tick(at("02:00")) == [] and len(delivered) == 1


def test_a_local_schedule_is_never_retried_this_way(database, delivered):
    schedule(database, agent="")
    database.record_schedule_run(VM, job_id="local-1", when="2026-09-14T01:05:00Z",
                                 status="failed", is_full=True)
    assert scheduler_for(database)._retry_decision(database.get_schedule(VM), at("02:00"), 6 * 3600) is None


# ------------------------------------------------- the manager backs nothing up
# 2026-10-14: mail01, the last VM the manager captured itself, moved to
# ACME-VMWARE; backup.local_backups is off by default from then on.

def test_a_schedule_with_no_agent_is_not_run_here_and_says_so_once_a_day(database, delivered):
    scheduler = scheduler_for(database)
    scheduler.config.backup = SimpleNamespace(local_backups=False)
    said = []
    scheduler.log = SimpleNamespace(warning=said.append, info=lambda m: None, debug=lambda m: None)
    schedule(database, agent="")

    assert scheduler.tick(now=MONDAY_0105) == []
    assert scheduler.tick(now=MONDAY_0105.replace(minute=6)) == []
    assert len(said) == 1 and "names no agent" in said[0] and "does not back up or restore" in said[0]
    assert delivered == [], "nothing sent anywhere, and _resolve_moids (vSphere) was never reached"


def test_the_manager_never_backs_up_itself_whatever_an_old_config_says(config_path: Path):
    """P27, 2026-10-21: off for good - an old file's local_backups: true is read and ignored."""
    from vmbackup.config import LOCAL_BACKUPS_OFF

    assert "local_backups: true" in config_path.read_text()
    assert load_config(str(config_path)).backup.local_backups is False
    lines = [line for line in config_path.read_text().splitlines() if "local_backups" not in line]
    config_path.write_text("\n".join(lines) + "\n")
    assert load_config(str(config_path)).backup.local_backups is False, "unset means off"
    assert "does not back up or restore VMs itself" in LOCAL_BACKUPS_OFF


def test_the_manager_has_no_backup_restore_or_job_routes(config_path: Path, token: str):
    """P27 step 2: the manager's own job, restore, plan, boot-check, VM and
    repository routes are gone, not merely refused."""
    import vmbackup.api as api_module

    app = api_module.create_app(str(config_path))      # local_backups: true in the file, ignored
    with TestClient(app) as client:
        for method, path, body in (("post", "/jobs", {"vm": "w11"}), ("get", "/jobs", None),
                                   ("post", "/restore", {"vm": "w11", "output_dir": "/tmp/r"}),
                                   ("get", "/restore/plan?vm=w11", None),
                                   ("get", "/backup/plan?vm=w11", None), ("post", "/bootchecks", {"vm": "w11"}),
                                   ("get", "/bootchecks", None), ("get", "/vms", None),
                                   ("get", "/backups/vms", None), ("get", "/repository", None),
                                   ("get", "/vms/w11/retention", None)):
            answer = getattr(client, method)(f"{API}{path}", **({"json": body} if body is not None else {}),
                                             headers={"X-API-Token": token})
            assert answer.status_code in (404, 405), (path, answer.status_code, answer.text)
        # The removals ledger stays: it is the record of what was deleted.
        assert client.get(f"{API}/removals", headers={"X-API-Token": token}).status_code == 200

    with TestClient(api_module.create_app(str(config_path))) as client:
        refused = client.post(f"{API}/schedules/w11", json={"time_of_day": "01:00"},
                              headers={"X-API-Token": token})
    assert refused.status_code == 400 and "must name the agent" in refused.text



# --- schedule CRUD, now that every schedule names its agent (P27, 2026-10-21) --------
# Moved from test_api.py, where they used schedules the manager ran itself.


def test_create_a_schedule_for_the_requested_pattern(agent_client):
    """Daily, full on Sunday and Thursday - the pattern that was asked for."""
    client, app = agent_client
    declare(app, ["capture", "verify"])
    response = client.post(f"{API}/schedules/{VM}", json={
        "agent": AGENT, "enabled": True, "time_of_day": "02:00",
        "days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"], "full_on": ["sun", "thu"],
        "full_every_days": 0, "timezone": "", "disks": [], "verify": True})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["vm"] == VM and body["time_of_day"] == "02:00" and body["full_on"] == ["sun", "thu"]
    assert body["next_run_utc"] is not None, "computed server-side so the UI does not reimplement it"


def test_schedule_can_be_read_back_and_updated(agent_client):
    client, app = agent_client
    declare(app, ["capture", "verify"])
    client.post(f"{API}/schedules/{VM}", json={"agent": AGENT, "time_of_day": "02:00",
                                               "days": ["sun"], "full_on": ["sun"]})
    updated = client.post(f"{API}/schedules/{VM}", json={"time_of_day": "23:30"})
    assert updated.status_code == 200, updated.text
    assert updated.json()["time_of_day"] == "23:30"
    assert updated.json()["days"] == ["sun"] and updated.json()["agent"] == AGENT, "a partial update keeps the rest"
    assert client.get(f"{API}/schedules/{VM}").json()["time_of_day"] == "23:30"


def test_a_schedule_can_leave_its_vm_out_of_offsite(agent_client):
    client, app = agent_client
    declare(app, ["capture", "verify"])
    created = client.post(f"{API}/schedules/{VM}", json={"agent": AGENT, "time_of_day": "02:00",
                                                         "days": ["sun"]}).json()
    assert created["offsite"] is True
    updated = client.post(f"{API}/schedules/{VM}", json={"offsite": False}).json()
    assert updated["offsite"] is False and updated["days"] == ["sun"]
    assert client.post(f"{API}/schedules/{VM}", json={"time_of_day": "03:00"}).json()["offsite"] is False


def test_schedule_can_be_deleted(agent_client):
    client, app = agent_client
    declare(app, ["capture", "verify"])
    client.post(f"{API}/schedules/{VM}", json={"agent": AGENT, "time_of_day": "02:00"})
    assert client.post(f"{API}/schedules/{VM}/delete").status_code == 200
    assert client.get(f"{API}/schedules/{VM}").status_code == 404
    assert client.post(f"{API}/schedules/{VM}/delete").status_code == 404


def test_schedule_rejects_a_bad_time(agent_client):
    client, app = agent_client
    declare(app, ["capture", "verify"])
    response = client.post(f"{API}/schedules/{VM}", json={"agent": AGENT, "time_of_day": "25:00"})
    assert response.status_code == 400 and "HH:MM" in response.json()["error"]["message"]


def test_schedule_keeps_disk_keys_that_look_like_nothing_special(agent_client):
    client, app = agent_client
    declare(app, ["capture", "verify"])
    body = client.post(f"{API}/schedules/{VM}", json={"agent": AGENT, "disks": ["2000", "2001"]}).json()
    assert body["disks"] == ["2000", "2001"]


# --- a capture that cannot be delivered is offered until its deadline ------------

def _stamp(hours: float) -> str:
    from datetime import timedelta
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _undelivered(database, monkeypatch, *, vm=VM, deadline_hours=None, job_id=None):
    """A capture recorded but not delivered: the agent did not answer."""
    def down(site, message, **kwargs):
        raise DispatchError(f"'{site.name}' did not answer within 45s")

    monkeypatch.setattr(dispatch_module, "deliver", down)
    with pytest.raises(DispatchError):
        dispatch_module.dispatch(database, a_site(), kind="capture", vm=vm,
                                 params={"backup_type": "incremental"}, job_id=job_id or "",
                                 deadline_utc=_stamp(deadline_hours) if deadline_hours is not None else "")
    return [row for row in database.list_dispatches(limit=50) if row["vm"] == vm][0]["id"]


def test_a_capture_is_offered_again_until_its_deadline_not_three_times(database, monkeypatch):
    job = _undelivered(database, monkeypatch, deadline_hours=5)
    for _ in range(6):   # an hour and a half of rounds with the agent still down
        dispatch_module.retry_pending(database, {AGENT: a_site()})
    assert database.get_dispatch(job)["state"] == "queued"
    assert database.get_dispatch(job)["attempts"] == 7

    monkeypatch.setattr(dispatch_module, "deliver",
                        lambda site, message, **kw: {"accepted": True, "queued_utc": utcnow_iso()})
    [outcome] = dispatch_module.retry_pending(database, {AGENT: a_site()})
    assert outcome["delivered"] and database.get_dispatch(job)["state"] != "queued"


def test_past_its_deadline_an_undelivered_capture_is_expired_and_its_schedule_says_so(
        database, monkeypatch):
    schedule(database)
    job = _undelivered(database, monkeypatch, deadline_hours=-1)
    database.record_schedule_run(VM, job_id=job, when=utcnow_iso(), status="queued", is_full=False)
    tried = []
    monkeypatch.setattr(dispatch_module, "deliver", lambda *a, **k: tried.append(1))

    [outcome] = dispatch_module.retry_pending(database, {AGENT: a_site()})

    assert outcome["expired"] and not tried
    row = database.get_dispatch(job)
    assert row["state"] == "expired" and "not delivered before its deadline" in row["detail"]
    assert database.get_schedule(VM)["last_status"] == "expired"


def test_an_unreachable_agent_is_tried_once_a_round_not_once_per_job(database, monkeypatch):
    for n in range(4):
        _undelivered(database, monkeypatch, vm=f"vm{n}", deadline_hours=5)
    tries = []

    def down(site, message, **kwargs):
        tries.append(message["job"]["id"])
        raise DispatchError("no route to host")

    monkeypatch.setattr(dispatch_module, "deliver", down)
    dispatch_module.retry_pending(database, {AGENT: a_site()})
    assert len(tries) == 1


def test_a_job_sent_by_hand_with_no_deadline_still_stops_after_three_tries(database, monkeypatch):
    job = _undelivered(database, monkeypatch)
    for _ in range(5):
        dispatch_module.retry_pending(database, {AGENT: a_site()})
    row = database.get_dispatch(job)
    assert row["state"] == "queued" and row["attempts"] == 3


# --- a weekly full that did not succeed is made up the next night -------------

WEDNESDAY_0105 = datetime(2026, 9, 16, 1, 5, tzinfo=timezone.utc)


def a_result_no_type(job: str, state: str = "success") -> dict:
    """What a Docker agent sends: no backup_type in its metrics."""
    return envelope(RESULT, {"job": job, "state": state, "evidence": "captured", "detail": "",
                             "finished_utc": utcnow_iso(), "metrics": {}}, sender=AGENT)


def last_week_full(database):
    """The schedule's last full a week ago, as its last settled result left it."""
    with database._lock:
        database._conn.execute("UPDATE schedules SET last_full_utc = ? WHERE vm = ?",
                               ("2026-09-07T01:30:00Z", VM))
        database._conn.commit()


def kinds(delivered):
    return [m["job"]["params"]["backup_type"] for m in delivered]


def test_a_full_that_failed_is_made_up_the_next_night_until_one_succeeds(database, delivered):
    schedule(database)                                     # full on Monday
    last_week_full(database)  # last week's
    scheduler = scheduler_for(database)
    monday = scheduler.tick(MONDAY_0105)
    record_results(database, a_site(), [a_result(monday[0], "failed")])
    tuesday = scheduler.tick(TUESDAY_0105)
    record_results(database, a_site(), [a_result_of(tuesday[0], "full", "2026-09-15T01:40:00Z")])
    scheduler.tick(WEDNESDAY_0105)

    assert kinds(delivered) == ["full", "full", "incremental"]


def test_a_full_that_was_never_delivered_is_made_up_too(database, delivered, monkeypatch):
    schedule(database)
    last_week_full(database)
    scheduler = scheduler_for(database)

    def down(site, message, **kwargs):
        raise DispatchError("no route to host")

    monkeypatch.setattr(dispatch_module, "deliver", down)
    scheduler.tick(MONDAY_0105)
    assert database.get_schedule(VM)["last_full_utc"] == "2026-09-07T01:30:00Z"

    # Monday's job is offered until its deadline (01:00 + 6 h grace), then expired.
    [expired] = dispatch_module.retry_pending(database, {AGENT: a_site()})
    assert expired["expired"] and database.get_schedule(VM)["last_status"] == "expired"

    sent = []
    monkeypatch.setattr(dispatch_module, "deliver",
                        lambda site, message, **kw: sent.append(message) or
                        {"accepted": True, "queued_utc": utcnow_iso()})
    scheduler.tick(TUESDAY_0105)
    assert [m["job"]["params"]["backup_type"] for m in sent] == ["full"]


def test_an_agent_that_does_not_say_the_type_has_the_full_it_was_sent_counted(database, delivered):
    schedule(database)
    scheduler = scheduler_for(database)
    monday = scheduler.tick(MONDAY_0105)
    record_results(database, a_site(), [a_result_no_type(monday[0])])
    assert database.get_schedule(VM)["last_full_utc"]
    scheduler.tick(TUESDAY_0105)
    assert kinds(delivered) == ["full", "incremental"]


def test_a_full_run_early_by_a_window_still_counts_and_a_missed_one_does_not():
    """The 02:00 schedule's Sunday full ran at 00:39 (the site's window starts at
    midnight): not owed. A last full from the Sunday before: owed."""
    from vmbackup.schedulemath import is_full_run

    s = {"time_of_day": "02:00", "timezone": "UTC", "full_on": "sun", "days": "mon,tue,wed,thu,fri,sat,sun"}
    thursday = datetime(2026, 10, 22, 2, 0, tzinfo=timezone.utc)
    assert not is_full_run({**s, "last_full_utc": "2026-10-18T00:39:45Z"}, thursday, thursday)
    assert is_full_run({**s, "last_full_utc": "2026-10-11T00:39:45Z"}, thursday, thursday)


def test_an_agent_kept_schedule_says_what_its_backups_show_about_fulls():
    """2026-11-27: the Schedules page said "each capture is a full" for every
    schedule an agent keeps - true of a Docker project, false of the VMware and
    Hyper-V sites' incrementals. It now reads the VM's held backups."""
    import json

    from vmbackup.health import site_vm_schedules

    def vm(name, runs, fulls):
        return {"name": name, "runs": runs, "fulls": fulls,
                "schedule": {"scheduled": True, "time_of_day": "01:00", "days": "mon"}}

    payload = json.dumps({"vms_detail": [
        vm("w11", 5, [["2026-11-15T05:01:02Z", 1], ["2026-11-22T05:01:18Z", 1]]),
        vm("gitlab", 2, [["2026-11-26T05:11:57Z", 1], ["2026-11-27T05:11:09Z", 1]]),
        vm("new", 1, [["2026-11-27T05:00:00Z", 1]]),
    ]})
    found = {e["vm"]: e for e in site_vm_schedules(payload)}
    assert found["w11"]["full_pattern"] == "incrementals"
    assert found["w11"]["last_full_utc"] == "2026-11-22T05:01:18Z"
    assert found["gitlab"]["full_pattern"] == "every_full"
    assert found["new"]["full_pattern"] == "unknown", "one backup shows nothing yet"
