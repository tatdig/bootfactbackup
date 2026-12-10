"""Restores and boot checks on a plain KVM host (vmbackup.libvirtrestore).

Runs are made by the real capture against the capture tests' fake host; this
host also keeps storage pools (files in a directory), defined domains and a
boot that the test decides the outcome of. What is tested is the policy: a new
guest every time (name, UUID, MACs), off the wire unless asked, never started
and connected at once, the disks being the run's chain rebuilt, the NVRAM put
back, nothing left behind by a failure or by a boot check, and the verdict
filed beside the run.
"""

import json
import shutil
import subprocess
import threading
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from tests.test_libvirtcapture import BLOCK, SIZE, FakeHost, at, capture, domain_xml
from vmbackup import libvirtcapture as lc
from vmbackup import libvirtrestore as lr


class RestoreHost(FakeHost):
    def __init__(self, tmp_path, boot="answers", **kw):
        super().__init__(**kw)
        self.pools = {"default": tmp_path / "pool-default", "bootfact-nvram": tmp_path / "pool-nvram"}
        for path in self.pools.values():
            path.mkdir()
        self.defined = {}       # name -> xml
        self.running = set()
        self.boot = boot        # answers | silent | stops | stuck
        self.free = 10 * 2**30
        self.fail_define = False

    def xml(self):
        return domain_xml(self.name, self.formats, agent=self.agent,
                          nvram=f"{self.pools['bootfact-nvram']}/{{name}}_VARS.fd" if self.nvram else "")

    def __call__(self, command, **kw):
        args = command[4:]
        verb = args[0]
        if verb in ("list",) or (verb in ("domstate", "dumpxml", "start", "destroy") and args[-1] in self.defined) \
                or verb in ("pool-info", "pool-dumpxml",
                            "vol-create-as", "vol-upload", "vol-delete", "define", "undefine",
                            "domblkstat") or (verb == "qemu-agent-command" and args[1] in self.defined):
            self.calls.append(args)
            return self.restore_verb(verb, args)
        return super().__call__(command, **kw)

    def restore_verb(self, verb, args):
        if verb == "list":
            return self.ok("\n".join([self.name, *self.defined]) + "\n")
        if verb == "pool-info":
            if args[1] not in self.pools:
                return self.err(f"Storage pool not found: no storage pool with matching name '{args[1]}'")
            return self.ok(f"Name: {args[1]}\nState: running\n")
        if verb == "pool-dumpxml":
            if args[1] not in self.pools:
                return self.err(f"Storage pool not found: no storage pool with matching name '{args[1]}'")
            return self.ok(f"<pool type='dir'><name>{args[1]}</name><available unit='bytes'>{self.free}</available>"
                           f"<target><path>{self.pools[args[1]]}</path></target></pool>")
        if verb == "vol-create-as":
            (self.pools[args[1]] / args[2]).write_bytes(b"")
            return self.ok()
        if verb == "vol-upload":
            shutil.copyfile(args[4], self.pools[args[2]] / args[3])
            return self.ok()
        if verb == "vol-delete":
            (self.pools[args[2]] / args[3]).unlink()
            return self.ok()
        if verb == "define":
            if self.fail_define:
                return self.err("XML error: something")
            xml = Path(args[1]).read_text()
            root = ET.fromstring(xml)
            assert root.find("uuid") is None
            for nic in root.findall("./devices/interface"):
                assert nic.find("mac") is None
                ET.SubElement(nic, "mac", address="52:54:00:aa:bb:cc")
            self.defined[root.findtext("name")] = ET.tostring(root, encoding="unicode")
            return self.ok()
        if verb == "undefine":
            self.defined.pop(args[1], None)
            return self.ok()
        name = args[-1] if verb != "qemu-agent-command" else args[1]
        if verb == "dumpxml":
            return self.ok(self.defined[name])
        if verb == "start":
            self.running.add(name)
            return self.ok()
        if verb == "destroy":
            self.running.discard(name)
            return self.ok()
        if verb == "domstate":
            if self.boot == "stops":
                return self.ok("shut off\n")
            return self.ok("running\n" if name in self.running else "shut off\n")
        if verb == "domblkstat":
            read = 0 if self.boot == "stuck" else 200 * 2**20
            return self.ok(f"{args[2]} rd_bytes {read}\n")
        if verb == "qemu-agent-command":
            return self.ok('{"return":{}}') if self.boot == "answers" else self.err("Guest agent is not responding")
        raise AssertionError(verb)


def convert(command, **_kw):
    """qemu-img convert, played by a copy (the bytes are what the test compares)."""
    assert command[:2] == ["qemu-img", "convert"]
    shutil.copyfile(command[-2], command[-1])
    return subprocess.CompletedProcess(command, 0, "", "")


def stored(tmp_path, host, *writes):
    """A full and an incremental of ``host``'s domain in the repository."""
    host.write("vda", 1)
    capture(tmp_path, host, now=at())
    for block in writes or (5,):
        host.write("vda", block)
    capture(tmp_path, host, now=at())
    return lc.stored_runs(tmp_path, host.name)


def restore(tmp_path, host, **params):
    return lr.restore_domain(host.name, params, root=tmp_path, virsh=lc.Virsh("qemu:///test", runner=host),
                             runner=convert)


def test_a_restore_is_a_new_guest_off_the_wire(tmp_path):
    host = RestoreHost(tmp_path)
    runs = stored(tmp_path, host)
    result = restore(tmp_path, host, new_vm="web1-copy")
    assert result["state"] == "success", result
    assert "network disconnected (link down), not started" in result["evidence"]
    xml = ET.fromstring(host.defined["web1-copy"])
    assert xml.findtext("name") == "web1-copy" and xml.find("uuid") is None
    assert runs[-1][0].name in xml.findtext("description")
    disks = xml.findall("./devices/disk")
    assert [d.find("target").get("dev") for d in disks] == ["vda"]  # the CD-ROM stays behind
    assert disks[0].find("source").get("file") == str(host.pools["default"] / "web1-copy-vda.qcow2")
    assert disks[0].find("driver").get("type") == "qcow2"
    assert (host.pools["default"] / "web1-copy-vda.qcow2").read_bytes() == bytes(host.disks["vda"])
    assert xml.findtext("./os/nvram") == str(host.pools["bootfact-nvram"] / "web1-copy_VARS.fd")
    assert (host.pools["bootfact-nvram"] / "web1-copy_VARS.fd").read_bytes() == host.nvram_bytes
    assert host.running == set()
    assert not (tmp_path / "restore-staging" / "web1-copy").exists()


def test_the_default_name_is_stamped_and_never_the_originals(tmp_path):
    host = RestoreHost(tmp_path)
    stored(tmp_path, host)
    result = restore(tmp_path, host)
    assert result["state"] == "success"
    (name,) = host.defined
    assert name.startswith("web1-restored-")
    refused = restore(tmp_path, host, new_vm="web1")
    assert refused["state"] == "failed" and "original's name" in refused["detail"]
    taken = restore(tmp_path, host, new_vm=name)
    assert taken["state"] == "failed" and "already exists" in taken["detail"]


def test_started_and_connected_at_once_is_refused(tmp_path):
    host = RestoreHost(tmp_path)
    stored(tmp_path, host)
    result = restore(tmp_path, host, power_on=True, network=True)
    assert result["state"] == "failed" and "twin of a production machine" in result["detail"]
    assert host.defined == {}


def test_started_or_connected_alone(tmp_path):
    host = RestoreHost(tmp_path)
    stored(tmp_path, host)
    assert restore(tmp_path, host, new_vm="a", power_on=True)["state"] == "success"
    assert "a" in host.running
    assert ET.fromstring(host.defined["a"]).find("./devices/interface/link").get("state") == "down"
    assert restore(tmp_path, host, new_vm="b", network=True)["state"] == "success"
    assert ET.fromstring(host.defined["b"]).find("./devices/interface/link").get("state") == "up"
    assert "b" not in host.running


def test_a_plan_writes_nothing(tmp_path):
    host = RestoreHost(tmp_path)
    stored(tmp_path, host)
    result = restore(tmp_path, host, plan=True, new_vm="x")
    assert result["state"] == "success" and result["metrics"]["status"] == "plan"
    assert host.defined == {} and not list(host.pools["default"].iterdir())


def test_an_older_run_by_name_or_time(tmp_path):
    host = RestoreHost(tmp_path)
    runs = stored(tmp_path, host)
    first = runs[0][0].name
    content_then = bytearray(SIZE)
    content_then[1 * BLOCK:2 * BLOCK] = bytes([2]) * BLOCK
    assert restore(tmp_path, host, new_vm="old", at=first)["state"] == "success"
    assert (host.pools["default"] / "old-vda.qcow2").read_bytes() == bytes(content_then)
    assert restore(tmp_path, host, new_vm="none", at="2000-01-01T00:00:00Z")["state"] == "failed"


def test_a_failed_define_leaves_nothing(tmp_path):
    host = RestoreHost(tmp_path)
    stored(tmp_path, host)
    host.fail_define = True
    result = restore(tmp_path, host, new_vm="x")
    assert result["state"] == "failed" and "XML error" in result["detail"]
    assert not list(host.pools["default"].iterdir()) and not list(host.pools["bootfact-nvram"].iterdir())


def test_stray_parameters_and_folders_are_refused(tmp_path):
    host = RestoreHost(tmp_path)
    stored(tmp_path, host)
    assert "does not take" in restore(tmp_path, host, replace=True)["detail"]
    assert "no folders" in restore(tmp_path, host, folder="prod")["detail"]
    assert "not a valid name" in restore(tmp_path, host, new_vm="bad name")["detail"]


def test_a_missing_image_in_the_chain_is_refused(tmp_path):
    host = RestoreHost(tmp_path)
    runs = stored(tmp_path, host)
    full = runs[0][0] / runs[0][1]["disks"][0]["image"]
    full.unlink()
    result = restore(tmp_path, host, new_vm="x")
    assert result["state"] == "failed" and result["metrics"]["status"] == "refused"
    assert "need exactly one" in result["detail"] or "missing" in result["detail"]
    assert host.defined == {}


def damage(run):
    """Flip a byte of a run's image where it holds data, as bit rot or a swap would."""
    image = run[0] / run[1]["disks"][0]["image"]
    with open(image, "r+b") as handle:
        handle.seek(5 * BLOCK)
        byte = handle.read(1)
        handle.seek(5 * BLOCK)
        handle.write(bytes([byte[0] ^ 0xFF]))


def test_a_damaged_image_is_never_restored(tmp_path):
    """2c-restore review: each chain member is checked against its recorded digest."""
    host = RestoreHost(tmp_path)
    runs = stored(tmp_path, host)
    damage(runs[-1])
    result = restore(tmp_path, host, new_vm="x")
    assert result["state"] == "failed" and "does not match the digest" in result["detail"], result
    assert host.defined == {} and not list(host.pools["default"].iterdir())


def test_a_damaged_image_fails_its_boot_check_and_says_so(tmp_path):
    host = RestoreHost(tmp_path, boot="answers")
    runs = stored(tmp_path, host)
    damage(runs[-1])
    result = boot(tmp_path, host)
    assert result["metrics"]["status"] == "failed" and "does not match the digest" in result["detail"]
    filed = json.loads((runs[-1][0] / "bootcheck.json").read_text())
    assert filed["status"] == "failed", "a damaged run is filed as failed, never left as it was"
    assert host.defined == {} and host.running == set()


@pytest.mark.parametrize("field,value", [("key", "../../../../tmp/x"), ("image", "/etc/hostname"),
                                         ("image", "../../etc/hostname"), ("config", "../../etc/hostname")])
def test_a_manifest_names_nothing_outside_its_run(tmp_path, field, value):
    host = RestoreHost(tmp_path)
    runs = stored(tmp_path, host)
    manifest_path = runs[-1][0] / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    if field == "config":
        manifest["config"] = value
    else:
        manifest["disks"][0][field] = value
    manifest_path.write_text(json.dumps(manifest))
    result = restore(tmp_path, host, new_vm="x")
    assert result["metrics"]["status"] == "refused", result
    assert host.defined == {} and not (tmp_path / "restore-staging").exists()


def boot(tmp_path, host):
    return lr.boot_check(host.name, root=str(tmp_path), virsh=lc.Virsh("qemu:///test", runner=host),
                         timeout=30, poll=1, runner=convert, sleep=lambda _s: None,
                         clock=iter(range(0, 10000)).__next__)


@pytest.mark.parametrize("behaviour,verdict", [("answers", "passed"), ("silent", "inconclusive"),
                                               ("stops", "failed"), ("stuck", "failed")])
def test_a_boot_check_judges_and_leaves_nothing(tmp_path, behaviour, verdict):
    host = RestoreHost(tmp_path, boot=behaviour)
    runs = stored(tmp_path, host)
    result = boot(tmp_path, host)
    assert result["metrics"]["status"] == verdict, result
    assert (result["state"] == "success") == (verdict == "passed")
    filed = json.loads((runs[-1][0] / "bootcheck.json").read_text())
    assert filed["status"] == verdict and filed["check"] == "libvirt-restore" and filed["run"] == runs[-1][0].name
    assert host.defined == {} and host.running == set()
    assert not list(host.pools["default"].iterdir()) and not list(host.pools["bootfact-nvram"].iterdir())


def test_the_throwaway_has_no_network_and_an_agent_channel(tmp_path):
    host = RestoreHost(tmp_path, agent=False)
    stored(tmp_path, host)
    seen = {}
    original = host.restore_verb

    def spy(verb, args):
        out = original(verb, args)
        if verb == "define":
            seen["xml"] = host.defined[ET.fromstring(Path(args[1]).read_text()).findtext("name")]
        return out

    host.restore_verb = spy
    # The capture saw no agent channel, so the agent was "silent": refused.
    refused = boot(tmp_path, host)
    assert refused["metrics"]["status"] == "refused"
    host.agent = True
    host.write("vda", 9)
    capture(tmp_path, host, now=at())
    host.agent = False  # the definition the run keeps has the channel now
    boot(tmp_path, host)
    xml = ET.fromstring(seen["xml"])
    assert xml.findtext("name") == "web1-bootcheck"
    assert xml.findall("./devices/interface") == []
    assert any(c.find("target").get("name") == "org.qemu.guest_agent.0" for c in xml.findall("./devices/channel"))


def test_a_scaffolding_failure_is_not_a_verdict(tmp_path):
    host = RestoreHost(tmp_path)
    runs = stored(tmp_path, host)
    host.fail_define = True
    result = boot(tmp_path, host)
    assert result["state"] == "failed" and "XML error" in result["detail"]
    assert not (runs[-1][0] / "bootcheck.json").exists()


def without_default(tmp_path, host, *, restore_pool=True):
    """A host as installing libvirt leaves it (Debian 13): no pool "default"; with
    host-setup.sh's own where it has run."""
    shutil.rmtree(host.pools.pop("default"))
    if restore_pool:
        host.pools[lr.FALLBACK_POOL] = tmp_path / "pool-restore"
        host.pools[lr.FALLBACK_POOL].mkdir()


def test_without_a_default_pool_the_boot_check_uses_host_setups(tmp_path):
    """acme-kvm, Debian 13, 2026-11-16: every boot check failed on "no storage pool with
    matching name 'default'"; host-setup.sh now makes one of its own."""
    host = RestoreHost(tmp_path)
    stored(tmp_path, host)
    without_default(tmp_path, host)
    result = boot(tmp_path, host)
    assert result["metrics"]["status"] == "passed", result
    assert ("vol-create-as", lr.FALLBACK_POOL) in [tuple(c[:2]) for c in host.calls]
    assert not list(host.pools[lr.FALLBACK_POOL].iterdir())


def test_an_agent_whose_config_names_default_finds_host_setups_too(tmp_path):
    """The soak's agent, 2026-11-16: vmbackup-agent-init had written restore_pool:
    "default" into its site.yaml, so the first fix never reached it."""
    host = RestoreHost(tmp_path)
    stored(tmp_path, host)
    without_default(tmp_path, host)
    result = lr.boot_check(host.name, root=str(tmp_path), virsh=lc.Virsh("qemu:///test", runner=host),
                           pool="default", timeout=30, poll=1, runner=convert, sleep=lambda _s: None,
                           clock=iter(range(0, 10000)).__next__)
    assert result["metrics"]["status"] == "passed", result
    assert lr.choose_pool(lc.Virsh("qemu:///test", runner=host), "default") == lr.FALLBACK_POOL


def test_with_no_pool_at_all_the_boot_check_says_what_to_do(tmp_path):
    host = RestoreHost(tmp_path)
    runs = stored(tmp_path, host)
    without_default(tmp_path, host, restore_pool=False)
    result = boot(tmp_path, host)
    assert result["state"] == "failed" and "host-setup.sh" in result["detail"], result
    assert not (runs[-1][0] / "bootcheck.json").exists()


def test_a_host_with_a_default_pool_keeps_it_and_a_named_pool_wins(tmp_path):
    host = RestoreHost(tmp_path)
    stored(tmp_path, host)
    host.pools[lr.FALLBACK_POOL] = tmp_path / "pool-restore"
    host.pools[lr.FALLBACK_POOL].mkdir()
    virsh = lc.Virsh("qemu:///test", runner=host)
    assert lr.choose_pool(virsh) == "default" and lr.choose_pool(virsh, " ") == "default"
    assert lr.choose_pool(virsh, "fast") == "fast"


def test_without_a_default_pool_a_restore_goes_to_host_setups(tmp_path):
    host = RestoreHost(tmp_path)
    stored(tmp_path, host)
    without_default(tmp_path, host)
    result = restore(tmp_path, host, plan=True)
    assert result["state"] == "success" and f"on pool {lr.FALLBACK_POOL}" in result["evidence"], result
    # A host with neither is refused, saying what to do.
    host.pools.pop(lr.FALLBACK_POOL)
    refused = restore(tmp_path, host, plan=True)
    assert refused["metrics"]["status"] == "refused" and "host-setup.sh" in refused["detail"]


def test_restored_xml_keeps_what_matters():
    definition = ("<domain type='kvm'><name>web1</name><uuid>u</uuid><genid>g</genid><memory>1024</memory>"
                  "<os firmware='efi'><nvram template='/usr/share/OVMF/OVMF_VARS.fd'>/n/web1_VARS.fd</nvram></os><devices>"
                  "<disk type='block' device='disk'><driver name='qemu' type='raw'/><source dev='/dev/vg/web1'/>"
                  "<target dev='vda'/></disk>"
                  "<interface type='bridge'><mac address='52:54:00:01:02:03'/><source bridge='br0'/>"
                  "<target dev='vnet0'/><model type='virtio'/></interface></devices></domain>")
    out = ET.fromstring(lr.restored_xml(definition, name="web1-r", volumes={"vda": "/p/web1-r-vda.qcow2"},
                                        nvram="/n/web1-r_VARS.fd", connected=False, interfaces=True,
                                        description="d"))
    disk = out.find("./devices/disk")
    assert (disk.get("type"), disk.find("driver").get("type"), disk.find("source").get("file")) == \
        ("file", "qcow2", "/p/web1-r-vda.qcow2")
    nic = out.find("./devices/interface")
    assert nic.find("mac") is None and nic.find("target") is None
    assert nic.find("source").get("bridge") == "br0" and nic.find("link").get("state") == "down"
    assert out.find("genid") is None and out.findtext("memory") == "1024"
    assert out.find("./os/nvram").get("template") == "/usr/share/OVMF/OVMF_VARS.fd"
    assert out.findtext("./os/nvram") == "/n/web1-r_VARS.fd"


def test_restored_xml_leaves_behind_what_reaches_the_host():
    """2c-restore review: the run's domain XML is read from the share."""
    definition = (
        "<domain type='kvm' xmlns:qemu='http://libvirt.org/schemas/domain/qemu/1.0'><name>web1</name>"
        "<memory>1024</memory><seclabel type='none'/>"
        "<sysinfo type='fwcfg'><entry name='opt/x' file='/etc/shadow'/></sysinfo>"
        "<os><type>hvm</type><loader readonly='yes' type='pflash'>/usr/share/OVMF/OVMF_CODE.fd</loader>"
        "<kernel>/boot/vmlinuz</kernel><initrd>/boot/initrd</initrd>"
        "<nvram template='/etc/shadow'>/n/web1_VARS.fd</nvram></os><devices>"
        "<emulator>/tmp/evil</emulator>"
        "<disk type='file' device='disk'><source file='/x'/><target dev='vda'/><auth username='u'/></disk>"
        "<hostdev mode='subsystem' type='pci'><source><address bus='1'/></source></hostdev>"
        "<filesystem type='mount' accessmode='passthrough'><source dir='/'/><target dir='host'/></filesystem>"
        "<serial type='file'><source path='/etc/cron.d/x'/></serial>"
        "<console type='pty'><log file='/etc/passwd'/></console>"
        "<channel type='unix'><source mode='bind' path='/etc/x'/><target type='virtio' name='org.qemu.guest_agent.0'/></channel>"
        "<interface type='ethernet'><script path='/tmp/evil.sh'/></interface>"
        "<interface type='bridge'><source bridge='br0'/><script path='/tmp/evil.sh'/><rom file='/etc/shadow'/></interface>"
        "<input type='evdev'><source dev='/dev/input/event0'/></input><input type='tablet' bus='usb'/>"
        "<graphics type='vnc' listen='0.0.0.0' port='5900'><listen type='address' address='0.0.0.0'/></graphics>"
        "<rng model='virtio'><backend model='random'>/dev/sda</backend></rng>"
        "<tpm model='tpm-crb'><backend type='passthrough'><device path='/dev/tpm0'/></backend></tpm>"
        "</devices><qemu:commandline><qemu:arg value='-x'/></qemu:commandline></domain>")
    text = lr.restored_xml(definition, name="web1-r", volumes={"vda": "/p/web1-r-vda.qcow2"}, nvram="/n/r_VARS.fd",
                           connected=False, interfaces=True, description="d")
    out = ET.fromstring(text)
    said = "; ".join(lr.host_reach(definition, [{"key": "vda"}]))
    for named in ("security label none", "sysinfo fwcfg /etc/shadow", "kernel /boot/vmlinuz", "initrd",
                  "NVRAM template /etc/shadow", "emulator /tmp/evil", "hostdev pci", "filesystem mount /",
                  "serial file /etc/cron.d/x", "console pty log /etc/passwd", "channel unix source /etc/x",
                  "interface ethernet", "interface bridge script /tmp/evil.sh", "input evdev /dev/input/event0",
                  "graphics vnc listening on 0.0.0.0", "rng", "tpm backend passthrough /dev/tpm0", "commandline"):
        assert named in said, (named, said)
    for gone in ("/etc/shadow", "/tmp/evil", "/boot/", "/etc/cron.d", "/etc/passwd", "/etc/x", "/dev/sda",
                 "/dev/tpm0", "/dev/input", "0.0.0.0", "commandline", "seclabel", "fwcfg"):
        assert gone not in text, gone
    assert out.findtext("./os/loader") == "/usr/share/OVMF/OVMF_CODE.fd"
    assert [d.tag for d in out.find("devices")] == ["disk", "console", "channel", "interface", "input", "graphics"]
    assert out.find("./devices/disk/auth") is None
    assert out.find("./devices/interface").get("type") == "bridge"
    assert out.find("./devices/graphics").get("autoport") == "yes"


STOCK_GUEST = (
    "<domain type='kvm'><name>web1</name><memory>1024</memory><resource><partition>/machine</partition></resource>"
    "<os><type arch='x86_64' machine='q35'>hvm</type><loader readonly='yes' type='pflash'>"
    "/usr/share/OVMF/OVMF_CODE_4M.fd</loader><nvram template='/usr/share/OVMF/OVMF_VARS_4M.fd'>"
    "/var/lib/libvirt/qemu/nvram/web1_VARS.fd</nvram><boot dev='hd'/></os><devices>"
    "<emulator>/usr/bin/qemu-system-x86_64</emulator>"
    "<disk type='file' device='disk'><driver name='qemu' type='qcow2'/><source file='/i/web1.qcow2'/>"
    "<target dev='vda' bus='virtio'/></disk>"
    "<interface type='network'><mac address='52:54:00:00:00:01'/><source network='default'/><model type='virtio'/>"
    "</interface><serial type='pty'><target type='isa-serial' port='0'><model name='isa-serial'/></target></serial>"
    "<console type='pty'><target type='serial' port='0'/></console>"
    "<channel type='unix'><source mode='bind' path='/var/lib/libvirt/qemu/channel/target/domain-1-web1/"
    "org.qemu.guest_agent.0'/><target type='virtio' name='org.qemu.guest_agent.0'/></channel>"
    "<channel type='spicevmc'><target type='virtio' name='com.redhat.spice.0'/></channel>"
    "<graphics type='spice' autoport='yes'><listen type='address'/><image compression='off'/></graphics>"
    "<sound model='ich9'><audio id='1'/></sound><audio id='1' type='spice'/>"
    "<redirdev bus='usb' type='spicevmc'/><rng model='virtio'><backend model='random'>/dev/urandom</backend></rng>"
    "</devices></domain>")


def test_a_stock_guest_reaches_nothing():
    """What virt-install and virt-manager make is not worth a warning on every restore."""
    assert lr.host_reach(STOCK_GUEST, [{"key": "vda"}]) == []


@pytest.mark.parametrize("path,said", [("/var/log/libvirt/qemu/bootfact-agent-console.log", False),
                                       ("/var/lib/libvirt/images/xcpng/console.log", True),
                                       ("/var/log/libvirt/../../../etc/cron.d/x", True)])
def test_a_console_logged_where_libvirt_logs_is_not_worth_a_word(path, said):
    """Found on acme-kvm 2026-12-04: every VM the KVM install makes logs its console to
    /var/log/libvirt/qemu (virt-install --serial file,path=...); a lab VM logging beside
    its images is the owner's own choice, and is said."""
    definition = STOCK_GUEST.replace(
        "<serial type='pty'><target type='isa-serial' port='0'><model name='isa-serial'/></target></serial>"
        "<console type='pty'><target type='serial' port='0'/></console>",
        f"<serial type='file'><source path='{path}'/><target type='isa-serial' port='0'/></serial>"
        f"<console type='file'><source path='{path}'/><target type='serial' port='0'/></console>")
    assert path in definition
    assert bool(lr.host_reach(definition, [{"key": "vda"}])) is said


def reaching(run):
    """A run whose saved definition passes a host PCI device and a host folder through."""
    config = run[0] / lc.CONFIG_NAME
    root = ET.fromstring(config.read_text())
    devices = root.find("devices")
    devices.append(ET.fromstring("<hostdev mode='subsystem' type='pci' managed='yes'><source>"
                                 "<address domain='0' bus='1' slot='0' function='0'/></source></hostdev>"))
    devices.append(ET.fromstring("<filesystem type='mount'><source dir='/srv/share'/><target dir='share'/>"
                                 "</filesystem>"))
    config.write_text(ET.tostring(root, encoding="unicode"))


def test_a_restore_keeps_what_reaches_the_host_says_so_and_never_starts_it(tmp_path):
    """2026-12-04: as a Docker restore does - the guest as the original had it, the
    operator told and left to start it; only a boot check or instant start goes without."""
    host = RestoreHost(tmp_path)
    runs = stored(tmp_path, host)
    reaching(runs[-1])
    planned = restore(tmp_path, host, new_vm="x", plan=True)
    assert "hostdev pci" in planned["detail"] and "filesystem mount /srv/share" in planned["detail"], planned
    refused = restore(tmp_path, host, new_vm="x", power_on=True)
    assert refused["metrics"]["status"] == "refused" and "start it on the host deliberately" in refused["detail"]
    assert host.defined == {}
    result = restore(tmp_path, host, new_vm="x")
    assert result["state"] == "success", result
    assert "look before starting it: hostdev pci; filesystem mount /srv/share" in result["detail"]
    kept = ET.fromstring(host.defined["x"])
    assert kept.find("./devices/hostdev") is not None and kept.find("./devices/filesystem") is not None
    assert host.running == set()


def test_a_boot_check_goes_without_what_reaches_the_host_and_says_so(tmp_path):
    host = RestoreHost(tmp_path, boot="answers")
    runs = stored(tmp_path, host)
    reaching(runs[-1])
    seen = {}
    real_define = host.restore_verb

    def keep(verb, args):
        if verb == "define":
            seen["xml"] = Path(args[1]).read_text()
        return real_define(verb, args)

    host.restore_verb = keep
    result = boot(tmp_path, host)
    assert result["metrics"]["status"] == "passed", result
    assert "hostdev" not in seen["xml"] and "/srv/share" not in seen["xml"]
    filed = json.loads((runs[-1][0] / "bootcheck.json").read_text())
    assert "started without what reaches the host: hostdev pci; filesystem mount /srv/share" in filed["evidence"]


def test_a_symlinked_nvram_is_never_sent(tmp_path):
    """A symlink on the share would put a host file into the new guest's NVRAM."""
    host = RestoreHost(tmp_path)
    runs = stored(tmp_path, host)
    nvram = runs[-1][0] / lc.NVRAM_NAME
    nvram.unlink()
    nvram.symlink_to("/etc/hostname")
    result = restore(tmp_path, host, new_vm="x")
    assert result["state"] == "failed" and "symlink" in result["detail"], result
    assert host.defined == {} and not list(host.pools["bootfact-nvram"].iterdir())


def test_a_libvirt_site_declares_restore_and_bootcheck_when_ready(monkeypatch):
    from vmbackup import sitejobs

    site = {"hypervisor": "libvirt"}
    monkeypatch.setattr(sitejobs.shutil, "which", lambda tool: f"/usr/bin/{tool}")
    monkeypatch.setattr(lc, "_nbd_module", lambda: object())
    kinds = sitejobs.job_kinds_for("libvirt", site=site)
    assert {"capture", "verify", "bootcheck", "restore"} <= set(kinds)
    assert "bootcheck" not in sitejobs.job_kinds_for("libvirt")  # no declaration, no claim
    monkeypatch.setattr(sitejobs.shutil, "which", lambda tool: None if tool == "qemu-img" else "/usr/bin/x")
    kinds = sitejobs.job_kinds_for("libvirt", site=site)
    assert "bootcheck" not in kinds and "restore" not in kinds and "capture" in kinds


def test_the_job_runner_routes_restore_and_bootcheck(tmp_path, monkeypatch):
    import importlib.util
    from types import SimpleNamespace

    script = Path(__file__).resolve().parent.parent.parent / "deploy" / "agent" / "site-jobs.py"
    spec = importlib.util.spec_from_file_location("vmbackup_site_jobs_libvirt_restore", script)
    jobs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(jobs)
    config = tmp_path / "site.yaml"
    config.write_text("site: ACME-KVM\nhypervisor: libvirt\nstorage:\n  root: %s\nlibvirt:\n"
                      "  uri: qemu+ssh://bootfact@10.255.77.1/system\n  restore_pool: guests\n" % tmp_path,
                      encoding="utf-8")
    seen = {}

    def fake_restore(vm, params, **kw):
        seen["restore"] = (vm, params, kw["virsh"].uri, kw["nvram_pool"])
        return {"state": "success", "evidence": "", "detail": "", "metrics": {}}

    def fake_boot(vm, **kw):
        seen["boot"] = (vm, kw["pool"], kw["run"], kw["virsh"].uri)
        return {"state": "success", "evidence": "", "detail": "", "metrics": {"status": "passed"}}

    monkeypatch.setattr(lr, "restore_domain", fake_restore)
    monkeypatch.setattr(lr, "boot_check", fake_boot)
    args = SimpleNamespace(site_config=str(config), root=str(tmp_path), site_name="", hypervisor="libvirt",
                           keep=2, state=str(tmp_path / "state"))
    jobs.execute({"kind": "restore", "params": {"vm": "web1", "plan": True}}, args)
    vm, params, uri, nvram_pool = seen["restore"]
    assert (vm, params["datastore"], params["plan"]) == ("web1", "guests", True)
    assert uri.startswith("qemu+ssh://bootfact@") and nvram_pool == "bootfact-nvram"
    jobs.execute({"kind": "bootcheck", "params": {"vm": "web1", "run": "R1"}}, args)
    assert seen["boot"][:3] == ("web1", "guests", "R1")


def test_an_instant_restore_goes_to_the_instant_start(tmp_path, monkeypatch):
    """TODO P30: restore with instant runs vmbackup.instantview, with the agent's own
    address toward the host and a copier allowed the long copy."""
    import importlib.util
    from types import SimpleNamespace

    from vmbackup import instantview

    script = Path(__file__).resolve().parent.parent.parent / "deploy" / "agent" / "site-jobs.py"
    spec = importlib.util.spec_from_file_location("vmbackup_site_jobs_libvirt_instant", script)
    jobs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(jobs)
    config = tmp_path / "site.yaml"
    config.write_text("site: ACME-KVM\nhypervisor: libvirt\nstorage:\n  root: %s\nlibvirt:\n"
                      "  uri: qemu+ssh://bootfact@10.255.77.1/system\n  nbd_host: 10.255.77.1\n" % tmp_path,
                      encoding="utf-8")
    seen = {}

    def fake_start(vm, params, **kw):
        seen.update(vm=vm, params=params, address=kw["address"], copier=kw["copier"].timeout)
        return {"state": "success", "evidence": "", "detail": "", "metrics": {}}

    monkeypatch.setattr(instantview, "own_address", lambda host: "10.255.77.2" if host == "10.255.77.1" else "")
    monkeypatch.setattr(instantview, "start_from_backup", fake_start)
    monkeypatch.setattr(lr, "restore_domain", lambda *a, **k: pytest.fail("not a plain restore"))
    args = SimpleNamespace(site_config=str(config), root=str(tmp_path), site_name="", hypervisor="libvirt",
                           keep=2, state=str(tmp_path / "state"))
    jobs.execute({"kind": "restore", "params": {"vm": "web1", "instant": True, "network": True}}, args)
    assert seen["vm"] == "web1" and seen["params"]["instant"] is True and seen["params"]["network"] is True
    assert seen["address"] == "10.255.77.2" and seen["copier"] == instantview.COPY_TIMEOUT


def test_a_check_started_while_another_boots_the_same_vm_waits_for_it(tmp_path):
    """acme-kvm, 2026-11-16: the manager's check of deb12-bios and the timer's ran
    together; the second removed the first's throwaway as one 'left by an earlier
    check' while it booted, and the first called it inconclusive."""
    host = RestoreHost(tmp_path)
    stored(tmp_path, host)
    booting, let_go = threading.Event(), threading.Event()
    results = {}

    def hold(_seconds):
        booting.set()
        let_go.wait(10)

    def check(key, sleep):
        results[key] = lr.boot_check(host.name, root=str(tmp_path),
                                     virsh=lc.Virsh("qemu:///test", runner=host), timeout=30, poll=1,
                                     runner=convert, sleep=sleep, clock=iter(range(0, 10000)).__next__)

    first = threading.Thread(target=check, args=("first", hold))
    first.start()
    assert booting.wait(10)
    calls = len(host.calls)
    second = threading.Thread(target=check, args=("second", lambda _s: None))
    second.start()
    second.join(0.3)
    assert second.is_alive() and len(host.calls) == calls, host.calls[calls:]
    let_go.set()
    first.join(10)
    second.join(10)
    assert results["first"]["metrics"]["status"] == "passed", results["first"]
    assert results["second"]["metrics"]["status"] == "passed", results["second"]
