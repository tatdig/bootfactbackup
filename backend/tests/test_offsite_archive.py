"""The monthly archive (TODO 4a, 2026-10-22): each VM's newest full, once a month,
in a bucket of its own with a long lock, and an alarm when a month is missing."""

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_offsite import FakeS3, a_run, keys  # noqa: F401 - keys is a fixture
from vmbackup import offsite
from vmbackup.health import site_offsite_archive, site_problems
from vmbackup.protocol import build_job, job_problem

OCT18, OCT19, NOV02 = "20261018T010000Z", "20261019T010000Z", "20261102T010000Z"


def chain(root: Path):
    full = a_run(root, OCT18, "2026-10-18T01:00:00Z", os.urandom(100000))
    image = json.loads((full / "manifest.json").read_text())["disks"][0]["image"]
    a_run(root, OCT19, "2026-10-19T01:00:00Z", os.urandom(4096), parent=image)
    return full


def test_the_newest_full_is_archived_once_a_month_with_the_long_lock(tmp_path, keys):
    cert, private = keys
    root = tmp_path / "repo"
    chain(root)
    s3 = FakeS3()
    when = datetime(2026, 10, 20, 10, 0, tzinfo=timezone.utc)
    first = offsite.archive_vm(s3, root, "vm1", site="ACME-TEST", recipient_pem=cert, lock_days=400, now=when)
    assert first["archived"] and first["run"] == OCT18 and first["month"] == "202610"
    assert first["retain_until_utc"] == "2027-11-24T10:00:00Z"
    assert sorted({k.split("/")[2] for k in s3.objects}) == [OCT18], "the full only, not the incremental"
    again = offsite.archive_vm(s3, root, "vm1", site="ACME-TEST", recipient_pem=cert, now=when)
    assert not again["archived"] and again["reason"] == "this month is already archived"
    # The archive copy restores on its own: a chain of one.
    offsite.restore_run(s3, "ACME-TEST", "vm1", OCT18, tmp_path / "back", private)
    assert (tmp_path / "back" / "manifest.json").is_file()


def test_a_new_months_full_is_archived_beside_the_last(tmp_path, keys):
    cert, _ = keys
    root = tmp_path / "repo"
    chain(root)
    s3 = FakeS3()
    offsite.archive_vm(s3, root, "vm1", site="S", recipient_pem=cert)
    a_run(root, NOV02, "2026-11-02T01:00:00Z", os.urandom(100000))
    result = offsite.archive_vm(s3, root, "vm1", site="S", recipient_pem=cert)
    assert result["archived"] and result["month"] == "202611"
    assert offsite.archived_months(s3, "S", "vm1") == {"202610": OCT18, "202611": NOV02}


def test_nothing_held_is_nothing_archived(tmp_path, keys):
    assert offsite.archive_vm(FakeS3(), tmp_path, "nobody", site="S", recipient_pem=keys[0])["archived"] is False


def test_the_job_carries_the_archive_bucket_only_when_set(tmp_path, keys):
    cert, _ = keys
    (tmp_path / "c.pem").write_text(cert)
    base = (f"offsite:\n  endpoint: https://s3.example\n  bucket: nightly\n  recipient: {tmp_path / 'c.pem'}\n"
            "  sites: [ACME-VMWARE, ACME-KVM]\n")
    config = tmp_path / "config.yaml"
    config.write_text(base)
    assert "archive" not in offsite.job_params(str(config), "ACME-VMWARE")
    config.write_text(base + "  archive:\n    bucket: archive\n    sites: [ACME-VMWARE]\n")
    params = offsite.job_params(str(config), "ACME-VMWARE")
    assert params["archive"] == {"bucket": "archive", "lock_days": 400}
    assert job_problem(build_job(job_id="j", agent="ACME-VMWARE", kind="offsite", params=params, manager="m"),
                       agent="ACME-VMWARE") is None
    assert "archive" not in offsite.job_params(str(config), "ACME-KVM")
    config.write_text(base + "  archive:\n    bucket: nightly\n")
    with pytest.raises(ValueError, match="of its own"):
        offsite.job_params(str(config), "ACME-VMWARE")


@pytest.mark.parametrize("archive", [
    {"bucket": "nightly", "lock_days": 400}, {"bucket": "a", "lock_days": 0}, {"bucket": "a"},
    {"bucket": "a", "lock_days": True}, {"bucket": "a", "lock_days": 400, "delete": True}, "a",
])
def test_a_bad_archive_parameter_is_refused(archive):
    job = build_job(job_id="j", agent="A", kind="offsite", manager="m",
                    params={"endpoint": "https://s3.example", "bucket": "nightly", "archive": archive})
    assert "archive must be" in (job_problem(job, agent="A") or "")


def report(block):
    return json.dumps({"offsite_archive": block})


def test_a_vm_without_this_months_copy_is_late_after_the_late_day():
    early = datetime(2026, 11, 5, tzinfo=timezone.utc).timestamp()
    later = datetime(2026, 11, 9, tzinfo=timezone.utc).timestamp()
    block = {"a": {"month": "202611", "run": NOV02}, "b": {"month": "202610", "run": OCT18}}
    assert site_offsite_archive(report(block), ["a", "b", "c"], now_epoch=early, late_day=8)["late"] == 0
    late = site_offsite_archive(report(block), ["a", "b", "c"], now_epoch=later, late_day=8)
    assert late["late_vms"] == ["b", "c"] and late["month"] == "202611"
    assert site_offsite_archive(json.dumps({}), ["a"], now_epoch=later, late_day=8) is None, \
        "an agent older than the archive says nothing"
    assert site_offsite_archive(report(None), ["a"], now_epoch=later, late_day=8)["late_vms"] == ["a"]


def test_a_late_archive_is_a_site_problem():
    site = {"name": "ACME-VMWARE", "admitted": True, "watched": True, "archive_late": 2,
            "archive_late_vms": ["b", "c"], "archive_month": "202611"}
    (problem,) = site_problems({"sites": [site]}, today="2026-11-09")
    assert problem["kind"] == "archive"
    assert problem["text"] == "2 VM(s) without a monthly archive copy for 2026-11: b, c"


def test_the_agent_archives_after_the_nightly_copies_and_records_it(tmp_path, monkeypatch):
    import importlib.util
    from vmbackup.util import vm_dir

    spec = importlib.util.spec_from_file_location(
        "vmbackup_site_jobs_archive", Path(__file__).resolve().parents[2] / "deploy" / "agent" / "site-jobs.py")
    jobs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(jobs)
    for vm in ("w11", "app01"):
        run = vm_dir(tmp_path, vm) / "20261020T040000Z"
        run.mkdir(parents=True)
        (run / "manifest.json").write_text(json.dumps({"vm": vm, "disks": []}))
    state = tmp_path / "state"
    state.mkdir()
    buckets = []
    monkeypatch.setattr(jobs, "_offsite_key", lambda path: ("id", "secret"))
    monkeypatch.setattr(jobs, "repository_root", lambda config, root: str(tmp_path))
    monkeypatch.setattr(offsite, "bucket_census", lambda store, site: {
        "versions": 1, "hidden": 0, "bytes": 1, "oldest_utc": "", "newest_utc": "", "checked_utc": ""})
    monkeypatch.setattr(offsite, "copy_vm", lambda store, root, name, **k: {
        "vm": name, "newest": "20261020T040000Z", "copied": [], "sealed_bytes": 0, "plain_bytes": 0})
    monkeypatch.setattr(offsite, "archive_vm", lambda store, root, name, **k: buckets.append(
        (store.bucket, name, k["lock_days"])) or {"vm": name, "month": "202610", "run": "20261020T040000Z",
                                                 "archived": name == "w11"})
    args = SimpleNamespace(site_config=str(tmp_path / "site.yaml"), root=str(tmp_path), site_name="ACME-VMWARE",
                           state=str(state))
    params = {"endpoint": "https://s3.x.example", "bucket": "nightly", "prefix": "ACME-VMWARE",
              "recipient": "-----BEGIN CERTIFICATE-----\nx\n-----END CERTIFICATE-----",
              "archive": {"bucket": "archive", "lock_days": 400}}
    result = jobs.copy_offsite("", params, args)
    assert result["state"] == "success", result
    assert buckets == [("archive", "app01", 400), ("archive", "w11", 400)]
    assert result["metrics"]["archived"] == ["w11"]
    kept = json.loads((state / jobs.OFFSITE_ARCHIVE_STATE).read_text())
    assert kept["w11"]["month"] == "202610" and kept["w11"]["archived_utc"]
    assert kept["app01"]["archived_utc"] == "", "already archived this month: no new copy"
