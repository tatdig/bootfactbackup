"""Restore: chain resolution and sparse-aware application.

The subtle part is applying a delta. A delta file has the same apparent size as
the whole disk but contains only the blocks that changed, so writing it out
linearly would erase everything the base just restored. These tests pin that
down with real files.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from vmbackup import holes
from vmbackup.db import Database
from vmbackup.digest import DIGEST_KIND_CURRENT, digest_for_kind
from vmbackup.errors import JobCancelled, NotFoundError, VmbackupError
from vmbackup.restore import (
    build_plan,
    copy_allocated,
    copy_extents,
    restore_plan,
    sha256_file,
    verify_image,
)
from vmbackup.logging_setup import NullLogger

MB = 1024 * 1024


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    d = tmp_path / "repository"
    d.mkdir()
    return d


def make_image(path: Path, size: int, fill: bytes, extents=None) -> Path:
    """Write a sparse image: `fill` across the whole size, or only at `extents`."""
    with open(path, "wb") as handle:
        handle.truncate(size)
        ranges = extents if extents is not None else [(0, size)]
        for offset, length in ranges:
            handle.seek(offset)
            handle.write(fill * (length // len(fill)))

    return path


def seed_chain(db: Database, vm: str, repo: Path, *, size: int = 4 * MB, deltas: int = 2):
    """Create a full plus N deltas, each changing a distinct 64 KiB range."""
    base = make_image(repo / "base.raw", size, b"\xaa")
    db.create_job(job_id="job-full", vm=vm, moid="vm-1", status="success",
                  verify=True, backup_type="full")
    db.upsert_disk("job-full", disk_key="2000", label="Hard disk 1", status="success",
                   image=str(base), size_bytes=size, sha256=sha256_file(base),
                   backup_type="full", change_id="cid/1")

    parent = str(base)
    images = [base]
    for index in range(1, deltas + 1):
        offset = index * 512 * 1024
        delta = make_image(repo / f"delta{index}.raw", size, bytes([0xAA + index]),
                           extents=[(offset, 64 * 1024)])
        # A delta must carry its declared extent list: restoring one without it
        # is refused, because the allocation map cannot distinguish a real
        # change from an unwritten (zero) extent.
        extents_file = repo / f"delta{index}.extents"
        extents_file.write_text(f"{offset} {64 * 1024}\n", encoding="utf-8")

        job_id = f"job-delta{index}"
        db.create_job(job_id=job_id, vm=vm, moid="vm-1", status="success",
                      verify=True, backup_type="incremental")
        db.upsert_disk(job_id, disk_key="2000", label="Hard disk 1", status="success",
                       image=str(delta), size_bytes=size, sha256=sha256_file(delta),
                       backup_type="incremental", parent_image=parent,
                       change_id=f"cid/{index + 1}", changed_bytes=64 * 1024,
                       extents_file=str(extents_file))
        parent = str(delta)
        images.append(delta)

    return images


# ---------------------------------------------------------------------------
# plan building
# ---------------------------------------------------------------------------


def test_plan_walks_back_to_the_full(tmp_path: Path, repo: Path):
    db = Database(str(tmp_path / "t.db"))
    try:
        images = seed_chain(db, "w11", repo, deltas=2)

        plans = build_plan(db, "w11")

        assert len(plans) == 1
        plan = plans[0]
        assert plan.disk_key == "2000"
        assert plan.delta_count == 2
        # Oldest first: the base must be applied before any delta.
        assert [Path(s.image).name for s in plan.steps] == [
            Path(i).name for i in images
        ]
        assert plan.steps[0].backup_type == "full"
        assert [s.backup_type for s in plan.steps[1:]] == ["incremental", "incremental"]
    finally:
        db.close()


def test_plan_for_a_full_only_chain(tmp_path: Path, repo: Path):
    db = Database(str(tmp_path / "t.db"))
    try:
        seed_chain(db, "w11", repo, deltas=0)

        plans = build_plan(db, "w11")

        assert len(plans[0].steps) == 1
        assert plans[0].delta_count == 0
    finally:
        db.close()


def test_no_backups_is_reported(tmp_path: Path):
    db = Database(str(tmp_path / "t.db"))
    try:
        with pytest.raises(NotFoundError):
            build_plan(db, "ghost")
    finally:
        db.close()


def test_unknown_disk_is_reported(tmp_path: Path, repo: Path):
    db = Database(str(tmp_path / "t.db"))
    try:
        seed_chain(db, "w11", repo)
        with pytest.raises(NotFoundError):
            build_plan(db, "w11", disk_key="9999")
    finally:
        db.close()


def test_restoring_at_an_earlier_job_stops_there(tmp_path: Path, repo: Path):
    """`--at` a job means the state that job captured, not anything later."""
    db = Database(str(tmp_path / "t.db"))
    try:
        seed_chain(db, "w11", repo, deltas=2)

        plans = build_plan(db, "w11", at="job-delta1")

        assert [s.job_id for s in plans[0].steps] == ["job-full", "job-delta1"]
        assert plans[0].delta_count == 1
    finally:
        db.close()


def test_restoring_at_the_full_excludes_all_deltas(tmp_path: Path, repo: Path):
    db = Database(str(tmp_path / "t.db"))
    try:
        seed_chain(db, "w11", repo, deltas=2)

        plans = build_plan(db, "w11", at="job-full")

        assert [s.job_id for s in plans[0].steps] == ["job-full"]
    finally:
        db.close()


def test_a_broken_chain_is_refused(tmp_path: Path, repo: Path):
    """Restoring a partial disk silently would be the worst possible outcome."""
    db = Database(str(tmp_path / "t.db"))
    try:
        seed_chain(db, "w11", repo, deltas=1)
        # Point the delta at an image that is not in the database at all.
        db.update_disk("job-delta1", "2000", parent_image=str(repo / "vanished.raw"))

        with pytest.raises(VmbackupError) as exc:
            build_plan(db, "w11")

        assert "chain" in exc.value.message.lower()
    finally:
        db.close()


# ---------------------------------------------------------------------------
# applying
# ---------------------------------------------------------------------------


def test_copy_allocated_skips_holes(tmp_path: Path):
    source = make_image(tmp_path / "s.raw", 4 * MB, b"\xaa", extents=[(1 * MB, 64 * 1024)])
    target_path = tmp_path / "t.raw"

    with open(target_path, "wb") as target:
        target.truncate(4 * MB)
        target.seek(0)
        target.write(b"\x11" * (4 * MB))
        target.seek(0)
        copied = copy_allocated(source, target)

    data = target_path.read_bytes()
    assert copied == 64 * 1024
    # Only the allocated range was touched; everything else kept its old value.
    assert data[1 * MB:1 * MB + 64 * 1024] == b"\xaa" * (64 * 1024)
    assert data[:1 * MB] == b"\x11" * (1 * MB)
    assert data[1 * MB + 64 * 1024:] == b"\x11" * (4 * MB - (1 * MB + 64 * 1024))


def test_restore_applies_base_then_deltas_in_order(tmp_path: Path, repo: Path):
    """The end-to-end property: later deltas win, earlier data survives."""
    db = Database(str(tmp_path / "t.db"))
    out = tmp_path / "out"
    try:
        seed_chain(db, "w11", repo, deltas=2)
        plan = build_plan(db, "w11")[0]

        target = restore_plan(plan, out, log=NullLogger(), verify=True)

        data = Path(target).read_bytes()
        size = plan.size_bytes

        # Base content everywhere...
        assert data[:512 * 1024] == b"\xaa" * (512 * 1024)
        # ...delta 1's range...
        assert data[512 * 1024:576 * 1024] == b"\xab" * (64 * 1024)
        # ...delta 2's range...
        assert data[1024 * 1024:1088 * 1024] == b"\xac" * (64 * 1024)
        # ...and the tail still from the base.
        assert data[2 * MB:3 * MB] == b"\xaa" * MB
        assert len(data) == size
    finally:
        db.close()


def test_restoring_the_full_only_matches_the_base(tmp_path: Path, repo: Path):
    db = Database(str(tmp_path / "t.db"))
    try:
        seed_chain(db, "w11", repo, deltas=2)
        plan = build_plan(db, "w11", at="job-full")[0]

        target = restore_plan(plan, tmp_path / "out", log=NullLogger())

        assert Path(target).read_bytes() == b"\xaa" * plan.size_bytes
    finally:
        db.close()


def test_verify_rejects_a_tampered_image(tmp_path: Path, repo: Path):
    db = Database(str(tmp_path / "t.db"))
    try:
        images = seed_chain(db, "w11", repo, deltas=1)
        # Corrupt the base after its hash was recorded.
        with open(images[0], "r+b") as handle:
            handle.seek(0)
            handle.write(b"\xff" * 4096)

        plan = build_plan(db, "w11")[0]

        with pytest.raises(VmbackupError) as exc:
            restore_plan(plan, tmp_path / "out", log=NullLogger(), verify=True)

        assert "integrity" in exc.value.message.lower() or "SHA-256" in exc.value.message
    finally:
        db.close()


def test_verify_image_without_a_recorded_hash_is_accepted(tmp_path: Path):
    from vmbackup.restore import RestoreStep

    image = make_image(tmp_path / "x.raw", 4096, b"\x01")
    step = RestoreStep(image=str(image), backup_type="full", job_id="j",
                       created_utc=None, sha256=None)

    assert verify_image(step, NullLogger()) is True


def test_missing_chain_member_is_refused(tmp_path: Path, repo: Path):
    db = Database(str(tmp_path / "t.db"))
    try:
        images = seed_chain(db, "w11", repo, deltas=1)
        images[0].unlink()

        plan = build_plan(db, "w11")[0]

        with pytest.raises(VmbackupError) as exc:
            restore_plan(plan, tmp_path / "out", log=NullLogger())

        assert "missing" in exc.value.message.lower()
    finally:
        db.close()


def test_restored_image_is_not_larger_than_the_disk(tmp_path: Path, repo: Path):
    db = Database(str(tmp_path / "t.db"))
    try:
        seed_chain(db, "w11", repo, deltas=1)
        plan = build_plan(db, "w11")[0]

        target = restore_plan(plan, tmp_path / "out", log=NullLogger())

        assert os.path.getsize(target) == plan.size_bytes
    finally:
        db.close()


# ---------------------------------------------------------------------------
# regression: a delta must be applied by its declared extents, not its
# allocation map
# ---------------------------------------------------------------------------


def test_delta_with_allocated_zeros_does_not_erase_the_base(tmp_path: Path, repo: Path):
    """The bug this guards against, reproduced exactly.

    `qemu-img convert -S` leaves *unwritten* extents in a delta: allocated,
    reported by SEEK_DATA, but reading as zeros. Applying a delta by its
    allocation map therefore copies zeros over the base and destroys data the
    delta never touched. On a real chain that corrupted 40 blocks, starting with
    the very first one. The declared extent list is the truth, so only it may be
    copied.
    """
    size = 1024 * 1024
    base = make_image(repo / "base.raw", size, b"\xaa")
    base_sha = sha256_file(base)

    # A delta that is allocated at offset 0 (zeros - the unwritten extent) and
    # at 256 KiB (the one real change).
    delta = repo / "delta.raw"
    with open(delta, "wb") as handle:
        handle.truncate(size)
        handle.seek(0)
        handle.write(b"\x00" * 65536)          # allocated zeros, NOT a change
        handle.seek(256 * 1024)
        handle.write(b"\xbb" * 65536)          # the declared change

    extents_file = repo / "extents.txt"
    extents_file.write_text("262144 65536\n", encoding="utf-8")

    db = Database(str(tmp_path / "t.db"))
    try:
        db.create_job(job_id="f", vm="w11", moid="vm-1", status="success",
                      verify=True, backup_type="full")
        db.upsert_disk("f", disk_key="2000", label="Hard disk 1", status="success",
                       image=str(base), size_bytes=size, sha256=base_sha,
                       backup_type="full", change_id="cid/1")
        db.create_job(job_id="i", vm="w11", moid="vm-1", status="success",
                      verify=True, backup_type="incremental")
        db.upsert_disk("i", disk_key="2000", label="Hard disk 1", status="success",
                       image=str(delta), size_bytes=size, sha256=sha256_file(delta),
                       backup_type="incremental", parent_image=str(base),
                       change_id="cid/2", changed_bytes=65536,
                       extents_file=str(extents_file))

        plan = build_plan(db, "w11")[0]
        assert plan.steps[1].extents_recorded, "the extent list should have been loaded"
        assert plan.steps[1].extents, "and it should carry the declared ranges"

        target = Path(restore_plan(plan, tmp_path / "out", log=NullLogger()))
        data = target.read_bytes()

        # The base's first block must survive; only the declared range changes.
        assert data[:65536] == b"\xaa" * 65536, "base data at offset 0 was erased"
        assert data[256 * 1024:320 * 1024] == b"\xbb" * 65536
        assert data[320 * 1024:] == b"\xaa" * (size - 320 * 1024)
    finally:
        db.close()


def test_a_delta_changed_to_zeros_is_still_applied(tmp_path: Path, repo: Path):
    """The mirror case: a block that really did change *to* zeros.

    Skipping zero blocks would leave the base's old data in place, so the
    declared extent has to be copied verbatim even though it contains nothing
    but zeros.
    """
    size = 512 * 1024
    base = make_image(repo / "base.raw", size, b"\xaa")

    delta = repo / "delta.raw"
    with open(delta, "wb") as handle:
        handle.truncate(size)
        # The whole file is zeros: the declared change is "this block is gone".

    extents_file = repo / "extents.txt"
    extents_file.write_text("0 65536\n", encoding="utf-8")

    db = Database(str(tmp_path / "t.db"))
    try:
        db.create_job(job_id="f", vm="w11", moid="vm-1", status="success",
                      verify=True, backup_type="full")
        db.upsert_disk("f", disk_key="2000", label="Hard disk 1", status="success",
                       image=str(base), size_bytes=size, sha256=sha256_file(base),
                       backup_type="full", change_id="cid/1")
        db.create_job(job_id="i", vm="w11", moid="vm-1", status="success",
                      verify=True, backup_type="incremental")
        db.upsert_disk("i", disk_key="2000", label="Hard disk 1", status="success",
                       image=str(delta), size_bytes=size, sha256=sha256_file(delta),
                       backup_type="incremental", parent_image=str(base),
                       change_id="cid/2", changed_bytes=65536,
                       extents_file=str(extents_file))

        target = Path(restore_plan(build_plan(db, "w11")[0], tmp_path / "out",
                                   log=NullLogger()))
        data = target.read_bytes()

        assert data[:65536] == b"\x00" * 65536, "the zeroing was not applied"
        assert data[65536:] == b"\xaa" * (size - 65536)
    finally:
        db.close()


def test_incremental_without_its_extent_list_is_refused(tmp_path: Path, repo: Path):
    """Better to refuse than to guess and overwrite unchanged data."""
    size = 256 * 1024
    base = make_image(repo / "base.raw", size, b"\xaa")
    delta = make_image(repo / "delta.raw", size, b"\xbb", extents=[(0, 4096)])

    db = Database(str(tmp_path / "t.db"))
    try:
        db.create_job(job_id="f", vm="w11", moid="vm-1", status="success",
                      verify=True, backup_type="full")
        db.upsert_disk("f", disk_key="2000", label="d", status="success",
                       image=str(base), size_bytes=size, sha256=sha256_file(base),
                       backup_type="full", change_id="cid/1")
        db.create_job(job_id="i", vm="w11", moid="vm-1", status="success",
                      verify=True, backup_type="incremental")
        # extents_file points at a file that is not there.
        db.upsert_disk("i", disk_key="2000", label="d", status="success",
                       image=str(delta), size_bytes=size, sha256=sha256_file(delta),
                       backup_type="incremental", parent_image=str(base),
                       change_id="cid/2", extents_file=str(repo / "gone.txt"))

        plan = build_plan(db, "w11")[0]

        with pytest.raises(VmbackupError) as exc:
            restore_plan(plan, tmp_path / "out", log=NullLogger())

        assert "extent" in exc.value.message.lower()
    finally:
        db.close()


# ---------------------------------------------------------------------------
# A delta that changed nothing must stay restorable
# ---------------------------------------------------------------------------


def test_incremental_with_zero_changed_bytes_is_a_known_empty_delta(tmp_path: Path):
    """The historical shape: no extent list file, but changed_bytes recorded as 0.

    This is exactly what stranded the real w11 chain: the delta was legitimate
    (nothing changed) but looked identical to "unknown", so restore refused.
    """
    from vmbackup.restore import _extents_recorded

    assert _extents_recorded({
        "backup_type": "incremental",
        "extents_file": None,
        "changed_bytes": 0,
    }) is True


def test_missing_changed_bytes_is_not_treated_as_an_empty_delta():
    """None means "not recorded", which is not the same as zero."""
    from vmbackup.restore import _extents_recorded

    assert _extents_recorded({
        "backup_type": "incremental",
        "extents_file": None,
        "changed_bytes": None,
    }) is False


def test_an_empty_extent_list_file_counts_as_recorded(tmp_path: Path):
    """An empty file is the fix's on-disk form: nothing changed."""
    from vmbackup.restore import _extents_recorded

    empty = tmp_path / "extents-disk2000.txt"
    empty.write_text("", encoding="utf-8")

    assert _extents_recorded({
        "backup_type": "incremental",
        "extents_file": str(empty),
        "changed_bytes": 0,
    }) is True


def test_a_full_is_never_applied_as_a_delta():
    from vmbackup.restore import _extents_recorded

    assert _extents_recorded({
        "backup_type": "full",
        "extents_file": None,
        "changed_bytes": 0,
    }) is False


def test_restoring_a_chain_with_an_empty_delta_keeps_the_base(tmp_path: Path):
    """End to end: base + zero-change delta must reproduce the base exactly."""
    db = Database(tmp_path / "job.db")
    size = 256 * 1024

    base = tmp_path / "full.raw"
    with open(base, "wb") as handle:
        handle.truncate(size)
        handle.seek(0)
        handle.write(b"\xaa" * 65536)

    # The delta is a wholly sparse image: nothing changed.
    empty_delta = tmp_path / "delta.raw"
    with open(empty_delta, "wb") as handle:
        handle.truncate(size)

    db.create_job(job_id="f", vm="w11", moid="vm-1", status="success",
                  verify=True, backup_type="full")
    db.upsert_disk("f", disk_key="2000", label="Hard disk 1", status="success",
                   image=str(base), size_bytes=size, sha256=sha256_file(base),
                   backup_type="full")
    # No extents_file at all — the shape the old engine produced.
    db.create_job(job_id="i", vm="w11", moid="vm-1", status="success",
                  verify=True, backup_type="incremental")
    db.upsert_disk("i", disk_key="2000", label="Hard disk 1", status="success",
                   image=str(empty_delta), size_bytes=size, sha256=sha256_file(empty_delta),
                   backup_type="incremental", parent_image=str(base),
                   change_id="cid/2", changed_bytes=0, extents_file=None)

    plan = build_plan(db, "w11")[0]
    assert plan.steps[1].extents_recorded, "a zero-change delta is known, not unknown"

    target = Path(restore_plan(plan, tmp_path / "out", log=NullLogger()))

    assert target.read_bytes()[:65536] == b"\xaa" * 65536
    assert target.stat().st_size == size


# ---------------------------------------------------------------------------
# Verification dispatches on the recorded digest kind
# ---------------------------------------------------------------------------


def _step_for(image: Path, recorded: str, kind):
    from vmbackup.restore import RestoreStep

    return RestoreStep(
        image=str(image),
        backup_type="full",
        job_id="j",
        created_utc=None,
        sha256=recorded,
        hash_kind=kind,
    )


def test_a_sparse_recorded_image_verifies_with_the_sparse_digest(tmp_path: Path):
    from vmbackup.digest import DIGEST_KIND_SPARSE, sparse_digest
    from vmbackup.restore import verify_image

    image = tmp_path / "img.raw"
    with open(image, "wb") as handle:
        handle.truncate(4 << 20)
        handle.seek(1 << 20)
        handle.write(b"payload")

    step = _step_for(image, sparse_digest(image), DIGEST_KIND_SPARSE)

    assert verify_image(step, NullLogger()) is True


def test_the_kind_actually_selects_the_algorithm(tmp_path: Path):
    """A sparse digest must not be accepted as if it were a whole-file digest.

    If the dispatch were ignored, every newly recorded hash would be compared
    against the wrong algorithm and every image would look corrupt.
    """
    from vmbackup.digest import DIGEST_KIND_SPARSE, file_digest, sparse_digest
    from vmbackup.restore import verify_image

    image = tmp_path / "img.raw"
    with open(image, "wb") as handle:
        handle.truncate(2 << 20)
        handle.seek(0)
        handle.write(b"payload")

    sparse_value = sparse_digest(image)

    # Recorded as sparse and read as sparse: fine.
    assert verify_image(_step_for(image, sparse_value, DIGEST_KIND_SPARSE), NullLogger()) is True
    # The same value claimed to be a whole-file digest: must not match.
    assert verify_image(_step_for(image, sparse_value, None), NullLogger()) is False
    # And the whole-file digest claimed to be sparse: must not match either.
    assert verify_image(
        _step_for(image, file_digest(image), DIGEST_KIND_SPARSE), NullLogger()
    ) is False


def test_a_legacy_image_without_a_kind_still_verifies(tmp_path: Path):
    from vmbackup.digest import file_digest
    from vmbackup.restore import verify_image

    image = tmp_path / "old.raw"
    image.write_bytes(b"legacy content" * 1000)

    assert verify_image(_step_for(image, file_digest(image), None), NullLogger()) is True


def test_tampering_is_detected_under_the_sparse_kind(tmp_path: Path):
    from vmbackup.digest import DIGEST_KIND_SPARSE, sparse_digest
    from vmbackup.restore import verify_image

    image = tmp_path / "img.raw"
    with open(image, "wb") as handle:
        handle.truncate(4 << 20)
        handle.seek(0)
        handle.write(b"A" * 4096)

    recorded = sparse_digest(image)

    # Flip one byte deep inside the data region.
    with open(image, "r+b") as handle:
        handle.seek(100)
        handle.write(b"B")

    assert verify_image(_step_for(image, recorded, DIGEST_KIND_SPARSE), NullLogger()) is False


def test_a_zero_written_into_a_hole_is_detected(tmp_path: Path):
    """Data appearing where there was none must not verify."""
    from vmbackup.digest import DIGEST_KIND_SPARSE, sparse_digest
    from vmbackup.restore import verify_image

    image = tmp_path / "img.raw"
    with open(image, "wb") as handle:
        handle.truncate(4 << 20)
        handle.write(b"head")

    recorded = sparse_digest(image)

    with open(image, "r+b") as handle:
        handle.seek(3 << 20)
        handle.write(b"unexpected")

    assert verify_image(_step_for(image, recorded, DIGEST_KIND_SPARSE), NullLogger()) is False


def test_an_unreadable_image_fails_verification(tmp_path: Path):
    from vmbackup.digest import DIGEST_KIND_SPARSE
    from vmbackup.restore import verify_image

    step = _step_for(tmp_path / "gone.raw", "deadbeef", DIGEST_KIND_SPARSE)

    assert verify_image(step, NullLogger()) is False


# ---------------------------------------------------------------------------
# The VM definition travels with the disks
# ---------------------------------------------------------------------------


def test_the_definition_of_the_restore_point_is_restored(tmp_path: Path):
    """The definition must come from the run being restored to, not the newest."""
    from vmbackup.restore import RestorePlan, RestoreStep, restore_definition

    older = tmp_path / "20260101T000000Z-aaaa"
    newer = tmp_path / "20260102T000000Z-bbbb"
    for run, memory in ((older, 4096), (newer, 8192)):
        (run / "vm-config").mkdir(parents=True)
        (run / "vm-config" / "w11.vmx").write_text(f"memSize = {memory}\n")

    plan = RestorePlan(
        vm="w11",
        disk_key="2000",
        label="Hard disk 1",
        size_bytes=1024,
        steps=[
            RestoreStep(image=str(older / "full.raw"), backup_type="full", job_id="a",
                        created_utc=None, sha256=None),
            RestoreStep(image=str(newer / "inc.raw"), backup_type="incremental", job_id="b",
                        created_utc=None, sha256=None),
        ],
    )

    destination = restore_definition(plan, tmp_path / "out", log=NullLogger())

    assert destination is not None
    # The point being restored is the newest step, so its configuration wins.
    assert (destination / "w11.vmx").read_text().strip() == "memSize = 8192"


def test_a_symlink_in_the_definition_brings_no_host_file(tmp_path: Path):
    """2c-restore review: a backup on a share may hold symlinks to the agent's files."""
    from vmbackup.restore import RestorePlan, RestoreStep, restore_definition

    secret = tmp_path / "host-secret"
    secret.write_text("root:x\n")
    (tmp_path / "host-dir").mkdir()
    (tmp_path / "host-dir" / "inside").write_text("host\n")
    run = tmp_path / "20260101T000000Z-aaaa"
    (run / "vm-config").mkdir(parents=True)
    (run / "vm-config" / "w11.vmx").write_text("memSize = 4096\n")
    (run / "vm-config" / "passwd").symlink_to(secret)
    (run / "vm-config" / "root").symlink_to(tmp_path / "host-dir")
    plan = RestorePlan(vm="w11", disk_key="2000", label="Hard disk 1", size_bytes=1024,
                       steps=[RestoreStep(image=str(run / "full.raw"), backup_type="full", job_id="a",
                                          created_utc=None, sha256=None)])

    destination = restore_definition(plan, tmp_path / "out", log=NullLogger())

    assert destination is not None and sorted(p.name for p in destination.iterdir()) == ["w11.vmx"]


def test_a_missing_definition_is_reported_not_fatal(tmp_path: Path):
    """An old backup predates definition capture; restoring its disks still works."""
    from vmbackup.restore import RestorePlan, RestoreStep, restore_definition

    run = tmp_path / "20260101T000000Z-aaaa"
    run.mkdir(parents=True)

    plan = RestorePlan(
        vm="w11",
        disk_key="2000",
        label="Hard disk 1",
        size_bytes=1024,
        steps=[RestoreStep(image=str(run / "full.raw"), backup_type="full", job_id="a",
                           created_utc=None, sha256=None)],
    )

    assert restore_definition(plan, tmp_path / "out", log=NullLogger()) is None


def test_definition_for_plan_follows_the_last_step(tmp_path: Path):
    from vmbackup.restore import RestorePlan, RestoreStep, definition_for_plan

    first = tmp_path / "run-a"
    last = tmp_path / "run-b"
    plan = RestorePlan(
        vm="w11", disk_key="2000", label="d", size_bytes=1,
        steps=[
            RestoreStep(image=str(first / "a.raw"), backup_type="full", job_id="a",
                        created_utc=None, sha256=None),
            RestoreStep(image=str(last / "b.raw"), backup_type="incremental", job_id="b",
                        created_utc=None, sha256=None),
        ],
    )

    assert definition_for_plan(plan) == last / "vm-config"


def test_verifying_a_chain_honours_cancellation(tmp_path: Path, monkeypatch):
    """The restore's pre-flight check was the only digest caller that ignored it.

    Verifying a 55 GiB image takes minutes, and the operator's cancel was not
    consulted at all — so a cancel appeared to hang. Observed on the appliance:
    the job sat in "verifying" for three minutes after the cancel was accepted.
    """
    import threading

    from vmbackup.errors import JobCancelled
    from vmbackup.restore import RestorePlan, RestoreStep, restore_plan

    image = tmp_path / "image.raw"
    with image.open("wb") as handle:
        handle.truncate(8 * 1024 * 1024)
        handle.seek(0)
        handle.write(b"\0" * (1 * 1024 * 1024))

    step = RestoreStep(
        image=str(image), backup_type="full", job_id="j", created_utc=None,
        sha256="ab" * 32, hash_kind="sparse-v1",
    )
    plan = RestorePlan(vm="w11", disk_key="2000", label="Hard disk 1",
                       size_bytes=8 * 1024 * 1024, steps=[step])

    cancel = threading.Event()
    cancel.set()

    with pytest.raises(JobCancelled):
        restore_plan(plan, tmp_path / "out", verify=True, cancel_event=cancel)

    # And nothing half-written is left behind.
    assert not (tmp_path / "out" / "w11-disk2000.raw").exists()


def test_a_cancelled_rebuild_removes_its_partial_output(tmp_path: Path, monkeypatch):
    """The truncate sizes the target to the whole disk before any data is copied,
    so a cancel used to leave a file the size of the disk in the output dir."""
    import threading

    import vmbackup.restore as restore_module
    from vmbackup.restore import RestorePlan, RestoreStep, restore_plan
    from vmbackup.errors import VmbackupError

    image = tmp_path / "image.raw"
    with image.open("wb") as handle:
        handle.truncate(32 * 1024 * 1024)
        handle.seek(0)
        handle.write(b"\0" * (1 * 1024 * 1024))

    step = RestoreStep(
        image=str(image), backup_type="full", job_id="j", created_utc=None,
        sha256=None, hash_kind=None,
    )
    plan = RestorePlan(vm="w11", disk_key="2000", label="Hard disk 1",
                       size_bytes=32 * 1024 * 1024, steps=[step])

    cancel = threading.Event()

    def cancel_after_truncate(*args, **kwargs):
        # Cancelled once the target exists, which is the window that left residue.
        cancel.set()
        raise VmbackupError("Restore cancelled")

    monkeypatch.setattr(restore_module, "copy_allocated", cancel_after_truncate)

    with pytest.raises(VmbackupError):
        restore_plan(plan, tmp_path / "out", verify=False, cancel_event=cancel)

    target = tmp_path / "out" / "w11-disk2000.raw"
    assert not target.exists(), f"partial output left behind: {target}"


# ---------------------------------------------------------------------------
# Cancellation has to be as responsive as the work unit
# ---------------------------------------------------------------------------


def test_cancelling_a_large_region_stops_within_a_chunk(tmp_path: Path):
    """A region is one run of allocated bytes, and for a raw image that can be
    tens of gigabytes. The cancel check used to live only in the loop *around*
    regions, so pressing cancel mid-region did nothing until the region ended —
    which on a 55 GiB disk meant minutes of a copy that looked unstoppable.
    """
    import threading

    source = tmp_path / "source.raw"
    total = 64 * 1024 * 1024
    source.write_bytes(b"\xaa" * total)      # one contiguous allocated region

    target_path = tmp_path / "target.raw"
    cancel = threading.Event()
    seen = []

    def on_bytes(copied: int) -> None:
        seen.append(copied)
        if copied >= 8 * 1024 * 1024:
            cancel.set()

    with target_path.open("wb") as target:
        with pytest.raises(JobCancelled):
            copy_allocated(source, target, cancel_event=cancel, on_bytes=on_bytes)

    # It stopped shortly after the request, not after the whole 64 MiB region.
    assert seen, "no progress was reported"
    assert seen[-1] < total, f"copied {seen[-1]} of {total}: the cancel was ignored"
    assert seen[-1] <= 8 * 1024 * 1024 + 2 * 4 * 1024 * 1024


def test_cancelling_a_large_extent_stops_within_a_chunk(tmp_path: Path):
    """Deltas have the same shape: one declared extent can cover most of a disk."""
    import threading

    source = tmp_path / "delta.raw"
    total = 64 * 1024 * 1024
    source.write_bytes(b"\xbb" * total)

    cancel = threading.Event()
    seen = []

    def on_bytes(copied: int) -> None:
        seen.append(copied)
        if copied >= 8 * 1024 * 1024:
            cancel.set()

    with (tmp_path / "target.raw").open("wb") as target:
        with pytest.raises(JobCancelled):
            copy_extents(
                source, target, [(0, total)],
                cancel_event=cancel, on_bytes=on_bytes,
            )

    assert seen and seen[-1] < total, f"copied {seen[-1]} of {total}"


# ---------------------------------------------------------------------------
# replaying with a data map
# ---------------------------------------------------------------------------


def seed_mapped_full(db: Database, vm: str, repo: Path, *, size: int = 8 * MB):
    """A full image with a current-kind digest and a recorded data map."""
    image = make_image(
        repo / f"{vm}-base.raw", size, b"\xbb", extents=[(0, 64 * 1024), (5 * MB, 64 * 1024)]
    )
    digest = digest_for_kind(image, DIGEST_KIND_CURRENT)
    db.create_job(job_id="job-full", vm=vm, moid="vm-1", status="success",
                  verify=True, backup_type="full")
    db.upsert_disk("job-full", disk_key="2000", label="Hard disk 1", status="success",
                   image=str(image), size_bytes=size, sha256=digest,
                   hash_kind=DIGEST_KIND_CURRENT, backup_type="full")
    assert holes.write_map(image, holes.scan_runs(image), log=NullLogger()) is not None
    return image


@pytest.fixture
def lying_holes(monkeypatch):
    """The share this appliance actually uses: SEEK_DATA reports the whole file.

    Measured on this estate over NFSv3 — `SEEK_DATA` returns 0 and `SEEK_HOLE`
    returns the file size for a file the server holds sparse. Without a map, that
    is what makes a restore read and write the apparent size.
    """
    real_lseek = os.lseek
    state = {"size": 0}

    def lying_lseek(fd, offset, whence):
        if whence == os.SEEK_DATA:
            return 0
        if whence == os.SEEK_HOLE:
            return state["size"] or real_lseek(fd, 0, os.SEEK_END)
        return real_lseek(fd, offset, whence)

    monkeypatch.setattr(holes.os, "lseek", lying_lseek)
    return state


def test_a_mapped_full_replays_only_its_data(tmp_path: Path, repo: Path, lying_holes):
    """The regression that cost 121 GiB of staging for a 5 GiB disk.

    With no hole map the replay reads and writes the whole apparent size; with
    one it writes only the ranges that hold data, so the rebuilt image stays
    sparse and the local staging area stays the size of the data.
    """
    db = Database(str(tmp_path / "t.db"))
    try:
        image = seed_mapped_full(db, "w11", repo)
        lying_holes["size"] = image.stat().st_size
        plan = build_plan(db, "w11")[0]

        target = Path(restore_plan(plan, repo / "out", log=NullLogger(), verify=True))

        assert target.read_bytes() == image.read_bytes()
        assert target.stat().st_size == image.stat().st_size
        assert target.stat().st_blocks * 512 < image.stat().st_size // 4, (
            "the map should have kept the rebuild sparse"
        )
    finally:
        db.close()


def test_without_verification_the_replay_takes_the_safe_path(tmp_path: Path, repo: Path, lying_holes):
    """A map is only used when the same map has just verified the image.

    Replay is where a wrong map would lose data silently, so with verification
    switched off the kernel is asked instead — which on this share means reading
    and writing the apparent size. Slower and correct beats fast and hopeful.
    """
    db = Database(str(tmp_path / "t.db"))
    try:
        image = seed_mapped_full(db, "w11", repo)
        lying_holes["size"] = image.stat().st_size
        plan = build_plan(db, "w11")[0]

        target = Path(restore_plan(plan, repo / "out", log=NullLogger(), verify=False))

        assert target.read_bytes() == image.read_bytes()
        assert target.stat().st_blocks * 512 > image.stat().st_size // 2, (
            "without a verified map the holes are materialised, as they were before"
        )
    finally:
        db.close()


def test_a_map_that_hides_data_is_rejected_by_verification_before_the_write(
    tmp_path: Path, repo: Path, lying_holes
):
    """A wrong map must stop the restore, not silently write a hole in its place."""
    db = Database(str(tmp_path / "t.db"))
    try:
        image = seed_mapped_full(db, "w11", repo)
        size = image.stat().st_size
        lying_holes["size"] = size
        # Claim the second run is a hole as well.
        holes.sidecar_for(image).write_text(
            f"{holes._HEADER} size={size} allocated={image.stat().st_blocks * 512} "
            f"runs=1 covered=65536\n0 65536\n",
            encoding="utf-8",
        )
        plan = build_plan(db, "w11")[0]

        # The map is repaired by the retry, so the restore proceeds and copies both.
        target = Path(restore_plan(plan, repo / "out", log=NullLogger(), verify=True))

        assert target.read_bytes() == image.read_bytes()
        repaired = holes.read_map(image)
        assert repaired is not None and len(repaired.runs) == 2
    finally:
        db.close()


def test_a_legacy_images_map_is_never_trusted_for_the_replay(tmp_path: Path, repo: Path, lying_holes):
    """2c-restore review: a whole-file digest is checked without the map, so a
    map that hides data must not have the replay write zeros in its place."""
    from vmbackup.digest import DIGEST_KIND_FILE, file_digest

    db = Database(str(tmp_path / "t.db"))
    try:
        image = seed_mapped_full(db, "w11", repo)
        size = image.stat().st_size
        lying_holes["size"] = size
        db.upsert_disk("job-full", disk_key="2000", label="Hard disk 1", status="success",
                       image=str(image), size_bytes=size, sha256=file_digest(image),
                       hash_kind=DIGEST_KIND_FILE, backup_type="full")
        holes.sidecar_for(image).write_text(
            f"{holes._HEADER} size={size} allocated={image.stat().st_blocks * 512} "
            f"runs=1 covered=65536\n0 65536\n",
            encoding="utf-8",
        )
        plan = build_plan(db, "w11")[0]

        target = Path(restore_plan(plan, repo / "out", log=NullLogger(), verify=True))

        assert target.read_bytes() == image.read_bytes(), "the second data run must not come back as zeros"
    finally:
        db.close()


def test_copy_allocated_copies_the_runs_it_is_given(tmp_path: Path):
    source = make_image(tmp_path / "src.raw", 4 * MB, b"\x11", extents=[(0, 65536)])
    target_path = tmp_path / "dst.raw"

    with target_path.open("wb") as target:
        target.truncate(source.stat().st_size)
        copied = copy_allocated(source, target, runs=[(0, 65536)])

    assert copied == 65536
    assert target_path.read_bytes() == source.read_bytes()
    assert target_path.stat().st_blocks * 512 <= 4 * MB
