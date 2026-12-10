"""Space the repository holds but does not need.

Measured on this repository: 56.14 GiB — 36% of it — is the same content stored
twice, and a failed run once left 45 GiB behind twice with nothing reporting it.
These tests are about the two figures being *right*, because both are about to
inform a storage decision: the bytes must be the bytes actually occupied (not the
guest's apparent disk size), a duplicate must be the same content in the same
place, and space a later backup chains onto must never be offered as spare.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from vmbackup import waste
from vmbackup.db import Database


MB = 1024 * 1024


def make_image(path: Path, size: int, *, data: bytes = b"x") -> Path:
    """A sparse image: `size` apparent, with `data` written at the front.

    `data=b""` is the shape of a real empty delta — a file the size of the disk
    with every byte a hole — which occupies nothing and must not be reported as
    waste.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        handle.truncate(size)
        if data:
            handle.write(data * 4096)
    return path


def seed_image(
    db: Database,
    repo: Path,
    *,
    vm: str = "w11",
    job: str = "job-1",
    key: str = "2000",
    digest: str = "digest-a",
    status: str = "success",
    backup_type: str = "full",
    size: int = 8 * MB,
    parent: str | None = None,
    removed: bool = False,
    data: bytes | None = None,
) -> Path:
    written = digest.encode()[:8] if data is None else data
    image = make_image(repo / vm / job / f"disk{key}.raw", size, data=written)
    db.create_job(job_id=job, vm=vm, moid="vm-1", status="running", verify=True,
                  backup_type=backup_type)
    db.upsert_disk(job, disk_key=key, status="success", image=str(image),
                   size_bytes=size, sha256=digest, backup_type=backup_type,
                   parent_image=parent)
    db.update_job(job, status=status, finished_utc="2026-09-21T00:00:00Z")
    if removed:
        db.mark_images_removed(images=[str(image)], reason="operator", actor="admin")
    return image


@pytest.fixture
def db(tmp_path: Path):
    database = Database(str(tmp_path / "waste.db"))
    try:
        yield database
    finally:
        database.close()


def test_the_same_content_twice_is_one_group(db: Database, tmp_path: Path):
    repo = tmp_path / "repository"
    seed_image(db, repo, job="job-a", digest="same", size=8 * MB)
    seed_image(db, repo, job="job-b", digest="same", size=8 * MB)

    groups = waste.duplicate_groups(db)

    assert len(groups) == 1
    group = groups[0]
    assert group.vm == "w11" and group.disk_key == "2000"
    assert len(group.images) == 2
    # The *extra* copy is the waste: one of them is doing its job.
    assert group.wasted_bytes == pytest.approx(
        min(Path(i).stat().st_blocks * 512 for i in group.images)
    )
    assert group.wasted_bytes > 0
    assert group.apparent_bytes == 8 * MB


def test_different_content_is_not_a_duplicate(db: Database, tmp_path: Path):
    repo = tmp_path / "repository"
    seed_image(db, repo, job="job-a", digest="one")
    seed_image(db, repo, job="job-b", digest="two")

    assert waste.duplicate_groups(db) == []


def test_the_same_content_on_another_disk_is_not_a_duplicate(db: Database, tmp_path: Path):
    repo = tmp_path / "repository"
    seed_image(db, repo, job="job-a", key="2000", digest="same")
    seed_image(db, repo, job="job-b", key="2001", digest="same")

    assert waste.duplicate_groups(db) == []


def test_a_removed_copy_is_not_counted(db: Database, tmp_path: Path):
    """Removed images cost nothing, so they are not waste either."""
    repo = tmp_path / "repository"
    seed_image(db, repo, job="job-a", digest="same")
    seed_image(db, repo, job="job-b", digest="same", removed=True)

    assert waste.duplicate_groups(db) == []


def test_identical_empty_deltas_are_not_reported(db: Database, tmp_path: Path):
    """Two empty deltas share a digest and occupy nothing: 0 B is not a finding."""
    repo = tmp_path / "repository"
    # A real empty delta: full apparent size, every byte a hole.
    seed_image(db, repo, job="job-a", digest="empty", backup_type="incremental",
               size=8 * MB, data=b"")
    seed_image(db, repo, job="job-b", digest="empty", backup_type="incremental",
               size=8 * MB, data=b"")

    assert waste.duplicate_groups(db) == []


def test_a_failed_run_holding_images_is_reported(db: Database, tmp_path: Path):
    repo = tmp_path / "repository"
    seed_image(db, repo, job="job-failed", status="failed", size=16 * MB)

    runs = waste.failed_runs(db)

    assert len(runs) == 1
    run = runs[0]
    assert run.vm == "w11"
    assert run.status == "failed"
    assert run.stored_bytes > 0
    assert run.removable is True


def test_space_a_later_backup_chains_onto_is_not_spare(db: Database, tmp_path: Path):
    """Deleting it would break the chain, so it must never be offered as cleanup."""
    repo = tmp_path / "repository"
    parent = seed_image(db, repo, job="job-failed", status="failed")
    seed_image(db, repo, job="job-next", digest="delta", backup_type="incremental",
               parent=str(parent))

    runs = waste.failed_runs(db)

    assert runs[0].removable is False
    assert runs[0].dependents == 1
    # And the report separates the two figures, so nobody subtracts the wrong one.
    state = waste.report(db)
    assert state["failed_runs"]["stored_bytes"] > state["failed_runs"]["removable_bytes"]


def test_the_report_is_full_of_numbers(db: Database, tmp_path: Path):
    repo = tmp_path / "repository"
    seed_image(db, repo, job="job-a", digest="same")
    seed_image(db, repo, job="job-b", digest="same")

    state = waste.report(db)
    counts = waste.summary(state)

    assert set(counts) == {
        "held_duplicate_groups",
        "held_duplicate_extra_images",
        "held_duplicate_bytes",
        "held_failed_jobs",
        "held_failed_bytes",
        "held_failed_removable_bytes",
    }
    assert counts["held_duplicate_groups"] == 1
    assert counts["held_duplicate_extra_images"] == 1
    assert counts["held_duplicate_bytes"] > 0
    assert counts["held_failed_jobs"] == 0
    assert all(isinstance(value, int) for value in counts.values())


def test_an_empty_repository_reports_zeroes(db: Database):
    state = waste.report(db)

    assert state["duplicates"]["groups"] == []
    assert state["failed_runs"]["jobs"] == []
    assert waste.summary(state)["held_duplicate_bytes"] == 0
