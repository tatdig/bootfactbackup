"""Every kind of site is declared once (vmbackup.sitekinds, TODO P38), and every
list of kinds is read from there."""

import importlib.util
from pathlib import Path

from vmbackup import inventory, siteboot, sitejobs, sitekinds

REPO = Path(__file__).resolve().parents[2]


def _script(name, file):
    spec = importlib.util.spec_from_file_location(name, REPO / "deploy" / "agent" / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_lists_of_kinds_are_the_ones_they_were():
    # Read from the declarations now; the values are what each list said by hand.
    assert sitejobs.CAPTURE_HYPERVISORS == ("docker", "hyperv", "kvm", "libvirt", "vmware", "windows")
    assert sitejobs.BOOTCHECK_HYPERVISORS == ("docker", "hyperv", "kvm", "libvirt", "vmware")
    assert sitejobs.RENAME_HYPERVISORS == ("hyperv", "libvirt", "vmware")
    assert siteboot.BOOT_CHECKED_KINDS == ("hyperv", "kvm", "libvirt", "vmware")
    pluggable = {"vmware": "VMware vSphere", "kvm": "Proxmox", "hyperv": "Hyper-V", "windows": "physical computer"}
    assert sitejobs.PLUGGABLE == inventory.PLUGGABLE == pluggable


def test_the_runners_take_their_modules_from_the_declarations():
    jobs = _script("vmbackup_site_jobs_kinds", "site-jobs.py")
    check = _script("vmbackup_site_bootcheck_kinds", "site-bootcheck.py")
    assert jobs.handler_modules() == sitekinds.modules("jobs")
    assert set(jobs.handler_modules()) == {k.name for k in sitekinds.KINDS}
    assert check.check_modules() == sitekinds.modules("check") == {
        "docker": "vmbackup.agentcheck_docker", "hyperv": "vmbackup.agentcheck_hyperv", "kvm": "vmbackup.agentcheck_proxmox",
        "libvirt": "vmbackup.agentcheck_libvirt", "vmware": "vmbackup.agentcheck_vmware"}
    # No runner lists the kinds by hand any more.
    for file in ("site-jobs.py", "site-bootcheck.py"):
        text = (REPO / "deploy" / "agent" / file).read_text()
        assert "HANDLER_MODULES" not in text and "CHECK_MODULES" not in text


def test_every_kind_this_build_has_is_whole():
    for kind in sitekinds.KINDS:
        assert kind.title and kind.jobs, kind.name
        module = sitekinds.load(kind.jobs)
        if module is None:
            # A build may leave a kind out, never one every build has.
            assert not kind.always, kind.name
            continue
        assert callable(module.bind) and isinstance(module.KINDS, dict), kind.name
        if kind.captures:
            assert "capture" in module.KINDS, kind.name
        if kind.check:
            assert callable(sitekinds.load(kind.check).RUN), kind.name
        # A kind proved by booting has a boot-check timer; one that can be asked for
        # a boot check has a job for it.
        if kind.boot_proved:
            assert kind.check and kind.boot_check, kind.name
        if kind.boot_check:
            assert "bootcheck" in module.KINDS, kind.name
        # What it declares by name is there.
        assert callable(sitekinds.function(kind.lister)), kind.name
        for ref in (kind.capture_ready, kind.bootcheck_ready):
            if ref:
                assert callable(sitekinds.function(ref)), (kind.name, ref)
        if kind.keeps:
            assert kind.settings, kind.name


def test_the_report_and_retention_ask_the_kind():
    intake = _script("vmbackup_site_intake_kinds", "site-intake.py")
    assert intake._has_section("vmware", "cleanup") and intake._has_section("kvm", "proxmox")
    assert not intake._has_section("libvirt", "cleanup") and not intake._has_section("xen", "proxmox")
    assert intake._retention_default("vmware", {"vmware": {"keep_chains": 5}}) == 5
    assert intake._retention_default("docker", {"docker": {"keep": 3}}) == 3
    # Another kind's key, a kind with none, nonsense: the default.
    assert intake._retention_default("libvirt", {"vmware": {"keep_chains": 5}}) == 2
    assert intake._retention_default("vmware", {"vmware": {"keep_chains": "many"}}) == 2
    text = (REPO / "deploy" / "agent" / "site-intake.py").read_text()
    assert 'hypervisor == "vmware"' not in text and 'hypervisor == "kvm"' not in text


def test_a_module_a_build_left_out_is_none_and_a_broken_one_raises(monkeypatch, tmp_path):
    assert sitekinds.load("vmbackup.agentjobs_nowhere") is None
    broken = tmp_path / "sitekinds_broken_probe.py"
    broken.write_text("import vmbackup_no_such_dependency\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        sitekinds.load("sitekinds_broken_probe")
    except ModuleNotFoundError as exc:
        assert exc.name == "vmbackup_no_such_dependency"
    else:
        raise AssertionError("a module whose own import fails must not pass for a missing one")


def test_a_kind_is_found_by_what_site_yaml_says():
    assert sitekinds.kind(" LibVirt ").name == "libvirt"
    assert sitekinds.kind("xen") is None and sitekinds.kind("") is None
