"""A site's production hours and the backup window they leave (the project's design notes).

The window logic decides when a scheduled backup may still start, so it must be
right on the site's own clock - across midnight, across a weekend, and across a
daylight-saving change - and refuse hours it cannot use, in words.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from tests.test_agent_schedules import (AGENT, MONDAY_0105, VM, agent_client, database, delivered,  # noqa: F401
                                        schedule, scheduler_for)
from vmbackup.windows import (WindowError, check_timezone, describe, in_production, next_production_start,
                              normalised, parse_production, start_deadline, view, window_at)

NY = "America/New_York"
OFFICE = {"mon": "07:00-19:00", "tue": "07:00-19:00", "wed": "07:00-19:00", "thu": "07:00-19:00",
          "fri": "07:00-19:00", "sat": "09:00-13:00"}


def utc(*parts) -> datetime:
    return datetime(*parts, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# reading the hours
# ---------------------------------------------------------------------------

def test_hours_are_normalised_to_every_weekday():
    stored = normalised({"mon": " 07:00 - 19:00 ", "sun": ""})
    assert stored == {"mon": "07:00-19:00", "tue": "", "wed": "", "thu": "", "fri": "", "sat": "", "sun": ""}
    assert normalised({"fri": "08:00-24:00"})["fri"] == "08:00-24:00"


@pytest.mark.parametrize("production, says", [
    ({"monday": "07:00-19:00"}, "not a weekday"),
    ({"mon": "7-19"}, "not a range"),
    ({"mon": "19:00-07:00"}, "two days' ranges"),
    ({"mon": "07:00-07:00"}, "ends before it starts"),
    ({"mon": "08:00-24:30"}, "ends after midnight"),
    ("mon-fri", "per weekday"),
])
def test_hours_that_cannot_be_used_are_refused_in_words(production, says):
    with pytest.raises(WindowError, match=says):
        parse_production(production)


def test_a_time_zone_is_required_and_must_exist():
    assert check_timezone(NY).key == NY
    for bad in ("", "Mars/Olympus", "../etc"):
        with pytest.raises(WindowError):
            check_timezone(bad)


def test_the_description_joins_days_with_the_same_hours():
    assert describe(OFFICE) == "mon-fri 07:00-19:00, sat 09:00-13:00"
    assert describe({}) == "no production hours (always a backup window)"
    assert describe({"mon": "07:00-19:00", "wed": "07:00-19:00"}) == "mon 07:00-19:00, wed 07:00-19:00"


# ---------------------------------------------------------------------------
# the window, on the site's clock
# ---------------------------------------------------------------------------

def test_production_is_read_on_the_sites_wall_clock():
    # Wednesday 2026-10-14, EDT (UTC-4): 10:00 local is busy, 22:00 local is not.
    assert in_production(utc(2026, 10, 14, 14), NY, OFFICE)
    assert not in_production(utc(2026, 10, 15, 2), NY, OFFICE)
    assert not in_production(utc(2026, 10, 18, 14), NY, OFFICE), "Sunday has no production"


def test_tonights_window_runs_from_the_end_of_production_to_its_next_start():
    start, end = window_at(utc(2026, 10, 15, 6), NY, OFFICE)          # 02:00 Thursday local
    assert (start, end) == (utc(2026, 10, 14, 23), utc(2026, 10, 15, 11))


def test_a_weekend_is_one_long_window():
    start, end = window_at(utc(2026, 10, 18, 12), NY, OFFICE)         # Sunday noon
    assert start == utc(2026, 10, 17, 17)                             # Saturday 13:00 EDT
    assert end == utc(2026, 10, 19, 11)                               # Monday 07:00 EDT


def test_during_production_the_window_shown_is_the_next_one():
    assert window_at(utc(2026, 10, 14, 14), NY, OFFICE) == (utc(2026, 10, 14, 23), utc(2026, 10, 15, 11))


def test_daylight_saving_moves_the_window_with_the_site():
    # 2026-11-01 the US falls back: Monday 07:00 is 12:00 UTC (EST), not 11:00.
    assert next_production_start(utc(2026, 11, 1, 12), NY, OFFICE) == utc(2026, 11, 2, 12)


def test_production_until_midnight_leaves_a_window_from_midnight():
    """All five sites, 2026-10-14: 08:00-24:00 every day - the window is 00:00-08:00, not 23:59:59."""
    late = {day: "08:00-24:00" for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")}
    assert window_at(utc(2026, 10, 15, 6), NY, late) == (utc(2026, 10, 15, 4), utc(2026, 10, 15, 12))
    assert in_production(utc(2026, 10, 15, 3, 59, 59), NY, late)
    assert not in_production(utc(2026, 10, 15, 4), NY, late)


def test_a_site_with_no_production_has_no_end_to_its_window():
    assert window_at(utc(2026, 10, 15, 6), NY, {}) is None
    assert next_production_start(utc(2026, 10, 15, 6), NY, {}) is None


# ---------------------------------------------------------------------------
# when a scheduled backup may still start
# ---------------------------------------------------------------------------

def test_a_night_backup_may_not_start_once_production_begins():
    slot = utc(2026, 10, 15, 6)                                       # 02:00 local
    grace = utc(2026, 10, 15, 12)                                     # 08:00 local
    assert start_deadline(slot, grace, NY, OFFICE) == utc(2026, 10, 15, 11)   # 07:00 local


def test_the_grace_deadline_stands_when_it_is_earlier():
    slot = utc(2026, 10, 15, 0)                                       # 20:00 local
    assert start_deadline(slot, utc(2026, 10, 15, 6), NY, OFFICE) == utc(2026, 10, 15, 6)


def test_a_slot_inside_production_hours_keeps_its_grace():
    """A computer backed up in the day was scheduled there on purpose."""
    slot = utc(2026, 10, 14, 16)                                      # 12:00 local, Wednesday
    assert start_deadline(slot, utc(2026, 10, 14, 22), NY, OFFICE) == utc(2026, 10, 14, 22)


def test_the_view_says_what_unset_means():
    shown = view("ACME-X", None)
    assert shown["configured"] is False and "6-hour grace" in shown["describe"]
    assert set(shown["production"]) == {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}


# ---------------------------------------------------------------------------
# the scheduler and the API
# ---------------------------------------------------------------------------

def test_the_scheduler_ends_a_nights_deadline_at_production_start(database, delivered):  # noqa: F811
    # The agent's site starts work at 05:00 UTC on Mondays: the 01:00 UTC slot may start until then.
    database.set_site_window(AGENT, timezone_name="UTC", production={"mon": "05:00-17:00"})
    schedule(database)
    scheduler_for(database).tick(MONDAY_0105)
    assert delivered[-1]["job"]["deadline_utc"] == "2026-09-14T05:00:00Z"


def test_without_hours_the_scheduler_keeps_the_grace_deadline(database, delivered):  # noqa: F811
    schedule(database)
    scheduler_for(database).tick(MONDAY_0105)
    assert delivered[-1]["job"]["deadline_utc"] == "2026-09-14T07:00:00Z"


def test_hours_that_cannot_be_read_fall_back_to_the_grace_deadline(database, delivered):  # noqa: F811
    database.set_site_window(AGENT, timezone_name="Nowhere/Gone", production={"mon": "05:00-17:00"})
    schedule(database)
    scheduler_for(database).tick(MONDAY_0105)
    assert delivered[-1]["job"]["deadline_utc"] == "2026-09-14T07:00:00Z"


def test_the_api_sets_shows_and_clears_a_sites_hours(agent_client):  # noqa: F811
    client, _app = agent_client
    saved = client.post(f"/api/v1/sites/{AGENT}/window",
                        json={"timezone": NY, "production": OFFICE, "actor": "it.pro"})
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["configured"] and body["timezone"] == NY and body["updated_by"] == "it.pro"
    assert body["production"]["sat"] == "09:00-13:00" and body["production"]["sun"] == ""
    assert body["window"]["start_utc"] < body["window"]["end_utc"]

    listed = next(s for s in client.get("/api/v1/sites").json()["sites"] if s["name"] == AGENT)
    assert listed["window"]["describe"] == "mon-fri 07:00-19:00, sat 09:00-13:00"

    cleared = client.post(f"/api/v1/sites/{AGENT}/window/delete")
    assert cleared.status_code == 200 and cleared.json()["configured"] is False


@pytest.mark.parametrize("body, says", [
    ({"timezone": "Mars/Olympus", "production": OFFICE}, "not a time zone"),
    ({"timezone": NY, "production": {"mon": "19:00-07:00"}}, "two days"),
    ({"timezone": NY, "production": {}, "colour": "red"}, ""),
])
def test_the_api_refuses_what_it_cannot_use_and_stores_nothing(agent_client, body, says):  # noqa: F811
    client, app = agent_client
    response = client.post(f"/api/v1/sites/{AGENT}/window", json=body)
    assert response.status_code in (400, 422)
    assert says in response.text
    assert app.state.context.require_database().get_site_window(AGENT) is None


def test_a_site_this_manager_does_not_configure_is_not_found(agent_client):  # noqa: F811
    client, _app = agent_client
    response = client.post("/api/v1/sites/NOBODY/window", json={"timezone": NY, "production": {}})
    assert response.status_code == 404


# ---------------------------------------------------------------------------
# the site decides when: schedules are queued when its window opens
# ---------------------------------------------------------------------------

from datetime import date, time  # noqa: E402

from vmbackup.windows import effective_schedule, queue_time  # noqa: E402

LATE = {day: "08:00-24:00" for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")}


@pytest.mark.parametrize("production, expected", [
    (OFFICE, time(0, 0)),                                  # starts later: queued at midnight
    ({"thu": "00:00-06:00"}, time(6, 0)),                 # a night shift: when it ends
    ({"thu": "00:00-24:00"}, None),                       # busy all day: the schedule's own time
    ({}, time(0, 0)),                                     # no production that day
])
def test_a_day_is_queued_at_its_first_minute_outside_production(production, expected):
    assert queue_time(NY, production, date(2026, 10, 15)) == expected     # a Thursday


def test_with_hours_the_site_decides_the_time_and_zone():
    stored = {"site": "ACME-VMWARE", "timezone": NY, "production": LATE}
    effective = effective_schedule({"vm": "w11", "time_of_day": "19:00", "timezone": "UTC"}, stored,
                                   utc(2026, 10, 15, 2))
    assert (effective["time_of_day"], effective["timezone"], effective["window_site"]) == ("00:00", NY, "ACME-VMWARE")
    unchanged = effective_schedule({"vm": "w11", "time_of_day": "19:00", "timezone": "UTC"}, None)
    assert (unchanged["time_of_day"], unchanged["window_site"]) == ("19:00", "")


def test_the_scheduler_queues_at_the_window_and_lets_it_run_to_production(database, delivered):  # noqa: F811
    """linux-hv01 ran at 23:00 UTC - 19:00 EDT, inside the new work hours. With hours set,
    its time no longer matters: it is queued when the window opens and may start until 08:00."""
    database.set_site_window(AGENT, timezone_name="UTC", production=LATE)
    schedule(database, time_of_day="23:00")
    sent = scheduler_for(database).tick(datetime(2026, 9, 14, 0, 0, 30, tzinfo=timezone.utc))
    assert len(sent) == 1
    assert delivered[-1]["job"]["deadline_utc"] == "2026-09-14T08:00:00Z", "the window, not the 6 h grace"
    assert scheduler_for(database).tick(datetime(2026, 9, 14, 23, 0, tzinfo=timezone.utc)) == [], \
        "its old 23:00 slot no longer fires"


def test_the_api_says_when_a_schedule_is_really_queued(agent_client):  # noqa: F811
    client, app = agent_client
    database = app.state.context.require_database()
    database.upsert_schedule(VM, {"time_of_day": "23:00", "timezone": "UTC", "agent": AGENT,
                                  "days": "mon,tue,wed,thu,fri,sat,sun"})
    shown = next(s for s in client.get("/api/v1/schedules").json()["schedules"] if s["vm"] == VM)
    assert shown["queued_at"]["source"] == "time" and shown["queued_at"]["time_of_day"] == "23:00"
    client.post(f"/api/v1/sites/{AGENT}/window", json={"timezone": NY, "production": LATE})
    shown = next(s for s in client.get("/api/v1/schedules").json()["schedules"] if s["vm"] == VM)
    assert shown["queued_at"] == {"source": "window", "site": AGENT, "time_of_day": "00:00", "timezone": NY}
    # Midnight in New York, on EDT or EST (the test runs on today's date).
    from zoneinfo import ZoneInfo  # noqa: PLC0415

    local = datetime.fromisoformat(shown["next_run_utc"].replace("Z", "+00:00")).astimezone(ZoneInfo(NY))
    assert (local.hour, local.minute) == (0, 0), shown["next_run_utc"]


def test_the_api_says_when_a_later_backup_made_a_failure_good(agent_client):  # noqa: F811
    client, app = agent_client
    database = app.state.context.require_database()
    database.upsert_schedule(VM, {"time_of_day": "02:00", "agent": AGENT})
    for job, state, at in (("f1", "failed", "2026-10-14T06:01:37Z"), ("ok", "success", "2026-10-14T14:06:00Z")):
        database.record_dispatch(job_id=job, agent=AGENT, kind="capture", vm=VM, created_utc=at, payload="{}")
        database.record_result(job, status=state, evidence="", detail="", finished_utc=at)
    database.record_schedule_run(VM, job_id="f1", when="2026-10-14T06:00:00Z", status="failed", is_full=False)
    shown = next(s for s in client.get("/api/v1/schedules").json()["schedules"] if s["vm"] == VM)
    assert shown["last_status"] == "failed" and shown["later_success_utc"] == "2026-10-14T14:06:00Z"
