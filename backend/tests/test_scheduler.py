"""Schedule arithmetic.

The due-date rules are pure functions taking a synthetic ``now``, so these tests
never wait for a clock. They pin down the exact pattern that was asked for:
daily runs with full backups on nominated weekdays and incrementals between.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from vmbackup.scheduler import (
    ScheduleError,
    decide,
    describe,
    is_full_run,
    next_instant,
    parse_days,
    parse_keys,
    parse_time_of_day,
    resolve_timezone,
)

UTC = timezone.utc


def schedule(**overrides):
    base = {
        "vm": "w11",
        "enabled": 1,
        "time_of_day": "02:00",
        "days": "mon,tue,wed,thu,fri,sat,sun",
        "full_on": "sun,thu",
        "full_every_days": 0,
        "timezone": "UTC",
        "last_run_utc": None,
        "last_full_utc": None,
    }
    base.update(overrides)
    return base


def at(year: int, month: int, day: int, hour: int, minute: int = 0, second: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=UTC)


# 2026-09-13 is a Sunday; the 17th is a Thursday.
SUNDAY = (2026, 9, 13)
MONDAY = (2026, 9, 14)
THURSDAY = (2026, 9, 17)
SATURDAY = (2026, 9, 19)


# ---------------------------------------------------------------------------
# parsing
# ---------------------------------------------------------------------------


def test_parse_days_accepts_csv_and_lists():
    assert parse_days("mon,tue") == ["mon", "tue"]
    assert parse_days(["Mon", " TUE "]) == ["mon", "tue"]
    assert parse_days("sun,sun,mon") == ["sun", "mon"]


def test_parse_days_drops_unknown_names():
    assert parse_days("mon,funday,3") == ["mon"]
    assert parse_days("") == []
    assert parse_days(None) == []


def test_parse_keys_keeps_disk_keys_that_are_not_weekdays():
    """parse_days would silently drop these; parse_keys must not."""
    assert parse_keys("2000,2001") == ["2000", "2001"]
    assert parse_keys(["2000", " 2001 "]) == ["2000", "2001"]
    assert parse_keys("") == []


def test_parse_time_of_day():
    assert parse_time_of_day("02:00") == (2, 0)
    assert parse_time_of_day("23:59") == (23, 59)


@pytest.mark.parametrize("bad", ["2", "24:00", "02:60", "", None, "2am", "aa:bb"])
def test_parse_time_of_day_rejects_nonsense(bad):
    with pytest.raises(ScheduleError):
        parse_time_of_day(bad)


def test_resolve_timezone_empty_means_server_local():
    assert resolve_timezone("") is None
    assert resolve_timezone("UTC") is not None


def test_resolve_timezone_rejects_unknown_names():
    with pytest.raises(ScheduleError):
        resolve_timezone("Mars/Olympus_Mons")


def test_describe_is_readable():
    assert describe(schedule()) == "02:00 on daily (full on sun,thu)"


# ---------------------------------------------------------------------------
# the requested pattern: daily, full on Sunday and Thursday
# ---------------------------------------------------------------------------


def test_the_full_incremental_week_pattern():
    """Sun FULL, Mon/Tue/Wed incremental, Thu FULL, Fri/Sat incremental."""
    expected = {
        SUNDAY: "full",
        MONDAY: "incremental",
        (2026, 9, 15): "incremental",
        (2026, 9, 16): "incremental",
        THURSDAY: "full",
        (2026, 9, 18): "incremental",
        SATURDAY: "incremental",
        (2026, 9, 20): "full",  # the following Sunday
    }

    last_full = None
    last_run = None

    for (year, month, day), want in expected.items():
        now = at(year, month, day, 2, 0, 30)
        sched = schedule(last_full_utc=last_full, last_run_utc=last_run)
        decision = decide(sched, now, grace_seconds=21600)

        assert decision is not None, f"{now} should have fired"
        _, is_full = decision
        assert ("full" if is_full else "incremental") == want, f"wrong type on {now}"

        if is_full:
            last_full = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        last_run = now.strftime("%Y-%m-%dT%H:%M:%SZ")


def test_first_ever_run_is_a_full_even_on_an_incremental_day():
    """There is nothing to base an incremental on, so the first run is a full."""
    decision = decide(schedule(last_full_utc=None), at(*MONDAY, 2, 0, 30), grace_seconds=21600)

    assert decision is not None
    assert decision[1] is True


# ---------------------------------------------------------------------------
# firing rules
# ---------------------------------------------------------------------------


def test_does_not_fire_before_the_scheduled_time():
    assert decide(schedule(), at(*SUNDAY, 1, 59), grace_seconds=21600) is None


def test_fires_within_the_same_minute():
    assert decide(schedule(), at(*SUNDAY, 2, 0), grace_seconds=21600) is not None


def test_does_not_fire_twice_for_the_same_day():
    sched = schedule(last_run_utc="2026-09-13T02:00:05Z")

    assert decide(sched, at(*SUNDAY, 3, 0), grace_seconds=21600) is None


def test_fires_again_the_next_day():
    sched = schedule(last_run_utc="2026-09-13T02:00:05Z")

    assert decide(sched, at(*MONDAY, 2, 0, 30), grace_seconds=21600) is not None


def test_a_day_not_selected_never_fires():
    sched = schedule(days="mon,wed")

    assert decide(sched, at(*SUNDAY, 3, 0), grace_seconds=21600) is None
    assert decide(sched, at(*MONDAY, 3, 0), grace_seconds=21600) is not None


def test_a_disabled_schedule_never_fires():
    assert decide(schedule(enabled=0), at(*SUNDAY, 3, 0), grace_seconds=21600) is None


def test_a_missed_run_is_skipped_beyond_the_grace_window():
    """The daemon was down; firing a very stale run would be worse."""
    sched = schedule(last_run_utc="2026-09-12T02:00:05Z")

    # Seven hours late with a six-hour grace: skipped.
    assert decide(sched, at(*SUNDAY, 9, 0), grace_seconds=21600) is None


def test_a_missed_run_still_fires_inside_the_grace_window():
    sched = schedule(last_run_utc="2026-09-12T02:00:05Z")

    # Five hours late with a six-hour grace: still runs.
    assert decide(sched, at(*SUNDAY, 7, 0), grace_seconds=21600) is not None


def test_zero_grace_means_any_lateness_is_accepted():
    sched = schedule(last_run_utc="2026-09-12T02:00:05Z")

    assert decide(sched, at(*SUNDAY, 20, 0), grace_seconds=0) is not None


def test_a_slot_from_before_the_schedule_existed_is_not_owed():
    """Docker run, 2026-11-15: a schedule saved at 05:21 fired that morning's 02:00 slot
    at once, inside the grace, while the Schedules page named the next day's."""
    sched = schedule(created_utc="2026-09-13T05:21:00Z")

    assert decide(sched, at(*SUNDAY, 5, 22), grace_seconds=21600) is None
    # Its first slot is the next one.
    assert decide(sched, at(2026, 9, 14, 2, 0, 30), grace_seconds=21600) is not None
    # One created before the slot still catches it up within the grace.
    assert decide(schedule(created_utc="2026-09-13T01:59:00Z"), at(*SUNDAY, 5, 22),
                  grace_seconds=21600) is not None


def test_invalid_schedule_raises_rather_than_firing():
    with pytest.raises(ScheduleError):
        decide(schedule(time_of_day="25:00"), at(*SUNDAY, 3, 0), grace_seconds=3600)


# ---------------------------------------------------------------------------
# full cadence
# ---------------------------------------------------------------------------


def test_full_every_days_triggers_once_the_interval_has_passed():
    sched = schedule(full_on="", full_every_days=3)
    now = at(*SUNDAY, 2, 0)

    assert is_full_run(sched, now, now) is True  # no full recorded yet

    for days_ago, expected in ((0, False), (1, False), (2, False), (3, True), (7, True)):
        sched_with_full = schedule(
            full_on="",
            full_every_days=3,
            last_full_utc=(now - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        assert is_full_run(sched_with_full, now, now) is expected, f"{days_ago} days ago"


def test_full_on_takes_precedence_over_full_every_days():
    """A nominated weekday is a full even when the interval has not elapsed."""
    now = at(*THURSDAY, 2, 0)
    sched = schedule(full_on="thu", full_every_days=30,
                     last_full_utc="2026-09-17T02:00:00Z")

    assert is_full_run(sched, now, now) is True


# ---------------------------------------------------------------------------
# next run
# ---------------------------------------------------------------------------


def test_next_instant_is_tomorrow_once_today_has_passed():
    nxt = next_instant(schedule(), at(*SUNDAY, 3, 0))

    assert nxt == at(*MONDAY, 2, 0)


def test_next_instant_skips_unselected_days():
    nxt = next_instant(schedule(days="sun"), at(*SUNDAY, 3, 0))

    assert nxt == at(2026, 9, 20, 2, 0)  # the following Sunday


def test_next_instant_is_none_when_disabled_or_empty():
    assert next_instant(schedule(enabled=0), at(*SUNDAY, 3, 0)) is None
    assert next_instant(schedule(days=""), at(*SUNDAY, 3, 0)) is None


def test_next_instant_respects_a_timezone():
    """02:00 in New York is 06:00 UTC in September."""
    sched = schedule(timezone="America/New_York")
    nxt = next_instant(sched, at(*SUNDAY, 3, 0))

    assert nxt is not None
    assert nxt.hour == 6  # 02:00 EDT == 06:00 UTC



def test_a_late_evening_slot_is_still_caught_after_midnight():
    """Review 2026-10-27: decide looked only at today's slot, so a 23:00 slot missed
    while the manager was down could not be caught up after midnight, though its
    grace window ran on."""
    # Saturday's 23:00 ran; Sunday's 23:00 was missed; it is now 00:30 on Monday.
    late = schedule(time_of_day="23:00", last_run_utc="2026-09-12T23:00:00Z")
    decision = decide(late, at(*MONDAY, 0, 30), grace_seconds=21600)
    assert decision is not None and decision[0] == at(*SUNDAY, 23, 0)
    # Already fired for Sunday's slot: nothing.
    done = schedule(time_of_day="23:00", last_run_utc="2026-09-13T23:00:05Z")
    assert decide(done, at(*MONDAY, 0, 30), grace_seconds=21600) is None
    # Past its grace: nothing; and with unbounded grace yesterday is never looked at.
    assert decide(late, at(*MONDAY, 5, 30), grace_seconds=3600) is None
    assert decide(late, at(*MONDAY, 0, 30), grace_seconds=0) is None
    # Sunday not a scheduled day: nothing.
    assert decide(dict(late, days="mon,tue,wed,thu,fri,sat"), at(*MONDAY, 0, 30), grace_seconds=21600) is None
    # Sunday is a full day here (full_on sun,thu): the caught-up slot keeps that.
    assert decision[1] is True
