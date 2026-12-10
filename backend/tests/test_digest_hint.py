"""The digest reads only where the source said it holds data.

On a share that cannot report holes (NFS 4.1; the QNAP has no 4.2) the capture
digest read the image's whole apparent size — `w11` spent 19 of 30 minutes
hashing 120 GiB for 5.1 GiB of data. The export's own data map, read over NBD
block status right after `qemu-img convert` acted on it, now stands in for the
kernel's hole reporting.

What makes that safe is a property of the digest, pinned here: any superset of
the non-zero blocks gives the same value. The one map that must never be used is
one that misses data, and the image's own allocation is the guard against that.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from vmbackup import nbdkit
from vmbackup.digest import factory_for_kind, sparse_digest

BLAKE = factory_for_kind("blake2b-sparse")
MIB = 1024 * 1024


def sparse_image(path: Path, size: int, data: dict) -> None:
    """A sparse file of ``size`` with non-zero bytes at the given offsets."""
    with open(path, "wb") as handle:
        handle.truncate(size)
        for offset, payload in data.items():
            handle.seek(offset)
            handle.write(payload)


def digest(path: Path, regions=None) -> str:
    return sparse_digest(path, factory=BLAKE, regions=regions)


# ---------------------------------------------------------------------------
# the property everything rests on
# ---------------------------------------------------------------------------


def test_a_superset_of_the_data_gives_the_same_digest_and_a_subset_does_not(tmp_path):
    image = tmp_path / "disk.raw"
    sparse_image(image, 64 * MIB, {3 * MIB: b"\x01" * 4096, 40 * MIB + 17: b"guest data"})
    whole = digest(image)

    exact = [(3 * MIB, 3 * MIB + 4096), (40 * MIB, 40 * MIB + 65536)]
    generous = [(0, 8 * MIB), (32 * MIB, 48 * MIB)]
    assert digest(image, exact) == whole
    assert digest(image, generous) == whole
    # The reason the guard exists: a map that misses data silently changes it.
    assert digest(image, [(0, 8 * MIB)]) != whole


# ---------------------------------------------------------------------------
# reading the export's map
# ---------------------------------------------------------------------------


def completed(stdout="", returncode=0, stderr=""):
    return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=returncode)


def test_the_map_keeps_data_runs_merged_and_drops_holes(monkeypatch):
    monkeypatch.setattr(nbdkit.shutil, "which", lambda name: "/usr/bin/qemu-img")
    answer = json.dumps([
        {"start": 0, "length": 65536, "data": True, "zero": False},
        {"start": 65536, "length": 65536, "data": True, "zero": False},
        {"start": 131072, "length": 1048576, "data": False, "zero": True},
        {"start": 1179648, "length": 4096, "data": True, "zero": False},
    ])
    seen = []

    def run(argv, **kwargs):
        seen.append(argv)
        return completed(answer)

    regions = nbdkit.export_data_regions("nbd://127.0.0.1:10809", run=run)

    assert regions == [(0, 131072), (1179648, 1183744)]
    assert seen[0][1:] == ["map", "-f", "raw", "--output=json", "nbd://127.0.0.1:10809"]


def test_a_hole_not_known_to_be_zero_is_part_of_the_map(monkeypatch):
    """convert reads such a hole and copies whatever it holds."""
    monkeypatch.setattr(nbdkit.shutil, "which", lambda name: "/usr/bin/qemu-img")
    answer = json.dumps([
        {"start": 0, "length": 4096, "data": False, "zero": True},
        {"start": 4096, "length": 8192, "data": False, "zero": False},
    ])
    assert nbdkit.export_data_regions("nbd://x", run=lambda a, **k: completed(answer)) \
        == [(4096, 12288)]


@pytest.mark.parametrize("answer", [
    completed("", returncode=1, stderr="qemu-img: Could not open 'nbd://...': Connection refused"),
    completed("not json"),
    completed(json.dumps([{"start": 0, "data": True}])),           # no length
])
def test_a_map_that_cannot_be_read_whole_is_unknown_not_empty(monkeypatch, answer):
    monkeypatch.setattr(nbdkit.shutil, "which", lambda name: "/usr/bin/qemu-img")
    assert nbdkit.export_data_regions("nbd://x", run=lambda argv, **kw: answer) is None


def test_no_qemu_img_is_unknown(monkeypatch):
    monkeypatch.setattr(nbdkit.shutil, "which", lambda name: None)
    assert nbdkit.export_data_regions("nbd://x") is None


# ---------------------------------------------------------------------------
# the guard in the engine
# ---------------------------------------------------------------------------


def engine_stub():
    BackupEngine = pytest.importorskip("vmbackup.engine").BackupEngine

    engine = BackupEngine.__new__(BackupEngine)
    engine.log = SimpleNamespace(info=lambda m: None, warning=lambda m: None)
    return engine


def test_the_hint_must_describe_this_image(tmp_path):
    image = tmp_path / "disk.raw"
    sparse_image(image, 64 * MIB, {0: b"\x07" * (8 * MIB)})
    engine = engine_stub()
    target = SimpleNamespace(key="2000")

    assert engine._digest_hint(target, image, [(0, 8 * MIB)]) == [(0, 8 * MIB)]
    assert engine._digest_hint(target, image, [(0, 128 * MIB)]) is None   # past the end
    assert engine._digest_hint(target, image, None) is None


def test_an_empty_delta_reads_nothing(tmp_path):
    image = tmp_path / "delta.raw"
    sparse_image(image, 64 * MIB, {})
    engine = engine_stub()
    assert engine._digest_hint(SimpleNamespace(key="2000"), image, []) == []
    assert digest(image, []) == digest(image)


# ---------------------------------------------------------------------------
# end to end, with the real tools where they exist
# ---------------------------------------------------------------------------


needs_tools = pytest.mark.skipif(
    not (shutil.which("nbdkit") and shutil.which("qemu-img")),
    reason="needs nbdkit and qemu-img",
)


@needs_tools
def test_the_exports_map_after_convert_gives_the_full_read_digest(tmp_path):
    """The engine's own sequence: export, convert with -S, read the map, digest."""
    source = tmp_path / "source.raw"
    sparse_image(source, 256 * MIB, {
        5 * MIB: b"\x11" * 70000,
        100 * MIB + 3: b"boot sector-ish",
        255 * MIB: b"\xff" * 4096,
    })
    port = nbdkit.allocate_port(10900)
    server = subprocess.Popen(
        ["nbdkit", "--foreground", "--exit-with-parent", "--readonly",
         "--ipaddr", "127.0.0.1", "--port", str(port), "file", str(source)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        url = f"nbd://127.0.0.1:{port}"
        for _ in range(50):
            if subprocess.run(["qemu-img", "info", "-f", "raw", url],
                              capture_output=True).returncode == 0:
                break
            time.sleep(0.1)
        image = tmp_path / "image.raw"
        subprocess.run(["qemu-img", "convert", "-p", "-f", "raw", "-O", "raw",
                        "-S", "4k", url, str(image)], check=True, capture_output=True)
        regions = nbdkit.export_data_regions(url)
    finally:
        server.terminate()
        server.wait(timeout=10)

    assert regions, "the export reported no data at all"
    assert sum(end - start for start, end in regions) < 256 * MIB
    assert engine_stub()._digest_hint(SimpleNamespace(key="2000"), image, regions) == regions
    assert digest(image, regions) == digest(image, [(0, 256 * MIB)]) == digest(source)
