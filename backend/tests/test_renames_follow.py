"""The agent moves a renamed VM's backups to its new name, chain intact."""

import json
from pathlib import Path

import pytest

from vmbackup import renames
from vmbackup.util import vm_folder


def run(root: Path, vm: str, label: str, vm_id: str = "vm-6005", parent: str = "") -> Path:
    directory = root / "repository" / vm_folder(vm) / label
    directory.mkdir(parents=True)
    image = f"{vm}-{label}-disk2000.raw"
    (directory / image).write_bytes(b"x")
    (directory / "manifest.json").write_text(json.dumps({
        "vm": vm, "vm_id": vm_id, "created_utc": label,
        "disks": [{"key": "2000", "image": image, "parent_image": parent or None}]}))
    return directory


def listing(*vms, error=""):
    return lambda: {"vms": [{"name": n, "id": i} for n, i in vms], "error": error}


def test_the_folder_and_every_manifest_follow_and_the_chain_still_links(tmp_path):
    full = run(tmp_path, "w11", "20261018T040000Z")
    run(tmp_path, "w11", "20261019T040000Z", parent="w11-20261018T040000Z-disk2000.raw")
    (full.parent / "bootcheck.json").write_text("{}")
    retention = tmp_path / "retention.json"
    retention.write_text(json.dumps({"w11": {"keep": 3}, "other": {"keep": 2}}))
    on_demand = tmp_path / "on-demand.json"

    done = renames.follow(tmp_path, old="w11", new="w11 office", vm_id="vm-6005",
                          listing=listing(("w11 office", "vm-6005")),
                          retention_path=retention, on_demand_path=on_demand)

    target = tmp_path / "repository" / vm_folder("w11 office")
    assert not (tmp_path / "repository" / "w11").exists()
    assert sorted(p.name for p in target.iterdir()) == ["20261018T040000Z", "20261019T040000Z",
                                                        "bootcheck.json"]
    manifests = [json.loads(p.read_text()) for p in sorted(target.glob("*/manifest.json"))]
    assert [m["vm"] for m in manifests] == ["w11 office", "w11 office"]
    # The images keep their names, so the delta still names its full.
    assert manifests[1]["disks"][0]["parent_image"] == manifests[0]["disks"][0]["image"]
    assert (target / "20261018T040000Z" / manifests[0]["disks"][0]["image"]).is_file()
    assert json.loads(retention.read_text()) == {vm_folder("w11 office"): {"keep": 3}, "other": {"keep": 2}}
    assert done["rewritten"] == 2 and done["moved"] == ["retention"] and not done["resumed"]
    assert "next capture is an incremental" in renames.describe(done)


@pytest.mark.parametrize("live, why", [
    (listing(("w11", "vm-6005")), "still has a VM called 'w11'"),
    (listing(("w11-office", "vm-9999")), "calls vm-6005 nothing"),
    (listing(("w11-other", "vm-6005")), "calls vm-6005 'w11-other'"),
    (listing(error="timed out"), "could not be listed"),
])
def test_the_live_listing_must_agree_or_nothing_moves(tmp_path, live, why):
    run(tmp_path, "w11", "20261018T040000Z")
    with pytest.raises(renames.RenameError, match=why):
        renames.follow(tmp_path, old="w11", new="w11-office", vm_id="vm-6005", listing=live)
    assert (tmp_path / "repository" / "w11" / "20261018T040000Z" / "manifest.json").is_file()


def test_runs_of_another_vm_are_not_moved(tmp_path):
    run(tmp_path, "w11", "20261018T040000Z", vm_id="vm-1111")
    with pytest.raises(renames.RenameError, match="recorded vm-1111, not vm-6005"):
        renames.follow(tmp_path, old="w11", new="w11-office", vm_id="vm-6005",
                       listing=listing(("w11-office", "vm-6005")))


def test_two_histories_are_never_joined(tmp_path):
    run(tmp_path, "w11", "20261018T040000Z")
    run(tmp_path, "w11-office", "20261020T040000Z")
    with pytest.raises(renames.RenameError, match="already has backups"):
        renames.follow(tmp_path, old="w11", new="w11-office", vm_id="vm-6005",
                       listing=listing(("w11-office", "vm-6005")))
    assert (tmp_path / "repository" / "w11").is_dir()


def test_nothing_held_under_the_old_name_is_refused(tmp_path):
    with pytest.raises(renames.RenameError, match="nothing is held under 'w11'"):
        renames.follow(tmp_path, old="w11", new="w11-office", vm_id="vm-6005")


def test_an_interrupted_rename_is_finished_by_running_it_again(tmp_path):
    run(tmp_path, "w11", "20261018T040000Z")
    # The folder moved, the manifests were not yet rewritten.
    (tmp_path / "repository" / "w11").rename(tmp_path / "repository" / "w11-office")
    done = renames.follow(tmp_path, old="w11", new="w11-office", vm_id="vm-6005",
                          listing=listing(("w11-office", "vm-6005")),
                          retention_path=tmp_path / "r.json", on_demand_path=tmp_path / "o.json")
    assert done["resumed"] and done["rewritten"] == 1
    manifest = tmp_path / "repository" / "w11-office" / "20261018T040000Z" / "manifest.json"
    assert json.loads(manifest.read_text())["vm"] == "w11-office"


def test_the_agents_runner_moves_the_runs_after_listing_its_hypervisor(tmp_path, monkeypatch):
    """The rename job end to end in site-jobs: the live listing is the agent's own."""
    import importlib.util
    from types import SimpleNamespace

    spec = importlib.util.spec_from_file_location(
        "vmbackup_site_jobs_rename", Path(__file__).resolve().parents[2] / "deploy" / "agent" / "site-jobs.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    run(tmp_path, "w11", "20261018T040000Z")
    asked = []

    def listing(hypervisor, site):
        asked.append(hypervisor)
        return {"vms": [{"name": "w11-office", "id": "vm-6005"}], "error": ""}

    monkeypatch.setattr("vmbackup.inventory.site_inventory", listing)
    monkeypatch.setattr(module, "read_site_config", lambda path: {"hypervisor": "vmware"})
    args = SimpleNamespace(root=str(tmp_path), hypervisor="vmware", site_config=str(tmp_path / "site.yaml"),
                           state=str(tmp_path / "state"))
    job = {"kind": "rename", "params": {"vm": "w11", "new_name": "w11-office", "vm_id": "vm-6005"}}

    done = module._execute(job, args)

    assert done["state"] == "success", done
    assert asked == ["vmware"] and done["metrics"]["status"] == "renamed"
    assert (tmp_path / "repository" / "w11-office" / "20261018T040000Z" / "manifest.json").is_file()
    again = module._execute(job, args)
    assert again["state"] == "failed" and "nothing is held under 'w11'" in again["detail"]
