"""The report a remote site builds, and the boot verdict it carries.

`deploy/agent/site-intake.py` runs on the site runner, not here, so nothing
imports it in normal use. Its report is what the appliance believes about a
repository 300 miles away, which makes two things worth testing without a site:

* the boot verdict travels with the right semantics — *never checked* must not
  read as *passed*, and a pass on an older image must not read as a pass on the
  image the site is actually holding;
* the space figures stay per-link, so a hard-linked duplicate is not counted (and
  later "released") twice.

Loaded from the file rather than imported, because it is a script installed by
hand on the runner and there is no package to import it from.
"""

from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path

import pytest

INTAKE_PATH = (
    Path(__file__).resolve().parent.parent.parent / "deploy" / "agent" / "site-intake.py"
)


@pytest.fixture(scope="module")
def intake():
    spec = importlib.util.spec_from_file_location("vmbackup_site_intake", INTAKE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def add_run(root: Path, vm: str, stamp: str, bootcheck: dict | None = None,
            created: str | None = None, image: str | None = None,
            digest: str | None = None, guest_agent: dict | None = None) -> Path:
    """One run directory, the shape `capture()` writes."""
    run = root / "repository" / vm / stamp
    run.mkdir(parents=True, exist_ok=True)
    name = image or f"{vm}-{stamp}-scsi0-0.raw"
    (run / name).write_bytes(b"x" * 65536)
    (run / "manifest.json").write_text(
        json.dumps(
            {
                "vm": vm,
                "vm_id": "id-" + vm,
                "created_utc": created or f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}"
                f"T{stamp[9:11]}:{stamp[11:13]}:{stamp[13:15]}Z",
                # Distinct per run unless asked otherwise: two captures of a VM
                # are normally two different images, and only the unchanged case
                # produces the same digest twice.
                "sha256": digest or (stamp * 8)[:64],
                "checkpoint_type": "Standard",
                "guest_agent": guest_agent,
                "disks": [{"key": "scsi0-0", "format": "vhdx", "image": name}],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    if bootcheck is not None:
        (run / "bootcheck.json").write_text(json.dumps(bootcheck) + "\n", encoding="utf-8")
    return run


def verdict(status: str, finished: str, evidence: str = "heartbeat OK") -> dict:
    return {"status": status, "finished_utc": finished, "evidence": evidence}


def test_a_verdict_on_the_held_image_is_marked_as_such(intake, tmp_path):
    add_run(tmp_path, "linux-hv01", "20260921T195205Z",
            verdict("passed", "2026-09-21T21:28:22Z"))

    report = intake.build_report(tmp_path, "ACME-DESK", "0.1.1")
    vm = report["vms_detail"][0]

    assert vm["bootcheck"]["status"] == "passed"
    assert vm["bootcheck"]["is_newest_run"] is True
    assert vm["bootcheck"]["evidence"] == "heartbeat OK"
    assert vm["bootcheck"]["age_seconds"] >= 0
    assert report["bootchecks"] == {
        "never": 0, "passed": 1, "failed": 0, "inconclusive": 0, "unprovable": 0,
        "checked": 1, "unproved_newest": 0, "no_known_good": 0, "verdicts_utc": "",
    }
    assert vm["last_known_good"]["run"] == "20260921T195205Z"
    assert vm["guest_agent"] is None, "an old capture records nothing, and claims nothing"


def test_the_report_declares_what_the_site_declaration_allows(intake, tmp_path):
    """A capability question needs the whole site file, not the schedule section.

    Measured on ACME-VMWARE 2026-09-24: the report said "no vmware.datastore is
    configured" while the same check run from the timer — which reads the whole
    file — said "no vSphere account", because the report had been handed the
    normalised *schedule* and the `vmware:` block was never in it.
    """
    pytest.importorskip("vmbackup.sitejobsplugins")  # not in a build without vSphere
    (tmp_path / "repository").mkdir()

    # The site's own block, read whole: the vmware account is the missing piece.
    report = intake.build_report(
        tmp_path, "ACME-VMWARE", "0.1.1", hypervisor="vmware",
        schedule={"schedules": {}, "grace_seconds": 21600},
        declaration={"hypervisor": "vmware",
                     "vmware": {"datastore": "bkp_Vol",
                                "creds": str(tmp_path / "absent")}},
    )
    capabilities = report["capabilities"]
    assert "bootcheck" not in capabilities["job_kinds"]
    assert "vSphere account" in capabilities["bootcheck_blocked_by"]

    # And with no declaration at all, the first missing piece is the datastore.
    report = intake.build_report(
        tmp_path, "ACME-VMWARE", "0.1.1", hypervisor="vmware",
        schedule={"schedules": {}, "grace_seconds": 21600},
    )
    assert "datastore" in report["capabilities"]["bootcheck_blocked_by"]

    # hyperv is unaffected: it can always run one.
    report = intake.build_report(tmp_path, "ACME-DESK", "0.1.1", hypervisor="hyperv")
    assert "bootcheck" in report["capabilities"]["job_kinds"]
    assert report["capabilities"]["bootcheck_blocked_by"] == ""


def test_a_silent_guest_is_reported_as_unprovable_rather_than_unproved(intake, tmp_path):
    """Measured shape of the fault: the guest was up and nothing answered.

    The image is not unproved — nobody can prove it, ever — so the report says
    so, carries the sentence that explains it, and keeps it out of
    `unproved_newest`, where it would look like work not yet done.
    """
    silent = {
        "status": "silent", "answering": False, "asked": True,
        "detail": "agent ping failed on the running guest: no agent",
        "source": "qemu-guest-agent", "checked_utc": "2026-09-24T15:35:46Z",
    }
    add_run(tmp_path, "10000", "20260924T153515Z", guest_agent=silent)

    report = intake.build_report(tmp_path, "ACME-PVE", "0.1.1")
    vm = report["vms_detail"][0]

    assert vm["bootcheck"]["status"] == "unprovable"
    assert "cannot be proved to boot" in vm["bootcheck"]["evidence"]
    assert vm["guest_agent"]["status"] == "silent"
    assert "silent" in vm["guest_agent_detail"]
    assert report["bootchecks"]["unprovable"] == 1
    assert report["bootchecks"]["unproved_newest"] == 0, (
        "one dead agent must not be counted as two problems"
    )


def test_a_verdict_on_these_bytes_outranks_a_silent_agent_now(intake, tmp_path):
    """An unchanged capture is hard-linked, so the old verdict still covers it.

    The verdict was taken while the guest answered, on the same bytes: the image
    is proved, whatever the agent is doing at the later capture.
    """
    silent = {"status": "silent", "answering": False, "asked": True,
              "detail": "no answer", "source": "qemu-guest-agent",
              "checked_utc": "2026-09-24T15:35:46Z"}
    add_run(tmp_path, "10000", "20260924T153515Z",
            verdict("passed", "2026-09-24T16:00:00Z"), digest="d" * 64)
    add_run(tmp_path, "10000", "20260924T170000Z", digest="d" * 64,
            guest_agent=silent)

    report = intake.build_report(tmp_path, "ACME-PVE", "0.1.1")

    assert report["vms_detail"][0]["bootcheck"]["status"] == "passed"
    assert report["bootchecks"]["unprovable"] == 0
    assert report["bootchecks"]["unproved_newest"] == 0


def test_a_guest_that_was_powered_off_stays_merely_unproved(intake, tmp_path):
    """`unasked` must not be read as unprovable: the image may boot a good agent."""
    unasked = {"status": "unasked", "answering": False, "asked": False,
               "detail": "the guest was not running",
               "source": "integration-services",
               "checked_utc": "2026-09-24T15:35:46Z"}
    add_run(tmp_path, "linux-hv01", "20260924T153515Z", guest_agent=unasked)

    report = intake.build_report(tmp_path, "ACME-DESK", "0.1.1")

    assert report["vms_detail"][0]["bootcheck"]["status"] == "never"
    assert report["bootchecks"]["unprovable"] == 0
    assert report["bootchecks"]["unproved_newest"] == 1


def test_a_later_capture_makes_the_older_pass_a_stale_verdict(intake, tmp_path):
    """A passing check on yesterday's image does not prove today's boots.

    Captures run on a timer and boot checks cost a full copy, so this is the
    normal state rather than an edge case: the verdict is still reported, and it
    says plainly that it describes an older image.
    """
    add_run(tmp_path, "linux-hv01", "20260921T195205Z",
            verdict("passed", "2026-09-21T21:28:22Z"))
    add_run(tmp_path, "linux-hv01", "20260921T230000Z")

    report = intake.build_report(tmp_path, "ACME-DESK", "0.1.1")
    vm = report["vms_detail"][0]

    assert vm["runs"] == 2
    assert vm["bootcheck"]["status"] == "passed"
    assert vm["bootcheck"]["is_newest_run"] is False, (
        "the verdict describes the old run; the held image has not been checked"
    )
    assert report["bootchecks"]["unproved_newest"] == 1
    assert report["bootchecks"]["passed"] == 1, (
        "the site did prove it can boot an image, which is a fact worth keeping"
    )
    assert vm["bootcheck"]["proves_held_image"] is False


def test_an_unchanged_vm_inherits_the_verdict_without_being_checked_again(
    intake, tmp_path
):
    """The case the boot-check timer depends on.

    Every capture here is a full, and the intake stores a second full that
    matches an older one as a hard link rather than a second copy. So an idle VM
    produces run after run with no `bootcheck.json` of its own while the bytes it
    names have already been booted. Reading that as unproved would send the timer
    back to convert and boot the same image on every tick — 3 GB and a minute of
    work per tick, for ever, on a VM that has not changed.

    The verdict is still reported as taken on an older *run* (that is where the
    file is), but it proves the held image, because it is the same bytes.
    """
    digest = "d" * 64
    add_run(tmp_path, "linux-hv01", "20260921T195205Z",
            verdict("passed", "2026-09-21T21:28:22Z"), digest=digest)
    add_run(tmp_path, "linux-hv01", "20260921T230000Z", digest=digest)

    report = intake.build_report(tmp_path, "ACME-DESK", "0.1.1")
    vm = report["vms_detail"][0]

    assert vm["bootcheck"]["status"] == "passed"
    assert vm["bootcheck"]["is_newest_run"] is False, "the file really is on the older run"
    assert vm["bootcheck"]["proves_held_image"] is True, "same bytes, so the same proof"
    assert report["bootchecks"]["unproved_newest"] == 0
    assert report["bootchecks"]["passed"] == 1


def test_an_image_never_checked_reports_never_rather_than_a_pass(intake, tmp_path):
    add_run(tmp_path, "fresh", "20260921T100000Z")

    report = intake.build_report(tmp_path, "ACME-DESK", "0.1.1")

    assert report["vms_detail"][0]["bootcheck"]["status"] == "never"
    assert report["bootchecks"]["never"] == 1
    assert report["bootchecks"]["checked"] == 0
    assert report["bootchecks"]["passed"] == 0
    assert report["bootchecks"]["unproved_newest"] == 1


def test_a_failed_check_is_reported_with_its_evidence(intake, tmp_path):
    add_run(tmp_path, "dc-kvm", "20260920T201635Z",
            verdict("failed", "2026-09-20T20:20:00Z", "no heartbeat in 300s"))

    report = intake.build_report(tmp_path, "ACME-DESK", "0.1.1")

    assert report["bootchecks"]["failed"] == 1
    assert report["vms_detail"][0]["bootcheck"]["evidence"] == "no heartbeat in 300s"


def test_an_unreadable_verdict_is_not_a_passing_one(intake, tmp_path):
    run = add_run(tmp_path, "linux-hv01", "20260921T195205Z")
    (run / "bootcheck.json").write_text("{ truncated", encoding="utf-8")

    report = intake.build_report(tmp_path, "ACME-DESK", "0.1.1")
    check = report["vms_detail"][0]["bootcheck"]

    assert check["status"] == "never"
    assert check["evidence"] == "verdict unreadable"
    assert report["bootchecks"]["passed"] == 0


def test_an_unknown_verdict_status_is_not_a_pass(intake, tmp_path):
    """A status this code does not know is not evidence of anything."""
    add_run(tmp_path, "linux-hv01", "20260921T195205Z",
            verdict("probably-fine", "2026-09-21T21:28:22Z"))

    report = intake.build_report(tmp_path, "ACME-DESK", "0.1.1")

    assert report["vms_detail"][0]["bootcheck"]["status"] == "never"
    assert report["bootchecks"]["passed"] == 0


def test_prune_keeps_a_transferred_chain_whole(intake, tmp_path):
    """The acceptance test for the hazard that stopped the migration.

    A transferred chain is a full plus its deltas. Keeping two *runs* of this one
    would leave the newest delta and its parent — or the delta alone — and the
    repository would then claim a restore point it cannot produce. `keep=2` is the
    site's configured policy, so this is the policy, not an edge case.
    """
    vm = tmp_path / "repository" / "dc-kvm.lab_"
    labels = ["20260917T060019Z-aaaa1111", "20260918T060022Z-bbbb2222",
              "20260919T060024Z-cccc3333", "20260920T060026Z-dddd4444"]
    previous = ""
    for label in labels:
        run = add_run(tmp_path, "dc-kvm.lab_", label, created=None)
        manifest = json.loads((run / "manifest.json").read_text())
        # Rewrite it as a transferred delta: the chain is what prune must respect.
        name = manifest["disks"][0]["image"]
        manifest["disks"][0]["backup_type"] = "incremental" if previous else "full"
        manifest["disks"][0]["parent_image"] = previous or None
        manifest["created_utc"] = (f"{label[:4]}-{label[4:6]}-{label[6:8]}T"
                                   f"{label[9:11]}:{label[11:13]}:{label[13:15]}Z")
        (run / "manifest.json").write_text(json.dumps(manifest) + "\n", encoding="utf-8")
        previous = f"{label}/{name}"

    removed, _freed = intake.prune(tmp_path, 2, io.StringIO())

    assert removed == [], "a single chain is kept whole however many runs it has"
    for label in labels:
        assert (vm / label).is_dir()

    # And with a second, older chain, only that chain goes.
    for label in ("20260915T060007Z-eeee5555", "20260916T060010Z-ffff6666"):
        run = add_run(tmp_path, "dc-kvm.lab_", label)
        manifest = json.loads((run / "manifest.json").read_text())
        manifest["disks"][0]["backup_type"] = (
            "incremental" if label.endswith("ffff6666") else "full")
        if label.endswith("ffff6666"):
            manifest["disks"][0]["parent_image"] = (
                "20260915T060007Z-eeee5555/"
                + json.loads((vm / "20260915T060007Z-eeee5555" / "manifest.json")
                             .read_text())["disks"][0]["image"])
        manifest["created_utc"] = (f"{label[:4]}-{label[4:6]}-{label[6:8]}T"
                                   f"{label[9:11]}:{label[11:13]}:{label[13:15]}Z")
        (run / "manifest.json").write_text(json.dumps(manifest) + "\n", encoding="utf-8")

    # Two chains, keep 2: nothing goes — the count is chains, not runs.
    removed, _freed = intake.prune(tmp_path, 2, io.StringIO())
    assert removed == [], "two chains and a keep of two is nothing to prune"

    # Keep 1, and the older chain goes whole while the newer is untouched.
    removed, _freed = intake.prune(tmp_path, 1, io.StringIO())

    gone = {path.name for path, _size in removed}
    assert gone == {"20260915T060007Z-eeee5555", "20260916T060010Z-ffff6666"}
    for label in labels:
        assert (vm / label).is_dir(), "the newer chain is untouched"


def test_space_is_attributed_per_link_not_per_run(intake, tmp_path):
    """The identical-full case: two runs, one set of blocks.

    Counting the second copy as stored space would report bytes the site never
    spent, and pruning it would report bytes the filesystem never freed.
    """
    first = add_run(tmp_path, "linux-hv01", "20260921T195205Z")
    second = add_run(tmp_path, "linux-hv01", "20260921T230000Z")
    image_a = next(first.glob("*.raw"))
    image_b = next(second.glob("*.raw"))
    image_b.unlink()
    image_b.hardlink_to(image_a)

    report = intake.build_report(tmp_path, "ACME-DESK", "0.1.1")
    vm = report["vms_detail"][0]

    stat = image_a.stat()
    whole_image = stat.st_blocks * 512
    manifests = sum(
        (run / "manifest.json").stat().st_blocks * 512 for run in (first, second)
    )

    # Each run is charged its own share of the shared blocks, so the two shares
    # add up to the one image the VM actually occupies -- plus both manifests,
    # which are genuinely two files.
    assert vm["stored_bytes"] == whole_image + manifests, (
        f"two links to one image must add up to one copy: got {vm['stored_bytes']} "
        f"for {whole_image} of image blocks plus {manifests} of manifests"
    )
    assert vm["stored_bytes"] < 2 * whole_image, (
        "the second run must not be charged for a copy of the image it shares"
    )
    assert whole_image > 0, "the image's blocks are real and must be counted"


def test_the_report_names_the_site_and_the_agent(intake, tmp_path):
    add_run(tmp_path, "linux-hv01", "20260921T195205Z")

    report = intake.build_report(tmp_path, "ACME-DESK", "0.1.2", last_error="mount went away")

    assert report["site"] == "ACME-DESK"
    assert report["agent_version"] == "0.1.2"
    assert report["hypervisor"] == "hyperv"
    assert report["last_error"] == "mount went away"
    assert report["vms"] == 1 and report["runs"] == 1
    assert report["repository"]["total_bytes"] > 0


def test_the_report_carries_the_schedule_and_whether_it_is_kept(intake, tmp_path):
    """Without this the appliance holds images but no promise, so "this site's VM
    has not been backed up since Tuesday" is a fact nobody can alarm on."""

    from vmbackup.sitesched import load_schedule_config

    add_run(tmp_path, "linux-hv01", "20260920T190000Z", created="2026-09-20T19:00:00Z")
    config = tmp_path / "site.yaml"
    config.write_text(
        "schedules:\n  linux-hv01:\n    days: \"mon,tue,wed,thu,fri,sat,sun\"\n"
        "    time_of_day: \"23:00\"\n    timezone: \"UTC\"\n",
        encoding="utf-8",
    )

    report = intake.build_report(
        tmp_path, "ACME-DESK", "0.1.1",
        schedule=load_schedule_config(config),
        attempts={"linux-hv01": {"attempt_utc": "2026-09-22T11:00:00Z", "ok": False,
                                 "detail": "the host did not confirm the push"}},
    )

    vm = report["vms_detail"][0]
    assert vm["schedule"]["scheduled"] is True
    assert vm["schedule"]["time_of_day"] == "23:00"
    assert vm["schedule"]["last_attempt_ok"] == 0
    assert "did not confirm" in vm["schedule"]["last_attempt_detail"]
    # Two days without a capture on a daily schedule is past gap + grace, and
    # the report has to say so from whatever the clock is now.
    assert report["schedules"]["scheduled"] == 1
    assert report["schedules"]["overdue"] in (0, 1)
    assert report["schedules"]["unscheduled"] == 0


def test_a_vm_with_no_schedule_is_reported_as_unscheduled(intake, tmp_path):
    add_run(tmp_path, "fresh", "20260921T100000Z")

    report = intake.build_report(tmp_path, "ACME-DESK", "0.1.1")

    assert report["vms_detail"][0]["schedule"]["scheduled"] is False
    assert report["schedules"] == {
        "scheduled": 0, "overdue": 0, "never": 0, "unscheduled": 1,
        "failed_attempts": 0, "running": 0,
    }


def test_a_broken_schedule_file_reaches_the_appliance_as_an_error(intake, tmp_path):
    """A misfiled schedule must not read as "nothing is scheduled" — that is a
    claim about the site, and the site did not make it."""
    from vmbackup.sitesched import ScheduleConfigError, load_schedule_config

    add_run(tmp_path, "linux-hv01", "20260921T100000Z")
    broken = tmp_path / "site.yaml"
    broken.write_text("schedules:\n  linux-hv01:\n    days: \"someday\"\n", encoding="utf-8")

    with pytest.raises(ScheduleConfigError):
        load_schedule_config(broken)

    # What main() does with it: the reason travels in last_error, and the report
    # is still written.
    report = intake.build_report(tmp_path, "ACME-DESK", "0.1.1",
                                 "schedules.linux-hv01.days must name at least one weekday")
    assert "must name at least one weekday" in report["last_error"]
    assert report["schedules"]["unscheduled"] == 1


def test_the_share_canary_reads_the_newest_image_across_every_vm(intake, tmp_path):
    """Sorting paths would pick the last VM alphabetically, not the newest image."""
    add_run(tmp_path, "Zulu", "20260901T000000Z")
    newest = add_run(tmp_path, "Alpha", "20260920T000000Z")

    result = intake.share_canary(tmp_path)

    assert result["attempted"] is True
    assert result["image"].startswith(str(newest))
    assert result["ok"] is True and result["bytes"] == 65536


def test_a_site_with_nothing_to_read_is_unmeasured_not_failing(intake, tmp_path, monkeypatch):
    monkeypatch.setattr(intake, "site_storage", lambda *a, **k: {})

    assert intake.share_canary(tmp_path)["attempted"] is False
    block = intake.share_health(tmp_path)  # through the real child process
    assert block["canary_ok"] is None
    assert block["canary_note"] == "no image to read yet"

    assert intake.share_health(None)["canary_ok"] is None  # no root configured


def test_the_report_probes_the_root_it_was_given(intake, tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(intake, "_run_canary",
                        lambda root: seen.append(root) or {"attempted": False})
    monkeypatch.setattr(intake, "site_storage", lambda *a, **k: {"root": "/elsewhere"})

    intake.build_report(tmp_path, "ACME-DESK", "0.1.1")

    assert seen == [str(tmp_path)]


def test_a_stalled_canary_is_abandoned_at_the_deadline(intake, monkeypatch):
    monkeypatch.setattr(intake, "SHARE_CANARY_SECONDS", 0.5)
    monkeypatch.setattr(intake, "_canary_command", lambda root: ["sleep", "30"])

    result = intake._run_canary("ignored")

    assert result["attempted"] is True and result["ok"] is False
    assert result.get("timed_out") is True


def test_share_counters_are_since_the_previous_report(intake, tmp_path, monkeypatch):
    """Kernel counters only grow until a reboot; a total would keep one bad hour
    on the dashboard for ever."""
    state = tmp_path / "share.json"
    counters = {"boot": "boot-a", "retrans": 40, "stamps": [10.0, 20.0]}
    monkeypatch.setattr(intake, "site_storage", lambda *a, **k: {"mount": "/mnt/share"})
    monkeypatch.setattr(intake, "_run_canary", lambda root: {"attempted": False})
    monkeypatch.setattr(intake, "_boot_id", lambda: counters["boot"])
    monkeypatch.setattr(intake, "_mount_retransmissions", lambda mount: counters["retrans"])
    monkeypatch.setattr(intake, "_lost_lock_events", lambda: list(counters["stamps"]))

    first = intake.share_health(tmp_path, state)
    assert first["nfs_retrans"] == -1 and first["lost_locks"] == -1  # no baseline yet

    quiet = intake.share_health(tmp_path, state)
    assert quiet["nfs_retrans"] == 0 and quiet["lost_locks"] == 0

    counters["retrans"], counters["stamps"] = 43, [10.0, 20.0, 30.0]
    bad = intake.share_health(tmp_path, state)
    assert bad["nfs_retrans"] == 3 and bad["lost_locks"] == 1

    counters["boot"], counters["retrans"], counters["stamps"] = "boot-b", 2, [5.0]
    rebooted = intake.share_health(tmp_path, state)
    assert rebooted["nfs_retrans"] == 2 and rebooted["lost_locks"] == 1

    # Without a state file nothing can be said about "since", so nothing is.
    alone = intake.share_health(tmp_path, None)
    assert alone["nfs_retrans"] == -1 and alone["lost_locks"] == -1


def test_retransmissions_are_read_for_this_mount_only(intake):
    stats = (
        "device nas:/other mounted on /mnt/other with fstype nfs4 statvers=1.1\n"
        "\tper-op statistics\n"
        "\t        READ: 10 90 0 0 0 0 0 0\n"
        "device nas:/vmbackup mounted on /mnt/share with fstype nfs4 statvers=1.1\n"
        "\topts:\trw,vers=4.2\n"
        # Same `name: n n` shape, but not ops: counting these is how an idle,
        # healthy mount once reported 254 retransmissions in a minute.
        "\tevents:\t56 579 0 0 3 12 600 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0\n"
        "\tbytes:\t1048576 0 0 0 1048576 0 256 0\n"
        "\tper-op statistics\n"
        "\t        NULL: 0 0 0 0 0 0 0 0\n"
        "\t        READ: 100 103 0 0 0 0 0 0\n"
        "\t       WRITE: 50 52 0 0 0 0 0 0\n"
    )
    assert intake.parse_mount_retransmissions(stats, "/mnt/share") == 5
    assert intake.parse_mount_retransmissions(stats, "/mnt/absent") is None


def test_only_the_kernels_lost_lock_message_counts(intake):
    assert intake.LOST_LOCKS.search("NFS: nas01: lost 3 locks")
    assert not intake.LOST_LOCKS.search("usb 1-1: lost connection; locks released")


def test_each_vm_names_its_last_known_good_run_and_the_site_counts_those_without(intake, tmp_path):
    # Retention keeps the newest run proved to boot; the report says which, and
    # counts the machines that hold none - there retention has nothing to protect.
    add_run(tmp_path, "linux-hv01", "20261010T230000Z", verdict("passed", "2026-10-11T02:00:00Z"))
    add_run(tmp_path, "linux-hv01", "20261011T230000Z", verdict("failed", "2026-10-12T02:00:00Z"))
    add_run(tmp_path, "linux-hv01", "20261012T230000Z")
    add_run(tmp_path, "Alma9-HV", "20261012T230000Z", verdict("failed", "2026-10-13T02:00:00Z"))

    report = intake.build_report(tmp_path, "ACME-DESK", "0.1.1", hypervisor="hyperv")
    by_name = {vm["name"]: vm for vm in report["vms_detail"]}

    assert by_name["linux-hv01"]["last_known_good"]["run"] == "20261010T230000Z"
    assert by_name["Alma9-HV"]["last_known_good"] == {"run": "", "created_utc": "", "proof": "boot"}
    assert report["bootchecks"]["no_known_good"] == 1


def test_where_nothing_is_boot_checked_no_machine_counts_as_lacking_proof(intake, tmp_path):
    add_run(tmp_path, "docker-gitlab", "20261013T060537Z")
    report = intake.build_report(tmp_path, "ACME-DOCKER", "0.1.1", hypervisor="docker")
    assert report["bootchecks"]["no_known_good"] == 0


def test_a_docker_project_no_check_can_judge_is_reported_unprovable_with_the_reason(intake, tmp_path):
    """Docker run, 2026-11-15: the check of a project with no health check was skipped
    and wrote no verdict, so Boot checks and Repository said *never checked*."""
    for project, health in (("nohc", ""), ("db", "healthy"), ("checked", "")):
        run = add_run(tmp_path, project, "20261115T052428Z")
        manifest = json.loads((run / "manifest.json").read_text())
        manifest["containers"] = [{"name": f"{project}-web-1", "service": "web", "state": "running",
                                   "health": health}]
        (run / "manifest.json").write_text(json.dumps(manifest))
    declaration = {"docker": {"projects": {"checked": {"check": {"web": "http://:80/"}}}}}

    report = intake.build_report(tmp_path, "DOCKER-TEST", "0.1.1", hypervisor="docker",
                                 declaration=declaration, with_inventory=False)
    by_name = {vm["name"]: vm["bootcheck"] for vm in report["vms_detail"]}

    assert by_name["nohc"]["status"] == "unprovable"
    assert by_name["nohc"]["evidence"].startswith("skipped: no container of nohc has a health check (web)")
    assert "site.yaml" in by_name["nohc"]["evidence"]
    # A health check, the image's own or the site's, leaves it waiting for its check.
    assert by_name["db"]["status"] == by_name["checked"]["status"] == "never"
    assert report["bootchecks"]["unprovable"] == 1 and report["bootchecks"]["unproved_newest"] == 2


def test_with_scan_verdicts_known_good_is_booted_and_clean(intake, tmp_path, monkeypatch):
    # G3 phase 2: once the manager has sent the desks' verdicts, the report's
    # known-good and its count follow them.
    from vmbackup import chains

    path = tmp_path / "scan-verdicts.json"
    monkeypatch.setattr(chains, "SCAN_VERDICTS", path)
    add_run(tmp_path, "linux-hv01", "20261011T230000Z", verdict("passed", "2026-10-12T02:00:00Z"))
    add_run(tmp_path, "linux-hv01", "20261012T230000Z", verdict("passed", "2026-10-13T02:00:00Z"))
    path.write_text(json.dumps({"received_utc": "2026-10-14T13:00:00Z", "boot_checked": True, "runs": {
        "linux-hv01": {"20261011T230000Z": "clean", "20261012T230000Z": "infected"}}}))

    report = intake.build_report(tmp_path, "ACME-DESK", "0.1.1", hypervisor="hyperv")
    good = report["vms_detail"][0]["last_known_good"]
    assert good["run"] == "20261011T230000Z" and good["proof"] == "boot+clean"
    assert report["bootchecks"]["verdicts_utc"] == "2026-10-14T13:00:00Z"


def test_a_scanned_computer_counts_when_it_has_no_clean_run(intake, tmp_path, monkeypatch):
    # A Windows computer: no boot check, so clean is the proof - and once a desk
    # scans its site it counts toward the alarm (retention there is Windows' own).
    from vmbackup import chains

    path = tmp_path / "scan-verdicts.json"
    monkeypatch.setattr(chains, "SCAN_VERDICTS", path)
    add_run(tmp_path, "PC-TEST01", "20261010T061733Z")
    add_run(tmp_path, "linux-bm01", "20261008T215139Z")
    path.write_text(json.dumps({"boot_checked": False, "runs": {
        "PC-TEST01": {"20261010T061733Z": "infected"}, "linux-bm01": {"20261008T215139Z": "clean"}}}))

    report = intake.build_report(tmp_path, "ACME-WINPC", "0.1.1", hypervisor="windows")
    by_name = {vm["name"]: vm for vm in report["vms_detail"]}
    assert by_name["linux-bm01"]["last_known_good"] == {"run": "20261008T215139Z", "proof": "clean",
                                                       "created_utc": "2026-10-08T21:51:39Z"}
    assert report["bootchecks"]["no_known_good"] == 1


def test_a_pushed_rct_delta_is_filed_on_its_full(intake, tmp_path):
    """The intake files a .delta through vmbackup.hypervrct, on the run it came from."""
    import os as _os
    pytest.importorskip("vmbackup.hypervrct")  # not in a build without Hyper-V
    from test_hypervrct import KEY, SIZE, VM, a_full, a_push

    root = tmp_path / "repo"
    disk = bytearray(SIZE)
    a_full(root, disk, rct_id="rctX:aa:00000000")
    disk[4096:8192] = _os.urandom(4096)
    delta, _ = a_push(tmp_path / "incoming", disk, [(4096, 4096)], "rctX:aa:00000000", "rctX:aa:00000001")
    assert intake.ready_files(delta.parent, 0, "*.delta") == [delta]
    run, descriptor = intake.capture_delta(delta, root, str(Path(__file__).resolve().parents[1]), io.StringIO())
    data = json.loads((run / "manifest.json").read_text())
    assert data["backup_type"] == "incremental" and data["disks"][0]["key"] == KEY
    assert descriptor.name == f"{VM}-20261019T060000Z.json"


def test_a_push_that_died_part_way_is_removed_after_a_day(intake, tmp_path):
    """2026-10-28: a 23.8 GB .part from a failed push filled ACME-DESK's own disk; the
    intake ignores .part files, so nothing ever removed it."""
    import os
    import time

    incoming = tmp_path / "incoming"
    incoming.mkdir()
    old = incoming / "linux-hv01-scsi0-0-20261028T040048Z.delta.part"
    old.write_bytes(b"x" * 1000)
    day_ago = time.time() - 25 * 3600
    os.utime(old, (day_ago, day_ago))
    fresh = incoming / "linux-hv01-scsi0-0-20261029T040000Z.vhdx.part"
    fresh.write_bytes(b"y" * 10)                       # a push in progress: kept
    done = incoming / "linux-hv01-scsi0-0-20261029T040000Z.json"
    done.write_bytes(b"{}")
    state = intake.incoming_state(incoming)
    assert not old.exists() and fresh.exists() and done.exists()
    assert state == {"bytes": 12, "files": 2, "removed_parts": [old.name], "on_share": False}


def test_the_push_sends_the_whole_disk_when_a_delta_would_be_bigger():
    """A delta packs every changed range's bytes, zeros included: after a guest's
    fstrim it can dwarf the disk's own file (PowerShell is not run here, so this
    checks the script says so, in the right place)."""
    script = (Path(__file__).resolve().parents[2] / "deploy" / "hyperv" / "host-push.ps1").read_text()
    guard = script.index("if ($changed -ge $whole) {")
    assert script.index("[uint64]$whole = (Get-Item $frozen).Length") < guard
    assert "pushing it whole instead" in script[guard:guard + 400] and "$changes = $null" in script[guard:guard + 400]
    assert guard < script.index("Write-Delta $frozen $offs $lens $local"), "decided before the delta is written"
    assert "${key}:" in script[guard:guard + 400], "braced: '$key:' would be read as a drive-qualified variable"


def test_the_report_reads_the_managers_copy_when_the_site_file_schedules_nothing(intake, tmp_path):
    """Review 2026-11-09: every site reported all its VMs unscheduled, so its
    overdue count could never fire. A site file with schedules still wins."""
    from vmbackup.ownsched import store

    store(tmp_path, {"schedules": {"a1-test": {"days": "mon", "time_of_day": "02:00",
                                               "timezone": "UTC", "enabled": 1}},
                     "window": None, "grace_seconds": 21600, "margin_seconds": 7200,
                     "sent_utc": "2026-09-22T00:00:00Z"}, received_utc="2026-09-22T00:00:01Z")
    site_file = tmp_path / "site.yaml"
    site_file.write_text("root: /srv/backups\n", encoding="utf-8")

    schedule, _attempts, error = intake.load_schedule(
        str(site_file), str(tmp_path / "site-schedule.json"), str(tmp_path))
    assert error == "" and set(schedule["schedules"]) == {"a1-test"}
    assert schedule["source"] == "manager"

    site_file.write_text('schedules:\n  linux-hv01:\n    days: "mon"\n', encoding="utf-8")
    schedule, _attempts, error = intake.load_schedule(
        str(site_file), str(tmp_path / "site-schedule.json"), str(tmp_path))
    assert set(schedule["schedules"]) == {"linux-hv01"} and "source" not in schedule


def test_a_descriptor_is_kept_while_its_delta_waits(intake, tmp_path):
    """Review 2026-12-03: only a .vhdx counted as a descriptor's disk, so a pushed
    RCT delta not filed in the same pass - still a .part, not yet quiet, or set
    aside to retry - lost its descriptor and could never be filed."""
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    kept = {
        "linux-hv01-20261203T040000Z.json": "linux-hv01-scsi0-0-20261203T040000Z.delta.part",
        "linux-hv01-20261203T050000Z.json": "linux-hv01-scsi0-0-20261203T050000Z.delta",
        "linux-hv01-20261203T060000Z.json": "linux-hv01-scsi0-0-20261203T060000Z.vhdx",
    }
    for descriptor, disk in kept.items():
        (incoming / descriptor).write_text("{}")
        (incoming / disk).write_bytes(b"x")
    alone = incoming / "linux-hv01-20261203T070000Z.json"
    alone.write_text("{}")

    assert intake.prune_descriptors(incoming) == 1
    assert not alone.exists()
    assert all((incoming / descriptor).exists() for descriptor in kept)
