"""Handing the appliance's backups to a site: what the translation must not lose.

The appliance's repository and a site's are the same bytes under two different
records, and the differences are the ones that bite:

* the appliance writes **absolute paths** into its manifests, and a site resolves
  `manifest.parent / image` — with an absolute path that resolves to a directory
  on the *appliance's* mount, which the site does not have;
* a site's report orders runs by `created_utc` and its verify compares a top-level
  `sha256`, neither of which the appliance wrote;
* 22 of this estate's 31 runs are **deltas**, which are not bootable by
  themselves, so a transferred manifest has to say what its chain is — and a boot
  verdict has to be keyed on the chain, not on one delta's bytes.

These tests build the same shapes with a filesystem, and the real migration is a
dry run against `/mnt/vmupbackup/lab_storage/repository` before anything moves.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from vmbackup import transfer


def a_run(
    root: Path, vm: str, label: str, *, parent: str = "", digest: str = "",
    size: int = 1024, image: str = "", disk_key: str = "3000",
) -> Path:
    """A run directory shaped like the appliance writes one."""
    run = root / vm / label
    run.mkdir(parents=True, exist_ok=True)
    name = image or f"{vm}-{label}-disk{disk_key}.raw"
    (run / name).write_bytes(b"\x00" * 16)
    (run / f"{name}.extents").write_text("# vmbackup-extents v1\n", encoding="utf-8")
    manifest = {
        "tool": "vmbackup 0.1.1",
        "vm": vm,
        "moid": "vm-1062",
        "run_label": label,
        "snapshot_name": f"vmbackup-{label}",
        "finished_utc": "2026-09-24T06:06:43Z",
        "verify": True,
        "disks": [{
            "key": disk_key, "label": "Hard disk 1",
            # Absolute, exactly as the appliance writes it — the thing that breaks
            # a site if it is copied across unchanged.
            "image": str(run / name),
            "sha256": digest or (label * 8)[:64],
            "size_bytes": size, "hash_kind": "blake2b-sparse",
            "backup_type": "incremental" if parent else "full",
            "parent_image": str(run.parent / parent.split("/")[0] / parent) if parent else None,
        }],
    }
    (run / "manifest.json").write_text(json.dumps(manifest) + "\n", encoding="utf-8")
    return run


def test_the_run_label_gives_the_timestamp_the_site_orders_by():
    assert transfer.created_utc_from_label("20260924T060025Z-fc4d8138") == (
        "2026-09-24T06:00:25Z"
    )
    # A renamed directory never invents a time: it falls back, or reports nothing.
    assert transfer.created_utc_from_label("not-a-label", fallback="2020-01-01T00:00:00Z") == (
        "2020-01-01T00:00:00Z"
    )
    assert transfer.created_utc_from_label("") == ""


def test_a_chain_identity_is_an_identity_and_not_the_hash_of_nothing():
    a = transfer.chain_sha256(["a" * 8, "b" * 8])
    assert a == transfer.chain_sha256(["a" * 8, "b" * 8])
    assert a != transfer.chain_sha256(["b" * 8, "a" * 8]), "order is part of the chain"
    assert transfer.chain_sha256([]) == ""
    assert transfer.chain_sha256(["", None]) == ""


def test_paths_in_a_transferred_manifest_are_bare_names(tmp_path):
    """The bug this prevents: a site looking on a filesystem it does not have."""
    source = tmp_path / "appliance"
    a_run(source, "dc-kvm.lab_", "20260924T060025Z-fc4d8138")

    runs = transfer.plan(source, tmp_path / "site")
    manifest = transfer.site_manifest(runs[0], site="ACME-VMWARE")

    assert manifest["disks"][0]["image"] == (
        "dc-kvm.lab_-20260924T060025Z-fc4d8138-disk3000.raw"
    )
    assert "/" not in manifest["disks"][0]["image"]
    assert manifest["disks"][0]["parent_image"] is None
    assert manifest["sha256"] == runs[0].manifest["disks"][0]["sha256"]
    assert manifest["created_utc"] == "2026-09-24T06:00:25Z"
    assert manifest["vm_id"] == "vm-1062"
    assert manifest["hypervisor"] == "vmware" and manifest["site"] == "ACME-VMWARE"
    # Not recorded is not the same as silent: a boot check is allowed.
    assert manifest["guest_agent"] is None


def test_the_size_reported_is_allocation_not_apparent_size(tmp_path):
    """A sparse image's apparent size is the guest's disk, not what it costs."""
    import os

    source = tmp_path / "appliance"
    run = a_run(source, "w11", "20260916T121302Z-20bb45b3", size=120 * 1024 ** 3)
    image = next(run.glob("*.raw"))
    # A 16-byte file that claims a 120 GiB guest disk: st_size lies about cost.
    os.truncate(image, 16)
    planned = transfer.plan(source, tmp_path / "site")

    assert planned[0].apparent_bytes > 100 * 1024 ** 3
    assert planned[0].allocated_bytes < 1024 * 1024, (
        "allocation is st_blocks, not st_size"
    )
    report = transfer.transfer(source, tmp_path / "site", site="ACME-VMWARE", dry_run=True)
    assert report["apparent_bytes"] > 100 * 1024 ** 3
    assert report["allocated_bytes"] < 1024 * 1024


def test_a_delta_carries_the_chain_it_belongs_to(tmp_path):
    """22 of this estate's 31 runs are deltas, and a delta alone does not boot."""
    source = tmp_path / "appliance"
    a_run(source, "dc-kvm.lab_", "20260918T060021Z-aaaa1111", digest="f" * 64)
    a_run(source, "dc-kvm.lab_", "20260919T060021Z-bbbb2222",
          parent="20260918T060021Z-aaaa1111/dc-kvm.lab_-20260918T060021Z-aaaa1111-disk3000.raw",
          digest="e" * 64)
    a_run(source, "dc-kvm.lab_", "20260924T060025Z-fc4d8138",
          parent="20260919T060021Z-bbbb2222/dc-kvm.lab_-20260919T060021Z-bbbb2222-disk3000.raw",
          digest="d" * 64)

    runs = {run.label: run for run in transfer.plan(source, tmp_path / "site")}

    chain = runs["20260924T060025Z-fc4d8138"].chain
    assert [p.name for p in chain] == [
        "20260918T060021Z-aaaa1111", "20260919T060021Z-bbbb2222", "20260924T060025Z-fc4d8138"
    ], "the chain runs from the full to this run"

    manifest = transfer.site_manifest(runs["20260924T060025Z-fc4d8138"], site="ACME-VMWARE")
    assert manifest["backup_type"] == "incremental"
    assert len(manifest["chain"]) == 3
    assert manifest["chain_sha256"] == transfer.chain_sha256(["f" * 64, "e" * 64, "d" * 64])
    assert manifest["chain_sha256"] != manifest["sha256"], (
        "a delta's own digest is not the identity of the chain a verdict is about"
    )


def test_a_delta_whose_full_is_gone_is_reported_as_a_partial_chain(tmp_path):
    """Retention prunes old fulls; the migration must say so rather than pretend."""
    source = tmp_path / "appliance"
    a_run(source, "dc-kvm.lab_", "20260924T060025Z-fc4d8138",
          parent="20260918T060021Z-pruned00/dc-kvm.lab_-20260918T060021Z-pruned00-disk3000.raw")

    report = transfer.transfer(source, tmp_path / "site", site="ACME-VMWARE")

    assert report["runs"] == 1
    assert report["partial_chains"] and "full" in report["partial_chains"][0]["reason"]


def test_a_dry_run_writes_nothing_and_still_resolves_the_chains(tmp_path):
    source = tmp_path / "appliance"
    a_run(source, "dc-kvm.lab_", "20260918T060021Z-aaaa1111")
    a_run(source, "dc-kvm.lab_", "20260924T060025Z-fc4d8138",
          parent="20260918T060021Z-aaaa1111/dc-kvm.lab_-20260918T060021Z-aaaa1111-disk3000.raw")

    report = transfer.transfer(source, tmp_path / "site", site="ACME-VMWARE", dry_run=True)

    assert report["dry_run"] is True
    assert report["runs"] == 2 and len(report["moved"]) == 2
    assert report["moved"][1]["chain_length"] == 2
    assert not (tmp_path / "site").exists(), "a dry run creates no target"
    assert (source / "dc-kvm.lab_" / "20260924T060025Z-fc4d8138" / "manifest.json").is_file()
    assert not (source / "dc-kvm.lab_" / "20260924T060025Z-fc4d8138" /
                transfer.APPLIANCE_MANIFEST).exists(), "and rewrites no manifest"


def test_the_move_keeps_the_appliance_manifest_and_writes_the_site_one(tmp_path):
    source = tmp_path / "appliance"
    a_run(source, "w11", "20260916T121302Z-20bb45b3", digest="a" * 64)

    report = transfer.transfer(source, tmp_path / "site", site="ACME-VMWARE")

    moved = tmp_path / "site" / "w11" / "20260916T121302Z-20bb45b3"
    assert moved.is_dir() and report["moved"][0]["target"] == str(moved)
    assert not (source / "w11" / "20260916T121302Z-20bb45b3").exists()
    appliance = json.loads((moved / transfer.APPLIANCE_MANIFEST).read_text())
    assert appliance["tool"] == "vmbackup 0.1.1", "provenance is kept, not paraphrased"
    site = json.loads((moved / "manifest.json").read_text())
    assert site["transferred_from"]["manifest"] == transfer.APPLIANCE_MANIFEST
    assert site["sha256"] == "a" * 64
    # The images themselves travelled, sidecars and all.
    assert (moved / report["moved"][0]["image"]).is_file()
    assert (moved / f"{report['moved'][0]['image']}.extents").is_file()


def test_the_written_chain_is_complete_even_though_the_runs_move_as_they_are_written(
    tmp_path,
):
    """The bug the live verification caught, pinned.

    A manifest is translated before its directory moves, but the *chain* is read
    from its ancestors' directories — and by the time a delta is reached those
    ancestors are already in the target. So the chain came out as one element and
    `chain_sha256` named a single image while claiming to name a chain. A dry run
    cannot show this, because a dry run moves nothing.
    """
    source = tmp_path / "appliance"
    a_run(source, "dc-kvm.lab_", "20260918T060021Z-aaaa1111", digest="f" * 64)
    a_run(source, "dc-kvm.lab_", "20260919T060021Z-bbbb2222",
          parent="20260918T060021Z-aaaa1111/dc-kvm.lab_-20260918T060021Z-aaaa1111-disk3000.raw",
          digest="e" * 64)
    a_run(source, "dc-kvm.lab_", "20260924T060025Z-fc4d8138",
          parent="20260919T060021Z-bbbb2222/dc-kvm.lab_-20260919T060021Z-bbbb2222-disk3000.raw",
          digest="d" * 64)

    transfer.transfer(source, tmp_path / "site", site="ACME-VMWARE")

    last = json.loads((tmp_path / "site" / "dc-kvm.lab_" / "20260924T060025Z-fc4d8138"
                       / "manifest.json").read_text())
    expected = transfer.chain_sha256(["f" * 64, "e" * 64, "d" * 64])
    assert len(last["chain"]) == 3, last["chain"]
    assert last["chain"][0].endswith("20260918T060021Z-aaaa1111-disk3000.raw")
    assert last["chain_sha256"] == expected


def test_a_wrong_chain_can_be_repaired_from_the_repository_alone(tmp_path):
    """Everything a repair needs is in the repository: parent_image and images."""
    source = tmp_path / "appliance"
    a_run(source, "dc-kvm.lab_", "20260918T060021Z-aaaa1111", digest="f" * 64)
    a_run(source, "dc-kvm.lab_", "20260919T060021Z-bbbb2222",
          parent="20260918T060021Z-aaaa1111/dc-kvm.lab_-20260918T060021Z-aaaa1111-disk3000.raw",
          digest="e" * 64)
    site_root = tmp_path / "site"
    transfer.transfer(source, site_root, site="ACME-VMWARE")

    # Damage it exactly the way the ordering bug did.
    run = site_root / "dc-kvm.lab_" / "20260919T060021Z-bbbb2222"
    manifest = json.loads((run / "manifest.json").read_text())
    manifest["chain"] = [manifest["disks"][0]["image"]]
    manifest["chain_sha256"] = transfer.chain_sha256(["e" * 64])
    (run / "manifest.json").write_text(json.dumps(manifest) + "\n", encoding="utf-8")

    report = transfer.rewrite_manifests(site_root, site="ACME-VMWARE", dry_run=True)
    assert [item["run"] for item in report["rewritten"]] == ["20260919T060021Z-bbbb2222"]
    assert json.loads((run / "manifest.json").read_text())["chain_sha256"] == (
        transfer.chain_sha256(["e" * 64])
    ), "a dry run writes nothing"

    transfer.rewrite_manifests(site_root, site="ACME-VMWARE")

    fixed = json.loads((run / "manifest.json").read_text())
    assert len(fixed["chain"]) == 2
    assert fixed["chain_sha256"] == transfer.chain_sha256(["f" * 64, "e" * 64])
    assert transfer.rewrite_manifests(site_root, site="ACME-VMWARE")["rewritten"] == [], (
        "and a repair is idempotent"
    )


def test_a_run_already_in_the_site_repository_is_skipped_not_overwritten(tmp_path):
    source = tmp_path / "appliance"
    a_run(source, "w11", "20260916T121302Z-20bb45b3")
    target = tmp_path / "site" / "w11" / "20260916T121302Z-20bb45b3"
    target.mkdir(parents=True)
    (target / "manifest.json").write_text('{"vm": "w11"}\n', encoding="utf-8")

    report = transfer.transfer(source, tmp_path / "site", site="ACME-VMWARE")

    assert report["moved"] == []
    assert "already in the site's repository" in report["skipped"][0]["reason"]
    assert json.loads((target / "manifest.json").read_text()) == {"vm": "w11"}


def test_only_the_named_vms_are_planned(tmp_path):
    source = tmp_path / "appliance"
    a_run(source, "w11", "20260916T121302Z-20bb45b3")
    a_run(source, "app01", "20260916T121302Z-cc33dd44")

    runs = transfer.plan(source, tmp_path / "site", vms=["w11"])

    assert [run.vm for run in runs] == ["w11"]


def test_an_empty_vm_directory_is_not_a_run_and_can_be_swept(tmp_path):
    """Retention leaves these behind; they must not look like lost images."""
    source = tmp_path / "appliance"
    (source / "dc02.lab_").mkdir(parents=True)
    a_run(source, "w11", "20260916T121302Z-20bb45b3")

    assert [run.vm for run in transfer.plan(source, tmp_path / "site")] == ["w11"]
    swept = transfer.prune_empty_source_dirs(source, dry_run=True)
    assert swept == ["dc02.lab_"] and (source / "dc02.lab_").is_dir()
    assert transfer.prune_empty_source_dirs(source) == ["dc02.lab_"]
    assert not (source / "dc02.lab_").exists()
    assert (source / "w11").is_dir(), "a directory with runs is never swept"


def test_a_manifest_that_cannot_be_read_stops_the_plan_loudly(tmp_path):
    source = tmp_path / "appliance"
    run = a_run(source, "w11", "20260916T121302Z-20bb45b3")
    (run / "manifest.json").write_text("{not json", encoding="utf-8")

    with pytest.raises(Exception, match="cannot be read as JSON"):
        transfer.plan(source, tmp_path / "site")
