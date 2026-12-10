"""P30, instant recovery, slice 1: a stored run's disk served as one read-only disk."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from test_libvirtcapture import BLOCK, FakeHost, at, capture
from vmbackup import diskchain, instantview
from vmbackup import libvirtcapture as lc

VIEW = Path(__file__).resolve().parents[2] / "deploy" / "restore-workstation" / "vmbackup-chainview.py"


def chainview():
    spec = importlib.util.spec_from_file_location("vmbackup_chainview_iv", VIEW)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def a_chain(tmp_path):
    """A full, then an incremental that rewrites a block and zeroes another."""
    host = FakeHost()
    host.write("vda", 1)
    host.write("vda", 7)
    host.write("vda", 12)
    capture(tmp_path, host, now=at())
    host.write("vda", 7, b"\x09" * BLOCK)
    host.write("vda", 12, bytes(BLOCK))      # zeroed in the guest: must read as zeros
    host.write("vda", 30)
    capture(tmp_path, host, now=at())
    run_dir, data = lc.stored_runs(tmp_path, host.name)[-1]
    assert data["backup_type"] == "incremental"
    return host, run_dir, data


def test_the_served_disk_is_byte_for_byte_the_guest_and_the_restore(tmp_path):
    host, run_dir, data = a_chain(tmp_path)
    images, changes, size = instantview.layers_for(run_dir, "vda")
    assert len(images) == 2 and changes[0] is None and changes[1].name == "changes-vda.txt"
    served = chainview().Chain([str(i) for i in images], size, [str(c) if c else None for c in changes]).read(0, size)
    assert served == bytes(host.disks["vda"])
    rebuilt = tmp_path / "rebuilt.raw"
    disk = next(d for d in data["disks"] if d["key"] == "vda")
    diskchain.rebuild(diskchain.disk_chain(run_dir, disk), rebuilt, disk["size"])
    assert served == rebuilt.read_bytes(), "the same disk the restore would write"


def test_nbdkit_serves_it_read_only_on_one_address(tmp_path):
    host, run_dir, _ = a_chain(tmp_path)
    started = []

    def popen(argv, **kw):
        started.append(argv)
        return object()

    served = instantview.serve(run_dir, "vda", address="10.255.77.3", port=10900, popen=popen)
    argv = started[0]
    assert argv[:7] == ["nbdkit", "--readonly", "--foreground", "--ipaddr", "10.255.77.3", "--port", "10900"]
    assert argv[7:9] == ["python", instantview.PLUGIN]
    layers = [a for a in argv if a.startswith(("layer=", "changes="))]
    assert layers[0].startswith("layer=") and layers[1].startswith("layer=") and layers[2].startswith("changes=")
    assert argv[-1] == f"size={served['size']}" and served["uri"] == "nbd://10.255.77.3:10900"


def test_an_incremental_without_its_changes_list_is_not_served(tmp_path):
    _host, run_dir, _ = a_chain(tmp_path)
    (run_dir / "changes-vda.txt").unlink()
    with pytest.raises(instantview.InstantViewError, match="no changes-vda.txt"):
        instantview.layers_for(run_dir, "vda")
    with pytest.raises(instantview.InstantViewError, match="holds no disk vdz"):
        instantview.layers_for(run_dir, "vdz")


# --- slice 2: the VM runs from it --------------------------------------------------------

def test_a_writable_export_keeps_every_write_in_nbdkits_scratch(tmp_path):
    host, run_dir, _ = a_chain(tmp_path)
    started = []

    def popen(argv, **kw):
        started.append((argv, kw))
        return object()

    instantview.serve(run_dir, "vda", address="10.255.77.3", port=10900, popen=popen, cow=True,
                      scratch=tmp_path / "scratch")
    argv, kw = started[0]
    assert "--readonly" not in argv and "--filter=cow" in argv
    assert argv.index("--filter=cow") < argv.index("python"), "the filter sits on the chain view"
    assert kw["env"]["TMPDIR"] == str(tmp_path / "scratch") and (tmp_path / "scratch").is_dir()
    # The backup's files are only read: the chain view opens them read-only.
    assert "os.O_RDONLY" in VIEW.read_text()
    # By default the scratch is the repository's staging on the share, not the agent's
    # own disk: a running VM can write as much as its whole disk.
    instantview.serve(run_dir, "vda", address="10.255.77.3", port=10900, popen=popen, cow=True)
    expected = run_dir.resolve().parents[2] / "staging" / "instant"
    assert started[1][1]["env"]["TMPDIR"] == str(expected) and expected.is_dir()


def test_the_instant_guest_is_a_new_guest_whose_disks_are_the_exports():
    import xml.etree.ElementTree as ET

    from test_libvirtcapture import domain_xml

    definition = domain_xml("web1", {"vda": "qcow2", "vdb": "raw"})
    text = instantview.instant_xml(definition, name="web1-instant", exports={"vda": ("10.255.77.3", 10900)},
                                   nvram="", connected=False, description="instant from run1")
    root = ET.fromstring(text)
    assert root.findtext("name") == "web1-instant" and root.find("uuid") is None
    disks = root.findall("./devices/disk")
    assert len(disks) == 1, "a disk not exported (vdb, the CD-ROM) is left behind"
    disk = disks[0]
    assert disk.get("type") == "network" and disk.find("driver").get("type") == "raw"
    source = disk.find("source")
    assert source.get("protocol") == "nbd" and source.find("host").attrib == {"name": "10.255.77.3", "port": "10900"}
    assert disk.find("target").get("dev") == "vda"
    for nic in root.findall("./devices/interface"):
        assert nic.find("link").get("state") == "down" and nic.find("mac") is None


# --- slice 3: starting from a backup (a restore job with instant) ---------------------

import json  # noqa: E402
import xml.etree.ElementTree as ET  # noqa: E402

from tests.test_libvirtrestore import RestoreHost, stored  # noqa: E402
from vmbackup.libvirtcapture import Virsh  # noqa: E402


class InstantHost(RestoreHost):
    """The restore tests' host, plus what an instant start asks of it."""

    def __init__(self, tmp_path, *, pivot_saved=True, copy_fails=False, networks=None, **kw):
        super().__init__(tmp_path, **kw)
        self.pivot_saved, self.copy_fails = pivot_saved, copy_fails
        self.networks = networks if networks is not None else {}

    def __call__(self, command, **kw):
        args = command[4:]
        verb = args[0]
        if verb == "pool-refresh":
            self.calls.append(args)
            return self.ok()
        if verb == "vol-info":
            self.calls.append(args)
            path = self.pools[args[2]] / args[3]
            return self.ok("Name: x\n") if path.exists() else self.err("Storage volume not found")
        if verb == "domname":
            self.calls.append(args)
            return self.ok(self.name + "\n")
        if verb == "net-info":
            self.calls.append(args)
            if args[1] not in self.networks:
                return self.err(f"Network not found: no network with matching name '{args[1]}'")
            return self.ok(f"Name: {args[1]}\nActive: {'yes' if self.networks[args[1]] else 'no'}\n")
        if verb == "blockcopy":
            self.calls.append(args)
            name, target, dest = args[1], args[2], args[3]
            Path(dest).write_bytes(b"copied")
            if self.copy_fails:
                return self.err("block copy still active: the disk went away")
            if self.pivot_saved:
                root = ET.fromstring(self.defined[name])
                for disk in root.findall("./devices/disk"):
                    if disk.find("target").get("dev") == target:
                        for child in list(disk):
                            if child.tag == "source":
                                disk.remove(child)
                        disk.set("type", "file")
                        ET.SubElement(disk, "source", file=dest)
                self.defined[name] = ET.tostring(root, encoding="unicode")
            return self.ok()
        return super().__call__(command, **kw)


class Export:
    def __init__(self):
        self.stderr, self.stopped = None, False

    def poll(self):
        return 0 if self.stopped else None

    def terminate(self):
        self.stopped = True

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.stopped = True


def proved(run_dir):
    (Path(run_dir) / "bootcheck.json").write_text(json.dumps({"status": "passed", "state": "done"}))


def instant(tmp_path, host, **params):
    started = []

    def popen(argv, **kw):
        export = Export()
        started.append((argv, kw, export))
        return export

    virsh = Virsh("qemu:///test", runner=host)
    result = instantview.start_from_backup(host.name, dict(params, instant=True), root=tmp_path, virsh=virsh,
                                           copier=virsh, nvram_pool="bootfact-nvram", address="10.255.77.2",
                                           popen=popen, settle=lambda _s: None)
    return result, started


def test_an_instant_start_runs_the_backup_then_moves_it_while_running(tmp_path):
    host = InstantHost(tmp_path, state="shut off")
    runs = stored(tmp_path, host)
    proved(runs[-1][0])
    result, started = instant(tmp_path, host, new_vm="web1-back")
    assert result["state"] == "success", result
    assert result["metrics"]["status"] == "instant" and result["metrics"]["run"] == runs[-1][0].name
    argv, kw, export = started[0]
    assert argv[:7] == ["nbdkit", "--foreground", "--ipaddr", "10.255.77.2", "--port", "10809", "--filter=cow"]
    assert kw["env"]["TMPDIR"].endswith("staging/instant")
    verbs = [c[0] for c in host.calls]
    assert verbs.index("start") < verbs.index("blockcopy"), "running first, moved after"
    copy = next(c for c in host.calls if c[0] == "blockcopy")
    assert copy[1:3] == ["web1-back", "vda"] and copy[3].endswith("/web1-back-vda.qcow2")
    assert {"--pivot", "--wait", "--transient-job"} <= set(copy) and "qcow2" in copy
    assert "web1-back" in host.running and "network disconnected" in result["evidence"]
    saved = host.defined["web1-back"]
    assert "nbd" not in saved and "web1-back-vda.qcow2" in saved and "state=\"down\"" in saved
    assert export.stopped, "the exports stop once every disk has moved"


def test_an_instant_start_goes_without_what_reaches_the_host_and_says_so(tmp_path):
    """Started at once from the share: as a boot check, never as an ordinary restore (2026-12-04)."""
    from tests.test_libvirtrestore import reaching

    host = InstantHost(tmp_path, state="shut off")
    runs = stored(tmp_path, host)
    proved(runs[-1][0])
    reaching(runs[-1])
    result, _started = instant(tmp_path, host, new_vm="web1-back")
    assert result["state"] == "success", result
    assert "started without what reaches the host: hostdev pci; filesystem mount /srv/share" in result["detail"]
    saved = host.defined["web1-back"]
    assert "hostdev" not in saved and "/srv/share" not in saved


def test_only_a_backup_seen_to_boot_is_started(tmp_path):
    host = InstantHost(tmp_path, state="shut off")
    runs = stored(tmp_path, host)
    result, started = instant(tmp_path, host)
    assert result["metrics"]["status"] == "refused" and "passed a boot check" in result["detail"] and not started
    proved(runs[0][0])
    result, _ = instant(tmp_path, host, at=runs[-1][0].name, plan=True)
    assert result["metrics"]["status"] == "refused" and runs[0][0].name in result["detail"]
    result, _ = instant(tmp_path, host, plan=True)
    assert result["metrics"]["status"] == "plan" and result["metrics"]["run"] == runs[0][0].name, \
        "without at: the newest run proved to boot, not the newest run"


def test_connected_only_when_the_original_is_not_alive(tmp_path):
    """Start it connected when that is safe (2026-10-28)."""
    host = InstantHost(tmp_path, state="running")
    proved(stored(tmp_path, host)[-1][0])
    result, started = instant(tmp_path, host, network=True)
    assert result["metrics"]["status"] == "refused" and not started
    assert "the original 'web1' is running on this host" in result["detail"]
    host.state = "shut off"
    result, _ = instant(tmp_path, host, network=True, new_vm="web1-live")
    assert result["state"] == "success", result
    assert "network connected" in result["evidence"] and "the original 'web1' is shut off" in result["evidence"]
    assert "state=\"down\"" not in host.defined["web1-live"]


def test_a_missing_or_inactive_network_keeps_it_from_starting_connected():
    answers = {("net-info", "lan"): (True, "Name: lan\nActive: no\n")}

    class Host:
        """No guest by that name or UUID; one network down, one missing."""
        def try_run(self, *args):
            return answers.get(tuple(args[:2]), (False, "not found"))

    virsh = Host()
    definition = ("<domain><name>db</name><uuid>u-1</uuid><devices>"
                  "<interface type='network'><source network='lan'/></interface>"
                  "<interface type='network'><source network='gone'/></interface>"
                  "<interface type='direct'><source dev='eth0'/></interface></devices></domain>")
    problems, checked = instantview.network_problems(virsh, definition)
    assert "network 'lan' is not active on this host" in problems
    assert "network 'gone' does not exist on this host" in problems
    assert any("type 'direct'" in p for p in problems)
    assert any("not on this host" in c for c in checked)


def test_a_failed_move_removes_the_new_guest_and_says_what_is_lost(tmp_path):
    host = InstantHost(tmp_path, state="shut off", copy_fails=True)
    proved(stored(tmp_path, host)[-1][0])
    result, _ = instant(tmp_path, host, new_vm="web1-back")
    assert result["state"] == "failed" and "the backup is untouched" in result["detail"]
    assert "wrote while running is gone" in result["detail"]
    assert "web1-back" not in host.defined and "web1-back" not in host.running
    assert not list(host.pools["default"].glob("web1-back*")), "the partial copy is removed"


def test_a_saved_definition_still_on_the_export_is_a_failure(tmp_path):
    host = InstantHost(tmp_path, state="shut off", pivot_saved=False)
    proved(stored(tmp_path, host)[-1][0])
    result, _ = instant(tmp_path, host, new_vm="web1-back")
    assert result["state"] == "failed" and "still has vda" in result["detail"]
    assert "web1-back" not in host.defined


def test_an_instant_start_is_refused_unless_started_and_names_are_new(tmp_path):
    host = InstantHost(tmp_path, state="shut off")
    proved(stored(tmp_path, host)[-1][0])
    assert "always starts" in instant(tmp_path, host, power_on=False)[0]["detail"]
    assert "original's name" in instant(tmp_path, host, new_vm="web1")[0]["detail"]
    (host.pools["default"] / "web1-x-vda.qcow2").write_bytes(b"")
    assert "already holds web1-x-vda.qcow2" in instant(tmp_path, host, new_vm="web1-x")[0]["detail"]


def test_own_address_is_the_route_source():
    import subprocess as sp
    done = lambda argv, **kw: sp.CompletedProcess(argv, 0, "10.255.77.1 dev ens4 src 10.255.77.2 uid 0\n", "")  # noqa: E731
    assert instantview.own_address("10.255.77.1", runner=done) == "10.255.77.2"
