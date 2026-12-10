"""SQLite persistence."""

from __future__ import annotations

from pathlib import Path

import pytest

from vmbackup.db import Database, backup_summary
from vmbackup.errors import ConfigError
from vmbackup.util import utcnow_iso


def make_db(tmp_path: Path) -> Database:
    return Database(str(tmp_path / "test.db"))


def test_job_round_trip(tmp_path: Path):
    db = make_db(tmp_path)
    try:
        db.create_job(job_id="j1", vm="w11", moid="vm-29", status="queued", verify=True)
        db.update_job("j1", status="running", started_utc=utcnow_iso())

        job = db.get_job("j1")
        assert job is not None
        assert job["status"] == "running"
        assert job["verify"] is True
        assert job["disks"] == []
        assert job["percent"] == 0.0
    finally:
        db.close()


def test_unknown_job_is_none(tmp_path: Path):
    db = make_db(tmp_path)
    try:
        assert db.get_job("nope") is None
    finally:
        db.close()


def test_disk_upsert_updates_rather_than_duplicates(tmp_path: Path):
    db = make_db(tmp_path)
    try:
        db.create_job(job_id="j1", vm="w11", moid="vm-29", status="queued", verify=True)

        db.upsert_disk("j1", disk_key="2000", label="Hard disk 1", status="pending")
        db.upsert_disk(
            "j1",
            disk_key="2000",
            label="Hard disk 1",
            status="success",
            image="/repo/w11/run/disk.raw",
            size_bytes=1024,
            sha256="abc",
        )
        db.upsert_disk("j1", disk_key="2001", label="Hard disk 2", disk_order=1)

        job = db.get_job("j1")
        assert len(job["disks"]) == 2
        assert job["disks"][0]["status"] == "success"
        assert job["disks"][0]["size_bytes"] == 1024
        assert job["disks"][0]["digest"] == "abc"
    finally:
        db.close()


def test_update_disk_targets_one_disk(tmp_path: Path):
    db = make_db(tmp_path)
    try:
        db.create_job(job_id="j1", vm="w11", moid="vm-29", status="queued", verify=True)
        db.upsert_disk("j1", disk_key="2000", status="pending")
        db.upsert_disk("j1", disk_key="2001", status="pending", disk_order=1)

        db.update_disk("j1", "2001", status="failed", error="boom")

        job = db.get_job("j1")
        by_key = {disk["key"]: disk for disk in job["disks"]}
        assert by_key["2000"]["status"] == "pending"
        assert by_key["2001"]["status"] == "failed"
        assert by_key["2001"]["error"] == "boom"
    finally:
        db.close()


def test_backups_exclude_jobs_that_stored_nothing(tmp_path: Path):
    db = make_db(tmp_path)
    try:
        db.create_job(job_id="failed", vm="w11", moid="vm-29", status="failed", verify=True)
        db.upsert_disk("failed", disk_key="2000", status="failed")

        db.create_job(job_id="ok", vm="w11", moid="vm-29", status="success", verify=True)
        db.upsert_disk(
            "ok",
            disk_key="2000",
            status="success",
            image="/repo/w11/run/disk.raw",
            size_bytes=2048,
        )

        backups = db.list_backups()
        assert [backup["id"] for backup in backups] == ["ok"]

        summary = backup_summary(backups[0])
        assert summary["job_id"] == "ok"
        assert summary["total_bytes"] == 2048
        assert summary["disk_count"] == 1
        assert summary["disks"][0]["digest"] is None
    finally:
        db.close()


def test_backups_can_be_filtered_by_vm(tmp_path: Path):
    db = make_db(tmp_path)
    try:
        for job_id, vm in (("a", "w11"), ("b", "w12")):
            db.create_job(job_id=job_id, vm=vm, moid="vm-1", status="success", verify=True)
            db.upsert_disk(job_id, disk_key="2000", status="success", image=f"/repo/{vm}/d.raw")

        assert [job["id"] for job in db.list_backups(vm="w11")] == ["a"]
        assert db.list_backups(vm="absent") == []
    finally:
        db.close()


def test_list_backups_without_a_limit_returns_the_whole_history(tmp_path: Path):
    """The repository page sizes itself on this, so it must not stop at 100."""
    db = make_db(tmp_path)
    try:
        for index in range(120):
            job_id = f"job{index:03d}"
            db.create_job(job_id=job_id, vm="w11", moid="vm-1", status="success", verify=True)
            db.update_job(job_id, created_utc=f"2025-01-01T00:{index // 60:02d}:{index % 60:02d}Z")
            db.upsert_disk(job_id, disk_key="2000", status="success", image=f"/repo/{job_id}.raw")

        assert len(db.list_backups()) == 100
        assert len(db.list_backups(limit=None)) == 120
        assert len(db.list_backups(vm="w11", limit=None)) == 120
    finally:
        db.close()


def test_latest_backups_picks_the_newest_per_vm(tmp_path: Path):
    db = make_db(tmp_path)
    try:
        for job_id, vm, when in (
            ("w11-old", "w11", "2025-01-01T00:00:00Z"),
            ("w11-new", "w11", "2025-06-01T00:00:00Z"),
            ("w12-only", "w12", "2025-02-01T00:00:00Z"),
        ):
            db.create_job(job_id=job_id, vm=vm, moid="vm-1", status="success", verify=True)
            db.update_job(job_id, created_utc=when)
            db.upsert_disk(job_id, disk_key="2000", status="success", image=f"/repo/{job_id}.raw")

        latest = db.latest_backups()
        assert [(job["vm"], job["id"]) for job in latest] == [
            ("w11", "w11-new"),
            ("w12", "w12-only"),
        ]
        assert [job["id"] for job in db.latest_backups(vm="w11")] == ["w11-new"]
        assert db.latest_backups(vm="absent") == []
    finally:
        db.close()


def test_latest_backups_breaks_a_tie_by_insertion_order(tmp_path: Path):
    """Two backups recorded in the same second: the later row is the newer one.

    The API timestamps to the second, so a retry inside the same second is a
    real possibility and must not resolve to whichever row SQLite happens to
    return first.
    """
    db = make_db(tmp_path)
    try:
        for job_id in ("first", "second"):
            db.create_job(job_id=job_id, vm="w11", moid="vm-1", status="success", verify=True)
            db.update_job(job_id, created_utc="2025-06-01T00:00:00Z")
            db.upsert_disk(job_id, disk_key="2000", status="success", image=f"/repo/{job_id}.raw")

        assert [job["id"] for job in db.latest_backups()] == ["second"]
    finally:
        db.close()


def test_latest_backups_skips_a_vm_whose_images_are_all_gone(tmp_path: Path):
    """A VM whose images retention pruned has nothing to show, not a bare row."""
    db = make_db(tmp_path)
    try:
        for job_id, vm in (("w11-gone", "w11"), ("w12-here", "w12")):
            db.create_job(job_id=job_id, vm=vm, moid="vm-1", status="success", verify=True)
            db.upsert_disk(job_id, disk_key="2000", status="success", image=f"/repo/{job_id}.raw")

        db.mark_images_removed(reason="retention", job_id="w11-gone")

        assert [job["vm"] for job in db.latest_backups()] == ["w12"]
    finally:
        db.close()


def test_latest_backups_ignores_a_restore(tmp_path: Path):
    """A restore writes a disk row too, and is not a backup of anything."""
    db = make_db(tmp_path)
    try:
        db.create_job(
            job_id="restore1", vm="w11", moid="vm-1", status="success",
            verify=True, kind="restore",
        )
        db.upsert_disk("restore1", disk_key="2000", status="success", image="/staging/rebuilt.raw")

        assert db.latest_backups() == []
    finally:
        db.close()


def test_a_transferred_backup_is_remembered_as_held_elsewhere(tmp_path):
    """The appliance handed the images to a site: not here, and not lost.

    `last_success` stays empty — the bytes really are not on this appliance's
    share any more, and pretending otherwise would make its own repository
    accounting lie. `transferred` names the run and **who holds it**, which is what
    turns "the file is gone" into "ACME-VMWARE holds it" for everything downstream.
    """
    db = make_db(tmp_path)
    try:
        db.create_job(job_id="w11-moved", vm="w11", moid="vm-1", status="success",
                      verify=True)
        db.update_job("w11-moved", finished_utc="2026-09-24T06:06:43Z")
        db.upsert_disk("w11-moved", disk_key="2000", status="success",
                       image="/repo/w11-moved.raw")
        db.create_job(job_id="w11-pruned", vm="w11", moid="vm-1", status="success",
                      verify=True)
        db.update_job("w11-pruned", finished_utc="2026-09-23T06:00:00Z")
        db.upsert_disk("w11-pruned", disk_key="2000", status="success",
                       image="/repo/w11-pruned.raw")

        # By image, because these two are single files: `directory=` takes a *run
        # directory* and marks everything under it, which is the shape the
        # migration uses (the appliance records images inside their run directory).
        db.mark_images_removed(images=["/repo/w11-moved.raw"], reason="transfer",
                               actor="ACME-VMWARE")
        db.mark_images_removed(images=["/repo/w11-pruned.raw"], reason="retention",
                               actor="cli")

        health = db.backup_health()["w11"]

        assert health["last_success"] is None
        assert health["transferred"]["job_id"] == "w11-moved"
        assert health["transferred"]["transferred_to"] == "ACME-VMWARE"
        assert health["transferred"]["transferred_utc"]

        # A run that was merely pruned is not "held elsewhere".
        db.create_job(job_id="w12-pruned", vm="w12", moid="vm-2", status="success",
                      verify=True)
        db.upsert_disk("w12-pruned", disk_key="2000", status="success",
                       image="/repo/w12-pruned.raw")
        db.mark_images_removed(reason="retention", job_id="w12-pruned")
        assert db.backup_health()["w12"]["transferred"] is None
    finally:
        db.close()


def test_mark_interrupted_jobs_fails_queued_and_running(tmp_path: Path):
    db = make_db(tmp_path)
    try:
        db.create_job(job_id="q", vm="w11", moid="vm-1", status="queued", verify=True)
        db.create_job(job_id="r", vm="w11", moid="vm-1", status="running", verify=True)
        db.create_job(job_id="d", vm="w11", moid="vm-1", status="success", verify=True)
        db.upsert_disk("r", disk_key="2000", status="running")

        changed = db.mark_interrupted_jobs("daemon restarted")

        assert changed == 2
        assert db.get_job("q")["status"] == "failed"
        assert db.get_job("r")["status"] == "failed"
        assert "daemon restarted" in db.get_job("r")["error"]
        # A job that genuinely succeeded must not be rewritten.
        assert db.get_job("d")["status"] == "success"
        assert db.get_job("r")["disks"][0]["status"] == "failed"
    finally:
        db.close()


def test_queue_depth_counts_only_queued(tmp_path: Path):
    db = make_db(tmp_path)
    try:
        db.create_job(job_id="a", vm="w11", moid="vm-1", status="queued", verify=True)
        db.create_job(job_id="b", vm="w11", moid="vm-1", status="queued", verify=True)
        db.create_job(job_id="c", vm="w11", moid="vm-1", status="running", verify=True)

        assert db.queue_depth() == 2
    finally:
        db.close()


def test_last_backup_map_uses_newest_job_per_vm(tmp_path: Path):
    db = make_db(tmp_path)
    try:
        db.create_job(job_id="old", vm="w11", moid="vm-1", status="failed", verify=True)
        db.update_job("old", created_utc="2025-01-01T00:00:00Z")
        db.create_job(job_id="new", vm="w11", moid="vm-1", status="success", verify=True)
        db.update_job("new", created_utc="2025-06-01T00:00:00Z")

        history = db.last_backup_map()
        assert history["w11"][1] == "success"
        assert history["w11"][0] == "2025-06-01T00:00:00Z"
    finally:
        db.close()


# ---------------------------------------------------------------------------
# a restore is a job, but it is not a backup
# ---------------------------------------------------------------------------


def seed_backup_and_restore(db: Database) -> None:
    """One real backup of w11, plus a restore of it that wrote a disk row.

    A restore records its rebuilt image in job_disks so its own page can list
    the disks. That image lives in the staging area, not in the repository, and
    retention does not manage it — so anything that treats "a job with a stored
    image" as a backup will pick it up.
    """
    db.create_job(
        job_id="b1", vm="w11", moid="vm-29", status="success",
        verify=True, backup_type="full",
    )
    db.upsert_disk(
        "b1", disk_key="2000", label="Hard disk 1", status="success",
        image="/repo/w11-disk2000.raw", size_bytes=2048,
        sha256="ab" * 32, backup_type="full", change_id="cid/1",
    )

    db.create_job(
        job_id="r1", vm="w11", moid="vm-29", status="cancelled",
        verify=True, backup_type="full", kind="restore",
    )
    db.upsert_disk(
        "r1", disk_key="2000", label="Hard disk 1", status="success",
        image="/staging/restore/w11-disk2000.raw", size_bytes=2048,
    )


def test_a_restore_does_not_appear_in_the_repository(tmp_path: Path):
    db = make_db(tmp_path)
    try:
        seed_backup_and_restore(db)
        listed = [job["id"] for job in db.list_backups()]
        assert listed == ["b1"]
    finally:
        db.close()


def test_a_restore_is_never_the_base_of_an_incremental(tmp_path: Path):
    """The one that matters: a staging image is not a chain member.

    Basing an incremental on it would record a parent outside the repository,
    which retention never prunes and the next restore overwrites.
    """
    db = make_db(tmp_path)
    try:
        seed_backup_and_restore(db)
        newest = db.successful_images_for_vm("w11")
        assert newest["2000"]["image"] == "/repo/w11-disk2000.raw"
        assert newest["2000"]["job_id"] == "b1"
    finally:
        db.close()


def test_a_restore_output_has_no_chain(tmp_path: Path):
    db = make_db(tmp_path)
    try:
        seed_backup_and_restore(db)
        assert db.chain_for_image("/staging/restore/w11-disk2000.raw") == []
        # ...while the real backup's image still resolves.
        chain = db.chain_for_image("/repo/w11-disk2000.raw")
        assert [step["image"] for step in chain] == ["/repo/w11-disk2000.raw"]
    finally:
        db.close()


def test_rehashing_ignores_a_restore_output(tmp_path: Path):
    db = make_db(tmp_path)
    try:
        seed_backup_and_restore(db)
        images = [row["image"] for row in db.list_images_for_rehash()]
        assert images == ["/repo/w11-disk2000.raw"]
    finally:
        db.close()


def test_last_backup_is_not_a_restore(tmp_path: Path):
    """The VM list shows "last backup"; a restore must not fill that in."""
    db = make_db(tmp_path)
    try:
        seed_backup_and_restore(db)
        # r1 was created second, so it is newer -- and it is cancelled.
        _, status = db.last_backup_map()["w11"]
        assert status == "success"
    finally:
        db.close()


def test_a_restore_is_still_an_active_job(tmp_path: Path):
    """Unlike the backup queries, the one-active-job-per-VM rule must see it:
    a backup must not snapshot a disk a restore is rewriting."""
    db = make_db(tmp_path)
    try:
        db.create_job(
            job_id="r1", vm="w11", moid="vm-29", status="queued",
            verify=True, kind="restore",
        )
        active = db.active_job_for_vm("w11")
        assert active is not None and active["id"] == "r1"
        assert "w11" in db.active_jobs_map()
    finally:
        db.close()


# ---------------------------------------------------------------------------
# where the database is allowed to be
# ---------------------------------------------------------------------------


def test_a_missing_directory_is_refused_not_created(tmp_path: Path):
    """The bug this guards against, reproduced exactly.

    The state directory is the installer's job. Creating it on demand turned a
    typo in api.database into an appliance that started cleanly, reported
    healthy, and had no history. The source tree's path against
    `/var/lib/vmbackup` (the state directory) is the transposition that did it.
    """
    missing = tmp_path / "vmwarebkp" / "vmbackup.db"
    with pytest.raises(ConfigError, match="does not exist"):
        Database(str(missing))

    # And nothing was created on the way.
    assert not missing.exists()
    assert not missing.parent.exists()


def test_a_wrong_filename_beside_a_real_database_is_refused(tmp_path: Path):
    """Directory right, filename wrong: refuse rather than start empty."""
    Database(str(tmp_path / "vmbackup.db")).close()

    with pytest.raises(ConfigError, match="mistyped filename"):
        Database(str(tmp_path / "vmbackup-typo.db"))

    assert not (tmp_path / "vmbackup-typo.db").exists()


def test_someone_elses_database_is_never_adopted(tmp_path: Path):
    """Do not graft our schema onto a database that is not ours."""
    import sqlite3

    foreign = tmp_path / "other.db"
    conn = sqlite3.connect(str(foreign))
    conn.execute("CREATE TABLE invoices (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()

    with pytest.raises(ConfigError, match="not a vmbackup history database"):
        Database(str(foreign))

    # Their table is still the only one in there.
    conn = sqlite3.connect(str(foreign))
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    assert tables == {"invoices"}


def test_a_first_run_is_allowed_and_announced(tmp_path: Path, capsys):
    """Creating one is legitimate; doing it quietly is not."""
    db = Database(str(tmp_path / "vmbackup.db"))
    try:
        assert db.get_job("anything") is None
    finally:
        db.close()

    err = capsys.readouterr().err
    assert "created a new history database" in err
    assert "empty" in err


def test_an_existing_database_is_reopened_without_ceremony(tmp_path: Path, capsys):
    path = str(tmp_path / "vmbackup.db")
    db = Database(path)
    db.create_job(job_id="j1", vm="w11", moid="vm-1", status="success", verify=True)
    db.close()
    capsys.readouterr()

    db = Database(path)
    try:
        assert db.get_job("j1") is not None
    finally:
        db.close()

    assert "created a new history database" not in capsys.readouterr().err


def test_create_false_requires_an_existing_database(tmp_path: Path):
    with pytest.raises(ConfigError, match="expected to exist"):
        Database(str(tmp_path / "absent.db"), create=False)


# ---------------------------------------------------------------------------
# per-VM retention overrides
# ---------------------------------------------------------------------------


def test_a_vm_with_no_override_has_none(tmp_path: Path):
    db = make_db(tmp_path)
    try:
        assert db.retention_override("w11") is None
        assert db.list_retention_overrides() == {}
    finally:
        db.close()


def test_an_override_is_stored_and_listed(tmp_path: Path):
    db = make_db(tmp_path)
    try:
        assert db.set_retention_override("w11", 3) == 3
        db.set_retention_override("dc-kvm.lab_", 0)

        assert db.retention_override("w11") == 3
        assert db.list_retention_overrides() == {"dc-kvm.lab_": 0, "w11": 3}
    finally:
        db.close()


def test_setting_an_override_twice_replaces_it(tmp_path: Path):
    db = make_db(tmp_path)
    try:
        db.set_retention_override("w11", 3)
        db.set_retention_override("w11", 7)

        assert db.retention_override("w11") == 7
        assert db.list_retention_overrides() == {"w11": 7}
    finally:
        db.close()


def test_zero_is_not_the_same_as_no_override(tmp_path: Path):
    """0 means "keep everything for that VM"; absent means "follow the default"."""
    db = make_db(tmp_path)
    try:
        db.set_retention_override("w11", 0)

        assert db.retention_override("w11") == 0
        assert db.retention_override("other-vm") is None
    finally:
        db.close()


def test_clearing_reports_whether_there_was_an_override(tmp_path: Path):
    db = make_db(tmp_path)
    try:
        db.set_retention_override("w11", 2)

        assert db.clear_retention_override("w11") is True
        assert db.retention_override("w11") is None
        assert db.clear_retention_override("w11") is False
    finally:
        db.close()


def test_a_negative_override_is_refused(tmp_path: Path):
    db = make_db(tmp_path)
    try:
        with pytest.raises(ConfigError):
            db.set_retention_override("w11", -1)

        assert db.retention_override("w11") is None
    finally:
        db.close()


# ---------------------------------------------------------------------------
# re-pointing the repository paths (storage adoption)
# ---------------------------------------------------------------------------


def record_backup(db: Database, job_id: str, vm: str, *, kind: str = "backup", **fields):
    db.create_job(job_id=job_id, vm=vm, moid="vm-1", status="success", verify=True, kind=kind)
    db.update_job(job_id, **fields)


def test_repository_paths_covers_all_four_columns(tmp_path: Path):
    """Missing one would leave a chain resolving through old and new locations."""
    db = make_db(tmp_path)
    try:
        record_backup(
            db, "j1", "w11",
            vm_config_dir="/repo/w11/run-1/vm-config",
        )
        db.upsert_disk(
            "j1", disk_key="2000", status="success",
            image="/repo/w11/run-1/w11-disk2000.raw",
            parent_image="/repo/w11/run-0/w11-disk2000.raw",
            extents_file="/repo/w11/run-1/extents-disk2000.txt",
        )

        found = {(row["kind"], row["path"]) for row in db.repository_paths()}

        assert ("image", "/repo/w11/run-1/w11-disk2000.raw") in found
        assert ("parent", "/repo/w11/run-0/w11-disk2000.raw") in found
        assert ("extents", "/repo/w11/run-1/extents-disk2000.txt") in found
        assert ("vm_config", "/repo/w11/run-1/vm-config") in found
    finally:
        db.close()


def test_repository_paths_skips_removed_images_and_restores(tmp_path: Path):
    """A removed image has no file to find; a restore's output is not the repository."""
    db = make_db(tmp_path)
    try:
        record_backup(db, "j1", "w11")
        db.upsert_disk("j1", disk_key="2000", status="success", image="/repo/w11/run-1/a.raw")
        db.mark_images_removed(
            images=["/repo/w11/run-1/a.raw"], reason="operator", actor="root"
        )

        record_backup(db, "r1", "w11", kind="restore")
        db.upsert_disk(
            "r1", disk_key="2000", status="success",
            image="/backup-local/staging/w11-disk2000.raw",
        )

        assert db.repository_paths() == []
    finally:
        db.close()


def test_repointing_rewrites_every_column(tmp_path: Path):
    db = make_db(tmp_path)
    try:
        record_backup(db, "j1", "w11", vm_config_dir="/old/w11/run-1/vm-config")
        db.upsert_disk(
            "j1", disk_key="2000", status="success",
            image="/old/w11/run-1/a.raw",
            parent_image="/old/w11/run-0/p.raw",
            extents_file="/old/w11/run-1/e.txt",
        )

        counts = db.repoint_repository_paths({
            "/old/w11/run-1/a.raw": "/new/w11/run-1/a.raw",
            "/old/w11/run-0/p.raw": "/new/w11/run-0/p.raw",
            "/old/w11/run-1/e.txt": "/new/w11/run-1/e.txt",
            "/old/w11/run-1/vm-config": "/new/w11/run-1/vm-config",
        })

        assert counts == {
            "image": 1, "parent_image": 1, "extents_file": 1, "vm_config_dir": 1,
        }
        # Read back through the same view adoption uses, so this covers the
        # columns the API's disk payload does not expose (extents_file).
        after = {(row["kind"], row["path"]) for row in db.repository_paths()}
        assert after == {
            ("image", "/new/w11/run-1/a.raw"),
            ("parent", "/new/w11/run-0/p.raw"),
            ("extents", "/new/w11/run-1/e.txt"),
            ("vm_config", "/new/w11/run-1/vm-config"),
        }
    finally:
        db.close()


def test_repointing_nothing_is_a_no_op(tmp_path: Path):
    db = make_db(tmp_path)
    try:
        assert db.repoint_repository_paths({}) == {
            "image": 0, "parent_image": 0, "extents_file": 0, "vm_config_dir": 0,
        }
    finally:
        db.close()


def test_counting_active_jobs(tmp_path: Path):
    db = make_db(tmp_path)
    try:
        assert db.count_active_jobs() == 0
        db.create_job(job_id="j1", vm="w11", moid="vm-1", status="queued", verify=True)
        assert db.count_active_jobs() == 1
        db.update_job("j1", status="running")
        assert db.count_active_jobs() == 1
        db.update_job("j1", status="success")
        assert db.count_active_jobs() == 0
    finally:
        db.close()


def test_the_quarantine_ledger_round_trips(tmp_path: Path):
    """The ledger is the list: an emptied quarantined folder is not reported by
    the datastore browser, so what was moved has to be remembered here."""
    db = make_db(tmp_path)
    try:
        entry_id = db.record_quarantine(
            datastore="ds",
            source_folder="VMs/oldbox",
            quarantine_path="[ds] .vmbackup-quarantine/20260101T000000Z/oldbox",
            moved_by="root",
            bytes=4096,
            files=2,
        )

        listed = db.list_quarantine()
        assert [row["id"] for row in listed] == [entry_id]
        assert listed[0]["source_folder"] == "VMs/oldbox"
        assert db.get_quarantine(entry_id)["bytes"] == 4096
        assert db.get_quarantine(999) is None

        assert db.mark_quarantine_purged(entry_id, purged_by="root") is True
        assert db.list_quarantine() == [], "a purged entry leaves the live list"
        kept = db.list_quarantine(include_purged=True)
        assert kept[0]["purged_by"] == "root" and kept[0]["purged_utc"]
        assert db.mark_quarantine_purged(entry_id) is False, "purging twice is not a change"
    finally:
        db.close()


# ---------------------------------------------------------------------------
# leftover backup snapshots
# ---------------------------------------------------------------------------


def test_an_orphan_snapshot_is_recorded_until_it_is_gone(tmp_path: Path):
    db = make_db(tmp_path)
    try:
        assert db.list_orphan_snapshots() == []

        db.record_orphan_snapshot("w11", "vmbackup-x", source="teardown")
        rows = db.list_orphan_snapshots()
        assert len(rows) == 1
        assert rows[0]["vm"] == "w11"
        assert rows[0]["snapshot"] == "vmbackup-x"
        assert rows[0]["source"] == "teardown"

        assert db.clear_orphan_snapshot("w11") is True
        assert db.list_orphan_snapshots() == []
        # Clearing one that is not there is a no-op, not an error: a scan and a
        # removal can both believe they saw the last of it.
        assert db.clear_orphan_snapshot("w11") is False
    finally:
        db.close()


def test_a_finding_keeps_the_first_time_it_was_seen(tmp_path: Path):
    """The age is what decides how loudly to shout, so it must not reset."""
    db = make_db(tmp_path)
    try:
        db.record_orphan_snapshot(
            "w11", "vmbackup-a", source="teardown", when="2026-09-20T01:00:00Z"
        )
        db.record_orphan_snapshot(
            "w11", "vmbackup-a", source="refused", when="2026-09-20T09:00:00Z"
        )

        row = db.list_orphan_snapshots()[0]
        assert row["first_seen_utc"] == "2026-09-20T01:00:00Z"
        assert row["last_seen_utc"] == "2026-09-20T09:00:00Z"
        # The latest sighting is the more useful source: something tried again.
        assert row["source"] == "refused"
    finally:
        db.close()


def test_reconciling_clears_what_a_scan_proved_gone_and_nothing_else(tmp_path: Path):
    """'Scanned and clean' clears an alarm; 'could not look' must not."""
    db = make_db(tmp_path)
    try:
        db.record_orphan_snapshot("gone", "vmbackup-1", source="teardown")
        db.record_orphan_snapshot("still-there", "vmbackup-2", source="teardown")
        db.record_orphan_snapshot("unreadable", "vmbackup-3", source="teardown")

        forgotten = db.reconcile_orphan_snapshots(
            # The scan could read two of the three VMs.
            checked=["gone", "still-there"],
            found={"still-there": "vmbackup-2"},
        )

        assert forgotten == ["gone"]
        remaining = {row["vm"]: row["snapshot"] for row in db.list_orphan_snapshots()}
        assert remaining == {"still-there": "vmbackup-2", "unreadable": "vmbackup-3"}
        # The one the scan re-found is refreshed as a scan sighting.
        assert db.list_orphan_snapshots()[0]["source"] in ("teardown", "scan")
    finally:
        db.close()


def test_marking_a_run_directory_records_every_image_under_it(tmp_path: Path):
    """Retention deletes a *directory*, so that is what it should name.

    The paths written inside a run's manifest are not authoritative. Measured on
    this estate: adoption re-pointed the database onto the repository's NFS target
    and left two manifests still naming `/backup-local/repository/...`, so a prune
    that matched on them recorded **0 of 1** deletions and left an image that was
    pruned on purpose looking exactly like one that vanished.
    """
    db = make_db(tmp_path)
    try:
        record_backup(db, "j1", "w11")
        run = "/repo/w11/20250101T000000Z-aaaa"
        db.upsert_disk("j1", disk_key="2000", status="success", image=f"{run}/disk2000.raw")
        db.upsert_disk("j1", disk_key="3000", status="success", image=f"{run}/disk3000.raw")
        # Two things a LIKE would have caught and must not: a sibling directory
        # whose name starts with the same characters, and a VM whose name holds an
        # underscore, which is a LIKE wildcard.
        db.upsert_disk("j1", disk_key="4000", status="success",
                       image="/repo/w11/20250101T000000Z-aaaa-old/disk4000.raw")
        db.upsert_disk("j1", disk_key="5000", status="success",
                       image="/repo/w11_extra/20250101T000000Z-aaaa/disk5000.raw")

        marked = db.mark_images_removed(directory=run, reason="retention",
                                        actor="retention")

        assert marked == 2
        disks = db.get_job("j1")["disks"]
        removed = {d["key"] for d in disks if d["removed_utc"]}
        assert removed == {"2000", "3000"}, "exactly the two under the directory"
        assert {d["removed_reason"] for d in disks if d["removed_utc"]} == {"retention"}
    finally:
        db.close()


def test_marking_nothing_is_not_an_error(tmp_path: Path):
    """A caller with no job, no images and no directory has nothing to say."""
    db = make_db(tmp_path)
    try:
        assert db.mark_images_removed(reason="retention") == 0
    finally:
        db.close()


def test_a_storage_declaration_is_history_not_a_single_row(tmp_path: Path):
    """The audit is the same rows the current declaration comes from."""
    db = make_db(tmp_path)
    try:
        assert db.record_storage_declaration(
            site="ACME-DESK", nas="a:/x", mount="/mnt/a", root="/mnt/a/vmbackup",
            declared_utc="2026-09-23T10:00:00Z", declared_by="op", job_id="j1") > 0
        assert db.latest_storage_declaration("ACME-DESK")["root"] == "/mnt/a/vmbackup"

        db.record_storage_declaration(
            site="ACME-DESK", nas="b:/y", mount="/mnt/b", root="/mnt/b/vmbackup",
            declared_utc="2026-09-23T11:00:00Z", declared_by="op2", job_id="j2")

        latest = db.latest_storage_declaration("ACME-DESK")
        assert latest["nas"] == "b:/y" and latest["declared_by"] == "op2"
        assert [row["job_id"] for row in db.list_storage_declarations("ACME-DESK")] == ["j2", "j1"]

        # Settling attaches to the job that carried the intent, not to whichever
        # declaration happens to be newest.
        assert db.settle_storage_declaration("j1", state="failed", detail="no room",
                                             finished_utc="2026-09-23T12:00:00Z")
        assert db.latest_storage_declaration("ACME-DESK")["state"] == "declared"
        assert db.list_storage_declarations("ACME-DESK")[1]["state"] == "failed"
        # Once: re-collecting the same result must not rewrite a settled row.
        assert not db.settle_storage_declaration("j1", state="confirmed", detail="",
                                                 finished_utc="2026-09-23T13:00:00Z")

        assert db.latest_storage_declaration("ACME-PVE") is None
        assert db.list_storage_declarations() and db.list_storage_declarations(site="")[0]["site"] == "ACME-DESK"
    finally:
        db.close()


def _chain(db: Database, repo: Path) -> None:
    """A full and an incremental on it, files on disk, as a backup writes them."""
    full, delta = repo / "w11-full.raw", repo / "w11-delta.raw"
    full.write_bytes(b"f"), delta.write_bytes(b"d")
    db.create_job(job_id="f1", vm="w11", moid="vm-29", status="success",
                  verify=True, backup_type="full")
    db.upsert_disk("f1", disk_key="2000", label="Hard disk 1", status="success",
                   image=str(full), size_bytes=1, backup_type="full", change_id="cid/1")
    db.create_job(job_id="i1", vm="w11", moid="vm-29", status="success",
                  verify=True, backup_type="incremental")
    db.upsert_disk("i1", disk_key="2000", label="Hard disk 1", status="success",
                   image=str(delta), size_bytes=1, backup_type="incremental",
                   parent_image=str(full), change_id="cid/2")


def test_an_intact_chain_is_a_usable_base(tmp_path: Path):
    db = make_db(tmp_path)
    try:
        _chain(db, tmp_path)
        base = db.incremental_bases_for_vm("w11")["2000"]
        assert base["job_id"] == "i1" and "unusable" not in base
    finally:
        db.close()


def test_a_chain_with_a_missing_file_is_not_a_base(tmp_path: Path):
    """The catalog still lists the full, but its file is gone: the newest
    image exists and is still unrestorable, so the next run must be a full.
    Measured 2026-10-01 on mail01 and game01."""
    db = make_db(tmp_path)
    try:
        _chain(db, tmp_path)
        (tmp_path / "w11-full.raw").unlink()
        base = db.incremental_bases_for_vm("w11")["2000"]
        assert "missing on disk" in base["unusable"] and "w11-full.raw" in base["unusable"]
        # The catalog-only lookup is unchanged: it never looked at the files.
        assert "unusable" not in db.successful_images_for_vm("w11")["2000"]
    finally:
        db.close()


def test_a_chain_broken_in_the_catalog_is_not_a_base(tmp_path: Path):
    db = make_db(tmp_path)
    try:
        _chain(db, tmp_path)
        db.mark_images_removed(reason="retention", images=[str(tmp_path / "w11-full.raw")])
        base = db.incremental_bases_for_vm("w11")["2000"]
        assert "broken in the catalog" in base["unusable"]
    finally:
        db.close()
