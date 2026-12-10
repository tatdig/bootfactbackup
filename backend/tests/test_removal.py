"""The three ways a backup can stop existing.

Retention pruned it, an operator deleted it, or it is simply gone. Only the
third is worth investigating, and without a record the three are
indistinguishable — which is the whole reason these fields exist.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from vmbackup.db import REMOVAL_OPERATOR, REMOVAL_RETENTION, Database
from vmbackup.errors import (
    BadRequestError,
    ConflictError,
    NotFoundError,
)
from vmbackup.removal import remove_backup
from vmbackup.restore import build_plan
from vmbackup.verify import STATUS_MISSING, STATUS_REMOVED, verify_repository


@pytest.fixture
def db(tmp_path: Path) -> Database:
    database = Database(str(tmp_path / "test.db"))
    try:
        yield database
    finally:
        database.close()


def seed(db: Database, tmp_path: Path, *, vm="w11", job="job1", parent=None,
         created="2026-01-01T00:00:00Z"):
    run = tmp_path / "repository" / vm / f"20260101T000000Z-{job}"
    run.mkdir(parents=True, exist_ok=True)
    image = run / f"{vm}-{job}-disk2000.raw"
    image.write_bytes(b"payload" * 1000)

    db.create_job(job_id=job, vm=vm, moid="vm-1", status="success", verify=True,
                  backup_type="incremental" if parent else "full")
    db.update_job(job, created_utc=created)
    db.upsert_disk(job, disk_key="2000", status="success", image=str(image),
                   size_bytes=image.stat().st_size, sha256="ab" * 32,
                   hash_kind="file", backup_type="full",
                   parent_image=str(parent) if parent else None)
    return image


# ---------------------------------------------------------------------------
# the record
# ---------------------------------------------------------------------------


def test_a_removal_records_when_why_and_who(db: Database, tmp_path: Path):
    image = seed(db, tmp_path)
    marked = db.mark_images_removed(
        images=[str(image)], reason=REMOVAL_OPERATOR, actor="alice"
    )
    assert marked == 1

    record = db.images_removed_for_job("job1")[0]
    assert record["removed_reason"] == REMOVAL_OPERATOR
    assert record["removed_by"] == "alice"
    assert record["removed_utc"]


def test_the_first_explanation_wins(db: Database, tmp_path: Path):
    """A later sweep must not rewrite why something went."""
    image = seed(db, tmp_path)
    db.mark_images_removed(images=[str(image)], reason=REMOVAL_RETENTION)
    marked = db.mark_images_removed(
        images=[str(image)], reason=REMOVAL_OPERATOR, actor="alice"
    )
    assert marked == 0
    assert db.images_removed_for_job("job1")[0]["removed_reason"] == REMOVAL_RETENTION


def test_recording_without_a_selector_does_nothing(db: Database):
    assert db.mark_images_removed(reason=REMOVAL_OPERATOR) == 0


# ---------------------------------------------------------------------------
# a removed image is not available
# ---------------------------------------------------------------------------


def test_a_removed_image_is_invisible_to_everything(db: Database, tmp_path: Path):
    """One rule, checked against every consumer at once.

    Missing one of these is how a repository ends up listing backups nobody can
    restore, or an incremental basing itself on an image that is gone.
    """
    image = seed(db, tmp_path)
    assert len(db.list_backups(vm="w11")) == 1
    assert db.successful_images_for_vm("w11")
    assert db.chain_for_image(str(image))
    assert len(build_plan(db, "w11")) == 1

    db.mark_images_removed(images=[str(image)], reason=REMOVAL_RETENTION)

    assert db.list_backups(vm="w11") == []
    assert db.successful_images_for_vm("w11") == {}
    assert db.chain_for_image(str(image)) == []
    assert db.list_images_for_rehash() == []

    # And a restore says why, rather than claiming the VM was never backed up.
    with pytest.raises(NotFoundError, match="has been removed"):
        build_plan(db, "w11")


def test_removed_images_can_still_be_listed_on_request(db: Database, tmp_path: Path):
    image = seed(db, tmp_path)
    db.mark_images_removed(images=[str(image)], reason=REMOVAL_RETENTION)

    rows = db.list_images_for_rehash(include_removed=True)
    assert len(rows) == 1
    assert rows[0]["removed_reason"] == REMOVAL_RETENTION


# ---------------------------------------------------------------------------
# the taxonomy, as verify sees it
# ---------------------------------------------------------------------------


def test_verify_tells_a_prune_from_a_disappearance(db: Database, tmp_path: Path):
    """The distinction this whole record exists for."""
    pruned = seed(db, tmp_path, job="pruned")
    vanished = seed(db, tmp_path, job="vanished", created="2026-01-02T00:00:00Z")

    db.mark_images_removed(images=[str(pruned)], reason=REMOVAL_RETENTION)
    pruned.unlink()
    vanished.unlink()          # no record: nobody knows why this is gone

    result = verify_repository(db)

    by_job = {check.job_id: check for check in result.checks}
    assert by_job["pruned"].status == STATUS_REMOVED
    assert by_job["pruned"].problem is False
    assert by_job["vanished"].status == STATUS_MISSING
    assert by_job["vanished"].problem is True
    assert result.ok is False


def test_an_operator_removal_is_reported_with_the_name(db: Database, tmp_path: Path):
    image = seed(db, tmp_path)
    db.mark_images_removed(images=[str(image)], reason=REMOVAL_OPERATOR, actor="alice")
    image.unlink()

    check = verify_repository(db).checks[0]
    assert check.status == STATUS_REMOVED
    assert check.removed_by == "alice"
    assert "alice" in (check.detail or "")


# ---------------------------------------------------------------------------
# operator deletion
# ---------------------------------------------------------------------------


def test_deleting_a_backup_removes_the_files_and_records_it(db: Database, tmp_path: Path):
    image = seed(db, tmp_path)
    run = image.parent

    result = remove_backup(db, "job1", actor="alice")

    assert result.files_deleted is True
    assert result.marked == 1
    assert not run.exists()
    record = db.images_removed_for_job("job1")[0]
    assert record["removed_reason"] == REMOVAL_OPERATOR
    assert record["removed_by"] == "alice"


def test_deleting_refuses_to_break_a_chain(db: Database, tmp_path: Path):
    """Deleting a base would leave every delta on it unrestorable, which is the
    worst thing this could do."""
    base = seed(db, tmp_path, job="base")
    seed(db, tmp_path, job="delta", parent=base, created="2026-01-02T00:00:00Z")

    with pytest.raises(ConflictError, match="built on it"):
        remove_backup(db, "base", actor="alice")

    assert base.exists()
    assert db.images_removed_for_job("base") == []


def test_the_newest_backup_can_be_deleted(db: Database, tmp_path: Path):
    base = seed(db, tmp_path, job="base")
    seed(db, tmp_path, job="delta", parent=base, created="2026-01-02T00:00:00Z")

    result = remove_backup(db, "delta", actor="alice")
    assert result.marked == 1
    assert base.exists(), "the base is untouched"


def test_deleting_refuses_a_directory_holding_another_backup(db: Database, tmp_path: Path):
    """Run directories are one per job, but check rather than assume: getting
    this wrong deletes somebody else's backup."""
    image = seed(db, tmp_path, job="job1")
    intruder = image.parent / "someone-elses.raw"
    intruder.write_bytes(b"x")
    db.create_job(job_id="job2", vm="w11", moid="vm-1", status="success", verify=True)
    db.upsert_disk("job2", disk_key="2000", status="success", image=str(intruder),
                   size_bytes=1, backup_type="full")

    with pytest.raises(ConflictError, match="also holds images from another backup"):
        remove_backup(db, "job1", actor="alice")

    assert image.exists()


def test_recording_without_deleting_is_possible(db: Database, tmp_path: Path):
    """For a backup removed outside the tool: record it, do not touch the disk."""
    image = seed(db, tmp_path)

    result = remove_backup(db, "job1", actor="alice", delete_files=False)

    assert result.files_deleted is False
    assert image.exists()
    assert db.images_removed_for_job("job1")[0]["removed_by"] == "alice"


def test_an_unknown_job_is_refused(db: Database):
    with pytest.raises(NotFoundError, match="No such job"):
        remove_backup(db, "nope", actor="alice")


def test_a_restore_job_cannot_be_deleted_as_a_backup(db: Database, tmp_path: Path):
    db.create_job(job_id="r1", vm="w11", moid="vm-1", status="success",
                  verify=True, kind="restore")
    db.upsert_disk("r1", disk_key="2000", status="success", image="/staging/x.raw",
                   size_bytes=1)

    with pytest.raises(BadRequestError, match="not a backup"):
        remove_backup(db, "r1", actor="alice")


def test_deleting_twice_is_refused(db: Database, tmp_path: Path):
    seed(db, tmp_path)
    remove_backup(db, "job1", actor="alice")

    with pytest.raises(ConflictError, match="already been removed"):
        remove_backup(db, "job1", actor="bob")


# ---------------------------------------------------------------------------
# seeing the record
# ---------------------------------------------------------------------------


def test_removals_are_listed_newest_first(db: Database, tmp_path: Path):
    """The record is only useful if somebody can see it without reading SQL."""
    older = seed(db, tmp_path, job="older", created="2026-01-01T00:00:00Z")
    newer = seed(db, tmp_path, job="newer", created="2026-01-02T00:00:00Z")

    db.mark_images_removed(images=[str(older)], reason=REMOVAL_RETENTION,
                           when="2026-02-01T00:00:00Z")
    db.mark_images_removed(images=[str(newer)], reason=REMOVAL_OPERATOR,
                           actor="alice", when="2026-03-01T00:00:00Z")

    rows = db.recent_removals()
    assert [row["job_id"] for row in rows] == ["newer", "older"]
    assert rows[0]["removed_reason"] == REMOVAL_OPERATOR
    assert rows[0]["removed_by"] == "alice"
    assert rows[0]["vm"] == "w11"
    # Enough to render a row without a second query.
    assert rows[0]["image"] and rows[0]["size_bytes"] and rows[0]["created_utc"]


def test_an_empty_removal_log_is_empty(db: Database, tmp_path: Path):
    seed(db, tmp_path)
    assert db.recent_removals() == []


def test_the_removal_log_is_bounded(db: Database, tmp_path: Path):
    for index in range(5):
        image = seed(db, tmp_path, job=f"job{index}",
                     created=f"2026-01-0{index + 1}T00:00:00Z")
        db.mark_images_removed(images=[str(image)], reason=REMOVAL_RETENTION)
    assert len(db.recent_removals(limit=2)) == 2


def test_a_failed_job_is_not_a_later_image(db: Database, tmp_path: Path):
    """The failed attempt records a parent without ever writing a delta.

    Seen in production: deleting an old base reported "2 later image(s) ...
    (w11 disk 2000, w11 disk 2000)" because the job that had *failed* to build on
    it was counted. Two entries for one disk read like a forked chain, so the
    operator is sent looking for a problem that does not exist.
    """
    base = seed(db, tmp_path, job="base")

    # A job that failed before writing anything, still pointing at the base.
    db.create_job(job_id="failed", vm="w11", moid="vm-1", status="failed",
                  verify=True, backup_type="incremental")
    db.update_job("failed", created_utc="2026-01-02T00:00:00Z",
                  status="failed", error="conversion failed")
    db.upsert_disk("failed", disk_key="2000", status="failed", image=None,
                   backup_type="incremental", parent_image=str(base))

    dependents = db.images_depending_on([str(base)])
    assert dependents == []

    # And with nothing real depending on it, the base can be deleted.
    result = remove_backup(db, "base", actor="alice")
    assert result.marked == 1
    assert not base.exists()


def test_the_message_names_the_job_not_just_the_disk(db: Database, tmp_path: Path):
    """Two dependents on one disk are two jobs, and the message must say so."""
    base = seed(db, tmp_path, job="base")
    seed(db, tmp_path, job="delta1", parent=base, created="2026-01-02T00:00:00Z")
    seed(db, tmp_path, job="delta2", parent=base, created="2026-01-03T00:00:00Z")

    with pytest.raises(ConflictError) as excinfo:
        remove_backup(db, "base", actor="alice")

    message = excinfo.value.message
    assert "2 later images are built on it" in message
    assert "job delta1" in message
    assert "job delta2" in message
    # Each entry carries when it was made, so a same-disk pair is distinguishable.
    assert "2026-01-02T00:00:00Z" in message
    assert "2026-01-03T00:00:00Z" in message


def test_a_single_dependent_reads_in_the_singular(db: Database, tmp_path: Path):
    base = seed(db, tmp_path, job="base")
    seed(db, tmp_path, job="delta", parent=base, created="2026-01-02T00:00:00Z")

    with pytest.raises(ConflictError) as excinfo:
        remove_backup(db, "base", actor="alice")

    assert "1 later image is built on it" in str(excinfo.value)
    assert "that image unrestorable" in str(excinfo.value)


# ---------------------------------------------------------------------------
# "reclaimed" means space actually freed
# ---------------------------------------------------------------------------


def seed_sparse(tmp_path: Path, *, apparent: int, allocated: int) -> Path:
    """A sparse file with a chosen apparent and allocated size."""
    run = tmp_path / "repository" / "w11" / "20260101T000000Z-sparse"
    run.mkdir(parents=True, exist_ok=True)
    image = run / "w11-sparse-disk2000.raw"
    with image.open("wb") as handle:
        handle.truncate(apparent)
        if allocated:
            # Write real blocks at the start, then truncate back so the apparent
            # size is unchanged.
            handle.seek(0)
            handle.write(b"\0" * allocated)
            handle.truncate(apparent)
    return run


def test_reclaimed_bytes_are_the_allocated_size_not_the_apparent_size(tmp_path: Path):
    """The number an operator reads must be the space they get back.

    Stored images are sparse raw files: deleting a 120 GiB image that occupies
    5 GiB returns 5 GiB to the filesystem. Reporting the apparent size claimed
    twelve times the space actually freed.
    """
    from vmbackup.removal import _directory_size

    apparent = 120 * 1024 * 1024 * 1024
    run = seed_sparse(tmp_path, apparent=apparent, allocated=4 * 1024 * 1024)

    on_disk, apparent_bytes = _directory_size(run)

    assert apparent_bytes == apparent
    assert on_disk < 16 * 1024 * 1024, on_disk  # allocation, not 120 GiB
    assert on_disk >= 4 * 1024 * 1024


def test_a_wholly_sparse_image_reclaims_nothing(tmp_path: Path):
    """A zero-change incremental is all holes: deleting it frees nothing, and
    saying so is more useful than repeating the guest's disk size."""
    from vmbackup.removal import _directory_size

    run = seed_sparse(tmp_path, apparent=8 * 1024 * 1024 * 1024, allocated=0)

    on_disk, apparent_bytes = _directory_size(run)

    assert apparent_bytes == 8 * 1024 * 1024 * 1024
    # The directory entry itself occupies a block, but zero *content* blocks.
    assert on_disk == 0


def test_removing_a_sparse_backup_reports_what_it_frees(db: Database, tmp_path: Path):
    """End to end through remove_backup, since that is what the UI reports."""
    run = tmp_path / "repository" / "w11" / "20260101T000000Z-sparse"
    run.mkdir(parents=True, exist_ok=True)
    image = run / "w11-sparse-disk2000.raw"
    with image.open("wb") as handle:
        handle.truncate(64 * 1024 * 1024 * 1024)   # 64 GiB apparent
        handle.seek(0)
        handle.write(b"\0" * (2 * 1024 * 1024))    # 2 MiB of real blocks

    db.create_job(job_id="sparse", vm="w11", moid="vm-1", status="success", verify=True)
    db.upsert_disk("sparse", disk_key="2000", status="success", image=str(image),
                   size_bytes=64 * 1024 * 1024 * 1024, sha256="cd" * 32,
                   hash_kind="file", backup_type="full")

    result = remove_backup(db, "sparse", actor="alice")

    assert result.apparent_bytes == 64 * 1024 * 1024 * 1024
    # Includes the block the directory entry and any sibling files take, so it is
    # bounded rather than exact.
    assert 0 < result.bytes_reclaimed < 16 * 1024 * 1024
    assert not run.exists()


def test_the_removal_record_keeps_the_space_that_was_freed(db: Database, tmp_path: Path):
    """The only moment the freed size can be measured is before the delete.

    The removal record is the evidence trail for a deliberate deletion, and
    "how much did we get back?" is what it is for. The image's own size_bytes is
    the size of the guest's disk, which is a different number entirely.
    """
    run = tmp_path / "repository" / "w11" / "20260101T000000Z-sparse"
    run.mkdir(parents=True, exist_ok=True)
    image = run / "w11-sparse-disk2000.raw"
    with image.open("wb") as handle:
        handle.truncate(32 * 1024 * 1024 * 1024)   # 32 GiB apparent
        handle.seek(0)
        handle.write(b"\0" * (3 * 1024 * 1024))    # 3 MiB of blocks

    db.create_job(job_id="sparse", vm="w11", moid="vm-1", status="success", verify=True)
    db.upsert_disk("sparse", disk_key="2000", status="success", image=str(image),
                   size_bytes=32 * 1024 * 1024 * 1024, backup_type="full")

    remove_backup(db, "sparse", actor="alice")

    record = db.recent_removals(5)[0]
    assert record["size_bytes"] == 32 * 1024 * 1024 * 1024   # the guest's disk
    assert 0 < record["removed_bytes"] < 16 * 1024 * 1024    # what was freed
    assert record["removed_bytes"] >= 3 * 1024 * 1024


def test_recording_without_deleting_leaves_the_freed_size_unknown(db: Database, tmp_path: Path):
    """`delete_files=False` records the removal of files this tool never touched,
    so it must not claim to know what they occupied."""
    image = seed(db, tmp_path)

    remove_backup(db, "job1", actor="alice", delete_files=False)

    record = db.recent_removals(5)[0]
    assert record["removed_reason"] == REMOVAL_OPERATOR
    assert record["removed_bytes"] is None
    assert image.exists()


def test_a_retention_prune_also_records_what_it_freed(db: Database, tmp_path: Path):
    """Retention is where most space is reclaimed, so it needs the same record."""
    image = seed(db, tmp_path, job="pruned")
    freed = {str(image): image.stat().st_blocks * 512}

    db.mark_images_removed(
        images=[str(image)], reason=REMOVAL_RETENTION, actor="retention",
        freed_bytes=freed,
    )

    record = db.recent_removals(5)[0]
    assert record["removed_bytes"] == freed[str(image)]
