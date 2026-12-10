"""An unchanged full is a hard link of the stored one (vmbackup.samefull)."""

from __future__ import annotations

import json
import os
from pathlib import Path

from vmbackup import samefull


def run(vm_dir: Path, name: str, created: str, disks, backup_type="full"):
    run_dir = vm_dir / name
    run_dir.mkdir(parents=True)
    for disk in disks:
        if disk.get("image"):
            (run_dir / disk["image"]).write_bytes(b"x" * 4096)
    (run_dir / "manifest.json").write_text(json.dumps({"created_utc": created, "backup_type": backup_type,
                                                       "disks": disks}))
    return run_dir


def test_each_disk_takes_its_newest_full_and_skips_deltas_and_missing_images(tmp_path):
    vm = tmp_path / "web1"
    old = run(vm, "r1", "2026-10-20T04:00:00Z", [{"key": "a", "image": "a1.raw", "sha256": "A1"},
                                                  {"key": "b", "image": "b1.raw", "sha256": "B1"}])
    newer = run(vm, "r2", "2026-10-21T04:00:00Z", [{"key": "a", "image": "a2.raw", "sha256": "A2"},
                                                    {"key": "b", "image": "", "sha256": "B2"}])
    run(vm, "r3", "2026-10-22T04:00:00Z", [{"key": "a", "image": "a3.raw", "sha256": "D3",
                                            "backup_type": "incremental"}], backup_type="incremental")
    found = samefull.newest_fulls(vm)
    assert found == {"a": (newer / "a2.raw", "A2"), "b": (old / "b1.raw", "B1")}
    assert samefull.newest_fulls(vm, exclude="r2")["a"] == (old / "a1.raw", "A1")
    assert samefull.newest_fulls(tmp_path / "nothing") == {}


def test_linked_only_when_digest_and_size_match(tmp_path):
    stored = tmp_path / "old.raw"
    stored.write_bytes(b"same" * 100)
    new = tmp_path / "new.raw"
    new.write_bytes(b"same" * 100)
    said = []
    assert samefull.link_if_identical(new, "S", (stored, "T"), log=said.append) is None
    assert samefull.link_if_identical(new, "S", None) is None
    assert samefull.link_if_identical(new, "S", (stored, "S"), log=said.append) == str(stored)
    assert os.path.samefile(new, stored) and "hard-linked" in said[-1]
    # Asked again (a retried filing): already the same file, nothing to do.
    assert samefull.link_if_identical(new, "S", (stored, "S")) == str(stored)


def test_a_verdict_is_carried_only_when_every_disk_is_the_same_runs(tmp_path):
    old = tmp_path / "old"
    other = tmp_path / "other"
    new = tmp_path / "new"
    for d in (old, other, new):
        d.mkdir()
    (old / "bootcheck.json").write_text('{"status": "passed"}')
    assert not samefull.carry_verdict_if_unchanged(new, [{"identical_to": str(old / "a.raw")},
                                                          {"identical_to": None}])
    assert not samefull.carry_verdict_if_unchanged(new, [{"identical_to": str(old / "a.raw")},
                                                          {"identical_to": str(other / "b.raw")}])
    assert not samefull.carry_verdict_if_unchanged(new, [])
    assert samefull.carry_verdict_if_unchanged(new, [{"identical_to": str(old / "a.raw")},
                                                      {"identical_to": str(old / "b.raw")}])
    assert (new / "bootcheck.json").read_text() == '{"status": "passed"}'


def test_a_stored_copy_that_rotted_is_not_linked_to(tmp_path):
    """Its recorded digest still matches the fresh full: only the bytes on disk can
    say it changed. The fresh copy is kept, and the log says the stored one may be damaged."""
    from vmbackup import holes

    good = b"\x00" * 8192 + b"data" * 2048 + b"\x00" * 8192
    stored = tmp_path / "old.raw"
    stored.write_bytes(good)
    runs = [(8192, 8192 + 8192)]
    holes.write_map(stored, runs)
    rotted = bytearray(good)
    rotted[9000] ^= 0xFF
    stored.write_bytes(bytes(rotted))          # bit rot: same size, same map, same recorded digest
    holes.write_map(stored, runs)
    new = tmp_path / "new.raw"
    new.write_bytes(good)
    holes.write_map(new, runs)
    said = []
    assert samefull.link_if_identical(new, "S", (stored, "S"), log=said.append) is None
    assert new.read_bytes() == good and not os.path.samefile(new, stored)
    assert "may be damaged" in said[-1] and "offset 8192" in said[-1]
    # Healthy again: linked, comparing only the data runs.
    stored.write_bytes(good)
    holes.write_map(stored, runs)
    assert samefull.link_if_identical(new, "S", (stored, "S"), runs=runs) == str(stored)


def test_maps_that_disagree_are_not_the_same_image(tmp_path):
    from vmbackup import holes

    stored, new = tmp_path / "old.raw", tmp_path / "new.raw"
    for path in (stored, new):
        path.write_bytes(b"x" * 16384)
    holes.write_map(stored, [(0, 8192)])
    same, why = samefull.same_bytes(new, stored, runs=[(0, 16384)])
    assert not same and "data map differs" in why
