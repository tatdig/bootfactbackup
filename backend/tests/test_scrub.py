"""The scheduled integrity scrub: when it fires, what it records, what it reports.

E2 makes `vmbackup verify` run itself. The interesting behaviour is not the
hashing -- that is E1 and is tested in test_verify.py -- but the three things
around it: the schedule arithmetic, what gets written when a scrub fails or is
interrupted, and what `/monitor` says about it.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path


from vmbackup.config import ScrubConfig, load_config
from vmbackup.db import Database
from vmbackup.scrub import (
    OVERDUE_GRACE_SECONDS,
    STATUS_FAILED,
    STATUS_NEVER,
    STATUS_OK,
    STATUS_PROBLEMS,
    STATUS_RUNNING,
    Scrubber,
    describe_scrub,
    next_scrub_due,
    scrub_due,
    scrub_problem_vms,
    scrub_state,
    scrub_summary,
)


def utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=timezone.utc)


def a_scrub(**overrides) -> ScrubConfig:
    base = ScrubConfig(
        enabled=True,
        time_of_day="03:00",
        days="sun",
        timezone="UTC",
        limit=0,
        grace_seconds=0,
        poll_seconds=300,
    )
    return replace(base, **overrides) if overrides else base


def make_db(workspace: Path) -> Database:
    return Database(str(workspace / "scrub-test.db"))


def seed_image(db: Database, *, vm: str = "w11") -> None:
    """Put one verifiable image in the repository.

    The staleness alarm is gated on there being something to verify, so a test
    about being overdue has to give the repository something in it.
    """
    db.create_job(
        job_id="job1", vm=vm, moid="vm-29", status="success", verify=True
    )
    db.update_job("job1", finished_utc="2026-09-12T02:00:00Z")
    db.upsert_disk(
        "job1",
        disk_key="2000",
        status="success",
        image="/repo/w11-disk2000.raw",
        size_bytes=1024,
        backup_type="full",
    )


# ---------------------------------------------------------------------------
# Schedule arithmetic
# ---------------------------------------------------------------------------
#
# 2026-09-13 is a Sunday; 2026-09-14 is a Monday. Verified against the calendar
# rather than assumed, because a wrong weekday would make every test below agree
# with a wrong implementation.


def test_sunday_is_sunday():
    assert utc(2026, 9, 13).strftime("%a") == "Sun"
    assert utc(2026, 9, 14).strftime("%a") == "Mon"


def test_a_weekly_scrub_is_not_due_before_its_time_once_the_last_slot_is_covered():
    """In the hour before Sunday's slot, the *previous* Sunday is covered."""
    covered = "2026-09-06T03:00:05Z"

    assert scrub_due(a_scrub(), utc(2026, 9, 13, 2, 59), last_run_utc=covered) is None


def test_a_weekly_scrub_is_due_at_its_time():
    assert scrub_due(a_scrub(), utc(2026, 9, 13, 3, 0)) == utc(2026, 9, 13, 3, 0)


def test_a_weekly_scrub_is_not_due_on_the_wrong_day_once_covered():
    covered = "2026-09-13T03:00:05Z"

    assert scrub_due(a_scrub(), utc(2026, 9, 14, 3, 0), last_run_utc=covered) is None


def test_a_scrub_owed_from_last_week_is_still_owed():
    """The catch-up rule, stated directly.

    A weekly scrub whose previous slot was never covered is due even though
    today is not Sunday. Without this, an outage silently costs a week of
    assurance: the appliance comes back and does nothing until next Sunday.
    """
    assert scrub_due(a_scrub(), utc(2026, 9, 16, 3, 0)) == utc(2026, 9, 13, 3, 0)


def test_a_scrub_that_already_ran_is_not_due_again():
    """The rule that stops a scrub restarting every poll interval."""
    ran = "2026-09-13T03:00:05Z"

    assert scrub_due(a_scrub(), utc(2026, 9, 13, 4, 0), last_run_utc=ran) is None


def test_a_scrub_fires_again_the_following_week():
    ran = "2026-09-13T03:00:05Z"

    assert scrub_due(
        a_scrub(), utc(2026, 9, 20, 3, 0), last_run_utc=ran
    ) == utc(2026, 9, 20, 3, 0)


def test_a_disabled_scrub_is_never_due():
    assert scrub_due(a_scrub(enabled=False), utc(2026, 9, 13, 3, 0)) is None


def test_a_missed_scrub_still_runs_by_default():
    """The deliberate difference from a backup schedule.

    A backup missed by more than its grace window is skipped, because firing a
    week-old backup at an arbitrary moment is worse than skipping it. A scrub
    only reads, so skipping it silently costs a week of assurance.
    """
    # Due Sunday 03:00, the appliance comes back on Tuesday.
    assert scrub_due(a_scrub(), utc(2026, 9, 15, 10, 0)) == utc(2026, 9, 13, 3, 0)


def test_a_missed_scrub_can_be_bounded_if_asked():
    bounded = a_scrub(grace_seconds=6 * 3600)

    assert scrub_due(bounded, utc(2026, 9, 15, 10, 0)) is None


def test_next_due_reports_the_pending_slot_when_overdue():
    """An overdue scrub must not look comfortably scheduled for next week."""
    assert next_scrub_due(a_scrub(), utc(2026, 9, 15, 10, 0)) == utc(2026, 9, 13, 3, 0)


def test_next_due_reports_next_week_once_this_week_has_run():
    ran = "2026-09-13T03:00:05Z"

    assert next_scrub_due(
        a_scrub(), utc(2026, 9, 14, 10, 0), last_run_utc=ran
    ) == utc(2026, 9, 20, 3, 0)


def test_a_daily_scrub_fires_every_day():
    daily = a_scrub(days="mon,tue,wed,thu,fri,sat,sun")

    assert scrub_due(daily, utc(2026, 9, 14, 3, 0)) == utc(2026, 9, 14, 3, 0)
    assert scrub_due(daily, utc(2026, 9, 15, 3, 0)) == utc(2026, 9, 15, 3, 0)


def test_describe_says_what_will_be_checked():
    assert "every image" in describe_scrub(a_scrub())
    assert "newest 5" in describe_scrub(a_scrub(limit=5))
    assert describe_scrub(a_scrub(enabled=False)) == "disabled"


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------


def test_a_scrub_run_is_recorded_with_its_outcome(workspace: Path):
    db = make_db(workspace)
    scrub_id = db.start_scrub()

    running = db.latest_scrub()
    assert running["status"] == STATUS_RUNNING
    assert running["finished_utc"] is None

    db.finish_scrub(
        scrub_id,
        status=STATUS_OK,
        checked=3,
        problems=0,
        counts={"ok": 3},
        seconds=12.5,
    )

    done = db.latest_scrub()
    assert done["status"] == STATUS_OK
    assert done["checked"] == 3
    assert done["counts"] == {"ok": 3}
    assert done["finished_utc"] is not None
    assert done["seconds"] == 12.5


def test_problem_images_round_trip_through_the_database(workspace: Path):
    db = make_db(workspace)
    scrub_id = db.start_scrub()
    problems = [
        {
            "vm": "w11",
            "disk_key": "2000",
            "job_id": "abc",
            "image": "/repo/w11.raw",
            "status": "mismatch",
            "detail": "the bytes on disk do not match",
        }
    ]

    db.finish_scrub(
        scrub_id,
        status=STATUS_PROBLEMS,
        checked=3,
        problems=1,
        counts={"ok": 2, "mismatch": 1},
        problem_images=problems,
    )

    stored = db.latest_scrub()
    assert stored["problems"] == 1
    assert stored["problem_images"] == problems


def test_the_latest_scrub_is_the_newest_one(workspace: Path):
    db = make_db(workspace)

    first = db.start_scrub(when="2026-09-06T03:00:00Z")
    db.finish_scrub(first, status=STATUS_OK, when="2026-09-06T03:05:00Z")
    second = db.start_scrub(when="2026-09-13T03:00:00Z")
    db.finish_scrub(second, status=STATUS_PROBLEMS, problems=2, when="2026-09-13T03:05:00Z")

    assert db.latest_scrub()["status"] == STATUS_PROBLEMS
    assert [row["status"] for row in db.recent_scrubs(5)] == [
        STATUS_PROBLEMS,
        STATUS_OK,
    ]


def test_an_interrupted_scrub_is_closed_out_at_startup(workspace: Path):
    """A reboot mid-scrub must not leave a row that looks in progress forever.

    Otherwise `running` suppresses the staleness alarm and the repository goes
    unverified indefinitely while monitoring reports that a scrub is under way.
    """
    db = make_db(workspace)
    db.start_scrub(when="2026-09-13T03:00:00Z")

    assert db.latest_scrub()["status"] == STATUS_RUNNING

    assert db.fail_orphan_scrubs("the appliance restarted") == 1

    closed = db.latest_scrub()
    assert closed["status"] == STATUS_FAILED
    assert "restarted" in closed["error"]


def test_closing_orphans_touches_nothing_that_finished(workspace: Path):
    db = make_db(workspace)
    done = db.start_scrub()
    db.finish_scrub(done, status=STATUS_OK)

    assert db.fail_orphan_scrubs("nothing to do") == 0
    assert db.latest_scrub()["status"] == STATUS_OK


# ---------------------------------------------------------------------------
# The Scrubber
# ---------------------------------------------------------------------------


def scrubber(config_path: Path, workspace: Path) -> Scrubber:
    config = load_config(str(config_path))
    config = replace(config, scrub=a_scrub())
    return Scrubber(config, Database(str(workspace / "scrubber.db")))


def test_the_scrubber_runs_when_due_and_records_an_empty_repository(
    config_path: Path, workspace: Path
):
    """No images is a clean result, not a failure: a fresh appliance has none."""
    worker = scrubber(config_path, workspace)

    record = worker.tick(now=utc(2026, 9, 13, 3, 0))

    assert record is not None
    assert record["status"] == STATUS_OK
    assert record["checked"] == 0


def test_the_scrubber_does_not_run_twice_for_one_slot(config_path: Path, workspace: Path):
    worker = scrubber(config_path, workspace)

    assert worker.tick(now=utc(2026, 9, 13, 3, 0)) is not None
    assert worker.tick(now=utc(2026, 9, 13, 3, 5)) is None


def test_a_disabled_scrubber_never_runs(config_path: Path, workspace: Path):
    config = replace(load_config(str(config_path)), scrub=a_scrub(enabled=False))
    worker = Scrubber(config, Database(str(workspace / "off.db")))

    assert worker.tick(now=utc(2026, 9, 13, 3, 0)) is None


def test_a_failing_scrub_is_recorded_as_failed_not_as_clean(
    config_path: Path, workspace: Path, monkeypatch
):
    """The distinction the whole feature rests on.

    A scrub that could not run tells you nothing about the images. If it were
    recorded as 'ok', a broken repository would look verified.
    """
    import vmbackup.scrub as scrub_module

    worker = scrubber(config_path, workspace)

    def explode(*args, **kwargs):
        raise OSError("the repository is not mounted")

    monkeypatch.setattr(scrub_module, "verify_repository", explode)

    record = worker.tick(now=utc(2026, 9, 13, 3, 0))

    assert record["status"] == STATUS_FAILED
    assert "not mounted" in record["error"]
    # And the run still counts as having happened, so it does not retry in a
    # tight loop against a repository that is still missing.
    assert worker.tick(now=utc(2026, 9, 13, 3, 5)) is None


def test_the_scrubber_reports_failing_images(config_path: Path, workspace: Path, monkeypatch):
    import vmbackup.scrub as scrub_module
    from vmbackup.verify import ImageCheck, VerifyReport

    def fake_verify(database, **kwargs):
        report = VerifyReport()
        report.checks.append(
            ImageCheck(
                vm="w11",
                disk_key="2000",
                job_id="abc",
                image="/repo/gone.raw",
                kind="blake2b-sparse",
                status="missing",
                detail="the image file is not on disk",
            )
        )
        report.checks.append(
            ImageCheck(
                vm="w11",
                disk_key="2001",
                job_id="abc",
                image="/repo/fine.raw",
                kind="blake2b-sparse",
                status="ok",
            )
        )
        return report

    monkeypatch.setattr(scrub_module, "verify_repository", fake_verify)

    record = scrubber(config_path, workspace).tick(now=utc(2026, 9, 13, 3, 0))

    assert record["status"] == STATUS_PROBLEMS
    assert record["checked"] == 2
    assert record["problems"] == 1
    assert record["problem_images"][0]["vm"] == "w11"
    assert record["problem_images"][0]["status"] == "missing"


# ---------------------------------------------------------------------------
# What monitoring is told
# ---------------------------------------------------------------------------


def state_for(workspace: Path, scrub: ScrubConfig, db: Database, when: datetime):
    config = replace(load_config(str(workspace / "config.yaml")), scrub=scrub)
    return scrub_state(config, db, now=when)


def a_config(workspace: Path, scrub: ScrubConfig):
    return replace(load_config(str(workspace / "config.yaml")), scrub=scrub)


def test_a_fresh_appliance_reports_never_and_is_not_overdue(
    config_path: Path, workspace: Path
):
    """An appliance with no backups has nothing to verify, so nothing is owed.

    Without the `images_to_verify` gate every new install would alarm on the
    first day, about a check that has no work to do.
    """
    config = a_config(workspace, a_scrub())
    state = scrub_state(config, make_db(workspace), now=utc(2026, 9, 14, 12, 0))

    assert state["status"] == STATUS_NEVER
    assert state["last_started_utc"] is None
    assert state["problems"] == 0
    assert state["images_to_verify"] == 0
    assert state["overdue"] is False
    # ... but the scrub is still owed the most recent slot, and will run as soon
    # as the repository has something in it.
    assert state["next_due_utc"] == "2026-09-13T03:00:00Z"


def test_a_scrub_pending_within_the_grace_is_not_yet_overdue(
    config_path: Path, workspace: Path
):
    """It may legitimately be waiting for a running backup."""
    config = a_config(workspace, a_scrub())
    db = make_db(workspace)
    seed_image(db)

    state = scrub_state(config, db, now=utc(2026, 9, 13, 4, 0))

    assert state["due"] is True
    assert state["overdue"] is False


def test_a_scrub_missed_by_more_than_the_grace_is_overdue(
    config_path: Path, workspace: Path
):
    config = a_config(workspace, a_scrub())
    db = make_db(workspace)
    seed_image(db)

    moment = utc(2026, 9, 13, 3, 0) + timedelta(seconds=OVERDUE_GRACE_SECONDS + 60)
    state = scrub_state(config, db, now=moment)

    assert state["overdue"] is True
    assert scrub_summary(state)["scrub_overdue"] == 1


def test_a_recent_scrub_reports_its_counts_and_age(config_path: Path, workspace: Path):
    config = a_config(workspace, a_scrub())
    db = make_db(workspace)
    scrub_id = db.start_scrub(when="2026-09-13T03:00:00Z")
    db.finish_scrub(
        scrub_id,
        status=STATUS_OK,
        checked=4,
        counts={"ok": 3, "removed": 1},
        seconds=42.0,
        when="2026-09-13T03:05:00Z",
    )

    state = scrub_state(config, db, now=utc(2026, 9, 13, 4, 0))

    assert state["status"] == STATUS_OK
    assert state["checked"] == 4
    assert state["counts"] == {"ok": 3, "removed": 1}
    assert state["last_finished_utc"] == "2026-09-13T03:05:00Z"
    # 55 minutes after the finish.
    assert state["last_age_seconds"] == 3300
    assert state["next_due_utc"] == "2026-09-20T03:00:00Z"


def test_a_failed_scrub_reports_zero_problems_but_is_not_silent(
    config_path: Path, workspace: Path
):
    """The trap this design exists to avoid.

    A failed scrub has found no problems, so a naive implementation would report
    "0 problems" and the repository would look verified.
    """
    config = a_config(workspace, a_scrub())
    db = make_db(workspace)
    scrub_id = db.start_scrub(when="2026-09-13T03:00:00Z")
    db.finish_scrub(
        scrub_id,
        status=STATUS_FAILED,
        error="OSError: the repository is not mounted",
        when="2026-09-13T03:00:01Z",
    )

    state = scrub_state(config, db, now=utc(2026, 9, 13, 4, 0))
    summary = scrub_summary(state)

    assert state["status"] == STATUS_FAILED
    assert summary["scrub_problems"] == 0
    assert summary["scrub_failed"] == 1


def test_a_problem_scrub_is_visible_in_the_summary(config_path: Path, workspace: Path):
    config = a_config(workspace, a_scrub())
    db = make_db(workspace)
    scrub_id = db.start_scrub(when="2026-09-13T03:00:00Z")
    db.finish_scrub(
        scrub_id,
        status=STATUS_PROBLEMS,
        checked=2,
        problems=2,
        counts={"ok": 0, "mismatch": 1, "missing": 1},
        problem_images=[
            {"vm": "w11", "disk_key": "2000", "status": "mismatch", "detail": "x"},
            {"vm": "w11", "disk_key": "2001", "status": "missing", "detail": "y"},
        ],
        when="2026-09-13T03:05:00Z",
    )

    state = scrub_state(config, db, now=utc(2026, 9, 13, 4, 0))

    assert scrub_summary(state)["scrub_problems"] == 2
    assert scrub_problem_vms(state) == {"w11": 2}


def test_a_running_scrub_does_not_look_overdue(config_path: Path, workspace: Path):
    """A scrub in flight is late but not missing; alarming would be noise."""
    config = a_config(workspace, a_scrub())
    db = make_db(workspace)
    db.start_scrub(when="2026-09-13T03:00:00Z")

    moment = utc(2026, 9, 13, 3, 0) + timedelta(seconds=OVERDUE_GRACE_SECONDS + 600)
    state = scrub_state(config, db, now=moment)

    assert state["status"] == STATUS_RUNNING
    assert state["running"] is True
    assert state["overdue"] is False


def test_a_failed_scrub_does_not_mark_any_vm(config_path: Path, workspace: Path):
    """A scrub that never ran must not implicate a VM."""
    state = {
        "status": STATUS_FAILED,
        "problem_images": [{"vm": "w11", "status": "missing"}],
    }

    assert scrub_problem_vms(state) == {}


def test_problem_vms_are_empty_before_the_first_scrub():
    assert scrub_problem_vms({"status": STATUS_NEVER, "problem_images": []}) == {}


def test_the_summary_is_all_numbers_so_no_trigger_sees_null(
    config_path: Path, workspace: Path
):
    config = a_config(workspace, a_scrub())
    state = scrub_state(config, make_db(workspace), now=utc(2026, 9, 14, 12, 0))

    for key, value in scrub_summary(state).items():
        assert isinstance(value, int), f"{key} is {type(value).__name__}, not int"


def test_a_disabled_scrub_reports_no_next_due(config_path: Path, workspace: Path):
    config = a_config(workspace, a_scrub(enabled=False))
    state = scrub_state(config, make_db(workspace), now=utc(2026, 9, 14, 12, 0))

    assert state["enabled"] is False
    assert state["next_due_utc"] is None
    assert state["overdue"] is False


def test_a_limited_scrub_records_what_it_covered(config_path: Path, workspace: Path):
    config = a_config(workspace, a_scrub(limit=3))
    worker = Scrubber(config, Database(str(workspace / "limited.db")))

    record = worker.tick(now=utc(2026, 9, 13, 3, 0))

    assert record["limited"] == 3


def test_the_actor_records_who_asked(workspace: Path):
    db = make_db(workspace)

    assert db.start_scrub(actor="cli") is not None
    assert db.latest_scrub()["actor"] == "cli"


def test_a_partial_check_does_not_satisfy_a_full_schedule(
    config_path: Path, workspace: Path
):
    """The trap a `--record --limit` would otherwise spring.

    A quick check of the newest few images is a reasonable thing for an operator
    to record, but it must not stop the full sweep from running: "verified" would
    then mean something weaker than the schedule promises, with nothing saying so.
    """
    config = a_config(workspace, a_scrub())
    db = make_db(workspace)
    seed_image(db)

    # A one-image check, recorded and clean.
    partial = db.start_scrub(limited=1, actor="cli", when="2026-09-13T03:00:00Z")
    db.finish_scrub(
        partial, status=STATUS_OK, checked=1, counts={"ok": 1},
        when="2026-09-13T03:01:00Z",
    )

    state = scrub_state(config, db, now=utc(2026, 9, 13, 4, 0))

    # Reported as the last sweep ...
    assert state["status"] == STATUS_OK
    assert state["limited"] == 1
    # ... but it does not cover the slot, so the full sweep is still owed.
    assert state["last_qualifying_utc"] is None
    assert state["due"] is True


def test_a_full_check_does_satisfy_the_schedule(config_path: Path, workspace: Path):
    config = a_config(workspace, a_scrub())
    db = make_db(workspace)
    seed_image(db)

    full = db.start_scrub(limited=0, when="2026-09-13T03:00:00Z")
    db.finish_scrub(full, status=STATUS_OK, checked=1, when="2026-09-13T03:01:00Z")

    state = scrub_state(config, db, now=utc(2026, 9, 13, 4, 0))

    assert state["last_qualifying_utc"] == "2026-09-13T03:00:00Z"
    assert state["due"] is False


def test_a_limited_schedule_is_satisfied_by_a_limited_sweep(
    config_path: Path, workspace: Path
):
    """The comparison must be against the *configured* coverage.

    A schedule that checks the newest 5 images would otherwise never be satisfied
    by its own runs and would sweep forever.
    """
    config = a_config(workspace, a_scrub(limit=5))
    db = make_db(workspace)
    seed_image(db)

    run = db.start_scrub(limited=5, when="2026-09-13T03:00:00Z")
    db.finish_scrub(run, status=STATUS_OK, checked=5, when="2026-09-13T03:01:00Z")

    state = scrub_state(config, db, now=utc(2026, 9, 13, 4, 0))

    assert state["due"] is False


def test_the_scrubber_ignores_a_partial_run_when_deciding(config_path: Path, workspace: Path):
    """The same rule at the tick, not just in the reported state."""
    config = a_config(workspace, a_scrub())
    worker = Scrubber(config, Database(str(workspace / "partial.db")))

    partial = worker.db.start_scrub(limited=1, actor="cli", when="2026-09-13T03:00:00Z")
    worker.db.finish_scrub(partial, status=STATUS_OK, when="2026-09-13T03:01:00Z")

    record = worker.tick(now=utc(2026, 9, 13, 4, 0))

    assert record is not None, "the full sweep was suppressed by a partial check"
    assert record["limited"] == 0
