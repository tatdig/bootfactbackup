"""Retention that cannot orphan a delta.

The site's prune kept the newest N *runs*. That was correct while every capture was
a full, and it is wrong the moment a chain exists: with a six-run chain, keeping two
runs keeps a delta and its parent — or a delta alone — and the repository then
claims a restore point it cannot produce. Measured on this estate's repository, 22
of 31 runs are deltas, so this is not a hypothetical.

The rule is now "keep the newest N *chains*, whole". For a repository of
independent fulls that is exactly the old behaviour, which is what makes it safe
for the sites that have never seen a delta.
"""

from __future__ import annotations

import json
from pathlib import Path

from vmbackup import chains


def a_run(vm_dir: Path, label: str, *, parent: str = "", image: str = "",
          created: str = "") -> Path:
    run = vm_dir / label
    run.mkdir(parents=True, exist_ok=True)
    name = image or f"{vm_dir.name}-{label}-disk3000.raw"
    (run / name).write_bytes(b"\x00" * 8)
    manifest = {
        "vm": vm_dir.name,
        "created_utc": created or f"{label[:4]}-{label[4:6]}-{label[6:8]}T"
                                  f"{label[9:11]}:{label[11:13]}:{label[13:15]}Z",
        "disks": [{"key": "3000", "image": name, "backup_type": "incremental" if parent else "full",
                   "parent_image": parent or None}],
    }
    (run / "manifest.json").write_text(json.dumps(manifest) + "\n", encoding="utf-8")
    return run


def a_chain(vm_dir: Path, *labels: str) -> None:
    """A full followed by deltas, each pointing at the previous image."""
    previous = ""
    for label in labels:
        run = a_run(vm_dir, label, parent=previous)
        previous = f"{label}/{run.name}" if False else f"{label}/" + (
            json.loads((run / "manifest.json").read_text())["disks"][0]["image"]
        )


def test_independent_fulls_behave_exactly_as_before(tmp_path):
    """The safety property: no delta, no change. A site's own captures are all fulls."""
    vm = tmp_path / "linux-hv01"
    for label in ("20260920T000000Z-aaaa", "20260921T000000Z-bbbb", "20260922T000000Z-cccc"):
        a_run(vm, label)

    doomed = chains.prune_plan(chains.load(vm), 2)

    assert [entry.label for entry in doomed] == ["20260920T000000Z-aaaa"]


def test_a_kept_chain_is_kept_whole(tmp_path):
    """The bug this exists for: keeping 2 runs of a 4-run chain orphans deltas."""
    vm = tmp_path / "dc-kvm.lab_"
    a_chain(vm, "20260917T000000Z-aaaa", "20260918T000000Z-bbbb",
            "20260919T000000Z-cccc", "20260920T000000Z-dddd")

    assert chains.prune_plan(chains.load(vm), 2) == [], (
        "one chain, kept in full, whatever the run count"
    )


def test_the_oldest_chains_go_first_and_whole(tmp_path):
    vm = tmp_path / "dc-kvm.lab_"
    a_chain(vm, "20260917T000000Z-aaaa", "20260918T000000Z-bbbb")
    a_chain(vm, "20260919T000000Z-cccc", "20260920T000000Z-dddd")

    doomed = chains.prune_plan(chains.load(vm), 1)

    assert [entry.label for entry in doomed] == [
        "20260917T000000Z-aaaa", "20260918T000000Z-bbbb"
    ], "both runs of the older chain, oldest first"


def test_keep_zero_means_keep_everything(tmp_path):
    vm = tmp_path / "dc-kvm.lab_"
    a_chain(vm, "20260917T000000Z-aaaa", "20260918T000000Z-bbbb")

    assert chains.prune_plan(chains.load(vm), 0) == []
    assert chains.prune_plan(chains.load(vm), -1) == []


def test_a_delta_whose_full_is_gone_is_its_own_chain_and_is_reported(tmp_path):
    """Retention pruned an old full: the delta is unrestorable, and visible."""
    vm = tmp_path / "dc-kvm.lab_"
    a_run(vm, "20260920T000000Z-dddd", parent="20260917T000000Z-pruned/old.raw")

    stored = chains.load(vm)

    assert [entry.label for entry in chains.orphans(stored)] == ["20260920T000000Z-dddd"]
    assert chains.prune_plan(stored, 1) == [], "an orphan inside the count is kept"
    assert [entry.label for entry in chains.prune_plan(stored, 0)] == []


def test_a_run_whose_manifest_cannot_be_read_is_neither_kept_nor_pruned(tmp_path):
    """Never delete data because its record is illegible.

    An empty `created_utc` would sort such a run as the *oldest* thing in the
    repository, which is precisely the wrong guess: retention cannot tell how old
    it is, so it leaves it alone and reports it.
    """
    vm = tmp_path / "w11"
    good = a_run(vm, "20260920T000000Z-aaaa")
    broken = vm / "20260921T000000Z-bbbb"
    broken.mkdir()
    (broken / "manifest.json").write_text("{not json", encoding="utf-8")

    stored = chains.load(vm)

    assert [entry.label for entry in chains.unmanaged(stored)] == ["20260921T000000Z-bbbb"]
    assert chains.prune_plan(stored, 1) == [], "the only managed run is kept"
    assert [(good / "manifest.json").is_file(), (broken / "manifest.json").is_file()] == [True, True]

    # And with two managed runs the rule still applies to them alone.
    a_run(vm, "20260918T000000Z-cccc")
    doomed = chains.prune_plan(chains.load(vm), 1)
    assert [entry.label for entry in doomed] == ["20260918T000000Z-cccc"], (
        "the unreadable run is not a candidate"
    )


def test_the_order_is_the_one_both_site_prunes_already_used(tmp_path):
    """created_utc first, directory mtime next, then the name."""
    vm = tmp_path / "w11"
    a = a_run(vm, "20260920T000000Z-aaaa", created="2026-09-21T00:00:00Z")
    b = a_run(vm, "20260921T000000Z-bbbb", created="2026-09-20T00:00:00Z")

    stored = chains.load(vm)

    assert [entry.label for entry in stored] == [
        "20260920T000000Z-aaaa", "20260921T000000Z-bbbb"
    ], "created_utc decides, not the directory name"
    assert set(entry.run for entry in stored) == {a, b}


def test_the_chain_is_returned_full_first(tmp_path):
    """A restore applies the full and then each delta, so that is the order."""
    vm = tmp_path / "dc-kvm.lab_"
    a_chain(vm, "20260917T000000Z-aaaa", "20260918T000000Z-bbbb",
            "20260919T000000Z-cccc")

    group = chains.chains(chains.load(vm))[0]

    assert [entry.label for entry in group] == [
        "20260917T000000Z-aaaa", "20260918T000000Z-bbbb", "20260919T000000Z-cccc"
    ]
    assert group[0].is_full and not group[-1].is_full


# --------------------------------------------------------------------------- G3
# Retention never removes the last known-good backup. Keep-N deletes by count,
# not by proof: two bad nights in a row would otherwise rotate the last run
# proved to boot away.

def _booted(run: Path, status: str = "passed") -> None:
    (run / "bootcheck.json").write_text(json.dumps({"status": status,
                                                    "finished_utc": "2026-10-14T06:00:00Z"}))


def test_the_last_known_good_chain_is_kept_beyond_the_count(tmp_path):
    vm = tmp_path / "linux-hv01"
    runs = [a_run(vm, label) for label in ("20261010T000000Z-aaaa", "20261011T000000Z-bbbb",
                                           "20261012T000000Z-cccc", "20261013T000000Z-dddd")]
    _booted(runs[0])
    _booted(runs[3], "failed")
    stored = chains.load(vm)
    doomed = chains.prune_plan(stored, 2)
    assert [entry.label for entry in doomed] == ["20261011T000000Z-bbbb"], "the proved run stays, the other old one goes"
    assert chains.held_back(stored, 2).label == "20261010T000000Z-aaaa"
    assert chains.last_known_good(stored).label == "20261010T000000Z-aaaa"


def test_a_newer_proved_run_lets_the_older_one_go(tmp_path):
    vm = tmp_path / "linux-hv01"
    runs = [a_run(vm, label) for label in ("20261010T000000Z-aaaa", "20261011T000000Z-bbbb",
                                           "20261012T000000Z-cccc")]
    _booted(runs[0])
    _booted(runs[2])
    stored = chains.load(vm)
    assert [entry.label for entry in chains.prune_plan(stored, 2)] == ["20261010T000000Z-aaaa"]
    assert chains.held_back(stored, 2) is None, "the count keeps the last known-good itself"


def test_with_no_proved_run_retention_is_plain_keep_n(tmp_path):
    vm = tmp_path / "linux-hv01"
    runs = [a_run(vm, label) for label in ("20261010T000000Z-aaaa", "20261011T000000Z-bbbb",
                                           "20261012T000000Z-cccc")]
    _booted(runs[0], "failed")
    _booted(runs[1], "inconclusive")
    stored = chains.load(vm)
    assert [entry.label for entry in chains.prune_plan(stored, 2)] == ["20261010T000000Z-aaaa"]
    assert chains.last_known_good(stored) is None and chains.held_back(stored, 2) is None


def test_a_proved_run_inside_an_old_chain_keeps_that_chain_whole(tmp_path):
    vm = tmp_path / "mail01"
    a_chain(vm, "20261001T000000Z-aaaa", "20261002T000000Z-bbbb", "20261003T000000Z-cccc")
    a_chain(vm, "20261008T000000Z-dddd", "20261009T000000Z-eeee")
    a_chain(vm, "20261012T000000Z-ffff")
    _booted(vm / "20261002T000000Z-bbbb")
    doomed = chains.prune_plan(chains.load(vm), 2)
    assert doomed == [], "the proved delta keeps its full and the rest of its chain"


def test_the_same_bytes_carry_the_proof(tmp_path):
    # A verdict is about bytes: a run holding the same image (by digest) as a run
    # that passed is proved too, so the newest such run is the one kept.
    vm = tmp_path / "linux-hv01"
    runs = [a_run(vm, label) for label in ("20261010T000000Z-aaaa", "20261011T000000Z-bbbb",
                                           "20261012T000000Z-cccc", "20261013T000000Z-dddd")]
    for run, digest in zip(runs, ("d1", "d2", "d2", "d3")):
        manifest = json.loads((run / "manifest.json").read_text())
        (run / "manifest.json").write_text(json.dumps(dict(manifest, sha256=digest)))
    _booted(runs[1])
    stored = chains.load(vm)
    assert chains.boot_proven(stored) == {"20261011T000000Z-bbbb", "20261012T000000Z-cccc"}
    assert chains.last_known_good(stored).label == "20261012T000000Z-cccc"
    assert [entry.label for entry in chains.prune_plan(stored, 1)] == \
        ["20261010T000000Z-aaaa", "20261011T000000Z-bbbb"]


# ------------------------------------------------------------------ G3 phase 2
# With the desks' scan verdicts, known-good is booted *and* clean (clean alone
# where nothing is boot-checked); strict: a run with no verdict is not clean.

def _verdicts(vm: str, boot_checked: bool = True, **runs: str) -> dict:
    return {"boot_checked": boot_checked, "runs": {vm: {k.replace("_", "-"): v for k, v in runs.items()}}}


def _three(vm_dir: Path) -> list:
    return [a_run(vm_dir, label) for label in ("20261010T000000Z-aaaa", "20261011T000000Z-bbbb",
                                               "20261012T000000Z-cccc")]


def test_known_good_needs_both_a_passed_boot_and_a_clean_scan(tmp_path):
    vm = tmp_path / "linux-hv01"
    runs = _three(vm)
    _booted(runs[1])
    _booted(runs[2])
    stored = chains.load(vm)
    verdicts = {"boot_checked": True, "runs": {"linux-hv01": {
        "20261010T000000Z-aaaa": "clean", "20261011T000000Z-bbbb": "clean",
        "20261012T000000Z-cccc": "infected"}}}
    labels, proof = chains.known_good(stored, verdicts)
    assert labels == {"20261011T000000Z-bbbb"} and proof == "boot+clean"
    assert chains.last_known_good(stored, labels).label == "20261011T000000Z-bbbb", \
        "the newest booted run is infected: the one before it is the last good"


def test_a_verdict_is_found_by_the_name_the_desk_gives_it(tmp_path):
    """A desk names a machine as its manifest does; a vSphere folder is not that
    name (ACME-VMWARE's vCenter had no known-good though it booted and scanned clean)."""
    vm = tmp_path / "VMware-vCenter-Server-3849bc79"
    runs = _three(vm)
    for run in runs:
        manifest = json.loads((run / "manifest.json").read_text())
        manifest["vm"] = "VMware vCenter Server"
        (run / "manifest.json").write_text(json.dumps(manifest) + "\n", encoding="utf-8")
    _booted(runs[1])
    _booted(runs[2])
    stored = chains.load(vm)
    verdicts = {"boot_checked": True, "runs": {"VMware vCenter Server": {
        "20261011T000000Z-bbbb": "clean", "20261012T000000Z-cccc": "incomplete"}}}
    assert chains.known_good(stored, verdicts) == ({"20261011T000000Z-bbbb"}, "boot+clean")
    verdicts["runs"]["VMware-vCenter-Server-3849bc79"] = {"20261011T000000Z-bbbb": "infected"}
    assert chains.known_good(stored, verdicts)[0] == set(), "a verdict under the folder still comes first"
    other = {"boot_checked": True, "runs": {"Another VM": {"20261011T000000Z-bbbb": "clean"}}}
    assert chains.known_good(stored, other)[0] == set()


def test_a_run_nobody_scanned_is_not_clean(tmp_path):
    vm = tmp_path / "linux-hv01"
    runs = _three(vm)
    _booted(runs[2])
    verdicts = {"boot_checked": True, "runs": {"linux-hv01": {"20261012T000000Z-cccc": "incomplete"}}}
    assert chains.known_good(chains.load(vm), verdicts)[0] == set()
    assert chains.known_good(chains.load(vm), {"boot_checked": True, "runs": {}})[0] == set()


def test_where_nothing_is_boot_checked_clean_alone_is_the_proof(tmp_path):
    vm = tmp_path / "docker-gitlab"
    _three(vm)
    verdicts = {"boot_checked": False, "runs": {"docker-gitlab": {
        "20261010T000000Z-aaaa": "clean", "20261012T000000Z-cccc": "infected"}}}
    stored = chains.load(vm)
    assert chains.known_good(stored, verdicts) == ({"20261010T000000Z-aaaa"}, "clean")
    assert [e.label for e in chains.prune_plan(stored, 1, chains.known_good(stored, verdicts)[0])] == \
        ["20261011T000000Z-bbbb"], "keep 1 keeps the newest, and the clean one beyond it"


def test_a_checked_project_counts_a_run_only_when_its_check_passed(tmp_path):
    """2026-12-09: docker-gitlab's newest run scanned clean but its restore check
    failed; clean alone made it the known-good, and keep-2 would have removed the
    last run whose check passed."""
    vm = tmp_path / "docker-gitlab"
    runs = _three(vm)
    _booted(runs[0])
    _booted(runs[1])
    _booted(runs[2], "failed")
    verdicts = {"boot_checked": False, "runs": {"docker-gitlab": {
        "20261010T000000Z-aaaa": "clean", "20261011T000000Z-bbbb": "clean", "20261012T000000Z-cccc": "clean"}}}
    stored = chains.load(vm)
    good, proof = chains.known_good(stored, verdicts)
    assert good == {"20261010T000000Z-aaaa", "20261011T000000Z-bbbb"} and proof == "boot+clean"
    assert [e.label for e in chains.prune_plan(stored, 1, good)] == ["20261010T000000Z-aaaa"], \
        "keep 1 keeps the newest, and beyond it the newest run whose check passed"


def test_a_project_no_check_has_decided_keeps_clean_alone(tmp_path):
    vm = tmp_path / "host-files"
    runs = _three(vm)
    _booted(runs[2], "inconclusive")
    verdicts = {"boot_checked": False, "runs": {"host-files": {"20261012T000000Z-cccc": "clean"}}}
    assert chains.known_good(chains.load(vm), verdicts) == ({"20261012T000000Z-cccc"}, "clean"), \
        "no health check, nothing running: what was never passed or failed is not a check"


def test_retention_reads_the_stored_verdicts_and_without_them_keeps_phase_one(tmp_path, monkeypatch):
    import json as _json

    vm = tmp_path / "linux-hv01"
    runs = _three(vm)
    _booted(runs[0])
    stored = chains.load(vm)
    assert [e.label for e in chains.prune_plan(stored, 1)] == ["20261011T000000Z-bbbb"], "phase 1: booted is enough"
    path = tmp_path / "scan-verdicts.json"
    monkeypatch.setattr(chains, "SCAN_VERDICTS", path)
    path.write_text(_json.dumps({"boot_checked": True, "runs": {"linux-hv01": {"20261010T000000Z-aaaa": "infected"}}}))
    assert [e.label for e in chains.prune_plan(stored, 1)] == \
        ["20261010T000000Z-aaaa", "20261011T000000Z-bbbb"], "booted but infected protects nothing"
    path.write_text("not json")
    assert chains.load_verdicts() is None, "unreadable: phase 1, never a guess"


# --- P26: older fulls kept as weekly / monthly points ------------------------------


def _weekly_chains(vm_dir: Path, weeks: int) -> list:
    """One chain a week, Sundays, a full and two incrementals each, newest last."""
    from datetime import datetime, timedelta

    start = datetime(2026, 10, 18, 4, 0, 0) - timedelta(weeks=weeks - 1)
    heads = []
    for n in range(weeks):
        day = start + timedelta(weeks=n)
        labels = [(day + timedelta(days=d)).strftime("%Y%m%dT%H%M%SZ") for d in range(3)]
        a_chain(vm_dir, *labels)
        heads.append(labels)
    return heads




def test_weekly_points_keep_older_fulls_alone(tmp_path):
    vm_dir = tmp_path / "vm"
    heads = _weekly_chains(vm_dir, 8)
    doomed = {e.label for e in chains.prune_plan(chains.load(vm_dir), 2, proven=set(), weekly=4)}
    # the newest 2 chains whole; the 2 weeks before them as their fulls alone; older ones gone
    for labels in heads[-2:]:
        assert not doomed & set(labels)
    for labels in heads[-4:-2]:
        assert labels[0] not in doomed and set(labels[1:]) <= doomed
    for labels in heads[:-4]:
        assert set(labels) <= doomed


def test_monthly_points_take_the_newest_full_of_each_month(tmp_path):
    vm_dir = tmp_path / "vm"
    heads = _weekly_chains(vm_dir, 12)   # 2026-08-02 .. 2026-10-18
    doomed = {e.label for e in chains.prune_plan(chains.load(vm_dir), 2, proven=set(), monthly=3)}
    kept_fulls = sorted(labels[0] for labels in heads if labels[0] not in doomed)
    # October's point is 10-18 (inside the 2 chains, so it counts); then 09-27 and 08-30
    assert kept_fulls == ["20260830T040000Z", "20260927T040000Z", "20261011T040000Z", "20261018T040000Z"]


def test_no_points_is_exactly_keep_n(tmp_path):
    vm_dir = tmp_path / "vm"
    _weekly_chains(vm_dir, 5)
    stored = chains.load(vm_dir)
    assert chains.prune_plan(stored, 2, proven=set()) == chains.prune_plan(stored, 2, proven=set(),
                                                                           weekly=0, monthly=0)


def test_the_policy_file_is_per_vm_and_a_bad_entry_is_the_default(tmp_path):
    path = tmp_path / "retention.json"
    assert chains.policy_for("w11", 2, path) == chains.Policy(2)
    assert chains.record_policy("w11", chains.Policy(4, weekly=4, monthly=3), path) is True
    assert chains.record_policy("w11", chains.Policy(4, weekly=4, monthly=3), path) is False
    assert chains.policy_for("w11", 2, path) == chains.Policy(4, 4, 3)
    assert chains.policy_for("app01", 2, path) == chains.Policy(2), "another VM keeps the default"
    assert chains.parse_policy({"keep": 0}) is None and chains.parse_policy({"keep": "x"}) is None
    assert chains.parse_policy({"keep": 1, "weekly": 9999}) is None



# --- P26: a by-hand full does not push the scheduled history out --------------------


def test_a_chain_a_by_hand_full_starts_does_not_count(tmp_path):
    """2026-10-21: two fulls by hand (tests, a re-run) left mail01 one day of
    history under keep 2. A by-hand chain is kept beside the scheduled ones."""
    vm_dir = tmp_path / "vm"
    a_chain(vm_dir, "20261010T040000Z", "20261011T040000Z")       # scheduled
    a_chain(vm_dir, "20261014T040000Z", "20261015T040000Z")       # scheduled
    a_chain(vm_dir, "20261017T040000Z", "20261018T040000Z")       # scheduled
    a_chain(vm_dir, "20261020T111836Z")                            # by hand
    a_chain(vm_dir, "20261021T102635Z")                            # by hand
    stored = chains.load(vm_dir)
    hand = {"20261020T111836Z", "20261021T102635Z"}
    doomed = {e.label for e in chains.prune_plan(stored, 2, proven=set(), hand=hand)}
    assert doomed == {"20261010T040000Z", "20261011T040000Z"}, "the two by hand ride free; the oldest scheduled goes"
    assert {e.label for e in chains.prune_plan(stored, 2, proven=set())} == {
        "20261010T040000Z", "20261011T040000Z", "20261014T040000Z", "20261015T040000Z",
        "20261017T040000Z", "20261018T040000Z"}, "before: counted, and two scheduled chains lost"


def test_a_by_hand_chain_older_than_the_kept_ones_goes_with_them(tmp_path):
    vm_dir = tmp_path / "vm"
    a_chain(vm_dir, "20261010T120000Z")                            # by hand, old
    a_chain(vm_dir, "20261014T040000Z")
    a_chain(vm_dir, "20261017T040000Z")
    doomed = {e.label for e in chains.prune_plan(chains.load(vm_dir), 2, proven=set(),
                                                  hand={"20261010T120000Z"})}
    assert doomed == {"20261010T120000Z"}


def test_the_by_hand_windows_mark_the_runs_inside_them(tmp_path):
    path = tmp_path / "on-demand.json"
    start = chains.on_demand_begin("mail", path)
    assert chains.by_hand("mail", [start, "2001-01-01T00:00:00Z"], path) == {start}, "open: reaches to now"
    chains.on_demand_end("mail", start, path)
    assert chains.by_hand("mail", [start], path) == {start}
    assert chains.by_hand("other", [start], path) == set()


def test_a_run_still_being_finished_is_never_pruned(tmp_path):
    """2026-10-23, ACME-VMWARE: a vSphere capture's engine writes its own manifest
    (finished_utc, no created_utc) and the site's replaces it only after the
    snapshot is removed, ~40 s later. The intake's prune ran in that window, sorted
    the new run oldest and deleted dc-kvm.lab_'s newest full (18 GB) with keep 2."""
    vm = tmp_path / "dc-kvm.lab_"
    a_run(vm, "20261021T040000Z-aaaa")
    a_run(vm, "20261022T040000Z-bbbb")
    fresh = vm / "20261023T162916Z"
    fresh.mkdir()
    (fresh / "dc-kvm.lab_-disk3000.raw").write_bytes(b"\x00" * 8)
    (fresh / "manifest.json").write_text(json.dumps({
        "tool": "vmbackup 0.1.1", "vm": "dc-kvm.lab_", "run_label": "20261023T162916Z",
        "finished_utc": "2026-10-23T16:37:04Z",
        "disks": [{"key": "3000", "image": str(fresh / "dc-kvm.lab_-disk3000.raw"), "backup_type": "full"}]}))

    stored = chains.load(vm)
    assert [entry.label for entry in chains.unmanaged(stored)] == ["20261023T162916Z"]
    assert chains.prune_plan(stored, 2) == [], "the new run is not a candidate, and two chains are kept"
    assert [e.label for e in chains.prune_plan(stored, 1)] == ["20261021T040000Z-aaaa"]
