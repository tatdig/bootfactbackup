"""The schedule a site holds, as its config defines it and its report carries it.

`vmbackup.sitesched` is shared by the script that fires a push and the script
that writes the report, so this pins what both rely on: the file's shape and its
validation, and the two different faults the report distinguishes — a VM that has
gone quiet (``overdue``) and one that a schedule promises and has never captured
(``never``).
"""

from __future__ import annotations

import textwrap
from datetime import datetime, timezone
from pathlib import Path

import pytest

from vmbackup.sitesched import (
    OVERDUE_GRACE_SECONDS,
    ScheduleConfigError,
    describe_vm,
    load_attempts,
    load_schedule_config,
    summarise,
)

NOW = datetime(2026, 9, 22, 12, 0, tzinfo=timezone.utc)


def write_config(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "site.yaml"
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return path


def test_a_missing_file_is_not_an_error(tmp_path):
    """A site with no schedule is one somebody pushes by hand, which is where
    this deployment started. Only a *broken* file is a fault."""
    config = load_schedule_config(tmp_path / "absent.yaml")

    assert config["schedules"] == {}
    assert config["grace_seconds"] > 0


def test_a_schedule_is_parsed_the_way_the_appliance_parses_one(tmp_path):
    config = load_schedule_config(write_config(tmp_path, """
        grace_seconds: 3600
        schedules:
          linux-hv01:
            days: "mon,wed,fri"
            time_of_day: "23:30"
            timezone: "UTC"
    """))

    entry = config["schedules"]["linux-hv01"]
    assert entry["days"] == "mon,wed,fri"
    assert entry["time_of_day"] == "23:30"
    assert entry["timezone"] == "UTC"
    assert entry["enabled"] is True
    assert config["grace_seconds"] == 3600
    # Every capture at a site is a full, so the schedule never has to say which
    # weekdays are fulls — and does not accept the keys that would.
    assert entry["full_on"] == ""


def test_the_full_only_keys_are_not_read_from_the_file(tmp_path):
    """Client Hyper-V has no reference-point backup: every capture at a site is
    already a full, so a `full_on` in the file is not a setting — and must not be
    silently honoured, which would make the site believe in incrementals it will
    never take."""
    config = load_schedule_config(write_config(tmp_path, """
        schedules:
          linux-hv01:
            full_on: "sun"
            full_every_days: 7
    """))

    entry = config["schedules"]["linux-hv01"]
    assert entry["full_on"] == ""
    assert entry["full_every_days"] == 0


def test_a_bad_day_list_is_refused_with_a_reason(tmp_path):
    with pytest.raises(ScheduleConfigError) as exc:
        load_schedule_config(write_config(tmp_path, """
            schedules:
              linux-hv01:
                days: "someday"
        """))
    assert "must name at least one weekday" in str(exc.value)


def test_a_bad_time_or_timezone_is_refused(tmp_path):
    with pytest.raises(ScheduleConfigError) as exc:
        load_schedule_config(write_config(tmp_path, """
            schedules:
              linux-hv01:
                time_of_day: "7pm"
        """))
    assert "not usable" in str(exc.value)

    with pytest.raises(ScheduleConfigError) as exc:
        load_schedule_config(write_config(tmp_path, """
            schedules:
              linux-hv01:
                timezone: "Mars/Olympus"
        """))
    assert "not usable" in str(exc.value)


def test_a_damaged_file_is_refused_rather_than_silently_empty(tmp_path):
    """Empty would read as "nothing is scheduled", which is a claim, not a gap."""
    path = tmp_path / "site.yaml"
    path.write_text("schedules: [ this is not a mapping\n", encoding="utf-8")

    with pytest.raises(ScheduleConfigError):
        load_schedule_config(path)


def an_entry() -> dict:
    return {"vm": "linux-hv01", "enabled": True, "days": "mon,tue,wed,thu,fri,sat,sun",
            "time_of_day": "23:00", "timezone": "UTC", "full_on": "", "full_every_days": 0}


def test_a_capture_inside_the_schedule_is_not_overdue():
    block = describe_vm(an_entry(), newest_utc="2026-09-22T01:00:00Z", now=NOW)

    assert block["scheduled"] is True
    assert block["overdue"] is False
    assert block["never"] is False
    assert block["overdue_seconds"] == -1
    assert block["expected_max_gap_seconds"] == 86400
    assert block["next_due_utc"] == "2026-09-22T23:00:00Z"


def test_a_vm_past_its_gap_plus_the_grace_is_overdue():
    """Daily schedule, last capture two days ago: the fault monitoring exists for."""
    block = describe_vm(an_entry(), newest_utc="2026-09-20T01:00:00Z", now=NOW)

    assert block["overdue"] is True
    assert block["overdue_seconds"] == int(
        (NOW - datetime(2026, 9, 20, 1, 0, tzinfo=timezone.utc)).total_seconds()
        - 86400 - OVERDUE_GRACE_SECONDS
    )


def test_a_scheduled_vm_with_no_capture_is_never_not_overdue():
    """A site has no "schedule created at" to measure lateness from.

    Inventing one from the config file's mtime would let an unrelated edit reset
    the clock on a VM that has been failing for a week, so it is reported as its
    own fact — the same split the appliance makes between never_backed_up and
    overdue.
    """
    block = describe_vm(an_entry(), newest_utc="", now=NOW)

    assert block["never"] is True
    assert block["overdue"] is False
    assert block["last_success_utc"] == ""
    assert block["last_success_age_seconds"] == -1


def test_an_unscheduled_vm_is_reported_as_unscheduled_not_as_a_failure():
    block = describe_vm(None, newest_utc="2026-09-22T01:00:00Z", now=NOW)

    assert block["scheduled"] is False
    assert block["overdue"] is False and block["never"] is False
    assert block["grace_seconds"] == -1 and block["expected_max_gap_seconds"] == -1
    assert block["next_due_utc"] == ""


def test_the_last_attempt_travels_with_the_schedule():
    """So the appliance can say *why* a site VM is overdue, not just that it is."""
    attempt = {"attempt_utc": "2026-09-22T11:00:00Z", "ok": False,
               "detail": "the host did not confirm the push (exit 1): no heartbeat"}
    block = describe_vm(an_entry(), newest_utc="2026-09-20T01:00:00Z", attempt=attempt, now=NOW)

    assert block["last_attempt_utc"] == "2026-09-22T11:00:00Z"
    assert block["last_attempt_ok"] == 0
    assert "did not confirm" in block["last_attempt_detail"]


def test_the_last_attempt_time_is_read_from_the_ledger_the_schedule_script_writes():
    """The script records started_utc / finished_utc / state, not attempt_utc;
    reading only the older key left every report without a time (2026-10-03)."""
    settled = {"state": "failed", "started_utc": "2026-10-03T15:00:12Z",
               "finished_utc": "2026-10-03T15:00:13Z",
               "detail": "Illegal operation attempted on a registry key"}
    block = describe_vm(an_entry(), newest_utc="2026-09-24T18:29:30Z", attempt=settled, now=NOW)
    assert block["last_attempt_utc"] == "2026-10-03T15:00:12Z"
    assert block["last_attempt_finished_utc"] == "2026-10-03T15:00:13Z"
    assert block["last_attempt_ok"] == 0

    running = {"state": "running", "started_utc": "2026-10-03T15:41:42Z"}
    block = describe_vm(an_entry(), newest_utc="2026-09-24T18:29:30Z", attempt=running, now=NOW)
    assert block["last_attempt_utc"] == "2026-10-03T15:41:42Z"
    assert block["last_attempt_finished_utc"] == ""          # still in flight

    unscheduled = describe_vm(None, newest_utc="", attempt=settled, now=NOW)
    assert unscheduled["last_attempt_utc"] == "2026-10-03T15:00:12Z"


def test_the_older_ledger_shape_still_reads_as_settled_when_recorded():
    block = describe_vm(an_entry(), newest_utc="2026-09-20T01:00:00Z", now=NOW,
                        attempt={"attempt_utc": "2026-09-22T11:00:00Z", "ok": True})
    assert block["last_attempt_utc"] == "2026-09-22T11:00:00Z"
    assert block["last_attempt_finished_utc"] == "2026-09-22T11:00:00Z"


def test_the_tally_counts_each_fault_separately():
    blocks = [
        describe_vm(an_entry(), newest_utc="2026-09-22T01:00:00Z", now=NOW),   # fine
        describe_vm(an_entry(), newest_utc="2026-09-20T01:00:00Z", now=NOW),   # overdue
        describe_vm(an_entry(), newest_utc="", now=NOW),                        # never
        describe_vm(None, newest_utc="2026-09-22T01:00:00Z", now=NOW),          # unscheduled
        describe_vm(an_entry(), newest_utc="2026-09-22T01:00:00Z", now=NOW,
                    attempt={"attempt_utc": "2026-09-22T11:00:00Z", "ok": False,
                             "detail": "x"}),                                   # failed attempt
    ]

    assert summarise(blocks) == {
        "scheduled": 4, "overdue": 1, "never": 1, "unscheduled": 1,
        "failed_attempts": 1, "running": 0,
    }


def test_a_push_in_flight_is_counted_apart_from_a_failure():
    """The work outlives the tick that started it, so "not yet finished" is a
    state an operator will see on every scheduled capture."""
    running = describe_vm(
        an_entry(), newest_utc="2026-09-22T01:00:00Z", now=NOW,
        attempt={"state": "running", "started_utc": "2026-09-22T11:59:00Z"},
    )

    tally = summarise([running])
    assert tally["running"] == 1
    assert tally["failed_attempts"] == 0


def test_the_attempt_ledger_is_read_leniently(tmp_path):
    """It is a convenience beside the repository, which is the record."""
    path = tmp_path / "state.json"
    path.write_text('{"linux-hv01": {"attempt_utc": "x", "ok": true}}', encoding="utf-8")
    assert load_attempts(path)["linux-hv01"]["ok"] is True

    path.write_text("{ truncated", encoding="utf-8")
    assert load_attempts(path) == {}
    assert load_attempts(tmp_path / "absent.json") == {}


def test_a_site_schedule_is_not_described_with_the_full_half():
    """The appliance's description ends "(full on sunday)"; copied verbatim for a
    site it reads "(full on never)", which sounds like the opposite of the truth.
    Every capture at a site is a full."""
    from vmbackup.sitesched import describe_site

    assert describe_site(an_entry()) == "23:00 on daily"
    assert describe_site({**an_entry(), "days": "mon,wed,fri"}) == "23:00 on mon,wed,fri"
    assert "full" not in describe_site(an_entry())


# --- the manager's copy (review, 2026-11-09) --------------------------------
# Every site reported its VMs "unscheduled": the manager schedules them, and the
# report read only the site's own file. The copy the manager sends is read instead.

def write_copy(state_dir: Path, schedules: dict) -> None:
    from vmbackup.ownsched import store

    store(state_dir, {"schedules": schedules, "window": None, "grace_seconds": 21600,
                      "margin_seconds": 7200, "sent_utc": "2026-09-22T00:00:00Z"},
          received_utc="2026-09-22T00:00:01Z")


def test_the_managers_copy_reads_as_a_schedule(tmp_path):
    from vmbackup.sitesched import load_manager_copy

    write_copy(tmp_path, {
        "a1-test": {"days": "mon,tue,wed,thu,fri,sat,sun", "time_of_day": "02:00",
                    "timezone": "America/New_York", "enabled": 1, "full_on": "sun"},
        "PC-TEST01": {"days": ["mon"], "time_of_day": "02:00", "timezone": "UTC", "enabled": 0},
        "broken": {"days": "", "time_of_day": "02:00", "timezone": "UTC", "enabled": 1},
        "bad-zone": {"days": "mon", "time_of_day": "02:00", "timezone": "Nowhere/Else", "enabled": 1},
    })
    config = load_manager_copy(tmp_path)

    assert config is not None and config["source"] == "manager"
    assert set(config["schedules"]) == {"a1-test", "PC-TEST01"}
    assert config["schedules"]["a1-test"]["enabled"] is True
    assert config["schedules"]["PC-TEST01"]["enabled"] is False
    assert config["schedules"]["PC-TEST01"]["days"] == "mon"
    # The manager's overdue grace, so the site calls a VM late when the manager does.
    assert config["grace_seconds"] == OVERDUE_GRACE_SECONDS


def test_no_copy_is_none(tmp_path):
    from vmbackup.sitesched import load_manager_copy

    assert load_manager_copy(tmp_path) is None
    (tmp_path / "schedule-copy.json").write_text("not json", encoding="utf-8")
    assert load_manager_copy(tmp_path) is None


def test_a_vm_late_by_the_copy_is_counted_overdue(tmp_path):
    from vmbackup.sitesched import load_manager_copy

    write_copy(tmp_path, {"a1-test": {"days": "mon,tue,wed,thu,fri,sat,sun", "time_of_day": "02:00",
                                      "timezone": "UTC", "enabled": 1}})
    config = load_manager_copy(tmp_path)
    entry = config["schedules"]["a1-test"]
    grace = config["grace_seconds"]
    late = describe_vm(entry, newest_utc="2026-09-20T12:00:00Z", now=NOW, grace_seconds=grace)
    fresh = describe_vm(entry, newest_utc="2026-09-22T02:30:00Z", now=NOW, grace_seconds=grace)

    assert late["overdue"] is True and fresh["overdue"] is False
    assert summarise([late, fresh]) == {"scheduled": 2, "overdue": 1, "never": 0, "unscheduled": 0,
                                        "failed_attempts": 0, "running": 0}
