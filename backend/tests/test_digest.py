"""The extent-aware digest.

The property that matters most is not speed but *stability*: the digest must
describe the content of a sparse image, not the way the filesystem happens to
store it. A digest tied to the allocation map would change the moment a
repository was copied without preserving holes, and the failure would present as
corruption of every backup at once.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from vmbackup import digest


def make_sparse(path: Path, size: int, blocks) -> None:
    """Create a sparse file with `blocks` = {offset: bytes}."""
    with open(path, "wb") as handle:
        handle.truncate(size)
        for offset, payload in blocks.items():
            handle.seek(offset)
            handle.write(payload)


def materialise(source: Path, target: Path) -> None:
    """Copy a file writing every hole out as real zeros.

    This is what a non-sparse-aware copy (scp, tar without -S, a filesystem
    without holes) does to a repository.
    """
    with open(source, "rb") as src, open(target, "wb") as dst:
        while True:
            chunk = src.read(1 << 20)
            if not chunk:
                break
            dst.write(chunk)


# ---------------------------------------------------------------------------
# stability: the whole point
# ---------------------------------------------------------------------------


def test_digest_is_unchanged_when_holes_are_materialised(tmp_path: Path):
    sparse = tmp_path / "sparse.raw"
    make_sparse(sparse, 8 << 20, {
        0: b"a" * 4096,
        (3 << 20): os.urandom(8192),
        (7 << 20): b"tail",
    })

    solid = tmp_path / "solid.raw"
    materialise(sparse, solid)

    # Precondition: the two files really do differ in how they are stored.
    assert (solid.stat().st_blocks * 512) > 4 * (sparse.stat().st_blocks * 512)

    assert digest.sparse_digest(sparse) == digest.sparse_digest(solid)


def test_allocated_zeros_and_holes_are_equivalent(tmp_path: Path):
    """Storing a zero region explicitly must not change the digest."""
    holed = tmp_path / "holed.raw"
    make_sparse(holed, 4 << 20, {0: b"x" * 1024, (2 << 20): b"y" * 1024})

    # Same logical content, but the second megabyte is written as real zeros.
    zeroed = tmp_path / "zeroed.raw"
    make_sparse(zeroed, 4 << 20, {
        0: b"x" * 1024,
        (1 << 20): b"\x00" * (1 << 20),
        (2 << 20): b"y" * 1024,
    })

    assert digest.sparse_digest(holed) == digest.sparse_digest(zeroed)


def test_digest_is_deterministic(tmp_path: Path):
    path = tmp_path / "a.raw"
    make_sparse(path, 1 << 20, {0: b"data"})

    assert digest.sparse_digest(path) == digest.sparse_digest(path)


# ---------------------------------------------------------------------------
# sensitivity: what must change the digest
# ---------------------------------------------------------------------------


def test_a_single_changed_byte_changes_the_digest(tmp_path: Path):
    before = tmp_path / "before.raw"
    after = tmp_path / "after.raw"
    make_sparse(before, 1 << 20, {4096: b"Z" * 512})
    make_sparse(after, 1 << 20, {4096: b"Z" * 511 + b"Y"})

    assert digest.sparse_digest(before) != digest.sparse_digest(after)


def test_the_same_bytes_at_a_different_offset_change_the_digest(tmp_path: Path):
    """Offsets are hashed, so a shifted image cannot collide with the original."""
    left = tmp_path / "left.raw"
    right = tmp_path / "right.raw"
    payload = b"identical payload" * 64
    make_sparse(left, 2 << 20, {4096: payload})
    make_sparse(right, 2 << 20, {8192: payload})

    assert digest.sparse_digest(left) != digest.sparse_digest(right)


def test_the_virtual_size_is_covered(tmp_path: Path):
    """A truncated image must not verify against the original."""
    full = tmp_path / "full.raw"
    cut = tmp_path / "cut.raw"
    make_sparse(full, 4 << 20, {0: b"head"})
    make_sparse(cut, 2 << 20, {0: b"head"})

    assert digest.sparse_digest(full) != digest.sparse_digest(cut)


def test_data_appearing_in_a_former_hole_changes_the_digest(tmp_path: Path):
    before = tmp_path / "before.raw"
    after = tmp_path / "after.raw"
    make_sparse(before, 4 << 20, {0: b"head"})
    make_sparse(after, 4 << 20, {0: b"head", (3 << 20): b"new"})

    assert digest.sparse_digest(before) != digest.sparse_digest(after)


def test_an_all_zero_image_has_a_stable_digest(tmp_path: Path):
    one = tmp_path / "one.raw"
    two = tmp_path / "two.raw"
    make_sparse(one, 1 << 20, {})
    make_sparse(two, 1 << 20, {(1 << 20) - 4096: b"\x00" * 4096})

    assert digest.sparse_digest(one) == digest.sparse_digest(two)


# ---------------------------------------------------------------------------
# cost: it must not read the holes
# ---------------------------------------------------------------------------


def test_only_the_data_blocks_are_read(monkeypatch, tmp_path: Path):
    """A 64 MiB image with 4 KiB of data must read ~4 KiB, not 64 MiB.

    Asserted by counting bytes rather than by timing, so it cannot flake on a
    slow machine.
    """
    path = tmp_path / "wide.raw"
    make_sparse(path, 64 << 20, {(60 << 20): os.urandom(4096)})

    read_total = 0
    real = digest._read_exactly

    def counting(fd, length):
        nonlocal read_total
        read_total += length
        return real(fd, length)

    monkeypatch.setattr(digest, "_read_exactly", counting)

    digest.sparse_digest(path)

    assert read_total <= 2 * digest.BLOCK_SIZE, (
        f"read {read_total} bytes; only the data block should be touched"
    )


# ---------------------------------------------------------------------------
# the legacy kind
# ---------------------------------------------------------------------------


def test_file_digest_matches_a_plain_sha256(tmp_path: Path):
    path = tmp_path / "legacy.raw"
    path.write_bytes(b"hello world" * 1000)

    assert digest.file_digest(path) == hashlib.sha256(path.read_bytes()).hexdigest()


def test_the_two_kinds_produce_different_values(tmp_path: Path):
    """They must not be confused for one another when reading old records."""
    path = tmp_path / "x.raw"
    make_sparse(path, 1 << 20, {0: b"data"})

    assert digest.file_digest(path) != digest.sparse_digest(path)


def test_an_absent_kind_is_treated_as_legacy(tmp_path: Path):
    """Rows written before the sparse digest must still verify."""
    path = tmp_path / "old.raw"
    make_sparse(path, 1 << 20, {0: b"data"})

    assert digest.digest_for_kind(path, None) == digest.file_digest(path)
    assert digest.digest_for_kind(path, "") == digest.file_digest(path)
    assert digest.digest_for_kind(path, "something-else") == digest.file_digest(path)


def test_the_recorded_kind_selects_the_algorithm(tmp_path: Path):
    path = tmp_path / "x.raw"
    make_sparse(path, 1 << 20, {0: b"data"})

    assert digest.digest_for_kind(path, digest.DIGEST_KIND_SPARSE) == digest.sparse_digest(path)
    assert digest.digest_for_kind(path, digest.DIGEST_KIND_FILE) == digest.file_digest(path)


def test_a_missing_file_raises_rather_than_returning_a_digest(tmp_path: Path):
    with pytest.raises(digest.DigestError):
        digest.sparse_digest(tmp_path / "gone.raw")

    with pytest.raises(digest.DigestError):
        digest.file_digest(tmp_path / "gone.raw")


# ---------------------------------------------------------------------------
# BLAKE2b: same coverage, roughly twice the throughput
# ---------------------------------------------------------------------------


def test_blake2b_covers_the_same_data_as_sha256(tmp_path: Path):
    """The walk must be identical, so only the hash changes."""
    path = tmp_path / "disk.raw"
    make_sparse(path, 8 << 20, {0: b"head" * 512, (4 << 20): b"tail" * 512})

    sha = digest.sparse_digest(path)
    b2 = digest.sparse_digest(path, factory=digest._blake2b)

    assert sha != b2, "different algorithms must not agree by construction"
    assert len(sha) == len(b2) == 64, "both are 32-byte digests, so the column width is unchanged"


def test_blake2b_is_sparseness_invariant_like_sha256(tmp_path: Path):
    """The property that made the digest safe to rely on must survive."""
    sparse = tmp_path / "sparse.raw"
    make_sparse(sparse, 8 << 20, {0: b"a" * 4096, (7 << 20): b"tail"})
    solid = tmp_path / "solid.raw"
    materialise(sparse, solid)

    assert (
        digest.sparse_digest(sparse, factory=digest._blake2b)
        == digest.sparse_digest(solid, factory=digest._blake2b)
    )


def test_blake2b_detects_a_changed_byte(tmp_path: Path):
    before = tmp_path / "before.raw"
    after = tmp_path / "after.raw"
    make_sparse(before, 1 << 20, {4096: b"Z" * 512})
    make_sparse(after, 1 << 20, {4096: b"Z" * 511 + b"Y"})

    assert (
        digest.sparse_digest(before, factory=digest._blake2b)
        != digest.sparse_digest(after, factory=digest._blake2b)
    )


def test_blake2b_reads_only_the_data_blocks(monkeypatch, tmp_path: Path):
    """The speedup must not come from silently reading less."""
    path = tmp_path / "wide.raw"
    make_sparse(path, 64 << 20, {(60 << 20): os.urandom(4096)})

    read_total = 0
    real = digest._read_exactly

    def counting(fd, length):
        nonlocal read_total
        read_total += length
        return real(fd, length)

    monkeypatch.setattr(digest, "_read_exactly", counting)
    digest.sparse_digest(path, factory=digest._blake2b)

    assert read_total <= 2 * digest.BLOCK_SIZE


def test_the_current_kind_is_blake2b_and_dispatch_selects_it(tmp_path: Path):
    path = tmp_path / "x.raw"
    make_sparse(path, 1 << 20, {0: b"data"})

    assert digest.DIGEST_KIND_CURRENT == digest.DIGEST_KIND_BLAKE2B
    assert digest.digest_for_kind(path, digest.DIGEST_KIND_BLAKE2B) == \
        digest.sparse_digest(path, factory=digest._blake2b)
    # The old kind must still compute the old value, or existing records break.
    assert digest.digest_for_kind(path, digest.DIGEST_KIND_SPARSE) == \
        digest.sparse_digest(path)


def test_a_cancelled_file_digest_is_a_cancel_not_an_unreadable_image(tmp_path: Path):
    import threading

    from vmbackup.errors import JobCancelled
    from vmbackup.verify import digest_status

    path = tmp_path / "img"
    path.write_bytes(b"x" * 4096)
    cancelled = threading.Event()
    cancelled.set()
    with pytest.raises(JobCancelled):
        digest.file_digest(path, cancel_event=cancelled)
    with pytest.raises(JobCancelled):
        digest_status(path, "0" * 64, "file", cancel_event=cancelled)



# --- a whole-disk hint over a sparse image (hot-add from an NFS datastore) -----


def test_a_whole_disk_hint_reads_only_where_the_image_has_data(tmp_path, monkeypatch):
    """2026-10-21: game01's source said its whole 60 GiB was data, so the
    digest re-read all of it from the repository (10 min). The image's own holes
    cut that to the data, and the value is the same."""
    from vmbackup import digest as module

    path = tmp_path / "disk.raw"
    size = 64 << 20
    with open(path, "wb") as f:
        f.truncate(size)
        f.seek(8 << 20)
        f.write(os.urandom(1 << 20))
        f.seek(40 << 20)
        f.write(os.urandom(128 << 10))
    fd = os.open(str(path), os.O_RDONLY)
    try:
        if module._data_regions(fd, size) == [(0, size)]:
            pytest.skip("this filesystem does not report holes")
    finally:
        os.close(fd)

    reads = []
    real = module._read_exactly
    monkeypatch.setattr(module, "_read_exactly", lambda fd, n: reads.append(n) or real(fd, n))
    hinted = module.sparse_digest(path, regions=[(0, size)])
    assert sum(reads) <= 4 << 20, "read the data, not the 64 MiB the hint allowed"
    monkeypatch.setattr(module, "_read_exactly", real)
    assert hinted == module.sparse_digest(path) == module.sparse_digest(path, regions=None)


def test_where_the_kernel_cannot_say_the_hint_stands(tmp_path, monkeypatch):
    from vmbackup import digest as module

    path = tmp_path / "disk.raw"
    path.write_bytes(b"\0" * (1 << 20) + os.urandom(1 << 16) + b"\0" * (1 << 20))
    whole = module.sparse_digest(path)
    monkeypatch.setattr(module, "_data_regions", lambda fd, size, **_: [(0, size)])
    assert module.sparse_digest(path, regions=[(1 << 20, (1 << 20) + (1 << 16))]) == whole


def test_intersect_and_the_region_cap():
    from vmbackup.digest import _intersect

    assert _intersect([(0, 10), (20, 30)], [(5, 25)]) == [(5, 10), (20, 25)]
    assert _intersect([(0, 100)], [(0, 100)]) == [(0, 100)]
    assert _intersect([(0, 10)], []) == []
