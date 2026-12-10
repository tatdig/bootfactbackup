"""Where the data is in an image.

Measured before this existed: verification, restore and the boot check read
**1,515 GiB to touch 157 GiB** — 9.6×, and 53.7× on the VM whose disk is mostly
empty — because NFSv3's `SEEK_HOLE` reports whole files as data.

These tests are about the map being a *cache* and nothing more. Every way it can
be wrong has to end in a slow read or a loud mismatch, never in a wrong answer:
a stale map, a truncated one, overlapping runs, runs outside the file, a header
that does not parse, a map written for a different file. And the property the
whole design leans on: hashing with a map and hashing without one must produce the
same digest, or existing repositories would light up with false corruption.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from vmbackup import digest, holes


def build_image(path: Path, pieces, *, size: int) -> Path:
    """A sparse file with the given non-zero pieces ``{offset: bytes}``."""
    with path.open("wb") as handle:
        handle.truncate(size)
        for offset, data in pieces.items():
            handle.seek(offset)
            handle.write(data)
    return path


def test_a_dense_image_is_one_run_and_a_sparse_one_is_not(tmp_path):
    dense = build_image(tmp_path / "dense.raw", {0: b"x" * (4 * holes.BLOCK)}, size=4 * holes.BLOCK)
    sparse = build_image(
        tmp_path / "sparse.raw",
        {0: b"a" * holes.BLOCK, 10 * holes.BLOCK: b"b" * holes.BLOCK},
        size=20 * holes.BLOCK,
    )

    # (start, end), not (start, length): the second value is an end offset. The
    # two are indistinguishable for a single block, which is how they were once
    # mixed — see the digest-invariance test below for what that cost.
    assert holes.scan_runs(dense) == [(0, 4 * holes.BLOCK)]
    assert holes.scan_runs(sparse) == [
        (0, holes.BLOCK),
        (10 * holes.BLOCK, 11 * holes.BLOCK),
    ]


def test_adjacent_blocks_merge_into_one_run(tmp_path):
    image = build_image(
        tmp_path / "a.raw", {0: b"x" * holes.BLOCK, holes.BLOCK: b"y" * holes.BLOCK}, size=4 * holes.BLOCK
    )

    assert holes.scan_runs(image) == [(0, 2 * holes.BLOCK)]


def test_a_partially_written_block_counts_as_data(tmp_path):
    """Erring towards reading too much is the safe direction."""
    image = build_image(tmp_path / "b.raw", {5: b"z"}, size=2 * holes.BLOCK)

    assert holes.scan_runs(image) == [(0, holes.BLOCK)]


def test_an_all_zero_image_has_no_runs(tmp_path):
    image = build_image(tmp_path / "c.raw", {}, size=8 * holes.BLOCK)

    assert holes.scan_runs(image) == []


def test_a_map_round_trips(tmp_path):
    image = build_image(
        tmp_path / "d.raw", {0: b"a" * holes.BLOCK, 3 * holes.BLOCK: b"b" * holes.BLOCK},
        size=4 * holes.BLOCK,
    )

    written = holes.write_map(image, holes.scan_runs(image))
    assert written is not None and written.exists()
    loaded = holes.read_map(image)

    assert loaded is not None
    assert loaded.runs == [(0, holes.BLOCK), (3 * holes.BLOCK, 4 * holes.BLOCK)]
    assert loaded.size == 4 * holes.BLOCK
    assert loaded.allocated == image.stat().st_blocks * 512
    assert loaded.recorded is True
    assert loaded.data_bytes == 2 * holes.BLOCK


def test_a_map_written_for_a_different_file_is_ignored(tmp_path):
    """Staleness is judged on size and allocation, which the server reports honestly."""
    image = build_image(tmp_path / "e.raw", {0: b"a" * holes.BLOCK}, size=4 * holes.BLOCK)
    holes.write_map(image, holes.scan_runs(image))

    # Rewritten with different content of the same size: more allocated blocks.
    build_image(image, {0: b"a" * holes.BLOCK, holes.BLOCK: b"b" * holes.BLOCK}, size=4 * holes.BLOCK)

    assert holes.read_map(image) is None
    assert holes.load_map(image) is None or holes.load_map(image).recorded is False


def test_a_truncated_image_invalidates_its_map(tmp_path):
    image = build_image(tmp_path / "f.raw", {0: b"a" * holes.BLOCK}, size=8 * holes.BLOCK)
    holes.write_map(image, holes.scan_runs(image))

    with image.open("r+b") as handle:
        handle.truncate(2 * holes.BLOCK)

    assert holes.read_map(image) is None


@pytest.mark.parametrize(
    "body",
    [
        "0 200\n100 100\n",  # overlapping
        "200 100\n0 100\n",  # unsorted
        "0 99999999\n",  # outside the file
        "0 -1\n",  # nonsense length
        "not numbers\n",
        "",
    ],
)
def test_a_malformed_map_is_ignored_rather_than_trusted(tmp_path, body):
    image = build_image(tmp_path / "g.raw", {0: b"a" * holes.BLOCK}, size=4 * holes.BLOCK)
    sidecar = holes.sidecar_for(image)
    sidecar.write_text(
        f"{holes._HEADER} size={4 * holes.BLOCK} "
        f"allocated={image.stat().st_blocks * 512} runs=1 covered=1\n{body}",
        encoding="utf-8",
    )

    assert holes.read_map(image) is None


def test_a_file_that_is_not_a_map_is_ignored(tmp_path):
    image = build_image(tmp_path / "h.raw", {0: b"a" * holes.BLOCK}, size=4 * holes.BLOCK)
    holes.sidecar_for(image).write_text("hello\n", encoding="utf-8")

    assert holes.read_map(image) is None


# ---------------------------------------------------------------------------
# the kernel's extents, and why they cannot be trusted here
# ---------------------------------------------------------------------------


def test_extents_that_contradict_the_allocation_count_are_refused():
    """The NFSv3 case, as a rule rather than a filesystem.

    "One run covering the whole file" is the answer both for a dense file and for
    a sparse one on a filesystem that cannot report holes. The allocation counter
    is what tells them apart.
    """
    size = 120 * 1024**3
    assert holes.extents_look_wrong([(0, size)], size, allocated=5 * 1024**3) is True
    assert holes.extents_look_wrong([(0, size)], size, allocated=size) is False


def test_a_half_empty_file_claiming_to_be_all_data_is_refused():
    """The case that slipped through the first version of this rule.

    Measured on the live repository: `dc-kvm`'s full image is 29.59 GiB allocated
    of 55 GiB apparent. "Half the file is allocated" was inside the old
    tolerance, so the whole-file answer was believed — the map said every byte
    was data, and reading it cost exactly what it cost before. Only a nearly
    dense file justifies that answer.
    """
    size = 55 * 1024**3
    half = int(29.59 * 1024**3)

    assert holes.extents_look_wrong([(0, size)], size, half) is True
    # A genuinely dense file still gets the whole-file answer.
    assert holes.extents_look_wrong([(0, size)], size, size) is False
    assert holes.extents_look_wrong([(0, size)], size, size - 1024) is False


def test_a_map_that_hides_data_changes_the_digest(tmp_path):
    """The property that makes a wrong map loud instead of silent.

    The digest covers a block only when it holds a non-zero byte, so a map that
    omits data produces a *different* digest from the recorded one — a mismatch,
    which an operator sees, rather than a pass over data nobody read.
    """
    image = build_image(
        tmp_path / "i.raw", {0: b"a" * holes.BLOCK, 5 * holes.BLOCK: b"b" * holes.BLOCK},
        size=8 * holes.BLOCK,
    )
    recorded = digest.sparse_digest(image)

    honest = digest.sparse_digest(
        image, regions=[(0, holes.BLOCK), (5 * holes.BLOCK, 6 * holes.BLOCK)]
    )
    assert honest == recorded

    # Deliberately wrong: the second block is claimed to be a hole.
    hiding = digest.sparse_digest(image, regions=[(0, holes.BLOCK)])

    assert hiding != recorded


def test_the_whole_file_and_a_map_agree(tmp_path):
    """The map is a read hint, not part of the digest's definition."""
    image = build_image(
        tmp_path / "j.raw",
        {0: b"a" * holes.BLOCK, 7 * holes.BLOCK: b"b" * 12345},
        size=16 * holes.BLOCK,
    )
    runs = holes.scan_runs(image)

    assert digest.sparse_digest(image, regions=runs) == digest.sparse_digest(image)


def test_the_digest_pass_can_record_the_map_it_read(tmp_path):
    """A digest pass already visits every block; recording the map is free."""
    image = build_image(
        tmp_path / "k.raw",
        {0: b"a" * holes.BLOCK, 9 * holes.BLOCK: b"b" * holes.BLOCK},
        size=12 * holes.BLOCK,
    )
    collected = holes.RunCollector()

    digest.sparse_digest(image, on_block=collected)

    assert collected.runs == [(0, holes.BLOCK), (9 * holes.BLOCK, 10 * holes.BLOCK)]
    assert collected.runs == holes.scan_runs(image)


def test_the_collected_map_coalesces_adjacent_blocks(tmp_path):
    """A run per 64 KiB block is the same coverage at 165x the cost.

    The first version of `RunCollector` appended every `on_block` call, and the
    test above could not see it: two *separated* blocks collect to two runs
    whether they are coalesced or not. Measured on the live repository
    2026-09-21, `dc-kvm`'s full was 493,747 runs (8.7 MB of sidecar, exactly
    64.0 KiB per run) where scanning the same 30.1 GiB gives 2,721 runs and
    52.8 KB.
    """
    blocks = 6
    image = build_image(
        tmp_path / "n.raw",
        {i * holes.BLOCK: b"x" * holes.BLOCK for i in range(3)},
        size=blocks * holes.BLOCK,
    )
    collected = holes.RunCollector()

    digest.sparse_digest(image, on_block=collected)

    assert collected.runs == [(0, 3 * holes.BLOCK)], collected.runs
    assert collected.runs == holes.scan_runs(image)

    # Gaps still split, and a contained or empty call changes nothing.
    collector = holes.RunCollector()
    collector(0, 10)
    collector(5, 8)
    collector(10, 10)
    collector(20, 30)
    collector(30, 40)
    assert collector.runs == [(0, 10), (20, 40)], collector.runs


def test_coverage_counts_what_is_mapped(tmp_path):
    a = build_image(tmp_path / "l.raw", {0: b"a" * holes.BLOCK}, size=4 * holes.BLOCK)
    b = build_image(tmp_path / "m.raw", {0: b"b" * holes.BLOCK}, size=4 * holes.BLOCK)
    holes.write_map(a, holes.scan_runs(a))

    report = holes.coverage([a, b])

    assert report.images == 2
    # Both count as mapped: this test filesystem reports its holes correctly, so
    # `b` has a usable map too — it just came from the kernel rather than from a
    # sidecar. On the appliance, where NFSv3 lies, only `recorded` ever appears.
    assert report.mapped == 2
    assert report.sources == {"recorded": 1, "filesystem": 1}
    assert report.apparent_bytes == 8 * holes.BLOCK
    assert report.data_bytes == 2 * holes.BLOCK
    assert report.as_dict()["missing"] == 0


def test_a_map_that_cannot_be_written_does_not_fail_the_caller(tmp_path):
    """A cache that cannot be written must never fail the backup that succeeded."""
    build_image(tmp_path / "n.raw", {0: b"a" * holes.BLOCK}, size=4 * holes.BLOCK)
    missing = tmp_path / "nowhere" / "o.raw"

    assert holes.write_map(missing, [(0, holes.BLOCK)]) is None
