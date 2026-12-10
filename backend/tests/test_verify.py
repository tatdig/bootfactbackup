"""Re-hashing stored images against their recorded digests.

The point of this command is to answer "are my backups good?" without
restoring, so the tests are mostly about the *classification*: a file that
matches, one that does not, one that is gone, and one that was never hashed are
four different answers and must not be conflated.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from vmbackup import holes
from vmbackup.db import Database
from vmbackup.logging_setup import NullLogger
from vmbackup.digest import DIGEST_KIND_FILE, digest_for_kind, file_digest
from vmbackup.verify import (
    STATUS_MISMATCH,
    STATUS_MISSING,
    STATUS_NO_DIGEST,
    STATUS_OK,
    digest_status,
    verify_repository,
)


@pytest.fixture
def db(tmp_path: Path) -> Database:
    database = Database(str(tmp_path / "test.db"))
    try:
        yield database
    finally:
        database.close()


def store(db: Database, tmp_path: Path, *, name="w11", job="job1", vm="w11",
          kind="blake2b-sparse", digest=None, image=None, created="2026-01-01T00:00:00Z"):
    path = tmp_path / "repository" / vm / job / f"{name}-disk2000.raw"
    path.parent.mkdir(parents=True, exist_ok=True)
    if image is None:
        with open(path, "wb") as handle:
            path.write_bytes(b"")
            handle.write(b"\x00" * 4096)
            handle.seek(100)
            handle.write(b"payload")
    else:
        path.write_bytes(image)

    db.create_job(job_id=job, vm=vm, moid="vm-1", status="success", verify=True,
                  backup_type="full")
    db.update_job(job, created_utc=created)
    db.upsert_disk(job, disk_key="2000", status="success", image=str(path),
                   size_bytes=4096, sha256=digest, hash_kind=kind, backup_type="full")
    return path


# ---------------------------------------------------------------------------
# classification
# ---------------------------------------------------------------------------


def test_a_matching_image_is_ok(tmp_path: Path):
    path = tmp_path / "image.raw"
    path.write_bytes(b"hello" * 1000)
    expected = file_digest(path)

    status, actual, detail = digest_status(path, expected, DIGEST_KIND_FILE)
    assert status == STATUS_OK
    assert actual == expected
    assert detail is None


def test_altered_bytes_are_reported_as_a_mismatch(tmp_path: Path):
    path = tmp_path / "image.raw"
    path.write_bytes(b"hello" * 1000)
    expected = file_digest(path)

    # One byte changes: the image is now a different disk.
    with open(path, "r+b") as handle:
        handle.seek(500)
        handle.write(b"X")

    status, actual, detail = digest_status(path, expected, DIGEST_KIND_FILE)
    assert status == STATUS_MISMATCH
    assert actual != expected
    assert "do not match" in (detail or "")


def test_a_deleted_image_is_missing_not_a_mismatch(tmp_path: Path):
    """Losing a file and corrupting one are different problems."""
    path = tmp_path / "image.raw"
    path.write_bytes(b"hello")
    expected = file_digest(path)
    path.unlink()

    status, actual, _ = digest_status(path, expected, DIGEST_KIND_FILE)
    assert status == STATUS_MISSING
    assert actual is None


def test_an_image_with_no_recorded_digest_is_not_a_failure(tmp_path: Path):
    """Nothing to compare against is not the same as a bad comparison."""
    path = tmp_path / "image.raw"
    path.write_bytes(b"hello")

    status, actual, detail = digest_status(path, None, DIGEST_KIND_FILE)
    assert status == STATUS_NO_DIGEST
    assert actual is None
    assert "no digest was recorded" in (detail or "")


def test_the_recorded_kind_decides_the_algorithm(tmp_path: Path):
    """A sparse digest and a whole-file digest of the same file differ, so
    checking with the wrong one would report a false mismatch."""
    path = tmp_path / "image.raw"
    with open(path, "wb") as handle:
        handle.truncate(4096)
        handle.seek(1024)
        handle.write(b"data")

    sparse = digest_for_kind(path, "blake2b-sparse")
    whole = file_digest(path)
    assert sparse != whole

    assert digest_status(path, sparse, "blake2b-sparse")[0] == STATUS_OK
    assert digest_status(path, whole, DIGEST_KIND_FILE)[0] == STATUS_OK
    # The wrong kind for the recorded value is a mismatch, not a pass.
    assert digest_status(path, whole, "blake2b-sparse")[0] == STATUS_MISMATCH


# ---------------------------------------------------------------------------
# the report
# ---------------------------------------------------------------------------


def test_every_stored_image_is_checked(db: Database, tmp_path: Path):
    first = store(db, tmp_path, job="job1", created="2026-01-01T00:00:00Z")
    second = store(db, tmp_path, job="job2", created="2026-01-02T00:00:00Z")
    for path, job in ((first, "job1"), (second, "job2")):
        digest = file_digest(path)
        db.update_disk("job" if False else job, "2000", sha256=digest,
                       hash_kind=DIGEST_KIND_FILE)

    result = verify_repository(db)
    assert len(result.checks) == 2
    assert result.ok
    assert result.counts == {STATUS_OK: 2}


def test_problems_are_collected_not_raised(db: Database, tmp_path: Path):
    good = store(db, tmp_path, job="job1", created="2026-01-01T00:00:00Z")
    gone = store(db, tmp_path, job="job2", created="2026-01-02T00:00:00Z")
    bad = store(db, tmp_path, job="job3", created="2026-01-03T00:00:00Z")

    db.update_disk("job1", "2000", sha256=file_digest(good), hash_kind=DIGEST_KIND_FILE)
    db.update_disk("job2", "2000", sha256=file_digest(gone), hash_kind=DIGEST_KIND_FILE)
    db.update_disk("job3", "2000", sha256=file_digest(bad), hash_kind=DIGEST_KIND_FILE)
    gone.unlink()
    with open(bad, "r+b") as handle:
        handle.seek(200)
        handle.write(b"tampered")

    result = verify_repository(db)

    assert len(result.checks) == 3
    assert result.ok is False
    assert {check.status for check in result.problems} == {STATUS_MISSING, STATUS_MISMATCH}
    assert len(result.problems) == 2


def test_newest_images_are_checked_first(db: Database, tmp_path: Path):
    store(db, tmp_path, job="old", created="2026-01-01T00:00:00Z")
    store(db, tmp_path, job="new", created="2026-06-01T00:00:00Z")

    result = verify_repository(db, limit=1)
    assert [check.job_id for check in result.checks] == ["new"]


def test_a_vm_filter_narrows_the_check(db: Database, tmp_path: Path):
    store(db, tmp_path, job="a", vm="w11", created="2026-01-01T00:00:00Z")
    store(db, tmp_path, job="b", vm="w12", created="2026-01-02T00:00:00Z")

    result = verify_repository(db, vm="w12")
    assert [check.vm for check in result.checks] == ["w12"]


def test_an_empty_repository_is_not_a_failure(db: Database):
    result = verify_repository(db)
    assert result.checks == []
    assert result.ok


def test_results_are_reported_as_they_are_produced(db: Database, tmp_path: Path):
    """A verification of a large repository takes minutes; the caller needs to
    be able to show progress rather than appear to hang."""
    store(db, tmp_path, job="job1", created="2026-01-01T00:00:00Z")
    store(db, tmp_path, job="job2", created="2026-01-02T00:00:00Z")

    seen = []
    verify_repository(db, on_result=seen.append)
    assert len(seen) == 2


def test_a_restore_and_a_verification_agree(db: Database, tmp_path: Path):
    """Both use verify.digest_status, so they cannot disagree about a match."""
    from vmbackup.restore import RestoreStep, verify_image

    path = store(db, tmp_path, job="job1")
    digest = file_digest(path)

    step = RestoreStep(
        image=str(path), backup_type="full", job_id="job1", created_utc=None,
        sha256=digest, hash_kind=DIGEST_KIND_FILE,
    )
    assert verify_image(step, NullLogger()) is True
    assert digest_status(path, digest, DIGEST_KIND_FILE)[0] == STATUS_OK

    path.write_bytes(b"different")
    assert verify_image(step, NullLogger()) is False
    assert digest_status(path, digest, DIGEST_KIND_FILE)[0] == STATUS_MISMATCH


# ---------------------------------------------------------------------------
# Cancellation is not corruption
# ---------------------------------------------------------------------------
#
# Three idioms for "the operator cancelled" existed at once: DigestError with a
# "cancelled" message, KeyboardInterrupt, and JobCancelled. Only the last is a
# control-flow signal, and because digest_status maps DigestError to
# STATUS_UNREADABLE, cancelling a verification reported the images as unreadable
# — a false corruption alarm raised by the act of stopping.


def test_a_cancelled_hash_is_not_reported_as_unreadable(tmp_path: Path):
    import threading

    from vmbackup.digest import DIGEST_KIND_SPARSE, digest_for_kind
    from vmbackup.errors import JobCancelled

    image = tmp_path / "image.raw"
    with image.open("wb") as handle:
        handle.truncate(64 * 1024 * 1024)
        handle.seek(0)
        handle.write(b"\0" * (4 * 1024 * 1024))

    cancel = threading.Event()
    cancel.set()

    with pytest.raises(JobCancelled):
        digest_for_kind(image, DIGEST_KIND_SPARSE, cancel_event=cancel)


def test_digest_status_propagates_a_cancellation(tmp_path: Path):
    """It must not return a status for a cancellation: the caller has to stop."""
    import threading

    from vmbackup.digest import DIGEST_KIND_SPARSE
    from vmbackup.errors import JobCancelled
    from vmbackup.verify import digest_status

    image = tmp_path / "image.raw"
    with image.open("wb") as handle:
        handle.truncate(64 * 1024 * 1024)
        handle.seek(0)
        handle.write(b"\0" * (4 * 1024 * 1024))

    cancel = threading.Event()
    cancel.set()

    with pytest.raises(JobCancelled):
        digest_status(image, "aa" * 32, DIGEST_KIND_SPARSE, cancel_event=cancel)


def test_verifying_a_repository_stops_when_cancelled(tmp_path: Path):
    import threading

    from vmbackup.errors import JobCancelled
    from vmbackup.verify import verify_repository

    db = Database(str(tmp_path / "vmbackup.db"))
    image = tmp_path / "image.raw"
    with image.open("wb") as handle:
        handle.truncate(16 * 1024 * 1024)
        handle.seek(0)
        handle.write(b"\0" * 1024 * 1024)
    db.create_job(job_id="j1", vm="w11", moid="vm-1", status="success", verify=True)
    db.upsert_disk("j1", disk_key="2000", status="success", image=str(image),
                   size_bytes=image.stat().st_size, sha256="ab" * 32, hash_kind="file")

    cancel = threading.Event()
    cancel.set()

    with pytest.raises(JobCancelled):
        verify_repository(db, cancel_event=cancel)


# ---------------------------------------------------------------------------
# the read hint
# ---------------------------------------------------------------------------


def test_a_recorded_map_is_used_and_reported(db: Database, tmp_path: Path):
    """Verification reads the data, not the apparent size, and says so."""
    image = store(db, tmp_path, digest=None)
    with image.open("r+b") as handle:
        handle.truncate(64 * 1024 * 1024)
        handle.seek(2 * 1024 * 1024)
        handle.write(b"data" * 4096)
    db.update_disk("job1", "2000", sha256=digest_for_kind(image, "blake2b-sparse"),
                   hash_kind="blake2b-sparse")
    holes.write_map(image, holes.scan_runs(image), log=NullLogger())

    report = verify_repository(db, log=NullLogger())

    check = report.checks[0]
    assert check.status == STATUS_OK
    assert check.extent_source == "recorded"
    # Two 64 KiB blocks hold data — block 0 from the fixture's payload and the
    # one written at 2 MiB — against 64 MiB of apparent size.
    assert check.read_bytes == 2 * 65536, "the map should have skipped the holes"
    assert report.mapped == 1
    assert image.stat().st_size == 64 * 1024 * 1024


def test_the_fast_and_slow_paths_agree(db: Database, tmp_path: Path):
    """`--no-map` is the dumb check, and it has to reach the same verdict."""
    image = store(db, tmp_path, digest=None)
    with image.open("r+b") as handle:
        handle.truncate(8 * 1024 * 1024)
        handle.seek(5 * 1024 * 1024)
        handle.write(b"x" * 4096)
    db.update_disk("job1", "2000", sha256=digest_for_kind(image, "blake2b-sparse"),
                   hash_kind="blake2b-sparse")
    holes.write_map(image, holes.scan_runs(image), log=NullLogger())

    with_map = verify_repository(db, log=NullLogger())
    without = verify_repository(db, log=NullLogger(), use_maps=False)

    assert with_map.checks[0].status == without.checks[0].status == STATUS_OK
    assert with_map.checks[0].extent_source == "recorded"
    assert without.checks[0].extent_source == "none"
    assert without.checks[0].read_bytes == 8 * 1024 * 1024


def test_no_map_really_does_not_read_a_map(db: Database, tmp_path: Path, monkeypatch):
    """`--no-map` has to be able to switch the fast path off.

    The first version could not: "no map given" and "no map wanted" were the same
    value, so the function looked one up anyway and the slow check silently ran
    fast. It was caught by running it on the appliance — a "whole image, 120 GiB
    read" that finished in 24 seconds — which is exactly the kind of certainty a
    test has to provide instead.
    """
    image = store(db, tmp_path, digest=None)
    with image.open("r+b") as handle:
        handle.truncate(4 * 1024 * 1024)
        handle.write(b"payload")
    db.update_disk("job1", "2000", sha256=digest_for_kind(image, "blake2b-sparse"),
                   hash_kind="blake2b-sparse")
    holes.write_map(image, holes.scan_runs(image), log=NullLogger())

    looked_up: list = []
    real = holes.load_map
    monkeypatch.setattr(
        holes, "load_map", lambda *a, **k: (looked_up.append(a), real(*a, **k))[1]
    )

    verify_repository(db, log=NullLogger(), use_maps=False)
    assert looked_up == [], "--no-map must not go looking for a map"

    verify_repository(db, log=NullLogger(), use_maps=True)
    assert looked_up, "the fast path should have used the map"


def test_a_map_that_hides_data_is_repaired_rather_than_believed(
    db: Database, tmp_path: Path
):
    """The map is on trial, not the image.

    A map that omits data changes the digest — that is the *only* way this cache
    can fail — and the answer is to re-read the file whole and find out which of
    the two is wrong. A healthy image must never be reported as corrupt because a
    cache drifted, and the cache must be corrected in the same pass.
    """
    image = store(db, tmp_path, digest=None)
    with image.open("r+b") as handle:
        handle.truncate(8 * 1024 * 1024)
        handle.seek(0)
        handle.write(b"a" * 65536)
        handle.seek(4 * 1024 * 1024)
        handle.write(b"b" * 65536)
    digest = digest_for_kind(image, "blake2b-sparse")
    db.update_disk("job1", "2000", sha256=digest, hash_kind="blake2b-sparse")

    # A map that claims only the first block holds data.
    sidecar = holes.sidecar_for(image)
    sidecar.write_text(
        f"{holes._HEADER} size={image.stat().st_size} "
        f"allocated={image.stat().st_blocks * 512} runs=1 covered=65536\n0 65536\n",
        encoding="utf-8",
    )

    report = verify_repository(db, log=NullLogger())

    check = report.checks[0]
    assert check.status == STATUS_OK, "a bad cache must not become a corruption report"
    assert check.extent_source == "discarded"
    assert report.maps_discarded == 1
    repaired = holes.read_map(image)
    assert repaired is not None, "the wrong map should have been rewritten"
    assert len(repaired.runs) == 2


def test_corruption_is_not_masked_by_a_map(db: Database, tmp_path: Path):
    """The map must not make a damaged image look healthy, either."""
    image = store(db, tmp_path, digest=None)
    with image.open("r+b") as handle:
        handle.truncate(8 * 1024 * 1024)
        handle.write(b"a" * 65536)
    db.update_disk("job1", "2000", sha256=digest_for_kind(image, "blake2b-sparse"),
                   hash_kind="blake2b-sparse")
    holes.write_map(image, holes.scan_runs(image), log=NullLogger())

    # Damaged after its map was recorded: a byte changes inside a mapped run.
    with image.open("r+b") as handle:
        handle.seek(100)
        handle.write(b"Z")

    report = verify_repository(db, log=NullLogger())

    assert report.checks[0].status == STATUS_MISMATCH
    assert report.problems


def test_an_image_that_reads_nothing_is_not_charged_its_apparent_size(
    db: Database, tmp_path: Path
):
    """Zero is a measurement; None is the absence of one.

    Measured live: three empty deltas (60 GiB apparent, no data at all) had a map
    listing nothing, read zero bytes, and were charged their full apparent size in
    the summary because `0` was falsy. The summary said 338.6 GiB for a repository
    whose data is 158.6 GiB — a number nobody could reconcile.
    """
    image = store(db, tmp_path, digest=None)
    with image.open("r+b") as handle:
        handle.truncate(64 * 1024 * 1024)  # 64 MiB of holes, no data
    db.update_disk("job1", "2000", sha256=digest_for_kind(image, "blake2b-sparse"),
                   hash_kind="blake2b-sparse")
    holes.write_map(image, [], log=NullLogger())

    report = verify_repository(db, log=NullLogger())

    check = report.checks[0]
    assert check.status == STATUS_OK
    assert check.read_bytes == 0
    assert report.bytes_hashed == 0
    assert report.as_dict()["bytes_hashed"] == 0


def test_a_legacy_digest_reports_the_whole_file(db: Database, tmp_path: Path):
    """`None` read bytes still falls back to the apparent size for the summary."""
    image = store(db, tmp_path, digest=None)
    db.update_disk("job1", "2000", sha256=file_digest(image), hash_kind=DIGEST_KIND_FILE)

    report = verify_repository(db, log=NullLogger())

    check = report.checks[0]
    assert check.extent_source == "none"
    assert check.read_bytes == image.stat().st_size
    assert report.bytes_hashed == image.stat().st_size


def test_an_image_gone_with_a_recorded_reason_is_not_a_mystery(db: Database, tmp_path: Path):
    """A reason with no timestamp still counts as an explanation.

    The removal-provenance columns arrived after the first repository did, so a
    few images went before anybody could write down *when*. Recording what is
    known — that it is gone and no record was ever made — and printing that, is
    better than a `missing` that no operator can ever clear: an alarm nobody can
    act on is one they learn to ignore.
    """
    store(db, tmp_path, job="old", vm="w11")
    db.mark_images_removed(
        images=[str(tmp_path / "repository" / "w11" / "old" / "w11-disk2000.raw")],
        reason="unrecorded", actor="audit",
    )
    # The row now has a reason but no timestamp, which is the case in question.
    row = db.get_job("old")["disks"][0]
    assert row["removed_reason"] == "unrecorded"

    report = verify_repository(db, log=NullLogger())
    check = [c for c in report.checks if c.job_id == "old"][0]
    assert check.status != STATUS_MISSING, (
        "a reason was recorded, so this is not the unexplained disappearance the "
        "status exists for"
    )
    assert "unrecorded" in (check.detail or "")
