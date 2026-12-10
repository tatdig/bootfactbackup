"""The restore workstation's chain view equals a restore of the same chain.

The view decides which layer of a chain supplies each byte. A restore decides
the same thing (restore.copy_extents): the full, then each delta's *declared*
changes copied verbatim, zeros included. If the two ever disagree, a person
browsing a backup sees a disk no restore would give them - so the main test
rebuilds a chain with the restore's own function and compares every byte.

Until 2026-10-19 both the view and this test followed `qemu-img convert -S 4k
-n --target-is-zero`, which skips a block a delta changed *to* zeros; the VMware
boot check wrote chains that way and dc-kvm.lab_'s copies came up corrupt.
"""

import importlib.util
import random
from types import SimpleNamespace
from pathlib import Path

import pytest

VIEW = Path(__file__).resolve().parent.parent.parent / "deploy" / "restore-workstation" / "vmbackup-chainview.py"
BLOCK = 4096
SIZE = 8 * 1024 * 1024


@pytest.fixture(scope="module")
def cv():
    spec = importlib.util.spec_from_file_location("vmbackup_chainview", VIEW)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_layer(path: Path, blocks: dict, *, size: int = SIZE) -> None:
    """A sparse raw image holding ``blocks`` {block number: 4 KiB of bytes}."""
    with open(path, "wb") as stream:
        stream.truncate(size)
        for number, data in blocks.items():
            stream.seek(number * BLOCK)
            stream.write(data)


def write_map(path: Path, blocks: dict, *, size: int = SIZE, grid: int = 64 * 1024) -> None:
    """A map on the 64 KiB grid the agents record: a superset of the data."""
    cells = sorted({(n * BLOCK) // grid for n in blocks})
    runs = []
    for cell in cells:
        start, end = cell * grid, min(cell * grid + grid, size)
        if runs and runs[-1][1] == start:
            runs[-1] = (runs[-1][0], end)
        else:
            runs.append((start, end))
    lines = [f"# vmbackup-extents v1 size={size} allocated=0 runs={len(runs)} "
             f"covered={sum(e - s for s, e in runs)}"] + [f"{s} {e - s}" for s, e in runs]
    Path(str(path) + ".extents").write_text("\n".join(lines) + "\n", encoding="utf-8")


def random_blocks(rng: random.Random, count: int, *, partial_zero: bool = True) -> dict:
    blocks = {}
    for number in rng.sample(range(SIZE // BLOCK), count):
        data = bytearray(rng.randbytes(BLOCK))
        if partial_zero and rng.random() < 0.3:
            cut = rng.randrange(1, BLOCK // 512) * 512
            data[:cut] = bytes(cut)          # a block that is partly zero is still data
        blocks[number] = bytes(data)
    return blocks


def write_changes(path: Path, blocks) -> Path:
    """A delta's changed-block list, "offset length" per line, as the agents write it."""
    changes = Path(str(path) + ".changes.txt")
    changes.write_text("".join(f"{n * BLOCK} {BLOCK}\n" for n in sorted(blocks)), encoding="utf-8")
    return changes


def replay(layers, changes, target: Path) -> bytes:
    """What a restore writes (restore.copy_extents, the real function): the full,
    then each delta's declared changes verbatim."""
    from vmbackup.restore import copy_extents

    with open(target, "wb") as stream:
        stream.truncate(SIZE)
        stream.seek(0)
        stream.write(Path(layers[0]).read_bytes())
        for layer, listed in zip(layers[1:], changes[1:]):
            extents = [tuple(int(x) for x in line.split()) for line in Path(listed).read_text().splitlines()]
            copy_extents(Path(layer), stream, extents)
    return target.read_bytes()


def a_chain(tmp_path, rng, *, maps=(True, False, True, True)):
    """A full and three deltas; later deltas overwrite blocks earlier ones wrote,
    and some change blocks *to* zeros (declared, holding nothing)."""
    layers, changes, history = [], [], {}
    for index, with_map in enumerate(maps):
        blocks = random_blocks(rng, 300 if index == 0 else 60)
        # Overwrite some blocks an older layer holds, so "newest wins" is exercised.
        for number in rng.sample(sorted(history), min(20, len(history))):
            blocks[number] = rng.randbytes(BLOCK)
        zeroed = rng.sample(sorted(history), min(10, len(history))) if index else []
        path = tmp_path / f"layer{index}.raw"
        write_layer(path, blocks)
        if with_map:
            write_map(path, blocks)
        layers.append(path)
        changes.append(None if index == 0 else write_changes(path, set(blocks) | set(zeroed)))
        history.update(blocks)
        for number in zeroed:
            history[number] = bytes(BLOCK)
    return layers, changes


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_the_view_is_byte_for_byte_what_a_restore_writes(cv, tmp_path, seed):
    rng = random.Random(seed)
    layers, changes = a_chain(tmp_path, rng)
    restored = replay(layers, changes, tmp_path / "restored.raw")

    chain = cv.Chain([str(p) for p in layers], SIZE, [str(c) if c else None for c in changes])

    assert chain.read(0, SIZE) == restored
    for _ in range(200):                      # and any read, aligned or not
        offset = rng.randrange(SIZE)
        count = rng.randrange(1, min(300_000, SIZE - offset) + 1)
        assert chain.read(offset, count) == restored[offset:offset + count], (offset, count)


def test_a_delta_that_zeroed_a_block_shows_zeros_as_a_restore_writes(cv, tmp_path):
    """P23 (dc-kvm.lab_, 2026-10-19): a block changed *to* zeros is zeros, not the
    older data; the old rule showed "A" here."""
    full, delta = tmp_path / "full.raw", tmp_path / "delta.raw"
    write_layer(full, {5: b"A" * BLOCK, 7: b"K" * BLOCK})
    write_layer(delta, {6: b"B" * BLOCK})
    listed = write_changes(delta, {5, 6})
    restored = replay([full, delta], [None, listed], tmp_path / "restored.raw")

    view = cv.Chain([str(full), str(delta)], SIZE, [None, str(listed)]).read(5 * BLOCK, 3 * BLOCK)

    assert view == restored[5 * BLOCK:8 * BLOCK] == bytes(BLOCK) + b"B" * BLOCK + b"K" * BLOCK


def test_a_delta_without_its_changed_block_list_is_refused(cv, tmp_path):
    full, delta = tmp_path / "full.raw", tmp_path / "delta.raw"
    write_layer(full, {})
    write_layer(delta, {})
    with pytest.raises(ValueError, match="no changed-block list"):
        cv.Chain([str(full), str(delta)], SIZE)


def test_a_map_for_another_size_is_ignored_for_the_filesystem(cv, tmp_path):
    image = tmp_path / "layer.raw"
    write_layer(image, {3: b"C" * BLOCK})
    write_map(image, {3: b""}, size=SIZE * 2)

    layer = cv.Layer(str(image), SIZE, full=True)

    assert layer.source == "filesystem"
    assert cv.Chain([str(image)], SIZE).read(3 * BLOCK, BLOCK) == b"C" * BLOCK


def test_a_map_whose_body_was_cut_short_is_not_trusted(cv, tmp_path):
    image = tmp_path / "layer.raw"
    write_layer(image, {3: b"C" * BLOCK, 900: b"D" * BLOCK})
    write_map(image, {3: b"", 900: b""})
    sidecar = Path(str(image) + ".extents")
    sidecar.write_text("\n".join(sidecar.read_text().splitlines()[:-1]) + "\n")

    layer = cv.Layer(str(image), SIZE, full=True)

    assert layer.source == "filesystem"
    assert cv.Chain([str(image)], SIZE).read(900 * BLOCK, BLOCK) == b"D" * BLOCK


def test_a_valid_map_is_used(cv, tmp_path):
    image = tmp_path / "layer.raw"
    write_layer(image, {3: b"C" * BLOCK})
    write_map(image, {3: b""})

    assert cv.Layer(str(image), SIZE, full=True).source == "map"


def test_a_layer_of_another_size_is_refused(cv, tmp_path):
    full, delta = tmp_path / "full.raw", tmp_path / "delta.raw"
    write_layer(full, {})
    write_layer(delta, {}, size=SIZE // 2)

    with pytest.raises(ValueError, match="bytes"):
        cv.Chain([str(full), str(delta)], SIZE)


def test_reading_past_the_end_is_refused(cv, tmp_path):
    image = tmp_path / "layer.raw"
    write_layer(image, {})

    with pytest.raises(ValueError):
        cv.Chain([str(image)], SIZE).read(SIZE - 10, 20)


# --------------------------------------------------------------------------- vmbackup-browse


BROWSE = VIEW.with_name("vmbackup-browse")


@pytest.fixture(scope="module")
def browse():
    import importlib.machinery

    loader = importlib.machinery.SourceFileLoader("vmbackup_browse", str(BROWSE))
    spec = importlib.util.spec_from_loader("vmbackup_browse", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def a_run(vm_dir: Path, run: str, image: str, parent=None) -> Path:
    import json

    directory = vm_dir / run
    directory.mkdir(parents=True)
    (directory / image).write_bytes(b"")
    disk = {"key": "2000", "image": image, "parent_image": parent, "size_bytes": 0}
    (directory / "manifest.json").write_text(json.dumps({"disks": [disk]}), encoding="utf-8")
    return directory


def test_a_full_is_a_chain_of_one(browse, tmp_path):
    run = a_run(tmp_path / "w11", "20261004T060128Z", "w11-04.raw")

    assert browse.disk_chain(run, {"image": "w11-04.raw"}) == [run / "w11-04.raw"]


def test_an_incremental_is_followed_back_to_its_full(browse, tmp_path):
    vm = tmp_path / "w11"
    full = a_run(vm, "20261004T060128Z", "w11-04.raw")
    first = a_run(vm, "20261005T061424Z", "w11-05.raw", "w11-04.raw")
    newest = a_run(vm, "20261006T061613Z", "w11-06.raw", "w11-05.raw")
    a_run(vm, "20261003T165358Z", "w11-03.raw")          # an older full, not in this chain

    chain = browse.disk_chain(newest, {"image": "w11-06.raw", "parent_image": "w11-05.raw"})

    assert chain == [full / "w11-04.raw", first / "w11-05.raw", newest / "w11-06.raw"]


def test_a_chain_with_a_missing_link_is_refused(browse, tmp_path, capsys):
    vm = tmp_path / "w11"
    newest = a_run(vm, "20261006T061613Z", "w11-06.raw", "w11-05.raw")   # w11-05 is gone

    with pytest.raises(SystemExit):
        browse.disk_chain(newest, {"image": "w11-06.raw", "parent_image": "w11-05.raw"})
    assert "w11-05.raw" in capsys.readouterr().err


@pytest.mark.parametrize("listed", ["extents-disk2000.txt", "changes-2000.txt"])
def test_each_delta_is_served_with_its_changed_block_list(browse, tmp_path, listed, monkeypatch):
    vm = tmp_path / "w11"
    a_run(vm, "20261004T060128Z", "w11-04.raw")
    delta = a_run(vm, "20261005T061424Z", "w11-05.raw", "w11-04.raw")
    (delta / listed).write_text("0 4096\n")
    assert browse.change_list(delta / "w11-05.raw") == delta / listed

    seen = []
    monkeypatch.setattr(browse, "CHAINVIEW", tmp_path / "w11" / "20261004T060128Z" / "w11-04.raw")
    monkeypatch.setattr(browse, "STATE", tmp_path / "state")
    monkeypatch.setattr(browse.subprocess, "run",
                        lambda command, **k: seen.append(command) or SimpleNamespace(returncode=1, stderr="stop", stdout=""))
    with pytest.raises(SystemExit):
        browse.serve_chain([vm / "20261004T060128Z" / "w11-04.raw", delta / "w11-05.raw"], 4096, "n", [])
    args = seen[0]
    assert args[args.index(f"layer={delta / 'w11-05.raw'}") + 1] == f"changes={delta / listed}"


def test_a_delta_with_no_list_is_not_opened(browse, tmp_path, capsys):
    vm = tmp_path / "w11"
    a_run(vm, "20261004T060128Z", "w11-04.raw")
    delta = a_run(vm, "20261005T061424Z", "w11-05.raw", "w11-04.raw")
    with pytest.raises(SystemExit):
        browse.change_list(delta / "w11-05.raw")
    assert "no changed-block list" in capsys.readouterr().err
