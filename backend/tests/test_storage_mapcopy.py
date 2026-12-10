"""The storage move copies images by their hole maps (the project's design notes E23).

A move used to read every image's whole apparent size through rsync — 1,372 GiB
to move 58 GiB of data on ACME-VMWARE (2026-10-07). It now copies each image's
mapped ranges first and lets rsync copy the rest. These tests pin the parts that
matter: the copy is byte-identical and stays sparse, hard links stay links, a
missing map is left to rsync, a move that was killed resumes, and a wrong map is
caught by the move's own verification rather than becoming a bad copy.
"""

import importlib.util
import json
import os
import shutil
from pathlib import Path

import pytest

from vmbackup import digest, holes

AGENT_DIR = Path(__file__).resolve().parent.parent.parent / "deploy" / "agent"
MIB = 1024 * 1024


def jobs():
    spec = importlib.util.spec_from_file_location("vmbackup_site_jobs_mapcopy", AGENT_DIR / "site-jobs.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sparse_image(path: Path, size: int, pieces) -> None:
    """A sparse file of ``size`` bytes with data only at ``pieces`` [(offset, bytes)]."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as stream:
        stream.truncate(size)
        for offset, data in pieces:
            stream.seek(offset)
            stream.write(data)


def a_run(root: Path, vm: str, run: str, size: int, pieces, *, map_runs=None) -> Path:
    """A one-image run as an agent writes it: image, recorded map, manifest."""
    run_dir = root / "repository" / vm / run
    image = run_dir / f"{vm}.raw"
    sparse_image(image, size, pieces)
    collector = holes.RunCollector()
    sha = digest.sparse_digest(str(image), on_block=collector)
    holes.write_map(image, collector.runs if map_runs is None else map_runs)
    (run_dir / "manifest.json").write_text(json.dumps({
        "vm": vm, "sha256": sha, "hash_kind": digest.DIGEST_KIND_SPARSE,
        "created_utc": "2026-10-07T06:00:00Z",
        "disks": [{"key": "disk-0", "image": image.name, "hash_kind": digest.DIGEST_KIND_SPARSE}],
    }) + "\n", encoding="utf-8")
    os.utime(image, (1_700_000_000, 1_700_000_000))
    return image


PIECES = [(0, b"A" * 65536), (8 * MIB, b"B" * 131072), (40 * MIB - 65536, b"C" * 65536)]


def test_an_image_is_copied_by_its_map_identical_and_still_sparse(tmp_path):
    script = jobs()
    source, dest = tmp_path / "old", tmp_path / "new"
    image = a_run(source, "w11", "20261007T060000Z", 40 * MIB, PIECES)
    image.chmod(0o640)

    copied, done, data, linked = script._map_copy(source, dest, deadline=float("inf"))

    target = dest / image.relative_to(source)
    assert done == 1 and linked == 0
    assert data == sum(end - start for start, end in holes.read_map(image).runs)
    assert data < 1 * MIB, "only the mapped data is read, not the 40 MiB apparent size"
    assert target.read_bytes() == image.read_bytes()
    assert holes.allocated_bytes(target) < 2 * MIB, "the copy keeps its holes"
    assert target.stat().st_mtime_ns == image.stat().st_mtime_ns
    assert target.stat().st_mode & 0o777 == 0o640
    assert [t for t, _ in copied] == [target]
    assert not list(dest.rglob("*" + script.MAP_COPY_SUFFIX)), "no partial file left behind"


def test_a_hard_linked_image_is_linked_once_not_copied_twice(tmp_path):
    script = jobs()
    source, dest = tmp_path / "old", tmp_path / "new"
    first = a_run(source, "w11", "20261006T060000Z", 16 * MIB, [(0, b"X" * 65536)])
    second_dir = source / "repository" / "w11" / "20261007T060000Z"
    second_dir.mkdir(parents=True)
    os.link(first, second_dir / first.name)          # the intake links an unchanged image

    _, done, _, linked = script._map_copy(source, dest, deadline=float("inf"))

    a = dest / first.relative_to(source)
    b = dest / "repository" / "w11" / "20261007T060000Z" / first.name
    assert done == 1 and linked == 1
    assert a.stat().st_ino == b.stat().st_ino


def test_an_image_without_a_map_is_left_to_rsync(tmp_path):
    script = jobs()
    source, dest = tmp_path / "old", tmp_path / "new"
    image = a_run(source, "w11", "20261007T060000Z", 8 * MIB, [(0, b"D" * 65536)])
    holes.sidecar_for(image).unlink()

    copied, done, data, _ = script._map_copy(source, dest, deadline=float("inf"))

    assert (copied, done, data) == ([], 0, 0)
    assert not (dest / image.relative_to(source)).exists()


def test_a_stale_map_is_left_to_rsync(tmp_path):
    """A map recorded for another size is ignored (holes.read_map), never trusted."""
    script = jobs()
    source, dest = tmp_path / "old", tmp_path / "new"
    image = a_run(source, "w11", "20261007T060000Z", 8 * MIB, [(0, b"D" * 65536)])
    with open(image, "r+b") as stream:
        stream.truncate(9 * MIB)

    _, done, _, _ = script._map_copy(source, dest, deadline=float("inf"))

    assert done == 0


def test_a_killed_move_resumes_without_copying_again(tmp_path):
    script = jobs()
    source, dest = tmp_path / "old", tmp_path / "new"
    image = a_run(source, "w11", "20261007T060000Z", 16 * MIB, [(0, b"E" * 65536)])
    script._map_copy(source, dest, deadline=float("inf"))
    target = dest / image.relative_to(source)
    inode = target.stat().st_ino
    # What a kill mid-copy of another image leaves: a partial under the temporary name.
    leftover = target.parent / (".other.raw" + script.MAP_COPY_SUFFIX)
    leftover.write_bytes(b"half")

    _, done, data, _ = script._map_copy(source, dest, deadline=float("inf"))

    assert done == 1 and data == 0, "the finished image is recognised, not copied again"
    assert target.stat().st_ino == inode
    assert not leftover.exists(), "a partial from the killed attempt is cleared"


def test_running_out_of_time_leaves_no_partial_image(tmp_path):
    script = jobs()
    source, dest = tmp_path / "old", tmp_path / "new"
    image = a_run(source, "w11", "20261007T060000Z", 16 * MIB, PIECES[:1])

    with pytest.raises(TimeoutError):
        script._map_copy(source, dest, deadline=0.0)

    assert not (dest / image.relative_to(source)).exists()
    assert not list(dest.rglob("*" + script.MAP_COPY_SUFFIX))


# --------------------------------------------------------------------------- the whole move


def a_move(monkeypatch, tmp_path, *, map_runs=None):
    script = jobs()
    old_root = tmp_path / "old" / "vmbackup"
    image = a_run(old_root, "w11", "20261007T060000Z", 40 * MIB, PIECES, map_runs=map_runs)
    config = tmp_path / "site.yaml"
    config.write_text(
        "site: ACME-VMWARE\nstorage:\n"
        '  nas: "10.0.0.5:/old"\n  mount: "/mnt/old"\n'
        f'  root: "{old_root}"\n', encoding="utf-8")
    new_mount = tmp_path / "new"
    new_mount.mkdir()
    # A real agent mounts below /mnt; here the new share is a temporary folder.
    from vmbackup import protocol
    monkeypatch.setattr(protocol, "STORAGE_MOUNT_PARENT", str(tmp_path))
    monkeypatch.setattr(script.os.path, "ismount", lambda path: True)
    # The old repository is a temporary folder here, not a mount: it answers.
    monkeypatch.setattr(script, "old_repository_problem", lambda mount, root: "")
    monkeypatch.setattr(script, "_ensure_fstab", lambda nas, mount: "fstab entry added")
    args = type("args", (), {"root": str(old_root), "site_config": str(config)})()
    params = {"nas": "10.0.0.5:/new", "mount": str(new_mount), "root": str(new_mount / "vmbackup")}
    return script, params, args, config, image, new_mount / "vmbackup"


@pytest.mark.skipif(shutil.which("rsync") is None, reason="needs rsync")
def test_a_move_copies_by_the_maps_then_verifies_and_switches(monkeypatch, tmp_path):
    script, params, args, config, image, new_root = a_move(monkeypatch, tmp_path)

    result = script.move_storage(params, args)

    assert result["state"] == "success", result
    assert "copied by their hole maps" in result["detail"]
    target = new_root / image.relative_to(image.parents[3])
    assert target.read_bytes() == image.read_bytes()
    assert (target.parent / "manifest.json").is_file(), "rsync brought the rest"
    assert holes.read_map(target) is not None, "the map is valid for the copy too"
    assert script.storage_declaration(config)["root"] == str(new_root)


@pytest.mark.skipif(shutil.which("rsync") is None, reason="needs rsync")
def test_a_wrong_map_is_a_mismatch_and_the_move_keeps_the_old_place(monkeypatch, tmp_path):
    """The map is trusted for speed, never for correctness.

    A map that leaves out a data run copies an incomplete image; rsync then sees
    the same size and time and does not fix it — which is exactly why the move
    re-reads every run against the digest recorded at capture before it switches.
    """
    real = [(0, 65536), (8 * MIB, 8 * MIB + 131072), (40 * MIB - 65536, 40 * MIB)]
    script, params, args, config, image, new_root = a_move(
        monkeypatch, tmp_path, map_runs=real[:2])        # the last run is missing

    result = script.move_storage(params, args)

    assert result["state"] == "failed", result
    assert result["metrics"]["stage"] == "verify"
    assert script.storage_declaration(config)["root"] == str(image.parents[3])
