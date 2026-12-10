"""Offsite copies (vmbackup.offsite; G1): packing, the envelope, copying a chain.

A fake bucket stands in for B2 and a throwaway RSA key for the secrets
certificate; openssl and zstd are the real commands the agents use.
"""

import hashlib
import io
import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from vmbackup import offsite, s3lite
from vmbackup.digest import DIGEST_KIND_BLAKE2B, digest_for_kind
from vmbackup.transfer import chain_sha256

R1, R2, R3 = "20261018T010000Z", "20261019T010000Z", "20261020T010000Z"

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")


@pytest.fixture(scope="module")
def keys(tmp_path_factory):
    d = tmp_path_factory.mktemp("keys")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:3072", "-nodes", "-subj", "/CN=test",
                    "-keyout", str(d / "k.pem"), "-out", str(d / "c.pem"), "-days", "2"],
                   check=True, capture_output=True)
    return (d / "c.pem").read_text(), str(d / "k.pem")


class FakeS3:
    def __init__(self):
        self.objects = {}
        self.locks = {}

    def put(self, key, body, *, retain_until=None, content_type=""):
        self.objects[key] = bytes(body)
        self.locks[key] = retain_until
        return hashlib.md5(body).hexdigest()

    def multipart(self, key, parts, *, parallel=4, retain_until=None, on_part=None):
        parts = list(parts)
        assert all(len(p) >= 5 << 20 for p in parts[:-1]) or len(parts) == 1
        self.objects[key] = b"".join(parts)
        self.locks[key] = retain_until
        return "etag-" + str(len(parts))

    def get(self, key, *, byte_range=None):
        data = self.objects[key]
        return data if byte_range is None else data[byte_range[0]:byte_range[1] + 1]

    def head(self, key):
        return {"content-length": str(len(self.objects[key]))} if key in self.objects else None

    download = s3lite.S3.download

    def list(self, prefix):
        return [{"key": k, "size": str(len(v)), "etag": ""} for k, v in sorted(self.objects.items())
                if k.startswith(prefix)]


def sparse(path: Path, size: int, writes) -> bytes:
    with open(path, "wb") as f:
        f.truncate(size)
        for offset, data in writes:
            f.seek(offset)
            f.write(data)
    return path.read_bytes()


def test_a_packed_image_comes_back_with_its_holes(tmp_path):
    original = sparse(tmp_path / "d.raw", 64 << 20, [(1 << 20, os.urandom(300000)), (40 << 20, b"x" * 8192)])
    stream = b"".join(offsite.pack(tmp_path / "d.raw"))
    assert len(stream) < 1 << 20                        # the holes are not in it
    written = offsite.unpack(io.BytesIO(stream), tmp_path / "back.raw")
    assert (tmp_path / "back.raw").read_bytes() == original and written < 1 << 20
    assert os.stat(tmp_path / "back.raw").st_blocks * 512 < 4 << 20   # sparse again


@pytest.mark.parametrize("compression", ["zstd", "zlib"])
def test_the_envelope_round_trips_and_the_writer_cannot_read_it(tmp_path, keys, monkeypatch, compression):
    if compression == "zlib":
        monkeypatch.setattr(offsite, "_compressor", lambda: None)
    elif shutil.which("zstd") is None:
        pytest.skip("no zstd")
    cert, private = keys
    plain = os.urandom(3 << 20) + bytes(9 << 20)          # some data, then zeros
    stats = {}
    parts = list(offsite.sealed_parts(iter([plain[:5 << 20], plain[5 << 20:]]), cert,
                                      part_size=5 << 20, stats=stats))
    assert all(len(p) == 5 << 20 for p in parts[:-1])
    sealed = b"".join(parts)
    assert stats["plain_sha256"] == hashlib.sha256(plain).hexdigest() and stats["compression"] == compression
    assert plain[:4096] not in sealed and len(sealed) < len(plain)
    out = io.BytesIO()
    digest = offsite.open_sealed(io.BytesIO(sealed), private, out, compression=compression)
    assert digest == stats["plain_sha256"] and out.getvalue() == plain


def test_an_altered_or_cut_object_is_refused(keys):
    cert, private = keys
    sealed = bytearray(b"".join(offsite.sealed_parts(iter([os.urandom(100000)]), cert)))
    altered = bytes(sealed[:700]) + bytes([sealed[700] ^ 1]) + bytes(sealed[701:])
    for bad in (altered, bytes(sealed[:-5])):
        with pytest.raises(offsite.OffsiteError, match="authenticate"):
            offsite.open_sealed(io.BytesIO(bad), private, io.BytesIO(), compression="zstd")


def a_run(root: Path, name: str, created: str, image_bytes: bytes, parent: str = "",
          chain_of=()) -> Path:
    run = root / "repository" / "vm1" / name
    run.mkdir(parents=True)
    image = f"vm1-scsi0-{name}.raw"
    sparse(run / image, 16 << 20, [(0, image_bytes)])
    digest = digest_for_kind(run / image, DIGEST_KIND_BLAKE2B)
    disk = {"key": "scsi0", "image": image, "format": "raw", "size": 16 << 20,
            "sha256": digest, "hash_kind": DIGEST_KIND_BLAKE2B}
    chain = list(chain_of)
    if parent:
        disk["parent_image"] = parent
        (run / "changes-scsi0.txt").write_text(f"0 {len(image_bytes)}\n")
    (run / "manifest.json").write_text(json.dumps({
        "vm": "vm1", "created_utc": created, "sha256": digest, "disks": [disk],
        "backup_type": "incremental" if parent else "full",
        "chain": [n for n, _ in chain] + [image], "chain_sha256": chain_sha256([d for _, d in chain] + [digest])}))
    return run


def test_a_chain_is_copied_once_locked_and_restored_exactly(tmp_path, keys):
    cert, private = keys
    root = tmp_path / "repo"
    full = a_run(root, R1, "2026-10-18T01:00:00Z", os.urandom(200000))
    inc = a_run(root, R2, "2026-10-19T01:00:00Z", os.urandom(4096),
                parent=json.loads((full / "manifest.json").read_text())["disks"][0]["image"])
    s3 = FakeS3()

    first = offsite.copy_vm(s3, root, "vm1", site="ACME-TEST", recipient_pem=cert)
    assert first["copied"] == [R1, R2] and first["newest"] == R2
    again = offsite.copy_vm(s3, root, "vm1", site="ACME-TEST", recipient_pem=cert)
    assert again["copied"] == [] and again["already"] == [R1, R2]
    assert all(lock is not None for lock in s3.locks.values())
    index = json.loads(s3.objects[f"ACME-TEST/vm1/{R2}/index.json"])
    assert {o["kind"] for o in index["objects"]} == {"image", "files"}

    restored = tmp_path / "back"
    offsite.restore_run(s3, "ACME-TEST", "vm1", R2, restored, private)
    for name in os.listdir(inc):
        assert (restored / name).read_bytes() == (inc / name).read_bytes(), name


def test_a_docker_projects_large_archives_are_streamed_and_sent_in_parts(tmp_path, keys):
    cert, private = keys
    run = tmp_path / "repo" / "repository" / "docker-app" / R1
    run.mkdir(parents=True)
    (run / "manifest.json").write_text(json.dumps({"created_utc": "2026-10-18T01:00:00Z", "disks": []}))
    archive = os.urandom(70 << 20)                      # beyond one 64 MiB part, incompressible
    (run / "volume-data.tar.zst").write_bytes(archive)
    assert max(len(piece) for piece in offsite.small_files(run)) <= 4 << 20   # never held whole

    s3 = FakeS3()
    offsite.copy_vm(s3, tmp_path / "repo", "docker-app", site="ACME-TEST", recipient_pem=cert)
    index = json.loads(s3.objects[f"ACME-TEST/docker-app/{R1}/index.json"])
    files = [o for o in index["objects"] if o["kind"] == "files"]
    assert files[0]["etag"] == "etag-2" and files[0]["plain_bytes"] > len(archive)

    restored = tmp_path / "back"
    offsite.restore_run(s3, "ACME-TEST", "docker-app", R1, restored, private)
    assert (restored / "volume-data.tar.zst").read_bytes() == archive


def test_a_small_stream_is_one_put(keys):
    s3 = FakeS3()
    etag = offsite.upload(s3, "k", offsite.sealed_parts(iter([b"small"]), keys[0]))
    assert etag == hashlib.md5(s3.objects["k"]).hexdigest()


def test_nothing_is_copied_for_a_vm_without_runs(tmp_path, keys):
    assert offsite.copy_vm(FakeS3(), tmp_path, "nobody", site="S", recipient_pem=keys[0])["copied"] == []


def test_the_job_carries_the_bucket_and_the_certificate_not_the_key(tmp_path, keys):
    cert, _ = keys
    (tmp_path / "c.pem").write_text(cert)
    config = tmp_path / "config.yaml"
    config.write_text(f"offsite:\n  endpoint: https://s3.us-east-005.backblazeb2.com\n  bucket: b\n"
                      f"  recipient: {tmp_path / 'c.pem'}\n  sites: [ACME-VMWARE]\n")
    params = offsite.job_params(str(config), "ACME-VMWARE")
    assert params["bucket"] == "b" and params["prefix"] == "ACME-VMWARE" and params["lock_days"] == 30
    assert "BEGIN CERTIFICATE" in params["recipient"] and "SECRET" not in json.dumps(params)
    with pytest.raises(ValueError, match="not in offsite.sites"):
        offsite.job_params(str(config), "ACME-DESK")
    from vmbackup.protocol import build_job
    build_job(job_id="j", agent="ACME-VMWARE", kind="offsite", params=params, manager="m")   # accepted


def test_an_offsite_job_may_name_no_vm_but_needs_a_bucket():
    from vmbackup.protocol import build_job, job_problem

    good = build_job(job_id="j1", agent="A", kind="offsite", manager="m",
                     params={"endpoint": "https://s3.x.example", "bucket": "b"})
    assert job_problem(good, agent="A") is None
    bad = build_job(job_id="j2", agent="A", kind="offsite", manager="m", params={"bucket": "b"})
    assert "endpoint" in (job_problem(bad, agent="A") or "")


def test_zstd_uses_the_cpus_there_are(monkeypatch):
    monkeypatch.setattr(offsite.shutil, "which", lambda name: "/usr/bin/zstd")
    monkeypatch.setattr(offsite, "_cpus", lambda: 2)
    assert offsite._compressor()[2:4] == ["-1", "-T2"]
    monkeypatch.setattr(offsite, "_cpus", lambda: 8)
    assert offsite._compressor()[2:4] == ["-3", "-T8"]


def test_the_nightly_job_goes_once_a_day_after_its_time(tmp_path, keys, monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from vmbackup import dispatch as dispatch_module, lifecycle
    from vmbackup.config import SiteConfig
    from vmbackup.db import Database
    from vmbackup.util import utcnow_iso

    cert, _ = keys
    (tmp_path / "c.pem").write_text(cert)
    path = tmp_path / "config.yaml"
    path.write_text(f"offsite:\n  endpoint: https://s3.us-east-005.backblazeb2.com\n  bucket: b\n"
                    f"  recipient: {tmp_path / 'c.pem'}\n  time_of_day: '06:00'\n  timezone: UTC\n"
                    f"  sites: [A, F, N]\n")
    sites = {n: SiteConfig(name=n, host="h", user="u", id_file="k") for n in ("A", "F", "N", "Z")}
    config = SimpleNamespace(path=str(path), sites=sites)
    database = Database(str(tmp_path / "m.db"))
    for name, kinds in (("A", ["offsite"]), ("F", ["offsite"]), ("N", ["capture"]), ("Z", ["offsite"])):
        database.record_site_report(name, {"site": name, "generated_utc": utcnow_iso(), "vms": 0, "runs": 0,
                                           "capabilities": {"job_kinds": kinds}})
    monkeypatch.setattr(lifecycle, "declared", lambda db: {"F": "frozen"})
    monkeypatch.setattr(dispatch_module, "deliver", lambda *a, **k: {"accepted": True, "queued_utc": utcnow_iso()})
    day = lambda h, m=0: datetime(2026, 10, 19, h, m, tzinfo=timezone.utc)  # noqa: E731

    from vmbackup import protocol

    def at(moment):
        # The dispatcher stamps the job with the clock; the test's clock is the day.
        monkeypatch.setattr(protocol, "utcnow_iso", lambda: moment.strftime("%Y-%m-%dT%H:%M:%SZ"))
        return moment

    assert offsite.send_due(config, database, at(day(5, 59))) == []      # not yet
    first = offsite.send_due(config, database, at(day(6, 1)))
    assert len(first) == 1                                               # A only: F frozen, N no key, Z not listed
    row = database.get_dispatch(first[0])
    assert row["agent"] == "A" and row["kind"] == "offsite"
    assert offsite.send_due(config, database, at(day(9))) == []          # once a day
    assert len(offsite.send_due(config, database, at(datetime(2026, 10, 20, 6, 5, tzinfo=timezone.utc)))) == 1


def a_copied_chain(tmp_path, keys, site="ACME-TEST"):
    """Three runs of vm1 (a full, two incrementals) copied to a fake bucket."""
    cert, _ = keys
    root = tmp_path / "repo"
    full = a_run(root, R1, "2026-10-18T01:00:00Z", os.urandom(300000))
    m1 = json.loads((full / "manifest.json").read_text())["disks"][0]
    inc = a_run(root, R2, "2026-10-19T01:00:00Z", os.urandom(4096), parent=m1["image"],
                chain_of=[(m1["image"], m1["sha256"])])
    m2 = json.loads((inc / "manifest.json").read_text())["disks"][0]
    a_run(root, R3, "2026-10-20T01:00:00Z", os.urandom(4096), parent=m2["image"],
          chain_of=[(m1["image"], m1["sha256"]), (m2["image"], m2["sha256"])])
    s3 = FakeS3()
    offsite.copy_vm(s3, root, "vm1", site=site, recipient_pem=cert)
    return s3, root


def test_a_run_is_fetched_with_its_chain_and_checked_against_its_manifests(tmp_path, keys):
    s3, root = a_copied_chain(tmp_path, keys)
    indexes = offsite.bucket_runs(s3, "ACME-TEST", "vm1")
    out = tmp_path / "fetched"
    out.mkdir()

    def manifest(run):
        if not (out / run).is_dir():
            offsite.restore_run(s3, "ACME-TEST", "vm1", run, out / run, keys[1], index=indexes[run])
        return json.loads((out / run / "manifest.json").read_text())

    assert offsite.chain_runs(indexes, R2, manifest) == [R1, R2]      # not R3: newer than asked
    assert not (out / R3).exists()
    results = offsite.verify_runs({R1: out / R1, R2: out / R2})
    assert [r["ok"] for r in results] == [True, True] and results[1]["chain_ok"] is True
    image = results[1]["disks"][0]["image"]
    assert (out / R2 / image).read_bytes() == (root / "repository" / "vm1" / R2 / image).read_bytes()
    with open(out / R1 / results[0]["disks"][0]["image"], "r+b") as f:     # a flipped byte
        f.seek(10)
        b = f.read(1)
        f.seek(10)
        f.write(bytes([b[0] ^ 1]))
    again = offsite.verify_runs({R1: out / R1, R2: out / R2})
    assert again[0]["ok"] is False and again[1]["chain_ok"] is False


def test_a_missing_link_is_refused(tmp_path, keys):
    s3, _ = a_copied_chain(tmp_path, keys)
    indexes = offsite.bucket_runs(s3, "ACME-TEST", "vm1")
    del indexes[R1]
    out = tmp_path / "fetched"
    out.mkdir()

    def manifest(run):
        offsite.restore_run(s3, "ACME-TEST", "vm1", run, out / run, keys[1], index=indexes[run])
        return json.loads((out / run / "manifest.json").read_text())

    with pytest.raises(offsite.OffsiteError, match="in no copied run"):
        offsite.chain_runs(indexes, R2, manifest)


@pytest.mark.parametrize("change", ["traversal", "manifest", "digest", "run"])
def test_a_bad_run_is_refused_and_leaves_nothing(tmp_path, keys, change):
    s3, _ = a_copied_chain(tmp_path, keys)
    index = json.loads(s3.objects[f"ACME-TEST/vm1/{R1}/index.json"])
    run = R1
    image = next(o for o in index["objects"] if o["kind"] == "image")
    if change == "traversal":
        image["name"] = "../../escape.raw"
    elif change == "digest":
        image["plain_sha256"] = "0" * 64
    elif change == "run":
        run = "../" + R1
    else:
        # A manifest naming a file outside its run, sealed like a real one.
        import tarfile as tf
        buf = io.BytesIO()
        body = json.dumps({"disks": [{"image": image["name"], "parent_image": "../../etc/shadow"}]}).encode()
        with tf.open(fileobj=buf, mode="w") as tar:
            info = tf.TarInfo("manifest.json")
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
        stats = {}
        files = next(o for o in index["objects"] if o["kind"] == "files")
        s3.objects[files["key"]] = b"".join(offsite.sealed_parts(iter([buf.getvalue()]), keys[0], stats=stats))
        files.update(stats)
    target = tmp_path / "fetched" / R1
    target.parent.mkdir()
    with pytest.raises(offsite.OffsiteError):
        offsite.restore_run(s3, "ACME-TEST", "vm1", run, target, keys[1], index=index)
    assert list(target.parent.iterdir()) == []
    assert not (tmp_path / "escape.raw").exists()


def test_a_download_comes_in_ranges(tmp_path):
    s3 = FakeS3()
    s3.objects["k"] = os.urandom(1000)
    seen = []
    original = s3.get
    s3.get = lambda key, byte_range=None: seen.append(byte_range) or original(key, byte_range=byte_range)
    out = io.BytesIO()
    assert s3.download("k", out, piece=300) == 1000
    assert out.getvalue() == s3.objects["k"] and seen == [(0, 299), (300, 599), (600, 899), (900, 999)]


# -- which VMs go offsite (2026-10-20: "I do not need all VMs offsite") ------------


def test_each_site_can_leave_vms_out_or_name_the_only_ones(tmp_path, keys):
    (tmp_path / "c.pem").write_text(keys[0])
    config = tmp_path / "config.yaml"
    config.write_text(f"offsite:\n  endpoint: https://s3.x.example\n  bucket: b\n"
                      f"  recipient: {tmp_path / 'c.pem'}\n  sites: [ACME-VMWARE, ACME-DOCKER, ACME-DESK]\n"
                      "  exclude:\n    ACME-VMWARE: [\"VMware vCenter Server\"]\n"
                      "  only:\n    ACME-DOCKER: [docker-gitlab, portainer]\n")
    vmware = offsite.job_params(str(config), "ACME-VMWARE")
    docker = offsite.job_params(str(config), "ACME-DOCKER")
    desk = offsite.job_params(str(config), "ACME-DESK")
    assert vmware["exclude"] == ["VMware vCenter Server"] and "only" not in vmware
    assert docker["only"] == ["docker-gitlab", "portainer"] and "exclude" not in docker
    assert "only" not in desk and "exclude" not in desk, "a site with neither copies every VM"
    from vmbackup.protocol import build_job, job_problem
    job = build_job(job_id="j", agent="ACME-VMWARE", kind="offsite", params=vmware, manager="m")
    assert job_problem(job, agent="ACME-VMWARE") is None

    assert offsite.selected("w11", None, ["VMware vCenter Server"])
    assert not offsite.selected("VMware vCenter Server", None, ["VMware vCenter Server"])
    assert not offsite.selected("mc0", ["docker-gitlab"], [])
    assert not offsite.selected("a", ["a"], ["a"]), "exclude wins over only"


def test_a_name_that_is_not_a_list_is_refused(tmp_path):
    with pytest.raises(ValueError, match="must be a list"):
        offsite.site_selection({"exclude": {"S": {"vm": 1}}}, "S")
    assert offsite.site_selection({"exclude": {"S": "one vm"}}, "S") == (None, ["one vm"])


def test_the_agent_copies_only_the_selected_vms_and_forgets_the_rest(tmp_path, monkeypatch):
    import importlib.util
    from vmbackup.util import vm_dir

    spec = importlib.util.spec_from_file_location(
        "vmbackup_site_jobs_offsite", Path(__file__).resolve().parents[2] / "deploy" / "agent" / "site-jobs.py")
    jobs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(jobs)
    for vm in ("w11", "VMware vCenter Server", "app01"):
        run = vm_dir(tmp_path, vm) / "20261020T040000Z"
        run.mkdir(parents=True)
        (run / "manifest.json").write_text(json.dumps({"vm": vm, "disks": []}))
    state = tmp_path / "state"
    state.mkdir()
    (state / jobs.OFFSITE_STATE).write_text(json.dumps({"VMware vCenter Server": {"run": "old"}}))
    copied = []
    monkeypatch.setattr(jobs, "_offsite_key", lambda path: ("id", "secret"))
    monkeypatch.setattr(jobs, "repository_root", lambda config, root: str(tmp_path))
    monkeypatch.setattr(offsite, "bucket_census", lambda store, site: {
        "versions": 3, "hidden": 1, "bytes": 42, "oldest_utc": "2026-10-18T22:00:00Z",
        "newest_utc": "2026-10-20T04:10:00Z", "checked_utc": "2026-10-20T04:11:00Z"})
    monkeypatch.setattr(offsite, "copy_vm", lambda store, root, name, **k: copied.append(name) or {
        "vm": name, "newest": "20261020T040000Z", "copied": [], "sealed_bytes": 0, "plain_bytes": 0})
    args = SimpleNamespace(site_config=str(tmp_path / "site.yaml"), root=str(tmp_path), site_name="ACME-VMWARE",
                           state=str(state))
    params = {"endpoint": "https://s3.x.example", "bucket": "b", "prefix": "ACME-VMWARE",
              "recipient": "-----BEGIN CERTIFICATE-----\nx\n-----END CERTIFICATE-----",
              "exclude": ["VMware vCenter Server"]}

    result = jobs.copy_offsite("", params, args)

    assert result["state"] == "success", result
    assert copied == ["app01", "w11"]
    assert result["metrics"]["left_out"] == ["VMware vCenter Server"]
    kept = json.loads((state / jobs.OFFSITE_STATE).read_text())
    assert sorted(kept) == ["app01", "w11"], "a VM no longer copied leaves the report"
    counted = json.loads((state / jobs.OFFSITE_BUCKET_STATE).read_text())
    assert counted["oldest_utc"] == "2026-10-18T22:00:00Z" and counted["prefix"] == "ACME-VMWARE"

    copied.clear()
    jobs.copy_offsite("VMware vCenter Server", params, args)
    assert copied == ["VMware vCenter Server"], "a VM named in the job is copied: sent by hand, it is deliberate"


def test_a_selection_that_is_not_a_list_of_names_is_refused_by_the_agent():
    from vmbackup.protocol import build_job, job_problem

    job = build_job(job_id="j", agent="A", kind="offsite", manager="m",
                    params={"endpoint": "https://s3.x.example", "bucket": "b", "exclude": "vm"})
    assert "list of VM names" in (job_problem(job, agent="A") or "")


def test_a_vm_unticked_on_the_schedules_page_is_left_out_with_the_configs(tmp_path, keys):
    from vmbackup.db import Database

    (tmp_path / "c.pem").write_text(keys[0])
    config = tmp_path / "config.yaml"
    config.write_text(f"offsite:\n  endpoint: https://s3.x.example\n  bucket: b\n"
                      f"  recipient: {tmp_path / 'c.pem'}\n  sites: [ACME-VMWARE]\n"
                      "  exclude:\n    ACME-VMWARE: [w11]\n")
    database = Database(str(tmp_path / "m.db"))
    database.upsert_schedule("VMware vCenter Server", {"agent": "ACME-VMWARE", "offsite": False})
    database.upsert_schedule("app01", {"agent": "ACME-VMWARE"})
    database.upsert_schedule("elsewhere", {"agent": "ACME-DESK", "offsite": False})

    params = offsite.job_params(str(config), "ACME-VMWARE", database)
    assert params["exclude"] == ["VMware vCenter Server", "w11"]
    # Only scheduled VMs go offsite (2026-10-22): app01 is the one ticked here.
    assert params["only"] == ["app01"]
    assert offsite.selection(SimpleNamespace(path=str(config)), "ACME-VMWARE", database) == (
        ["app01"], ["VMware vCenter Server", "w11"])


def test_only_a_vm_with_an_enabled_ticked_schedule_goes_offsite(tmp_path, keys):
    from vmbackup.db import Database

    (tmp_path / "c.pem").write_text(keys[0])
    config = tmp_path / "config.yaml"
    config.write_text(f"offsite:\n  endpoint: https://s3.x.example\n  bucket: b\n"
                      f"  recipient: {tmp_path / 'c.pem'}\n  sites: [ACME-VMWARE, ACME-DOCKER]\n"
                      "  only:\n    ACME-DOCKER: [docker-gitlab, portainer]\n")
    database = Database(str(tmp_path / "m.db"))
    database.upsert_schedule("mail01.lab_", {"agent": "ACME-VMWARE"})
    database.upsert_schedule("paused-vm", {"agent": "ACME-VMWARE", "enabled": False})
    database.upsert_schedule("portainer", {"agent": "ACME-DOCKER"})
    # appsrv.lab_ was backed up once by hand and has no schedule: not copied.
    only = offsite.job_params(str(config), "ACME-VMWARE", database)["only"]
    assert only == ["mail01.lab_"]
    assert not offsite.selected("appsrv.lab_", only, [])
    assert offsite.job_params(str(config), "ACME-DOCKER", database)["only"] == ["portainer"], \
        "the config's only narrows the scheduled ones"
    (tmp_path / "other").mkdir()
    empty = Database(str(tmp_path / "other" / "empty.db"))
    assert offsite.job_params(str(config), "ACME-VMWARE", empty)["only"] == [], "no schedule, no copy"
    assert "only" not in offsite.job_params(str(config), "ACME-VMWARE"), "without a database the config decides"


def test_the_census_counts_every_version_hidden_ones_included():
    class Versions:
        def versions(self, prefix):
            assert prefix == "ACME-VMWARE/"
            return [
                {"key": "ACME-VMWARE/w11/r1/index.json", "size": "100", "modified": "2026-10-18T22:00:01.000Z",
                 "latest": "false", "delete_marker": "false"},
                {"key": "ACME-VMWARE/w11/r1/index.json", "size": "0", "modified": "2026-10-19T01:00:00.000Z",
                 "latest": "true", "delete_marker": "true"},
                {"key": "ACME-VMWARE/w11/r2/disk.sbo", "size": "5000", "modified": "2026-10-20T04:00:00.000Z",
                 "latest": "true", "delete_marker": "false"},
            ]

    census = offsite.bucket_census(Versions(), "ACME-VMWARE")
    assert census["versions"] == 3 and census["hidden"] == 2 and census["bytes"] == 5100
    assert census["oldest_utc"].startswith("2026-10-18T22:00:01")


def test_the_version_listing_follows_its_markers():
    pages = [
        b"""<ListVersionsResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><IsTruncated>true</IsTruncated>
        <NextKeyMarker>k2</NextKeyMarker><NextVersionIdMarker>v2</NextVersionIdMarker>
        <Version><Key>k1</Key><Size>10</Size><LastModified>2026-10-18T00:00:00.000Z</LastModified><IsLatest>true</IsLatest></Version>
        </ListVersionsResult>""",
        b"""<ListVersionsResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><IsTruncated>false</IsTruncated>
        <DeleteMarker><Key>k2</Key><LastModified>2026-10-19T00:00:00.000Z</LastModified><IsLatest>true</IsLatest></DeleteMarker>
        </ListVersionsResult>""",
    ]
    asked = []
    store = s3lite.S3.__new__(s3lite.S3)
    store.request = lambda method, key="", params=None, **k: asked.append(dict(params)) or (200, {}, pages[len(asked) - 1])
    found = store.versions("ACME-VMWARE/")
    assert [f["key"] for f in found] == ["k1", "k2"] and found[1]["delete_marker"] == "true"
    assert asked[1]["key-marker"] == "k2" and asked[1]["version-id-marker"] == "v2"


def test_the_desk_takes_the_run_names_every_agent_makes():
    """VMware's runs are the stamp alone; the KVM and Docker agents add eight hex digits."""
    for name in ("20261018T060012Z", "20261031T165637Z-f0fec139", "20261102T034447Z-00ab12cd"):
        assert offsite.RUN_NAME.match(name), name
    for name in ("20261031T165637Z-F0FEC139", "20261031T165637Z-f0fec1", "../20261031T165637Z", "x",
                 "20261031T165637Z-f0fec139/..", "20261031T165637Z-f0fec1399"):
        assert not offsite.RUN_NAME.match(name), name
