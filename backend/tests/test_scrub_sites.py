"""The sites' own sweep: every stored run re-read on the agent, the result to the manager.

The manager cannot see an agent's repository and a verify job checks only the
newest run, so each agent sweeps its own repository on a timer and its report
says what it found. What is pinned here: every kind of run is checked the way
it was written, a computer's older runs (one LUN, rewritten by each capture) are
not reported as damage, a damaged byte is, the sweep waits for a running job,
and the manager turns the report into a problem — or into "unknown", never into
a false "fine".
"""

from __future__ import annotations

import importlib.util
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from vmbackup import digest, health, holes
from vmbackup.dockercapture import combined_digest

AGENT_DIR = Path(__file__).resolve().parent.parent.parent / "deploy" / "agent"


def jobs():
    spec = importlib.util.spec_from_file_location("vmbackup_site_jobs_scrub", AGENT_DIR / "site-jobs.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def a_single_image_run(root: Path, vm: str, run: str, data: bytes, *, created: str,
                       image_path: str = "", source: str = "push") -> Path:
    run_dir = root / "repository" / vm / run
    run_dir.mkdir(parents=True)
    image = Path(image_path) if image_path else run_dir / f"{vm}.raw"
    image.parent.mkdir(parents=True, exist_ok=True)
    image.write_bytes(data)
    collector = holes.RunCollector()
    sha = digest.sparse_digest(str(image), on_block=collector)
    holes.write_map(image, collector.runs)
    # A computer's run names its LUN the way the agent does: ../../../luns/<NAME>.img
    name = str(Path("../../..") / image.relative_to(root)) if image_path else image.name
    (run_dir / "manifest.json").write_text(json.dumps({
        "vm": vm, "created_utc": created, "source": source, "sha256": sha,
        "hash_kind": digest.DIGEST_KIND_SPARSE,
        "disks": [{"key": "lun" if image_path else "scsi0", "image": name}]}))
    return image


def a_multi_file_run(root: Path, vm: str, run: str, disks: dict) -> list:
    """A libvirt run: a digest per disk, and the run's is the digest of those."""
    run_dir = root / "repository" / vm / run
    run_dir.mkdir(parents=True)
    entries, images = [], []
    for key, data in disks.items():
        image = run_dir / f"{vm}-{key}.raw"
        image.write_bytes(data)
        images.append(image)
        entries.append({"key": key, "image": image.name, "hash_kind": digest.DIGEST_KIND_FILE,
                        "sha256": digest.digest_for_kind(image, digest.DIGEST_KIND_FILE)})
    (run_dir / "manifest.json").write_text(json.dumps({
        "vm": vm, "created_utc": "2026-10-06T06:00:00Z", "source": "libvirt",
        "sha256": combined_digest(entries), "disks": entries}))
    return images


def a_repository(root: Path):
    raw = {"images": a_multi_file_run(root, "web01", "20261006T060000Z-bbbb",
                                      {"vda": b"a" * 16384, "vdb": b"b" * 8192})}
    single = a_single_image_run(root, "app01", "20261006T230000Z-aaaa", b"r" * 8192,
                                created="2026-10-06T23:00:00Z")
    lun = str(root / "luns" / "PC.img")
    a_single_image_run(root, "PC", "20261004T125022Z-old1", b"old" * 4000,
                       created="2026-10-04T12:50:22Z", image_path=lun, source="wbadmin-iscsi")
    # The next capture rewrites the same LUN: the older run's digest no longer
    # describes it, and that is how a computer's runs are meant to be.
    import shutil
    shutil.rmtree(root / "repository" / "PC" / "20261004T125022Z-old1")
    a_single_image_run(root, "PC", "20261004T125022Z-old1", b"old" * 4000,
                       created="2026-10-04T12:50:22Z", image_path=lun, source="wbadmin-iscsi")
    a_single_image_run(root, "PC", "20261007T060000Z-new1", b"new" * 4000,
                       created="2026-10-07T06:00:00Z", image_path=lun, source="wbadmin-iscsi")
    return raw, single


def sweep(tmp_path: Path, module=None):
    module = module or jobs()
    args = SimpleNamespace(state=str(tmp_path / "state"), root=str(tmp_path))
    return module.scrub_repository(args), module


def test_every_kind_of_run_is_checked_and_a_computer_only_by_its_newest(tmp_path):
    a_repository(tmp_path)

    record, _ = sweep(tmp_path)

    assert record["state"] == "done", record
    assert record["runs"] == 3 and record["ok"] == 3 and record["bad"] == 0, record
    saved = json.loads((tmp_path / "state" / "scrub.json").read_text())
    assert saved == record


def test_a_damaged_byte_is_found_and_named(tmp_path):
    _raw, single = a_repository(tmp_path)
    with open(single, "r+b") as handle:
        handle.seek(10)
        handle.write(b"X")

    record, _ = sweep(tmp_path)

    assert record["bad"] == 1 and record["ok"] == 2
    problem = record["problems"][0]
    assert problem["vm"] == "app01" and "app01.raw" in problem["detail"]


def test_a_damaged_raw_disk_of_a_multi_file_run_is_found(tmp_path):
    raw, _ = a_repository(tmp_path)
    with open(raw["images"][0], "r+b") as handle:
        handle.seek(100)
        handle.write(b"Z")

    record, _ = sweep(tmp_path)

    assert record["bad"] == 1 and record["problems"][0]["vm"] == "web01"


def a_vsphere_run(root: Path, vm: str, run: str, data: bytes) -> Path:
    """The shape a vSphere agent files: a digest per disk, and the run's is the disk's."""
    run_dir = root / "repository" / vm / run
    run_dir.mkdir(parents=True)
    image = run_dir / f"{vm}-{run}-disk2000.raw"
    image.write_bytes(data)
    collector = holes.RunCollector()
    sha = digest.digest_for_kind(image, digest.DIGEST_KIND_BLAKE2B)
    digest.sparse_digest(str(image), on_block=collector)
    holes.write_map(image, collector.runs)
    (run_dir / "manifest.json").write_text(json.dumps({
        "vm": vm, "created_utc": "2026-10-06T06:00:00Z", "source": "vddk", "sha256": sha,
        "hash_kind": digest.DIGEST_KIND_BLAKE2B,
        "disks": [{"key": "2000", "image": image.name, "sha256": sha,
                   "hash_kind": digest.DIGEST_KIND_BLAKE2B}]}))
    return image


def test_a_vsphere_run_is_checked_by_its_disk_not_the_multi_file_rule(tmp_path):
    """Measured on a vSphere site: the multi-file rule reported every vSphere run."""
    image = a_vsphere_run(tmp_path, "db01", "20261004T060013Z", b"v" * 65536)

    record, module = sweep(tmp_path)
    assert record["ok"] == 1 and record["bad"] == 0, record

    with open(image, "r+b") as handle:
        handle.write(b"X")
    record, _ = sweep(tmp_path, module)
    assert record["bad"] == 1 and "disk2000.raw" in record["problems"][0]["detail"]


def test_an_unreachable_repository_is_a_failed_sweep_not_a_clean_one(tmp_path):
    record, _ = sweep(tmp_path / "nowhere")

    assert record["state"] == "failed" and record["runs"] == 0
    assert "not reachable" in record["problems"][0]["detail"]


def test_the_sweep_waits_for_a_running_job(tmp_path):
    a_repository(tmp_path)
    module = jobs()
    state = tmp_path / "state"
    finished = {}

    def run_sweep():
        finished["record"] = module.scrub_repository(
            SimpleNamespace(state=str(state), root=str(tmp_path)))
        finished["at"] = time.monotonic()

    with module.work_lock(state):
        worker = threading.Thread(target=run_sweep)
        worker.start()
        time.sleep(0.5)
        assert "record" not in finished, "the sweep must not read while a job holds the lock"
        released = time.monotonic()
    worker.join(30)
    assert finished["record"]["ok"] == 3 and finished["at"] >= released


# ---------------------------------------------------------------------------
# the manager's side
# ---------------------------------------------------------------------------


def payload(scrub) -> str:
    return json.dumps({"scrub": scrub})


def test_a_report_without_a_sweep_is_unknown_not_fine():
    assert health.site_scrub(json.dumps({})) is None
    assert health.scrub_problem(None) == ""


def test_damage_is_a_problem_naming_the_first_run():
    scrub = health.site_scrub(payload({"state": "done", "finished_utc": "2026-10-07T12:40:00Z",
                                       "runs": 9, "ok": 8, "bad": 1,
                                       "problems": [{"vm": "w11", "run": "r1", "detail": "x.raw: corrupt"}]}))

    text = health.scrub_problem(scrub, now_epoch=time.time())

    assert text.startswith("1 stored run(s) no longer match") and "w11/r1" in text


def test_an_old_sweep_is_a_problem_and_a_recent_one_is_not():
    from datetime import datetime, timezone

    now = datetime(2026, 10, 10, 12, 0, tzinfo=timezone.utc).timestamp()
    recent = health.site_scrub(payload({"state": "done", "finished_utc": "2026-10-09T12:40:00Z", "runs": 3, "ok": 3}))
    old = health.site_scrub(payload({"state": "done", "finished_utc": "2026-10-07T12:40:00Z", "runs": 3, "ok": 3}))

    assert health.scrub_problem(recent, now_epoch=now) == ""
    assert "no sweep has completed for" in health.scrub_problem(old, now_epoch=now)


def test_a_failed_sweep_says_why():
    scrub = health.site_scrub(payload({"state": "failed", "problems": [{"detail": "/mnt/x/repository is not reachable"}]}))

    assert "not reachable" in health.scrub_problem(scrub)


def test_a_scrub_problem_reaches_the_alerts_and_digest():
    state = {"sites": [{"name": "SITE-A", "admitted": True, "reported": True,
                        "scrub_problem": "1 stored run(s) no longer match what was written"}]}

    problems = health.site_problems(state, today="2026-10-07")

    assert problems == [{"site": "SITE-A", "kind": "scrub", "key": "2026-10-07",
                         "text": "reports a backup integrity problem: 1 stored run(s) no longer match what was written"}]
