"""The repository growth report: rate, churn and the "full by" projection.

The numbers here are what a monitoring item and the Storage page both read,
so the tests are about the arithmetic being honest rather than about the shape:
what counts as growth, what the rate is divided by, and when no projection may
be offered at all.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path


from vmbackup import growth
from vmbackup.config import load_config
from vmbackup.db import Database
from vmbackup.util import allocated_bytes

#: A fixed "now" so the window and its floor are not functions of the clock.
NOW = datetime(2026, 9, 20, 12, 0, 0, tzinfo=timezone.utc)
NOW_EPOCH = NOW.timestamp()


def make_db(tmp_path: Path) -> Database:
    return Database(str(tmp_path / "growth.db"))


def seed_run(
    database: Database,
    job_id: str,
    *,
    when: str,
    image: Path,
    vm: str = "w11",
) -> str:
    """One completed backup whose single image is a real file on disk.

    A real file, not a stub: the report measures allocation with ``st_blocks``,
    so a test that stubbed the size would be testing its own arithmetic rather
    than the code's.
    """
    database.create_job(
        job_id=job_id, vm=vm, moid="vm-29", status="success", verify=True
    )
    database.update_job(job_id, created_utc=when)
    database.upsert_disk(
        job_id,
        disk_key="2000",
        label="Hard disk 1",
        status="success",
        image=str(image),
        size_bytes=image.stat().st_size if image.exists() else 0,
    )
    return str(image)


def growth_for(database: Database, config_path: Path, **kwargs):
    config = load_config(str(config_path))
    return growth.repository_growth(database, config, now_epoch=NOW_EPOCH, **kwargs)


def free_of(path: Path) -> int:
    import shutil

    return shutil.disk_usage(path).free


# ---------------------------------------------------------------------------
# what counts as growth
# ---------------------------------------------------------------------------


def test_growth_sums_what_runs_added_and_what_removals_freed(tmp_path, config_path):
    db = make_db(tmp_path)
    try:
        first = tmp_path / "one.raw"
        first.write_bytes(b"a" * 8192)
        second = tmp_path / "two.raw"
        second.write_bytes(b"b" * 8192)

        seed_run(db, "run1", when="2026-09-18T06:00:00Z", image=first)
        seed_run(db, "run2", when="2026-09-19T06:00:00Z", image=second)
        # The second image is pruned on the day after it was written, and the
        # space freed was measured at the time.
        db.mark_images_removed(
            reason="retention",
            images=[str(second)],
            freed_bytes={str(second): 8192},
            when="2026-09-20T07:00:00Z",
        )

        body = growth_for(db, config_path, window_days=14)

        one = allocated_bytes(str(first))
        assert one is not None and one >= 8192
        assert body["added_bytes"] == one + 8192
        assert body["freed_bytes"] == 8192
        assert body["net_bytes"] == body["added_bytes"] - body["freed_bytes"]
        # 18, 19 and 20 September: three days of history, and the divisor.
        assert body["days_observed"] == 3
        assert body["bytes_per_day"] == body["net_bytes"] // 3
        assert body["sufficient"] == 1
    finally:
        db.close()


def test_a_pruned_image_shows_as_churn_not_as_growth(tmp_path, config_path):
    """Written on one day, freed on another: both days say so.

    The alternative — netting it out of history — would make a cleanup day
    invisible and quietly lower the average, which is the opposite of what
    somebody looking at a growth chart needs to see.
    """
    db = make_db(tmp_path)
    try:
        image = tmp_path / "gone.raw"
        image.write_bytes(b"x" * 4096)
        seed_run(db, "run1", when="2026-09-18T06:00:00Z", image=image)
        db.mark_images_removed(
            reason="retention",
            images=[str(image)],
            freed_bytes={str(image): 4096},
            when="2026-09-19T06:00:00Z",
        )

        body = growth_for(db, config_path)
        series = {row["day"]: row for row in body["series"]}

        assert series["2026-09-18"]["added_bytes"] == 4096
        assert series["2026-09-18"]["net_bytes"] == 4096
        assert series["2026-09-19"]["freed_bytes"] == 4096
        assert series["2026-09-19"]["net_bytes"] == -4096
        # Over the whole history the image cost nothing, which is the truth.
        assert body["net_bytes"] == 0
    finally:
        db.close()


def test_an_image_removed_without_a_recorded_size_undercounts_visibly(tmp_path, config_path):
    """A removal nobody measured contributes zero rather than being dropped.

    The file is gone, so its cost cannot be measured now, and nothing recorded
    it at the time. Reporting zero is the only honest option left — the point of
    the test is that the day is still *there*, saying so, rather than the row
    vanishing and the report quietly disagreeing with the repository.
    """
    db = make_db(tmp_path)
    try:
        image = tmp_path / "unmeasured.raw"
        image.write_bytes(b"y" * 4096)
        seed_run(db, "run1", when="2026-09-18T06:00:00Z", image=image)
        db.mark_images_removed(reason="retention", images=[str(image)])

        body = growth_for(db, config_path)

        assert body["freed_bytes"] == 0
        assert body["net_bytes"] == 0
        assert [row["day"] for row in body["series"]] == ["2026-09-18", "2026-09-19", "2026-09-20"]
        assert body["series"][0]["added_bytes"] == 0
    finally:
        db.close()


# ---------------------------------------------------------------------------
# the divisor, and when there is not enough history to divide by
# ---------------------------------------------------------------------------


def test_the_rate_divides_by_the_days_that_have_data(tmp_path, config_path):
    """Three days of history is not a fourteen-day average, and must not read
    like one: the window is a cap on the divisor, not the divisor itself."""
    db = make_db(tmp_path)
    try:
        for index, day in enumerate(("17", "18", "19")):
            image = tmp_path / f"img{index}.raw"
            image.write_bytes(b"z" * 8192)
            seed_run(db, f"run{index}", when=f"2026-09-{day}T06:00:00Z", image=image)

        body = growth_for(db, config_path, window_days=14)

        assert body["window_days"] == 14
        assert body["days_observed"] == 4  # 17, 18, 19, 20 September
        assert body["from_utc"] == "2026-09-17"
        assert len(body["series"]) == 4
    finally:
        db.close()


def test_activity_older_than_the_window_is_not_counted(tmp_path, config_path):
    db = make_db(tmp_path)
    try:
        old = tmp_path / "old.raw"
        old.write_bytes(b"o" * 8192)
        seed_run(db, "run-old", when="2026-08-01T06:00:00Z", image=old)

        body = growth_for(db, config_path, window_days=14)

        assert body["added_bytes"] == 0
        assert body["days_observed"] == 0
        assert body["series"] == []
    finally:
        db.close()


def test_one_day_of_history_is_not_a_trend(tmp_path, config_path):
    db = make_db(tmp_path)
    try:
        image = tmp_path / "today.raw"
        image.write_bytes(b"t" * 8192)
        seed_run(db, "run1", when="2026-09-20T06:00:00Z", image=image)

        body = growth_for(db, config_path)

        assert body["days_observed"] == 1
        assert body["sufficient"] == 0
        assert body["days_to_full"] == -1
        assert body["full_by_utc"] == ""
    finally:
        db.close()


def test_an_empty_repository_projects_nothing(tmp_path, config_path):
    db = make_db(tmp_path)
    try:
        body = growth_for(db, config_path)

        assert body["added_bytes"] == 0
        assert body["days_observed"] == 0
        assert body["bytes_per_day"] == 0
        assert body["days_to_full"] == -1
    finally:
        db.close()


# ---------------------------------------------------------------------------
# the projection
# ---------------------------------------------------------------------------


def test_pruning_an_old_chain_shrinks_the_window(tmp_path, config_path):
    """A removal inside the window and a write outside it: the net goes negative.

    This is the case that matters now that retention is on — an old chain is
    pruned and nothing is added in the same fortnight — and it is why a
    shrinking repository must never be given a "full by" date. A pruned image
    written *inside* the window cancels itself out; one written before it does
    not, and that is the whole difference.
    """
    db = make_db(tmp_path)
    try:
        old = tmp_path / "old.raw"
        old.write_bytes(b"o" * 8192)
        seed_run(db, "run-old", when="2026-08-01T06:00:00Z", image=old)

        # Nothing at all in the window until the prune lands in it.
        db.mark_images_removed(
            reason="retention",
            images=[str(old)],
            freed_bytes={str(old): 10 ** 9},
            when="2026-09-19T07:00:00Z",
        )

        body = growth_for(db, config_path)

        assert body["added_bytes"] == 0
        assert body["freed_bytes"] == 10 ** 9
        assert body["net_bytes"] == -(10 ** 9)
        assert body["bytes_per_day"] < 0
        assert body["days_to_full"] == -1
        assert body["full_by_utc"] == ""
    finally:
        db.close()


def test_the_projection_divides_free_space_by_the_daily_rate(
    tmp_path, config_path, monkeypatch
):
    """Pinned against a known free space so the arithmetic is checkable."""
    db = make_db(tmp_path)
    try:
        for index, day in enumerate(("18", "19", "20")):
            image = tmp_path / f"f{index}.raw"
            image.write_bytes(b"f" * 8192)
            seed_run(db, f"run{index}", when=f"2026-09-{day}T06:00:00Z", image=image)

        # The rate first, then a free space that puts the projection inside a
        # planning horizon: the real filesystem has terabytes free, and a rate
        # of a few KiB a day against that is centuries, which is deliberately
        # reported as no projection at all.
        config = load_config(str(config_path))
        rate = growth.repository_growth(db, config, now_epoch=NOW_EPOCH)["bytes_per_day"]
        assert rate > 0

        class Usage:
            free = rate * 30

        monkeypatch.setattr(growth.shutil, "disk_usage", lambda path: Usage())

        body = growth_for(db, config_path)

        assert body["readable"] == 1
        assert body["free_bytes"] == rate * 30
        assert body["days_to_full"] == 30
        assert body["full_by_utc"].endswith("Z")
    finally:
        db.close()


def test_a_rate_too_small_to_matter_projects_nothing(tmp_path, config_path, monkeypatch):
    """A century out is not a projection, and must not be reported as a date.

    This is also the arithmetic guard: a small rate against a large volume
    overflows a date if it is not bounded, which is exactly what the first
    version did against a terabyte of free space.
    """
    db = make_db(tmp_path)
    try:
        for index, day in enumerate(("18", "19", "20")):
            image = tmp_path / f"s{index}.raw"
            image.write_bytes(b"s" * 8192)
            seed_run(db, f"run{index}", when=f"2026-09-{day}T06:00:00Z", image=image)

        config = load_config(str(config_path))
        rate = growth.repository_growth(db, config, now_epoch=NOW_EPOCH)["bytes_per_day"]

        class Usage:
            free = rate * (growth.MAX_PROJECTION_DAYS + 1)

        monkeypatch.setattr(growth.shutil, "disk_usage", lambda path: Usage())

        body = growth_for(db, config_path)

        assert body["free_bytes"] > 0
        assert body["days_to_full"] == -1
        assert body["full_by_utc"] == ""
    finally:
        db.close()


def test_an_unreadable_repository_reports_zero_free_and_no_projection(
    tmp_path, config_path, monkeypatch
):
    """The repository items raise the alarm for that; this only stops projecting."""
    db = make_db(tmp_path)
    try:
        for index, day in enumerate(("18", "19", "20")):
            image = tmp_path / f"u{index}.raw"
            image.write_bytes(b"u" * 8192)
            seed_run(db, f"run{index}", when=f"2026-09-{day}T06:00:00Z", image=image)

        def explode(path):
            raise OSError("the repository is not mounted")

        monkeypatch.setattr(growth.shutil, "disk_usage", explode)

        body = growth_for(db, config_path)

        assert body["readable"] == 0
        assert body["free_bytes"] == 0
        assert body["days_to_full"] == -1
    finally:
        db.close()


# ---------------------------------------------------------------------------
# the monitoring contract
# ---------------------------------------------------------------------------


def test_every_field_is_present_and_numeric_even_with_no_projection(tmp_path, config_path):
    """A JSONPath that finds nothing leaves a Zabbix item on its last value.

    So the shape may not depend on whether there is anything to say: a missing
    key is a stale number that reads as current, and a JSON boolean on a numeric
    item makes it unsupported without saying so.
    """
    db = make_db(tmp_path)
    try:
        body = growth_for(db, config_path)

        for key in (
            "window_days",
            "days_observed",
            "added_bytes",
            "freed_bytes",
            "net_bytes",
            "bytes_per_day",
            "free_bytes",
            "readable",
            "sufficient",
            "days_to_full",
        ):
            assert key in body, f"{key} is missing"
            value = body[key]
            assert isinstance(value, int) and not isinstance(value, bool), (
                f"{key} must be a plain number, got {value!r}"
            )
        assert isinstance(body["full_by_utc"], str)
        assert isinstance(body["series"], list)
    finally:
        db.close()
