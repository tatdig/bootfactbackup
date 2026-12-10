"""Backup windows, phase 1: the agent works its queue in order and keeps deadlines.

the project's design notes. The manager now sends each scheduled capture with a
deadline (its slot plus the grace window) and a plan (its expected size, from the
VM's own recent captures); the agent runs a job somebody asked for by hand first,
then the planned ones smallest first, re-reads the queue after every job, and
settles a job whose deadline has passed as ``expired`` instead of starting it.
"""

from __future__ import annotations

import json

import pytest

from tests.test_agent_schedules import (AGENT as SCHED_AGENT, MONDAY_0105, VM as SCHED_VM, a_site,
                                        database, delivered, schedule, scheduler_for)  # noqa: F401
from tests.test_dispatch import AGENT, MANAGER, jobs_script, received, run_args  # noqa: F401
from vmbackup.dispatch import record_results
from vmbackup.protocol import (JOB_EXPIRED, RESULT, build_job, envelope, job_deadline_passed, job_plan,
                               job_problem)


def a_capture(job_id: str, vm: str, *, plan=None, deadline: str = "", created: str = "2026-10-15T06:00:00Z"):
    return build_job(job_id=job_id, agent=AGENT, kind="capture", params={"vm": vm, "backup_type": "incremental"},
                     manager=MANAGER, created_utc=created, deadline_utc=deadline, plan=plan)


def ran_in(jobs_script, tmp_path, monkeypatch, *, now: str = "", during=None):
    order = []

    def execute(job, args, progress=None):
        order.append(job["params"]["vm"])
        if during:
            during(len(order))
        return {"state": "success", "evidence": f"{job['params']['vm']} captured", "detail": "", "metrics": {}}

    monkeypatch.setattr(jobs_script, "execute", execute)
    written = jobs_script.run_once(run_args(tmp_path), now=now)
    return order, written


# ---------------------------------------------------------------------------
# the order
# ---------------------------------------------------------------------------

def test_a_job_asked_for_by_hand_goes_first_then_the_smallest(jobs_script, tmp_path, monkeypatch):
    received(jobs_script, tmp_path, a_capture("aaaa0001", "big", plan={"expected_bytes": 30 * 2**30}))
    received(jobs_script, tmp_path, a_capture("aaaa0002", "small", plan={"expected_bytes": 5 * 2**20}))
    received(jobs_script, tmp_path, a_capture("aaaa0003", "medium", plan={"expected_bytes": 2 * 2**30}))
    received(jobs_script, tmp_path, a_capture("ffff0004", "by-hand"))           # no plan: somebody is waiting
    order, _ = ran_in(jobs_script, tmp_path, monkeypatch)
    assert order == ["by-hand", "small", "medium", "big"]


def test_the_managers_order_comes_before_size(jobs_script, tmp_path, monkeypatch):
    received(jobs_script, tmp_path, a_capture("aaaa0001", "first", plan={"order": 1, "expected_bytes": 10**12}))
    received(jobs_script, tmp_path, a_capture("aaaa0002", "second", plan={"order": 2, "expected_bytes": 1}))
    order, _ = ran_in(jobs_script, tmp_path, monkeypatch)
    assert order == ["first", "second"]


def test_without_any_plan_the_oldest_job_runs_first(jobs_script, tmp_path, monkeypatch):
    """Today's agents ran by job id - effectively random. Unplanned work is now first come, first served."""
    received(jobs_script, tmp_path, a_capture("0000aaaa", "later", created="2026-10-15T06:00:05Z"))
    received(jobs_script, tmp_path, a_capture("ffffffff", "earlier", created="2026-10-15T06:00:01Z"))
    order, _ = ran_in(jobs_script, tmp_path, monkeypatch)
    assert order == ["earlier", "later"]


def test_a_job_that_arrives_mid_batch_takes_its_place_in_the_order(jobs_script, tmp_path, monkeypatch):
    received(jobs_script, tmp_path, a_capture("aaaa0001", "running-first", plan={"expected_bytes": 1}))
    received(jobs_script, tmp_path, a_capture("aaaa0002", "long", plan={"expected_bytes": 10**12}))

    def arrive(count):
        if count == 1:   # while the first job runs, a short one is delivered
            received(jobs_script, tmp_path, a_capture("aaaa0003", "short-late", plan={"expected_bytes": 100}))

    order, _ = ran_in(jobs_script, tmp_path, monkeypatch, during=arrive)
    assert order == ["running-first", "short-late", "long"]


def test_each_job_still_runs_once(jobs_script, tmp_path, monkeypatch):
    for index in range(5):
        received(jobs_script, tmp_path, a_capture(f"aaaa000{index}", f"vm{index}", plan={"expected_bytes": index}))
    order, written = ran_in(jobs_script, tmp_path, monkeypatch)
    assert sorted(order) == [f"vm{i}" for i in range(5)] and len(written) == 5
    again, _ = ran_in(jobs_script, tmp_path, monkeypatch)
    assert again == []


# ---------------------------------------------------------------------------
# the deadline
# ---------------------------------------------------------------------------

def test_a_job_past_its_deadline_is_settled_expired_not_started(jobs_script, tmp_path, monkeypatch):
    received(jobs_script, tmp_path, a_capture("aaaa0001", "late", deadline="2026-10-15T12:00:00Z"))
    received(jobs_script, tmp_path, a_capture("aaaa0002", "in-time", deadline="2026-10-15T14:00:00Z"))
    order, written = ran_in(jobs_script, tmp_path, monkeypatch, now="2026-10-15T13:00:00Z")
    assert order == ["in-time"]
    expired = next(r for r in written if r["job"] == "aaaa0001")
    assert expired["state"] == JOB_EXPIRED and "deadline 2026-10-15T12:00:00Z had passed" in expired["detail"]
    ledger = jobs_script.read_ledger(tmp_path / "agent-jobs.json")
    assert ledger["aaaa0001"]["result"] == JOB_EXPIRED and ledger["aaaa0001"]["state"] == "settled"
    assert not list((tmp_path / "jobs").glob("*.json")), "both left the queue"


@pytest.mark.parametrize("deadline", ["", "tomorrow morning", "2026-10-15T23:00:00Z"])
def test_no_readable_deadline_or_a_future_one_never_expires_a_job(deadline):
    job = a_capture("aaaa0001", "x", deadline=deadline)["job"]
    if deadline == "tomorrow morning":
        job["deadline_utc"] = deadline     # build_job does not check it; the reader must not trip
    assert not job_deadline_passed(job, "2026-10-15T13:00:00Z")


def test_the_manager_reads_expired_as_not_a_failure(database):  # noqa: F811
    """An expired scheduled capture leaves the schedule's status `expired`, so no
    "last run failed" alarm - lateness, if it matters, is the overdue alarm's."""
    from tests.test_agent_schedules import schedule as make_schedule

    make_schedule(database)
    database.record_dispatch(job_id="aaaa0001", agent=SCHED_AGENT, kind="capture", vm=SCHED_VM,
                             created_utc="2026-09-14T01:05:00Z", payload="{}")
    database.record_schedule_run(SCHED_VM, job_id="aaaa0001", when="2026-09-14T01:05:00Z",
                                 status="dispatched", is_full=True)
    expired = envelope(RESULT, {"job": "aaaa0001", "state": JOB_EXPIRED, "evidence": "",
                                "detail": "not started: its deadline had passed",
                                "finished_utc": "2026-09-14T08:00:00Z"}, sender=SCHED_AGENT)
    assert record_results(database, a_site(), [expired])["stored"] == 1
    assert database.get_dispatch("aaaa0001")["state"] == JOB_EXPIRED
    assert database.get_schedule(SCHED_VM)["last_status"] == JOB_EXPIRED


# ---------------------------------------------------------------------------
# the plan on the wire
# ---------------------------------------------------------------------------

def test_a_plan_is_advice_an_older_agent_ignores():
    message = a_capture("aaaa0001", "x", plan={"order": 3, "expected_bytes": 1024})
    assert message["job"]["plan"] == {"order": 3, "expected_bytes": 1024}
    assert "plan" not in message["job"]["params"], "a parameter would be refused by an older agent"
    assert job_problem(message, agent=AGENT) is None


@pytest.mark.parametrize("plan, kept", [
    ({"order": -1, "expected_bytes": "big", "colour": "red"}, {}),
    ({"order": True}, {}),
    ({"expected_bytes": 0}, {"expected_bytes": 0}),
])
def test_unreadable_advice_is_dropped_never_refused(plan, kept):
    message = a_capture("aaaa0001", "x", plan=plan)
    assert message["job"].get("plan", {}) == kept
    assert job_problem(message, agent=AGENT) is None
    message["job"]["plan"] = plan              # as if sent by a careless manager
    assert job_plan(message["job"]) == {k: float(v) for k, v in kept.items()}


# ---------------------------------------------------------------------------
# what the scheduler sends
# ---------------------------------------------------------------------------

def test_a_scheduled_capture_carries_its_deadline_and_expected_size(database, delivered):  # noqa: F811
    schedule(database)
    for index, (when, size) in enumerate([("2026-09-10T01:20:00Z", 4 * 2**30), ("2026-09-11T01:20:00Z", 6 * 2**30)]):
        job_id = f"past{index}"
        database.record_dispatch(job_id=job_id, agent=SCHED_AGENT, kind="capture", vm=SCHED_VM, created_utc=when,
                                 payload=json.dumps({"job": {"params": {"backup_type": "full"}}}))
        database.record_result(job_id, status="success", evidence="", detail="", finished_utc=when,
                               metrics=json.dumps({"stored_bytes": size, "backup_type": "full"}))

    scheduler_for(database).tick(MONDAY_0105)

    job = delivered[-1]["job"]
    assert job["params"]["backup_type"] == "full"
    assert job["plan"] == {"expected_bytes": 5 * 2**30}       # the median of its fulls
    # Its slot (01:00) plus the six-hour grace the scheduler already allows itself.
    assert job["deadline_utc"] == "2026-09-14T07:00:00Z"


def test_a_vm_never_captured_is_sent_without_advice(database, delivered):  # noqa: F811
    schedule(database)
    scheduler_for(database).tick(MONDAY_0105)
    assert "plan" not in delivered[0]["job"]
    assert delivered[0]["job"]["deadline_utc"] == "2026-09-14T07:00:00Z"
