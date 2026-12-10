"""Old snapshots on any VM, whoever took them.

On 2026-10-02 three snapshots nobody was watching were found by hand: a Bareos
leftover 48 days old and two manual ones 217 days old. The six Content Library
template bases (`vm-template-snapshot`) are meant to be there and must not be
reported.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from vmbackup import notify, snapaudit

from test_notify import a_config, make_db

NOW = datetime(2026, 10, 2, 12, 0, tzinfo=timezone.utc)
NOW_EPOCH = NOW.timestamp()


def list_all_snapshots(inventory):
    """The vSphere walk, which only a build with the manager's own vCenter carries."""
    return pytest.importorskip("vmbackup.vsphere").list_all_snapshots(inventory)


def _node(name: str, created: datetime, children=()):
    return SimpleNamespace(name=name, description="", createTime=created,
                           childSnapshotList=list(children))


def _vm(name: str, moid: str, roots=None):
    tree = None if roots is None else SimpleNamespace(rootSnapshotList=list(roots))
    return SimpleNamespace(
        obj=SimpleNamespace(_moId=moid),
        propSet=[SimpleNamespace(name="name", val=name),
                 SimpleNamespace(name="snapshot", val=tree)],
    )


def _inventory():
    """Six template bases, one old test snapshot, one fresh one, one VM without any."""
    old_base = datetime(2025, 1, 10, tzinfo=timezone.utc)
    objects = [
        _vm(f"tmpl-{i}", f"vm-{100 + i}", [_node("vm-template-snapshot", old_base)])
        for i in range(6)
    ]
    objects += [
        _vm("solr", "vm-41", [_node("before-upgrade", datetime(2026, 9, 1, tzinfo=timezone.utc))]),
        _vm("w11", "vm-29", [_node("today", datetime(2026, 10, 2, 8, tzinfo=timezone.utc))]),
        # Nested under a template base: still reported, because the walk is the tree.
        _vm("mail01", "vm-17", [_node(
            "vm-template-snapshot", old_base,
            [_node("BareosTmpSnap_jobId_168", datetime(2026, 8, 15, tzinfo=timezone.utc))],
        )]),
        _vm("dc-kvm", "vm-9"),
    ]
    return objects


def _scanned_db(workspace: Path, when: str = "2026-10-02T11:30:00Z"):
    db = make_db(workspace)
    snapshots, unreadable, scanned = list_all_snapshots(_inventory())
    snapaudit.record_scan(db, snapshots=snapshots, unreadable=unreadable,
                          scanned=len(scanned), when=when)
    return db


def test_the_walk_lists_every_snapshot_including_nested_ones():
    snapshots, unreadable, scanned = list_all_snapshots(_inventory())
    assert unreadable == [] and len(scanned) == 10
    names = {(s["vm"], s["snapshot"]) for s in snapshots}
    assert ("mail01", "BareosTmpSnap_jobId_168") in names
    nested = next(s for s in snapshots if s["snapshot"] == "BareosTmpSnap_jobId_168")
    assert nested["depth"] == 1 and nested["created_utc"] == "2026-08-15T00:00:00Z"


def test_old_snapshots_are_reported_and_template_bases_are_not(config_path: Path, workspace: Path):
    config = a_config(workspace)
    db = _scanned_db(workspace)
    state = snapaudit.old_snapshot_state(config, db, now_epoch=NOW_EPOCH)

    assert state["checked"] is True and state["threshold_days"] == 7
    assert [(s["vm"], s["snapshot"]) for s in state["snapshots"]] == [
        ("mail01", "BareosTmpSnap_jobId_168"),  # oldest first
        ("solr", "before-upgrade"),
    ]
    assert state["ignored"] == 7  # six template VMs plus the base under mail01
    assert state["snapshots"][0]["age_days"] == 48
    assert snapaudit.old_snapshot_summary(state) == {
        "old_snapshots": 2, "old_snapshots_oldest_days": 48, "old_snapshots_unchecked": 0,
    }

    # The threshold is applied when read: no rescan needed to change it.
    longer = replace(config, notify=replace(config.notify, old_snapshot_days=40))
    assert [s["vm"] for s in snapaudit.old_snapshot_state(longer, db, now_epoch=NOW_EPOCH)["snapshots"]] == ["mail01"]


def test_the_digest_lists_old_snapshots_and_not_template_bases(config_path: Path, workspace: Path):
    """what "done" means for this check."""
    config = a_config(workspace)
    db = _scanned_db(workspace)
    subject, body, worrying = notify.render_digest(config, db, now=NOW)

    assert worrying and "2 old snapshot(s)" in subject
    assert "Snapshots older than 7 days" in body and "(any VM)" not in body
    assert 'solr: "before-upgrade", 31 days old (taken 2026-09-01)' in body
    assert 'mail01: "BareosTmpSnap_jobId_168", 48 days old' in body
    assert "vm-template-snapshot" not in body and "tmpl-" not in body
    assert '"today"' not in body


def test_a_missing_or_stale_scan_says_it_could_not_check(config_path: Path, workspace: Path):
    config = a_config(workspace)
    db = make_db(workspace)
    _, body, worrying = notify.render_digest(config, db, now=NOW)
    assert "could not check: no scan has completed." in body
    assert "none old on" not in body

    db = _scanned_db(workspace, when="2026-10-01T00:00:00Z")
    snapaudit.record_failure(db, "ConnectionError: vCenter unreachable", when="2026-10-02T11:00:00Z")
    state = snapaudit.old_snapshot_state(config, db, now_epoch=NOW_EPOCH)
    assert state["checked"] is False and state["error"].startswith("ConnectionError")
    assert snapaudit.old_snapshot_summary(state)["old_snapshots_unchecked"] == 1
    _, body, _ = notify.render_digest(config, db, now=NOW)
    assert "the last good scan is from 2026-10-01T00:00:00Z; last error: ConnectionError" in body


def test_a_clean_inventory_says_none(config_path: Path, workspace: Path):
    config = a_config(workspace)
    db = make_db(workspace)
    snapaudit.record_scan(db, snapshots=[], unreadable=[], scanned=59, when="2026-10-02T11:30:00Z")
    _, body, _ = notify.render_digest(config, db, now=NOW)
    assert "none old on 59 VM(s)." in body


def test_each_old_snapshot_is_announced_once(config_path: Path, workspace: Path):
    config = a_config(workspace)
    db = _scanned_db(workspace)
    queued = notify.ingest_old_snapshots(config, db, now=NOW)
    assert sorted(queued) == [
        "mail01:BareosTmpSnap_jobId_168:2026-08-15T00:00:00Z",
        "solr:before-upgrade:2026-09-01T00:00:00Z",
    ]
    assert notify.ingest_old_snapshots(config, db, now=NOW) == []
    row = next(r for r in db.recent_notifications(10) if r["vm"] == "solr")
    assert row["event"] == notify.EVENT_OLD_SNAPSHOT
    assert row["subject"] == '[Bootfact Backup] solr: snapshot "before-upgrade" is 31 days old'

    off = replace(config, notify=replace(config.notify, on_old_snapshots=False))
    db.set_setting(snapaudit.SETTING_SCAN, db.get_setting(snapaudit.SETTING_SCAN).replace(
        "2026-09-01T00:00:00Z", "2026-09-02T00:00:00Z"))  # a new snapshot, same name
    assert notify.ingest_old_snapshots(off, db, now=NOW) == []
    assert notify.ingest_old_snapshots(config, db, now=NOW) == ["solr:before-upgrade:2026-09-02T00:00:00Z"]


def test_switched_off_reports_nothing(config_path: Path, workspace: Path):
    config = a_config(workspace)
    config = replace(config, notify=replace(config.notify, old_snapshot_days=0))
    db = _scanned_db(workspace)
    state = snapaudit.old_snapshot_state(config, db, now_epoch=NOW_EPOCH)
    assert state["enabled"] is False and state["count"] == 0
    assert snapaudit.old_snapshot_summary(state)["old_snapshots_unchecked"] == 0
    _, body, _ = notify.render_digest(config, db, now=NOW)
    assert "Snapshots older than" not in body


def test_run_scan_records_results_and_failures(config_path: Path, workspace: Path):
    config = a_config(workspace)
    db = make_db(workspace)

    class Session:
        def __init__(self, *_):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    vsphere = pytest.importorskip("vmbackup.vsphere")

    original = vsphere.scan_all_snapshots
    try:
        vsphere.scan_all_snapshots = lambda session: list_all_snapshots(_inventory())
        assert snapaudit.run_scan(config, db, session_factory=Session) is True
        assert snapaudit.old_snapshot_state(config, db)["vms_scanned"] == 10

        def boom(*_):
            raise OSError("no route to host")

        assert snapaudit.run_scan(config, db, session_factory=boom) is False
        state = snapaudit.old_snapshot_state(config, db)
        assert state["error"] == "OSError: no route to host"
        assert state["vms_scanned"] == 10  # the last good result is kept
    finally:
        vsphere.scan_all_snapshots = original


def test_config_reads_the_settings(config_path: Path, workspace: Path):
    from vmbackup.config import load_config

    default = load_config(str(config_path)).notify
    assert default.old_snapshot_days == 7
    assert default.old_snapshot_ignore == ("vm-template-snapshot",)
    assert default.on_old_snapshots is True

    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + "notify:\n  old_snapshot_days: 14\n  old_snapshot_ignore: \"a, b\"\n"
        "  on_old_snapshots: false\n",
        encoding="utf-8",
    )
    loaded = load_config(str(config_path)).notify
    assert loaded.old_snapshot_days == 14
    assert loaded.old_snapshot_ignore == ("a", "b")
    assert loaded.on_old_snapshots is False


def test_names_are_shown_as_typed_not_as_vsphere_escapes_them():
    """Measured 2026-10-02: the Web Client's default name arrived as %2f."""
    display_name = pytest.importorskip("vmbackup.vsphere").display_name

    taken = datetime(2026, 10, 2, 22, 36, tzinfo=timezone.utc)
    snapshots, _, _ = list_all_snapshots(
        [_vm("w11", "vm-29", [_node("VM Snapshot 10%2f2%2f2026, 6:36:03 PM", taken)])]
    )
    assert snapshots[0]["snapshot"] == "VM Snapshot 10/2/2026, 6:36:03 PM"
    assert display_name("a%5cb") == "a\\b"
    assert display_name("100%252f") == "100%2f"  # an escaped percent is decoded once



# --- templates, and the other sites' hypervisors (2026-10-21) -----------------------


def test_a_templates_snapshot_is_not_counted(config_path: Path, workspace: Path):
    config = a_config(workspace)
    db = make_db(workspace)
    snapaudit.record_scan(db, snapshots=[
        {"vm": "RockyLinux_10_VMTMPL-LIB", "snapshot": "base", "created_utc": "2026-05-23T16:15:49Z",
         "depth": 0, "template": True},
        {"vm": "solr", "snapshot": "before-upgrade", "created_utc": "2026-09-01T10:00:00Z", "depth": 0}],
        unreadable=[], scanned=58, when="2026-10-02T11:30:00Z")
    state = snapaudit.old_snapshot_state(config, db, now_epoch=NOW_EPOCH)
    assert [s["vm"] for s in state["snapshots"]] == ["solr"] and state["templates"] == 1
    _, body, _ = notify.render_digest(config, db, now=NOW)
    assert "1 old on 58 VM(s) (1 on templates, not counted)" in body and "VMTMPL" not in body


def test_each_sites_hypervisor_is_checked_and_says_so(config_path: Path, workspace: Path):
    from types import SimpleNamespace

    config = a_config(workspace)
    config = replace(config, sites={"ACME-DESK": SimpleNamespace(), "ACME-PVE": SimpleNamespace(),
                                    "ACME-DOCKER": SimpleNamespace(), "ACME-KVM": SimpleNamespace()})
    db = make_db(workspace)
    snapaudit.record_scan(db, snapshots=[], unreadable=[], scanned=58, when="2026-10-02T11:30:00Z")

    def report(site, hypervisor, vms):
        db.record_site_report(site, {"site": site, "hypervisor": hypervisor, "generated_utc": "2026-10-02T11:00:00Z",
                                     "inventory": {"vms": vms, "error": "", "count": len(vms)}})

    report("ACME-DESK", "hyperv", [{"name": "linux-hv01", "snapshots": [
        {"name": "linux-hv01 - (09/01/2026)", "created_utc": "2026-09-01T12:00:00Z", "kind": "recovery"}]},
        {"name": "Win10", "snapshots": []}])
    report("ACME-PVE", "kvm", [{"name": "rocky-pve"}])                    # an older agent
    report("ACME-DOCKER", "docker", [{"name": "gitlab"}])
    report("ACME-KVM", "libvirt", [{"name": "a1-test", "snapshots": None}])
    state = snapaudit.old_snapshot_state(config, db, now_epoch=NOW_EPOCH)
    assert [(s["site"], s["vm"], s["kind"]) for s in state["snapshots"]] == [("ACME-DESK", "linux-hv01", "recovery")]
    assert snapaudit.old_snapshot_summary(state)["old_snapshots"] == 1, "a site's counts in the alarm too"
    _, body, _ = notify.render_digest(config, db, now=NOW)
    assert 'ACME-DESK: linux-hv01: "linux-hv01 - (09/01/2026)" (recovery checkpoint), 31 days old' in body
    assert "ACME-DESK (hyperv): 1 old on 2 VM(s)." in body
    assert "ACME-PVE (kvm): not checked - its agent does not list them yet" in body
    assert "ACME-DOCKER (docker): no snapshots to check." in body
    assert "ACME-KVM (libvirt): none old on 1 VM(s); could not read: a1-test." in body


def test_the_listing_marks_a_templates_snapshots():
    template = _vm("RockyLinux_10_VMTMPL-LIB", "vm-200", [_node("base", datetime(2026, 5, 23, tzinfo=timezone.utc))])
    template.propSet.append(SimpleNamespace(name="config.template", val=True))
    plain = _vm("solr", "vm-41", [_node("before-upgrade", datetime(2026, 9, 1, tzinfo=timezone.utc))])
    snapshots, _, _ = list_all_snapshots([template, plain])
    assert {s["vm"]: s["template"] for s in snapshots} == {"RockyLinux_10_VMTMPL-LIB": True, "solr": False}


# --- the whole list, for a support bundle (support's G4, 2026-11-03) ---------------


def test_the_inventory_lists_every_snapshot_with_whose_it_is_and_why_it_counts_or_not(config_path: Path,
                                                                                          workspace: Path):
    """The export kept counts and the old ones; "space does not come back" needs them all."""
    config = a_config(workspace)
    db = make_db(workspace)
    snapaudit.record_scan(db, snapshots=[
        {"vm": "w11", "snapshot": "vmbackup-20261002T0100", "created_utc": "2026-10-02T01:00:00Z", "depth": 0},
        {"vm": "solr", "snapshot": "before-upgrade", "created_utc": "2026-09-01T00:00:00Z", "depth": 0},
        {"vm": "tmpl-1", "snapshot": "base", "created_utc": "2025-01-10T00:00:00Z", "depth": 0, "template": True},
        {"vm": "mail", "snapshot": "vm-template-snapshot", "created_utc": "2025-01-10T00:00:00Z", "depth": 0},
    ], unreadable=["broken-vm"], scanned=5, when="2026-10-02T11:30:00Z")
    found = snapaudit.inventory(config, db, now_epoch=NOW_EPOCH)
    assert found["threshold_days"] == 7 and found["vcenter"]["unreadable"] == ["broken-vm"]
    rows = {s["vm"]: s for s in found["vcenter"]["snapshots"]}
    assert rows["w11"]["ours"] and not rows["w11"]["counted"] and rows["w11"]["why"] == ""
    assert rows["solr"]["counted"] and rows["solr"]["why"] == "old" and rows["solr"]["age_days"] == 31
    assert rows["tmpl-1"]["why"] == "a template's" and rows["mail"]["why"] == "ignored by name"
    assert not any(r["ours"] for r in (rows["solr"], rows["tmpl-1"], rows["mail"]))
    assert snapaudit.OUR_PREFIXES[0] == pytest.importorskip("vmbackup.engine").SNAPSHOT_PREFIX
    from vmbackup import libvirtcapture

    assert snapaudit.OUR_PREFIXES[1] == libvirtcapture.CHECKPOINT_PREFIX
