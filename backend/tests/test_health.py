"""When is a never-backed-up VM actually late?

Before this, `overdue` was true from the moment a schedule existed, because
`never_backed_up` was true from the moment a schedule existed. Giving a VM a
02:00 daily schedule at 10:00 therefore raised two HIGH alarms — for a run that
was not due until the next morning. The first thing an operator learns about the
monitoring is that it cries wolf.

The rule now: a VM is not late until the schedule has had a chance to fire, and
"a chance to fire" is defined by the scheduler's own rules, including its grace
window, so the two cannot disagree.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict

from vmbackup.config import load_config
from vmbackup.health import (
    OVERDUE_GRACE_SECONDS,
    first_expected_run,
    health_summary,
    protection_problems,
    vm_health,
)
from vmbackup.db import Database


def utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=timezone.utc)


def a_config(workspace: Path):
    return load_config(str(workspace / "config.yaml"))


def make_db(workspace: Path) -> Database:
    return Database(str(workspace / "health-test.db"))


def a_schedule(**overrides: Any) -> Dict[str, Any]:
    schedule = {
        "enabled": 1,
        "time_of_day": "02:00",
        # 2026-09-14 is a Monday.
        "days": "mon,tue,wed,thu,fri,sat,sun",
        "timezone": "UTC",
        "created_utc": "2026-09-14T10:00:00Z",
    }
    schedule.update(overrides)
    return schedule


# ---------------------------------------------------------------------------
# first_expected_run
# ---------------------------------------------------------------------------
#
# 2026-09-14 is a Monday. The scheduler's default grace is 6 hours, which is the
# number these expectations turn on: a slot more than 6 hours old is one the
# scheduler would refuse to fire, so the first expected run moves to the next day.


def test_a_schedule_created_before_its_slot_is_expected_that_day():
    schedule = a_schedule(created_utc="2026-09-14T00:00:00Z")

    assert first_expected_run(schedule, grace_seconds=6 * 3600) == utc(2026, 9, 14, 2, 0)


def test_a_schedule_created_just_after_its_slot_is_still_expected_that_day():
    """Inside the grace window the scheduler fires it late, so it is owed."""
    schedule = a_schedule(created_utc="2026-09-14T03:00:00Z")

    assert first_expected_run(schedule, grace_seconds=6 * 3600) == utc(2026, 9, 14, 2, 0)


def test_a_schedule_created_long_after_its_slot_is_expected_the_next_day():
    """Beyond the grace the scheduler skips today, and so must this.

    This is the case that produced the false alarm: 10:00 is eight hours past a
    02:00 slot, and the scheduler will not fire a slot that stale.
    """
    schedule = a_schedule(created_utc="2026-09-14T10:00:00Z")

    assert first_expected_run(schedule, grace_seconds=6 * 3600) == utc(2026, 9, 15, 2, 0)


def test_a_weekly_schedule_created_midweek_waits_for_its_day():
    schedule = a_schedule(days="sun", created_utc="2026-09-14T10:00:00Z")

    # The previous Sunday's slot is a day old, well past the grace.
    assert first_expected_run(schedule, grace_seconds=6 * 3600) == utc(2026, 9, 20, 2, 0)


def test_a_schedule_with_no_days_expects_nothing():
    assert first_expected_run(a_schedule(days=""), grace_seconds=6 * 3600) is None


def test_a_schedule_with_no_creation_time_expects_nothing():
    assert first_expected_run(a_schedule(created_utc=None), grace_seconds=6 * 3600) is None


def test_a_zero_grace_still_fires_a_recent_slot():
    """grace 0 means unbounded: any slot already passed is owed."""
    schedule = a_schedule(created_utc="2026-09-14T23:00:00Z")

    assert first_expected_run(schedule, grace_seconds=0) == utc(2026, 9, 14, 2, 0)


# ---------------------------------------------------------------------------
# The end-to-end signal
# ---------------------------------------------------------------------------


def seed_schedule(workspace: Path, **overrides: Any) -> Database:
    db = make_db(workspace)
    db.upsert_schedule("w11", {**a_schedule(), **overrides})
    return db


def only_vm(config, db, when: datetime) -> Dict[str, Any]:
    rows = vm_health(config, db, now_epoch=when.timestamp())
    assert len(rows) == 1, rows
    return rows[0]


def test_a_backup_held_by_a_site_is_not_reported_as_never_backed_up(
    config_path: Path, workspace: Path
):
    """The loudest alarm must not fire on a VM whose bytes a site holds.

    Measured shape after a transfer: the appliance's share no longer holds the
    images, so `last_success` is empty — but ACME-VMWARE holds them, and the VM was
    protected on the date the run finished. Counting that as "never backed up"
    would alarm about a machine that is, in fact, backed up.
    """
    config = a_config(workspace)
    db = seed_schedule(workspace)
    try:
        db.create_job(job_id="w11-moved", vm="w11", moid="vm-1", status="success",
                      verify=True)
        db.update_job("w11-moved", finished_utc="2026-09-14T06:06:43Z")
        db.upsert_disk("w11-moved", disk_key="2000", status="success",
                       image="/repo/w11-moved.raw")
        db.mark_images_removed(images=["/repo/w11-moved.raw"], reason="transfer",
                               actor="ACME-VMWARE")

        row = only_vm(config, db, utc(2026, 9, 14, 10, 5))

        assert row["transferred_to"] == "ACME-VMWARE"
        assert row["last_success_utc"] == "2026-09-14T06:06:43Z", (
            "the VM was protected then; lateness measures from that date"
        )
        assert row["never_backed_up"] is False
        assert row["unprotected"] is False
    finally:
        db.close()


def test_a_brand_new_schedule_is_not_late(config_path: Path, workspace: Path):
    config = a_config(workspace)
    db = seed_schedule(workspace)

    vm = only_vm(config, db, utc(2026, 9, 14, 10, 5))

    assert vm["never_backed_up"] is True
    assert vm["scheduled"] is True
    assert vm["awaiting_first_run"] is True
    assert vm["overdue"] is False
    assert vm["first_expected_run_utc"] == "2026-09-15T02:00:00Z"
    assert vm["schedule_created_utc"] == "2026-09-14T10:00:00Z"


def test_it_becomes_late_once_the_first_run_is_missed(config_path: Path, workspace: Path):
    """The grace is what the alarm waits for, and then it does fire."""
    config = a_config(workspace)
    db = seed_schedule(workspace)

    due = utc(2026, 9, 15, 2, 0)

    # Still pending inside the grace: the run could be under way.
    vm = only_vm(config, db, due + timedelta(seconds=OVERDUE_GRACE_SECONDS - 60))
    assert vm["overdue"] is False

    vm = only_vm(config, db, due + timedelta(seconds=OVERDUE_GRACE_SECONDS + 60))
    assert vm["awaiting_first_run"] is False
    assert vm["overdue"] is True


def test_a_schedule_that_started_long_ago_is_late_immediately(config_path: Path, workspace: Path):
    """The guard must not delay a genuine problem indefinitely."""
    config = a_config(workspace)
    db = seed_schedule(workspace, created_utc="2026-08-01T00:00:00Z")

    vm = only_vm(config, db, utc(2026, 9, 14, 12, 0))

    assert vm["awaiting_first_run"] is False
    assert vm["overdue"] is True


def test_an_awaiting_vm_is_not_counted_as_overdue_or_as_a_problem(
    config_path: Path, workspace: Path
):
    config = a_config(workspace)
    db = seed_schedule(workspace)

    vms = vm_health(config, db, now_epoch=utc(2026, 9, 14, 10, 5).timestamp())
    summary = health_summary(vms)
    problems = protection_problems(vms)

    assert summary["vms_overdue"] == 0
    assert summary["vms_awaiting_first_run"] == 1
    # The fact stays visible so it is not hidden, only un-alarmed ...
    assert summary["vms_never_backed_up"] == 1
    # ... but the digest must not list it as something needing attention.
    assert problems["never_backed_up"] == []


def test_a_vm_that_had_its_chance_is_still_listed_as_a_problem(
    config_path: Path, workspace: Path
):
    config = a_config(workspace)
    db = seed_schedule(workspace, created_utc="2026-08-01T00:00:00Z")

    vms = vm_health(config, db, now_epoch=utc(2026, 9, 14, 12, 0).timestamp())

    assert protection_problems(vms)["never_backed_up"] == [vms[0]]


def test_a_successful_backup_uses_the_normal_overdue_rule(
    config_path: Path, workspace: Path
):
    """The first-run rule must not leak into the ordinary case."""
    config = a_config(workspace)
    db = seed_schedule(workspace, created_utc="2026-08-01T00:00:00Z")
    db.create_job(
        job_id="ok", vm="w11", moid="vm-29", status="success", verify=True
    )
    db.update_job("ok", finished_utc="2026-09-14T02:30:00Z")
    # A successful job is only a backup if what it produced is still there, so
    # the image has to exist for this to count.
    image = workspace / "repository" / "w11-ok-disk2000.raw"
    image.parent.mkdir(parents=True, exist_ok=True)
    image.write_bytes(b"x" * 1024)
    db.upsert_disk(
        "ok", disk_key="2000", status="success", image=str(image),
        size_bytes=1024, backup_type="full",
    )

    vm = only_vm(config, db, utc(2026, 9, 14, 12, 0))

    assert vm["never_backed_up"] is False
    assert vm["awaiting_first_run"] is False
    # Nine and a half hours since a successful daily run: inside 24h + grace.
    assert vm["overdue"] is False

    vm = only_vm(config, db, utc(2026, 9, 16, 12, 0))
    assert vm["overdue"] is True


def test_deleting_every_image_makes_a_vm_unprotected_again(
    config_path: Path, workspace: Path
):
    """A successful job whose output has been deleted is not a backup.

    This is the false signal that matters most: monitoring reported w11 as
    successfully backed up the previous evening while the repository held no w11
    image at all, because `backup_health` counted jobs rather than surviving
    files. "You are protected" must never be said about a VM with nothing stored.
    """
    config = a_config(workspace)
    db = seed_schedule(workspace, created_utc="2026-08-01T00:00:00Z")
    db.create_job(job_id="ok", vm="w11", moid="vm-29", status="success", verify=True)
    db.update_job("ok", finished_utc="2026-09-14T02:30:00Z")
    image = workspace / "repository" / "w11-ok-disk2000.raw"
    image.parent.mkdir(parents=True, exist_ok=True)
    image.write_bytes(b"x" * 1024)
    db.upsert_disk("ok", disk_key="2000", status="success", image=str(image),
                   size_bytes=1024, backup_type="full")

    before = only_vm(config, db, utc(2026, 9, 14, 12, 0))
    assert before["never_backed_up"] is False
    assert before["last_success_utc"] == "2026-09-14T02:30:00Z"

    # Now the operator deletes it.
    db.mark_images_removed(images=[str(image)], reason="operator", actor="admin")

    after = only_vm(config, db, utc(2026, 9, 14, 12, 0))
    assert after["never_backed_up"] is True
    assert after["last_success_utc"] is None
    assert after["last_success_age_seconds"] is None
    # ... and it is overdue, because the schedule has had its chance and there is
    # nothing to show for it.
    assert after["overdue"] is True

    # The last *attempt* is still reported, so a failure is not hidden by this.
    assert after["last_status"] == "success"


def test_a_failed_run_is_still_the_last_run(config_path: Path, workspace: Path):
    """The surviving-images filter must not be applied to the latest attempt, or
    a failure (which writes no image) would become invisible."""
    config = a_config(workspace)
    db = seed_schedule(workspace, created_utc="2026-08-01T00:00:00Z")
    db.create_job(job_id="bad", vm="w11", moid="vm-29", status="failed", verify=True)
    db.update_job("bad", finished_utc="2026-09-14T09:00:00Z", error="boom")

    vm = only_vm(config, db, utc(2026, 9, 14, 12, 0))

    assert vm["last_status"] == "failed"
    assert vm["last_failed"] is True


def test_the_first_run_instant_matches_what_the_scheduler_would_do(
    config_path: Path, workspace: Path, monkeypatch
):
    """The guard must not become a second, disagreeing definition.

    `Scheduler.tick` decides whether to fire with `decide()`; `first_expected_run`
    must agree with it, or monitoring will report a run the scheduler never
    intended to make.
    """
    from vmbackup.scheduler import decide

    for created in (
        "2026-09-14T00:00:00Z",
        "2026-09-14T03:00:00Z",
        "2026-09-14T10:00:00Z",
        "2026-09-15T01:00:00Z",
    ):
        schedule = a_schedule(created_utc=created)
        created_dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
        first = first_expected_run(schedule, grace_seconds=6 * 3600)

        # At the instant the first run is expected, the scheduler must agree that
        # it is due (given no run has happened yet).
        stored = {
            "enabled": 1,
            "time_of_day": "02:00",
            "days": schedule["days"],
            "timezone": "UTC",
            "last_run_utc": None,
        }
        decision = decide(stored, first, grace_seconds=6 * 3600)
        assert decision is not None, f"created={created} first={first}"

        # And a moment before it, the scheduler must not yet consider it due.
        just_before = first - timedelta(seconds=60)
        if just_before >= created_dt:
            assert decide(stored, just_before, grace_seconds=6 * 3600) is None


# ---------------------------------------------------------------------------
# the two conclusions the Zabbix triggers read as single items
# ---------------------------------------------------------------------------


def test_a_schedule_that_has_not_had_its_chance_is_not_unprotected(
    config_path: Path, workspace: Path
):
    """The transient that raised a one-minute alarm is impossible in one value."""
    config = a_config(workspace)
    db = seed_schedule(workspace)

    vms = vm_health(config, db, now_epoch=utc(2026, 9, 14, 10, 5).timestamp())

    assert vms[0]["awaiting_first_run"] is True
    assert vms[0]["unprotected"] is False


def test_a_schedule_past_its_first_run_leaves_the_vm_unprotected(
    config_path: Path, workspace: Path
):
    config = a_config(workspace)
    db = seed_schedule(workspace, created_utc="2026-08-01T00:00:00Z")

    vms = vm_health(config, db, now_epoch=utc(2026, 9, 14, 12, 0).timestamp())

    assert vms[0]["unprotected"] is True
    assert vms[0]["awaiting_first_run"] is False


def test_unprotected_is_exactly_the_condition_the_trigger_used_to_build(
    config_path: Path, workspace: Path
):
    """Whatever the inputs say, one field has to carry the same decision.

    The trigger used to AND three separately collected items, which is what let
    it fire on a mixture. This pins the single field to the conjunction it
    replaced, so the two can never drift.
    """
    config = a_config(workspace)
    cases = [
        ("2026-08-01T00:00:00Z", utc(2026, 9, 14, 10, 5)),
        ("2026-08-01T00:00:00Z", utc(2026, 9, 14, 12, 0)),
        ("2026-09-14T10:00:00Z", utc(2026, 9, 14, 10, 5)),
        ("2026-09-14T10:00:00Z", utc(2026, 9, 14, 12, 0)),
    ]
    for index, (created, moment) in enumerate(cases):
        # A database each: upserting the same VM would keep the first
        # created_utc, which is one of the things under test.
        folder = workspace / f"case{index}"
        folder.mkdir(exist_ok=True)
        db = make_db(folder)
        db.upsert_schedule("w11", a_schedule(created_utc=created))
        try:
            vms = vm_health(config, db, now_epoch=moment.timestamp())
            assert len(vms) == 1
            vm = vms[0]
            expected = (
                vm["scheduled"]
                and vm["never_backed_up"]
                and not vm["awaiting_first_run"]
            )
            assert vm["unprotected"] is expected, (created, moment)
            assert vm["definition_missing"] is (
                not vm["never_backed_up"] and not vm["definition_ok"]
            ), (created, moment)
        finally:
            db.close()


def test_a_backup_without_its_definition_is_reported_as_one_field(
    config_path: Path, workspace: Path
):
    config = a_config(workspace)
    db = seed_schedule(workspace, created_utc="2026-08-01T00:00:00Z")
    db.create_job(job_id="ok", vm="w11", moid="vm-29", status="success", verify=True)
    db.update_job(
        "ok", finished_utc="2026-09-14T02:30:00Z", vm_config_status="failed"
    )
    # A successful job only counts as a backup if what it produced is still
    # there, so the image has to exist — otherwise this VM reads as never backed
    # up and the alarm under test is a different one.
    image = workspace / "repository" / "w11-ok-disk2000.raw"
    image.parent.mkdir(parents=True, exist_ok=True)
    image.write_bytes(b"x" * 1024)
    db.upsert_disk(
        "ok", disk_key="2000", status="success", image=str(image),
        size_bytes=1024, backup_type="full",
    )

    vms = vm_health(config, db, now_epoch=utc(2026, 9, 14, 10, 5).timestamp())

    assert vms[0]["definition_ok"] is False
    assert vms[0]["definition_missing"] is True
    assert vms[0]["unprotected"] is False, "it has been backed up; that is a different alarm"


def test_a_vm_never_backed_up_is_not_also_reported_as_missing_its_definition(
    config_path: Path, workspace: Path
):
    """Two alarms for one fact is how monitoring earns its reputation."""
    config = a_config(workspace)
    db = seed_schedule(workspace, created_utc="2026-08-01T00:00:00Z")

    vms = vm_health(config, db, now_epoch=utc(2026, 9, 14, 12, 0).timestamp())

    assert vms[0]["unprotected"] is True
    assert vms[0]["definition_missing"] is False


# ---------------------------------------------------------------------------
# leftover backup snapshots
# ---------------------------------------------------------------------------


def test_a_leftover_snapshot_is_flagged_per_vm_and_counted(config_path: Path, workspace: Path):
    """The per-VM signal a trigger reads, and the fleet-wide count."""
    from vmbackup.health import orphan_state

    config = a_config(workspace)
    db = seed_schedule(workspace)
    try:
        db.record_orphan_snapshot(
            "w11", "vmbackup-20260920T060026Z-abcd1234",
            source="teardown", when="2026-09-20T06:00:26Z",
        )

        vm = only_vm(config, db, utc(2026, 9, 20, 9, 0))
        assert vm["orphan_snapshot"] == 1
        assert vm["orphan_snapshot_name"] == "vmbackup-20260920T060026Z-abcd1234"
        # 06:00:26 to 09:00:00 is 2h59m34s — the timestamp carries seconds, so
        # the age does too.
        assert vm["orphan_snapshot_age_seconds"] == (2 * 3600) + (59 * 60) + 34

        block = orphan_state(db, now_epoch=utc(2026, 9, 20, 9, 0).timestamp())
        assert block["count"] == 1
        assert block["oldest_age_seconds"] == (2 * 3600) + (59 * 60) + 34
        assert block["vms"][0]["name"] == "w11"
        assert block["vms"][0]["source"] == "teardown"

        assert health_summary([vm])["vms_total"] == 1
    finally:
        db.close()


def test_a_vm_with_no_leftover_reads_zero_rather_than_missing(config_path: Path, workspace: Path):
    """A JSONPath that finds nothing leaves a monitoring item on its last value."""
    from vmbackup.health import orphan_state

    config = a_config(workspace)
    db = seed_schedule(workspace)
    try:
        vm = only_vm(config, db, utc(2026, 9, 20, 9, 0))

        assert vm["orphan_snapshot"] == 0
        assert vm["orphan_snapshot_name"] == ""
        assert vm["orphan_snapshot_age_seconds"] == 0
        # And the no-argument path works, which the API does not exercise
        # because it always passes its own clock reading.
        block = orphan_state(db)
        assert block == {"count": 0, "oldest_age_seconds": 0, "vms": []}
    finally:
        db.close()


def test_the_sites_storage_block_is_read_as_the_site_sent_it():
    """An agent older than the feature says nothing, and that is `None`, not `{}`."""
    import json

    from vmbackup.health import site_storage

    payload = json.dumps({"storage": {"nas": "n:/e", "mount": "/mnt/b",
                                      "root": "/mnt/b/v"}})
    assert site_storage(payload) == {"nas": "n:/e", "mount": "/mnt/b",
                                     "root": "/mnt/b/v"}
    assert site_storage(json.dumps({"vms": 1})) is None
    assert site_storage("not json") is None
    assert site_storage(json.dumps({"storage": "somewhere"})) is None
    assert site_storage(json.dumps({"storage": {"nas": "", "mount": "",
                                                "root": ""}})) is None


def test_declared_versus_in_effect_keeps_cannot_tell_as_its_own_answer():
    """`match` is True, False or None, and the third is not agreement."""
    from vmbackup.health import storage_status

    declared = {"nas": "n:/e", "mount": "/mnt/b", "root": "/mnt/b/v"}
    assert storage_status(declared, dict(declared))["match"] is True

    differs = storage_status(declared, {**declared, "mount": "/mnt/other",
                                        "root": "/mnt/other/v"})
    assert differs["match"] is False
    assert set(differs["differs"]) == {"mount", "root"}
    assert "somewhere else" in differs["note"]

    # A site that has not reported since the declaration: unconfirmed.
    unconfirmed = storage_status(declared, None)
    assert unconfirmed["match"] is None
    assert "unconfirmed" in unconfirmed["note"]

    nothing = storage_status(None, declared)
    assert nothing["match"] is None and nothing["declared"] is None
    assert "no storage has been declared" in nothing["note"]


def test_share_health_is_read_as_the_site_probed_it():
    """The one part of a report that read a byte — and `None` is not "healthy"."""
    import json

    from vmbackup.health import share_problem, site_share_health

    healthy = json.dumps({"share_health": {
        "canary_ok": True, "canary_seconds": 0.04, "canary_bytes": 1048576,
        "nfs_retrans": 0, "lost_locks": 0, "nfs_version": "4.1"}})
    block = site_share_health(healthy)
    assert block["canary_ok"] is True and block["nfs_version"] == "4.1"
    assert block["canary_offset"] == -1, (
        "an agent older than the deep read reports no offset, and unknown is -1 "
        "rather than byte 0"
    )
    assert share_problem(block) == ""

    stalled = json.dumps({"share_health": {
        "canary_ok": False, "canary_seconds": 15.0, "canary_bytes": 0,
        "canary_offset": 1468006400,
        "nfs_retrans": 0, "lost_locks": 13, "nfs_version": "4.1"}})
    problem = share_problem(site_share_health(stalled))
    assert "did not return one mebibyte" in problem
    assert "from offset 1468006400" in problem, "the operator is told where it read"
    assert "lost-lock" in problem

    # An agent older than the probe says nothing. Unknown is not healthy, and it
    # is not a fault either: the absence is reported, not invented.
    assert site_share_health(json.dumps({"vms": 1})) is None
    assert site_share_health("not json") is None
    assert share_problem(None) == ""

    # A site with no image yet measured nothing, and that is not a stalled share.
    empty = site_share_health(json.dumps({"share_health": {
        "canary_ok": None, "canary_note": "no image to read yet",
        "nfs_retrans": -1, "lost_locks": -1}}))
    assert empty["canary_ok"] is None and share_problem(empty) == ""

    # One odd field does not lose the rest of the block, and the agent's reason
    # reaches the operator.
    odd = site_share_health(json.dumps({"share_health": {
        "canary_ok": False, "canary_seconds": None, "canary_note": "no answer within 15s",
        "lost_locks": 2}}))
    assert odd["canary_seconds"] == -1.0 and odd["lost_locks"] == 2
    problem = share_problem(odd)
    assert "(no answer within 15s)" in problem and "2 lost-lock event(s)" in problem


def test_a_vms_record_carries_what_is_known_of_its_backups_and_nothing_more():
    """The Repository page's Proved column (2026-11-25): beyond the boot check, the
    desk's scan, the integrity sweep's re-read, the newest offsite copy and the backup
    retention keeps - each from where it is known, and None where it is not."""
    import json

    from vmbackup import health

    vm = {"name": "web01", "folder": "web01", "runs": 3, "stored_bytes": 4096,
          "newest_utc": "2026-11-24T07:00:00Z", "newest_digest": "aa11",
          "bootcheck": {"status": "passed", "proves_held_image": True, "run": "20261124T070000Z"},
          "last_known_good": {"run": "20261124T070000Z", "created_utc": "2026-11-24T07:00:00Z", "proof": "boot+clean"}}
    other = {"name": "db01", "folder": "db01", "bootcheck": {"status": "never", "run": "20261124T070500Z"},
             "last_known_good": {"run": "", "created_utc": "", "proof": "boot+clean"}}
    report = {"vms_detail": [vm, other],
              "scrub": {"state": "done", "started_utc": "2026-11-24T12:48:43Z", "finished_utc": "2026-11-24T14:19:03Z",
                        "problems": [{"vm": "db01", "run": "20261124T070500Z", "detail": "disk.raw does not match"}]},
              "offsite": {"web01": {"run": "20261124T070000Z", "copied_utc": "2026-11-24T11:00:45Z"}}}
    scans = {"web01": {"verdict": "clean", "run": "20261124T070000Z", "scanned_utc": "2026-11-24T14:30:00Z"},
             "db01": {"verdict": "clean", "run": "20261123T070500Z", "scanned_utc": "2026-11-23T14:30:00Z"}}
    records = {r["name"]: r for r in health.site_vm_records(json.dumps(report), scans=scans, lock_days=30)}

    web = records["web01"]["facts"]
    assert web["scan"] == {"verdict": "clean", "run": "20261124T070000Z",
                           "scanned_utc": "2026-11-24T14:30:00Z", "detail": "", "newest": True}
    assert web["reread"]["state"] == "ok" and web["reread"]["newest"] is True, "the sweep began after its backup"
    assert web["offsite"]["newest"] is True, "its newest copy is of its newest backup"
    assert web["offsite"]["locked_until"] == "2026-12-24T11:00:45Z"
    assert web["kept"]["proof"] == "boot+clean"

    db = records["db01"]["facts"]
    assert db["scan"]["newest"] is False, "a scan of an older backup is not the newest one's"
    assert db["reread"] == {"state": "bad", "finished_utc": "2026-11-24T14:19:03Z", "detail": "disk.raw does not match",
                            "newest": False}
    assert db["offsite"] is None and db["kept"] is None

    # A report with no sweep yet, no scans, no offsite: nothing is claimed.
    bare = health.site_vm_records(json.dumps({"vms_detail": [vm]}))[0]["facts"]
    assert bare["scan"] is None and bare["reread"] is None and bare["offsite"] is None
    assert bare["kept"]["run"] == "20261124T070000Z"
    # Without the lock's length, a copy is still shown, with no date it cannot know.
    assert health.site_vm_records(json.dumps(report))[0]["facts"]["offsite"]["locked_until"] == ""


def test_one_colour_says_how_far_a_vms_backups_are_proved():
    """Green when every fact that applies was done and passed,
    yellow when none failed but some are not done yet, red when one failed. Scanning
    counts only where a desk scans the site, offsite only where the site copies."""
    from vmbackup import health

    good_vm = {"name": "web01", "bootcheck": {"status": "passed", "proves_held_image": True}}
    clean = {"verdict": "clean", "newest": True}
    every = {"scan": clean, "reread": {"state": "ok", "newest": True}, "offsite": {"copied_utc": "x", "newest": True},
             "kept": {"run": "r"}}
    level = lambda vm, facts, **where: health.assurance(vm, facts, **where)

    assert level(good_vm, every, scanned_here=True, offsite_here=True)["level"] == "green"
    # Where there is no desk and no offsite copy, what is done is all that applies.
    bare = dict(every, scan=None, offsite=None)
    assert level(good_vm, bare, scanned_here=False, offsite_here=False) == {"level": "green", "failed": [], "missing": []}
    # Not done yet: yellow, saying which.
    waiting = level(good_vm, dict(every, scan={"verdict": "clean", "newest": False}, reread=None),
                    scanned_here=True, offsite_here=True)
    assert waiting == {"level": "yellow", "failed": [],
                       "missing": ["newest backup not scanned yet", "not re-read yet"]}
    assert level({"name": "n", "bootcheck": {"status": "never"}}, every, scanned_here=True,
                 offsite_here=True)["missing"] == ["not booted yet"]
    assert level(good_vm, dict(every, offsite=None), scanned_here=True, offsite_here=True)["missing"] \
        == ["not copied offsite yet"]
    # Nothing established and nothing failed: grey, not yellow - nothing is known yet.
    unknown = level({"name": "n", "bootcheck": {"status": "never"}},
                    {"scan": None, "reread": None, "offsite": None, "kept": None},
                    scanned_here=True, offsite_here=False)
    assert unknown["level"] == "grey" and "not booted yet" in unknown["missing"]
    # A re-read or an offsite copy of an older backup is not one of the newest.
    older = level(good_vm, dict(every, reread={"state": "ok", "newest": False}, offsite={"copied_utc": "x", "newest": False}),
                  scanned_here=True, offsite_here=True)
    assert older == {"level": "yellow", "failed": [],
                     "missing": ["newest backup not re-read yet", "newest backup not copied offsite yet"]}
    # A Docker project or a computer is not proved by booting: neither the boot check
    # nor a backup kept as proved good is asked of it - but a check that failed counts.
    project = {"name": "gitlab", "bootcheck": {"status": "unprovable"}}
    assert level(project, dict(every, kept=None), scanned_here=True, offsite_here=True,
                 booted_here=False)["level"] == "green"
    assert level({"name": "g", "bootcheck": {"status": "failed"}}, every, scanned_here=True,
                 offsite_here=True, booted_here=False)["failed"] == ["did not boot"]
    # A failure outranks what is merely missing.
    failed = level({"name": "n", "bootcheck": {"status": "failed"}},
                   dict(every, scan={"verdict": "infected", "newest": True}, reread={"state": "bad"}),
                   scanned_here=True, offsite_here=True)
    assert failed["level"] == "red" and failed["failed"] == ["did not boot", "infected", "failed its re-read"]


def test_a_vm_whose_newer_backups_go_unproved_for_three_days_is_a_problem():
    """2026-11-25: a site's boot checks were refused for three weeks and nothing
    said so - its proofs were not yet a month old. Proved once, not since, though
    newer backups came: after three days that is a problem of its own."""
    from vmbackup import health

    now = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)

    def vm(name, status, checked, proves=False):
        return {"name": name, "status": status, "checked_utc": checked, "proves_held_image": proves}

    verdicts = [
        vm("stuck", "passed", "2026-11-03T05:44:00Z"),
        vm("fresh", "passed", "2026-11-24T05:00:00Z"),            # within three days
        vm("proved", "passed", "2026-10-21T04:25:00Z", proves=True),  # same bytes, still proved
        vm("broken", "failed", "2026-11-01T05:00:00Z"),           # its own alarm
        vm("new", "never", ""),
        vm("guest", "inconclusive", "2026-11-10T05:00:00Z"),
    ]
    assert health.stalled_bootchecks(verdicts, now) == ["guest", "stuck"]

    problems = health.site_problems(
        {"sites": [{"name": "ACME-VMWARE", "reported": True, "admitted": True, "stale": False,
                    "bootcheck_stalled": ["guest", "stuck"]}]}, today="2026-11-25")
    stalled = [p for p in problems if p["kind"] == "bootcheck_stalled"]
    assert stalled and "guest, stuck" in stalled[0]["text"] and "not running or are refused" in stalled[0]["text"]
    from vmbackup import notify
    assert "bootcheck_stalled" in notify.SHORT_SITE_PROBLEMS
