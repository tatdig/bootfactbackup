"""Plain libvirt/KVM captures (vmbackup.libvirtcapture).

libvirt is played by a fake host that keeps what the real one does and what the
checks on acme-kvm measured (2026-10-17): disks as bytes, checkpoints as dirty sets
that every write marks, a pull-mode job that fixes the point in time when it
starts, refusals for an inactive domain, and a lost bitmap after a crash. What
is tested is the agent's side: fulls and incrementals filed as chains a rebuild
turns back into the disk, the shut-off, crash, new-disk and failure paths, and
that the agent only ever touches its own checkpoints.
"""

import json
import re
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path


from vmbackup import libvirtcapture as lc
from vmbackup import diskchain

BLOCK = 4096
SIZE = 64 * BLOCK


def domain_xml(name, disks, *, agent=True, nvram="/var/lib/libvirt/qemu/nvram/{name}_VARS.fd"):
    parts = [f"<domain type='kvm'><name>{name}</name><uuid>1111-2222</uuid><os>"]
    if nvram:
        parts.append(f"<nvram>{nvram.format(name=name)}</nvram>")
    parts.append("</os><devices>")
    for target, fmt in disks.items():
        parts.append(f"<disk type='file' device='disk'><driver name='qemu' type='{fmt}'/>"
                     f"<source file='/img/{name}-{target}.qcow2'/><target dev='{target}' bus='virtio'/></disk>")
    parts.append("<disk type='file' device='cdrom'><driver name='qemu' type='raw'/>"
                 "<source file='/img/seed.iso'/><target dev='sda' bus='sata'/></disk>")
    parts.append("<interface type='bridge'><mac address='52:54:00:00:00:01'/><source bridge='br0'/>"
                 "<model type='virtio'/></interface>")
    if agent:
        parts.append("<channel type='unix'><target type='virtio' name='org.qemu.guest_agent.0'/></channel>")
    parts.append("</devices></domain>")
    return "".join(parts)


class FakeHost:
    """One libvirt host with one domain, driven through the virsh command line."""

    def __init__(self, name="web1", disks=None, *, state="running", agent=True, nvram=True):
        self.name = name
        self.formats = dict(disks or {"vda": "qcow2"})
        self.disks = {t: bytearray(SIZE) for t in self.formats}
        self.state = state
        self.agent = agent
        self.nvram = nvram
        self.nvram_bytes = b"VARS" * 100
        self.checkpoints = {}  # name -> {target: set(blocks)}
        self.job = None
        self.calls = []
        self.frozen = False
        self.ports_in_use = set()
        self.refuse_dumpxml_backup = False

    # -- the guest writes; every checkpoint's bitmap marks it
    def write(self, target, block, data=None):
        data = data if data is not None else bytes([block % 250 + 1]) * BLOCK
        self.disks[target][block * BLOCK:(block + 1) * BLOCK] = data
        for bitmaps in self.checkpoints.values():
            if target in bitmaps:
                bitmaps[target].add(block)

    def crash(self):
        """QEMU killed: the newest bitmap is lost (as measured)."""
        newest = list(self.checkpoints)[-1]
        self.checkpoints[newest] = {"broken": True}

    def add_disk(self, target, fmt="qcow2"):
        self.formats[target] = fmt
        self.disks[target] = bytearray(SIZE)

    def xml(self):
        return domain_xml(self.name, self.formats, agent=self.agent, nvram="/var/lib/libvirt/qemu/nvram/{name}_VARS.fd" if self.nvram else "")

    def ok(self, out=""):
        return subprocess.CompletedProcess([], 0, out, "")

    def err(self, message):
        return subprocess.CompletedProcess([], 1, "", f"error: {message}\n")

    def __call__(self, command, **_kw):
        assert command[:4] == ["virsh", "-q", "-c", "qemu:///test"]
        args = command[4:]
        self.calls.append(args)
        verb = args[0]
        active = self.state in ("running", "paused")
        if verb == "domstate":
            return self.ok(self.state + "\n")
        if verb == "dumpxml":
            return self.ok(self.xml())
        if verb == "qemu-agent-command":
            return self.ok('{"return":{}}') if self.agent and self.state == "running" else self.err("Guest agent is not responding")
        if verb == "domjobinfo":
            return self.ok("Job type: Unbounded\nOperation: Backup\n" if self.job else "Job type: None\n")
        if verb == "domjobabort":
            if not self.job:
                return self.err("no job is active on the domain")
            self.job = None
            return self.ok()
        if verb == "checkpoint-list":
            return self.ok("\n".join(self.checkpoints) + "\n")
        if verb == "checkpoint-dumpxml":
            bitmaps = self.checkpoints.get(args[2])
            if bitmaps is None:
                return self.err("no such checkpoint")
            disks = "".join(f"<disk name='{t}' checkpoint='bitmap'/>" for t in self.formats if t in bitmaps)
            return self.ok(f"<domaincheckpoint><name>{args[2]}</name><disks>{disks}</disks></domaincheckpoint>")
        if verb == "checkpoint-delete":
            if args[2] not in self.checkpoints:
                return self.err("no such checkpoint")
            if "--metadata" in args:
                del self.checkpoints[args[2]]
                return self.ok()
            if not active:
                return self.err("Operation not supported: cannot delete checkpoint for inactive domain")
            if self.checkpoints[args[2]].get("broken"):
                return self.err(f"internal error: bitmap '{args[2]}' not found in backing chain of 'vda'")
            del self.checkpoints[args[2]]
            return self.ok()
        if verb == "domfsfreeze":
            if not (self.agent and self.state == "running"):
                return self.err("Guest agent is not responding")
            self.frozen = True
            return self.ok("Froze 1 filesystem(s)\n")
        if verb == "domfsthaw":
            self.frozen = False
            return self.ok("Thawed 1 filesystem(s)\n")
        if verb == "start":
            assert "--paused" in args
            self.state = "paused"
            return self.ok()
        if verb == "destroy":
            self.state = "shut off"
            return self.ok()
        if verb == "backup-begin":
            return self.begin(Path(args[2]).read_text(), Path(args[3]).read_text())
        if verb == "backup-dumpxml":
            if self.refuse_dumpxml_backup:
                return self.err("connection lost")
            disks = "".join(f"<disk name='{t}' backup='yes' exportname='{t}'"
                            + (f" exportbitmap='backup-{t}'" if t in self.job["dirty"] else "") + "/>"
                            for t in self.job["images"])
            return self.ok(f"<domainbackup><disks>{disks}</disks></domainbackup>")
        if verb == "pool-dumpxml":
            return self.ok("<pool><target><path>/var/lib/libvirt/qemu/nvram</path></target></pool>")
        if verb == "pool-refresh":
            return self.ok()
        if verb == "vol-download":
            Path(args[4]).write_bytes(self.nvram_bytes)
            return self.ok()
        raise AssertionError(f"unexpected virsh {args}")

    def begin(self, backup, checkpoint):
        if self.state not in ("running", "paused"):
            return self.err("Operation not supported: cannot perform disk backup for inactive domain")
        port = int(re.search(r"port='(\d+)'", backup).group(1))
        if port in self.ports_in_use:
            return self.err(f"internal error: unable to listen: Address already in use (port {port})")
        root = ET.fromstring(backup)
        images, dirty = {}, {}
        for disk in root.findall("./disks/disk"):
            if disk.get("backup") != "yes":
                continue
            target = disk.get("name")
            images[target] = bytes(self.disks[target])
            if disk.get("backupmode") == "incremental":
                base = self.checkpoints.get(disk.get("incremental"))
                if base is None or base.get("broken"):
                    return self.err(f"checkpoint inconsistent: missing or broken bitmap "
                                    f"'{disk.get('incremental')}' for disk '{target}'")
                dirty[target] = set(base[target])
        name = ET.fromstring(checkpoint).findtext("name")
        targets = [d.get("name") for d in ET.fromstring(checkpoint).findall("./disks/disk")
                   if d.get("checkpoint") == "bitmap"]
        self.checkpoints[name] = {t: set() for t in targets}
        self.job = {"images": images, "dirty": dirty, "port": port, "frozen_at_start": self.frozen}
        return self.ok("Backup started\n")


class FakeReader:
    def __init__(self, host, fail_on=None):
        self.host = host
        self.fail_on = fail_on

    def _target(self, uri):
        assert uri.startswith(f"nbd://10.255.77.1:{self.host.job['port']}/")
        return uri.rsplit("/", 1)[1]

    def copy_all(self, uri, dest):
        target = self._target(uri)
        if target == self.fail_on:
            raise lc.LibvirtError("NBD connection reset")
        with open(dest, "wb") as out:
            out.truncate(SIZE)
            data = self.host.job["images"][target]
            for n in range(SIZE // BLOCK):
                chunk = data[n * BLOCK:(n + 1) * BLOCK]
                if any(chunk):
                    out.seek(n * BLOCK)
                    out.write(chunk)
        return SIZE

    def copy_dirty(self, uri, context, dest):
        target = self._target(uri)
        assert context == f"qemu:dirty-bitmap:backup-{target}"
        data = self.host.job["images"][target]
        regions = [(n * BLOCK, BLOCK) for n in sorted(self.host.job["dirty"][target])]
        with open(dest, "wb") as out:
            out.truncate(SIZE)
            for offset, length in regions:
                chunk = data[offset:offset + length]
                if any(chunk):
                    out.seek(offset)
                    out.write(chunk)
        return SIZE, regions, sum(n for _, n in regions)


def capture(tmp_path, host, **kw):
    kw.setdefault("now", None)
    return lc.capture_domain(host.name, root=str(tmp_path), virsh=lc.Virsh("qemu:///test", runner=host),
                             reader=kw.pop("reader", FakeReader(host)), keep=kw.pop("keep", 10),
                             site=kw.pop("site", "acme-kvm"), **kw)


_clock = [0]


def at():
    from datetime import datetime, timedelta, timezone

    _clock[0] += 1
    return datetime(2026, 10, 18, tzinfo=timezone.utc) + timedelta(minutes=_clock[0])


def rebuilt(tmp_path, host, target):
    run_dir, data = lc.stored_runs(tmp_path, host.name)[-1]
    disk = next(d for d in data["disks"] if d["key"] == target)
    out = tmp_path / f"rebuilt-{target}.raw"
    diskchain.rebuild(diskchain.disk_chain(run_dir, disk), out, disk["size"])
    return out.read_bytes()


def manifests(tmp_path, host):
    return [data for _, data in lc.stored_runs(tmp_path, host.name)]


def test_a_full_then_incrementals_rebuild_into_the_disk(tmp_path):
    host = FakeHost()
    host.write("vda", 1)
    host.write("vda", 7)
    first = capture(tmp_path, host, now=at())
    assert first["state"] == "success", first
    host.write("vda", 7, b"\x09" * BLOCK)
    host.write("vda", 30)
    second = capture(tmp_path, host, now=at())
    assert second["state"] == "success", second

    m1, m2 = manifests(tmp_path, host)
    assert (m1["backup_type"], m2["backup_type"]) == ("full", "incremental")
    assert m2["disks"][0]["parent_image"] == m1["disks"][0]["image"]
    assert m2["libvirt"]["parent_run"] == first["metrics"]["run"]
    assert m2["disks"][0]["bytes_read"] == 2 * BLOCK
    assert rebuilt(tmp_path, host, "vda") == bytes(host.disks["vda"])
    # One checkpoint of ours is left: the base of the next run.
    assert list(host.checkpoints) == [m2["checkpoint"]]
    assert m2["consistency"] == "filesystems-frozen" and host.job is None and not host.frozen


def test_a_block_zeroed_in_the_guest_is_zero_after_the_rebuild(tmp_path):
    host = FakeHost()
    host.write("vda", 3)
    capture(tmp_path, host, now=at())
    host.write("vda", 3, bytes(BLOCK))
    capture(tmp_path, host, now=at())
    assert rebuilt(tmp_path, host, "vda") == bytes(SIZE)


def test_the_freeze_is_only_around_the_start(tmp_path):
    host = FakeHost()
    capture(tmp_path, host, now=at())
    verbs = [c[0] for c in host.calls]
    assert verbs.index("domfsfreeze") < verbs.index("backup-begin") < verbs.index("domfsthaw") \
        < verbs.index("backup-dumpxml")


def test_a_guest_without_an_agent_is_crash_consistent(tmp_path):
    host = FakeHost(agent=False)
    result = capture(tmp_path, host, now=at())
    assert result["state"] == "success"
    (data,) = manifests(tmp_path, host)
    assert data["consistency"] == "crash-consistent"
    assert data["guest_agent"]["status"] == "silent"
    assert not any(c[0] == "domfsfreeze" for c in host.calls)


def test_a_shut_off_guest_is_started_paused_and_destroyed_after(tmp_path):
    host = FakeHost(state="shut off")
    host.write("vda", 2)
    capture(tmp_path, host, now=at())
    host.write("vda", 4)  # changed while it ran in between; the bitmap keeps it
    second = capture(tmp_path, host, now=at())
    assert second["state"] == "success", second
    assert host.state == "shut off"
    m1, m2 = manifests(tmp_path, host)
    assert m2["backup_type"] == "incremental" and m2["consistency"] == "shut-off"
    assert m2["libvirt"]["started_paused"] and m2["guest_agent"]["status"] == "unasked"
    assert not any(c[0] == "domfsfreeze" for c in host.calls)
    # The older checkpoint was deleted while the domain was still up, not left as
    # a bitmap with no record (libvirt refuses a delete on an inactive domain).
    assert list(host.checkpoints) == [m2["checkpoint"]]
    deletes = [i for i, c in enumerate(host.calls) if c[0] == "checkpoint-delete"]
    destroys = [i for i, c in enumerate(host.calls) if c[0] == "destroy"]
    assert deletes and max(deletes) < max(destroys)
    assert rebuilt(tmp_path, host, "vda") == bytes(host.disks["vda"])


def test_a_bitmap_lost_in_a_crash_means_a_full_not_a_failure(tmp_path):
    host = FakeHost()
    host.write("vda", 5)
    capture(tmp_path, host, now=at())
    broken = next(iter(host.checkpoints))
    host.crash()
    host.write("vda", 6)
    result = capture(tmp_path, host, now=at())
    assert result["state"] == "success", result
    assert manifests(tmp_path, host)[-1]["backup_type"] == "full"
    assert ["checkpoint-delete", host.name, broken, "--metadata"] in host.calls
    assert broken not in host.checkpoints
    assert rebuilt(tmp_path, host, "vda") == bytes(host.disks["vda"])


def test_a_disk_added_since_is_a_full_in_the_same_job(tmp_path):
    host = FakeHost()
    host.write("vda", 1)
    capture(tmp_path, host, now=at())
    host.add_disk("vdb")
    host.write("vdb", 9)
    host.write("vda", 2)
    capture(tmp_path, host, now=at())
    data = manifests(tmp_path, host)[-1]
    kinds = {d["key"]: d["backup_type"] for d in data["disks"]}
    assert kinds == {"vda": "incremental", "vdb": "full"}
    assert data["backup_type"] == "incremental"
    for target in ("vda", "vdb"):
        assert rebuilt(tmp_path, host, target) == bytes(host.disks[target])


def test_a_raw_disk_is_a_full_every_time_and_gets_no_bitmap(tmp_path):
    host = FakeHost(disks={"vda": "qcow2", "vdb": "raw"})
    capture(tmp_path, host, now=at())
    capture(tmp_path, host, now=at())
    data = manifests(tmp_path, host)[-1]
    assert {d["key"]: d["backup_type"] for d in data["disks"]} == {"vda": "incremental", "vdb": "full"}
    assert "vdb" not in host.checkpoints[data["checkpoint"]]


def test_full_every_starts_a_new_chain(tmp_path):
    host = FakeHost()
    for _ in range(4):
        host.write("vda", 1)
        capture(tmp_path, host, full_every=3, now=at())
    kinds = [m["backup_type"] for m in manifests(tmp_path, host)]
    assert kinds == ["full", "incremental", "incremental", "full"]


def test_a_full_asked_for_starts_a_new_chain_and_still_rebuilds(tmp_path):
    host = FakeHost()
    for full in (False, False, True, False):
        host.write("vda", 1)
        capture(tmp_path, host, full=full, now=at())
    found = manifests(tmp_path, host)
    assert [m["backup_type"] for m in found] == ["full", "incremental", "full", "incremental"]
    assert len(host.checkpoints) == 1  # the full dropped the old chain's checkpoint


def test_a_failure_while_filing_keeps_the_old_base(tmp_path):
    host = FakeHost(disks={"vda": "qcow2", "vdb": "qcow2"})
    capture(tmp_path, host, now=at())
    base = list(host.checkpoints)
    result = capture(tmp_path, host, reader=FakeReader(host, fail_on="vdb"), full_every=1, now=at())
    assert result["state"] == "failed" and "NBD connection reset" in result["detail"]
    assert list(host.checkpoints) == base  # the new checkpoint has no run: dropped
    assert len(manifests(tmp_path, host)) == 1 and host.job is None
    assert len(list((tmp_path / "repository" / host.name).iterdir())) == 1
    after = capture(tmp_path, host, now=at())
    assert after["state"] == "success" and manifests(tmp_path, host)[-1]["backup_type"] == "incremental"


def test_a_taken_port_moves_to_the_next(tmp_path):
    host = FakeHost()
    host.ports_in_use = {10809, 10810}
    lines = []
    result = capture(tmp_path, host, log=lines.append, now=at())
    assert result["state"] == "success", result
    assert sum(1 for c in host.calls if c[0] == "backup-begin") == 3
    assert any("10.255.77.1:10811" in line for line in lines)
    assert any("port 10809 is taken" in line for line in lines)


def test_the_nvram_is_kept_with_the_run(tmp_path):
    host = FakeHost()
    capture(tmp_path, host, now=at())
    run_dir, data = lc.stored_runs(tmp_path, host.name)[-1]
    assert (run_dir / "nvram.fd").read_bytes() == host.nvram_bytes
    assert data["nvram"]["source"] == "/var/lib/libvirt/qemu/nvram/web1_VARS.fd"
    assert data["configs"] == ["domain.xml", "nvram.fd"]
    assert "<name>web1</name>" in (run_dir / "domain.xml").read_text()


def test_an_nvram_outside_the_pool_is_refused(tmp_path):
    host = FakeHost()
    host.xml = lambda: domain_xml("web1", {"vda": "qcow2"}, nvram="/srv/elsewhere/{name}_VARS.fd")
    result = capture(tmp_path, host, now=at())
    assert result["state"] == "failed" and "not in the storage pool" in result["detail"]
    assert not host.checkpoints and host.job is None
    assert not list((tmp_path / "repository" / "web1").iterdir())


def test_a_disk_left_out_on_purpose(tmp_path):
    host = FakeHost(disks={"vda": "qcow2", "vdb": "qcow2"})
    result = capture(tmp_path, host, not_backed_up=["web1:vdb"], now=at())
    assert result["state"] == "success" and "left out on purpose: vdb" in result["detail"]
    (data,) = manifests(tmp_path, host)
    assert [d["key"] for d in data["disks"]] == ["vda"]
    assert data["left_out"] == [{"key": "vdb", "reason": "not_backed_up"}]


def test_only_its_own_checkpoints_are_touched(tmp_path):
    host = FakeHost()
    host.checkpoints["operators-own"] = {"vda": set()}
    capture(tmp_path, host, now=at())
    capture(tmp_path, host, now=at())
    assert "operators-own" in host.checkpoints


def test_an_unsafe_name_is_refused(tmp_path):
    host = FakeHost(name="../etc")
    result = capture(tmp_path, host, now=at())
    assert result["state"] == "failed" and "not a domain name" in result["detail"]
    assert host.calls == []


def test_a_job_left_open_by_a_dead_capture_is_ended(tmp_path):
    host = FakeHost()
    host.job = {"images": {}, "dirty": {}, "port": 10809, "frozen_at_start": False}
    # What a capture that died left behind: its job and its checkpoint, no run.
    host.checkpoints["bootfact-acme-kvm-20261018T000000Z"] = {"vda": set()}
    result = capture(tmp_path, host, now=at())
    assert result["state"] == "success"
    # [:8]: the first call asks whether the domain is there by name (TODO P28), and
    # the checkpoints are listed to prove the open job is this site's.
    assert ["domjobabort", "web1"] in host.calls[:8]


def test_backup_and_checkpoint_xml():
    disks = lc.domain_disks(domain_xml("web1", {"vda": "qcow2", "vdb": "raw"}))
    assert [(d.target, d.device, d.fmt) for d in disks] == [("vda", "disk", "qcow2"), ("vdb", "disk", "raw"),
                                                            ("sda", "cdrom", "raw")]
    xml = lc.backup_xml(disks, host="10.255.77.1", port=10809, scratch_dir="/s", vm="web1",
                        stamp="T", incremental={"vda": "bootfact-A"})
    root = ET.fromstring(xml)
    by = {d.get("name"): d for d in root.findall("./disks/disk")}
    assert by["vda"].get("backupmode") == "incremental" and by["vda"].get("incremental") == "bootfact-A"
    assert by["vdb"].get("backupmode") == "full" and by["sda"].get("backup") == "no"
    assert root.find("server").get("name") == "10.255.77.1"
    checkpoint = ET.fromstring(lc.checkpoint_xml(disks, "bootfact-B"))
    assert {d.get("name"): d.get("checkpoint") for d in checkpoint.findall("./disks/disk")} == \
        {"vda": "bitmap", "vdb": "no", "sda": "no"}


def test_a_libvirt_site_declares_capture_only_when_its_tools_are_there(monkeypatch):
    from vmbackup import sitejobs

    site = {"hypervisor": "libvirt"}
    monkeypatch.setattr(sitejobs.shutil, "which", lambda tool: f"/usr/bin/{tool}")
    monkeypatch.setattr(lc, "_nbd_module", lambda: object())
    assert sitejobs.capture_readiness(site) == (True, "")
    kinds = sitejobs.job_kinds_for("libvirt", site=site)
    assert "capture" in kinds and "verify" in kinds
    # The boot check and the restore come with stage 2 (tests/test_libvirtrestore.py).
    assert "bootcheck" in kinds and "restore" in kinds
    monkeypatch.setattr(sitejobs.shutil, "which", lambda tool: None if tool == "nbdcopy" else "/usr/bin/x")
    ready, why = sitejobs.capture_readiness(site)
    assert not ready and "nbdcopy is not installed" in why
    assert "capture" not in sitejobs.job_kinds_for("libvirt", site=site)


def test_the_inventory_lists_domains_by_name():
    from vmbackup import inventory

    class Lists:
        def run(self, *args):
            return {("list", "--name", "--all"): "a1-test\nweb 2\ndb1\n\n",
                    ("list", "--name", "--state-running"): "a1-test\n",
                    ("list", "--name", "--state-paused"): "db1\n"}[args]

    assert inventory.libvirt_vms({}, virsh=Lists()) == [
        {"name": "a1-test", "id": "a1-test", "power_state": "running", "snapshots": None},
        {"name": "web 2", "id": "web 2", "power_state": "shut off", "snapshots": None},
        {"name": "db1", "id": "db1", "power_state": "paused", "snapshots": None}]
    assert inventory.lister_for("libvirt") is inventory.libvirt_vms


def test_the_job_runner_routes_a_libvirt_capture_with_the_sites_settings(tmp_path, monkeypatch):
    import importlib.util
    from types import SimpleNamespace

    script = Path(__file__).resolve().parent.parent.parent / "deploy" / "agent" / "site-jobs.py"
    spec = importlib.util.spec_from_file_location("vmbackup_site_jobs_libvirt", script)
    jobs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(jobs)
    root = tmp_path / "repo"
    config = tmp_path / "site.yaml"
    config.write_text(
        "site: ACME-KVM\nhypervisor: libvirt\nstorage:\n  root: %s\nlibvirt:\n"
        "  uri: qemu+ssh://bootfact@10.255.77.1/system\n  full_every: 5\n"
        "  not_backed_up: [\"web1:vdc\"]\n" % root, encoding="utf-8")
    seen = {}

    def fake_capture(vm, **kw):
        seen.update(kw, vm=vm)
        return {"state": "success", "evidence": "", "detail": "", "metrics": {}}

    monkeypatch.setattr(lc, "capture_domain", fake_capture)
    args = SimpleNamespace(site_config=str(config), root=str(root), site_name="", hypervisor="libvirt",
                           keep=3, state=str(tmp_path / "state"))
    result = jobs.execute({"kind": "capture", "params": {"vm": "web1"}}, args)
    assert result["state"] == "success", result
    assert seen["vm"] == "web1" and seen["virsh"].uri == "qemu+ssh://bootfact@10.255.77.1/system"
    assert (seen["full_every"], seen["keep"], seen["nbd_host"]) == (5, 3, "10.255.77.1")
    assert seen["not_backed_up"] == ["web1:vdc"] and seen["root"] == str(root)
    assert "libvirt" in jobs.MULTI_FILE_SOURCES


# --- a domain renamed on the host and not yet followed (TODO P28, part 4) -------

class RenamedHost(FakeHost):
    """web1 renamed web1-prod after its first capture: the old name is unknown,
    its UUID (1111-2222) still answers."""

    renamed = False

    def __call__(self, command, **kw):
        args = command[4:]
        if self.renamed:
            if "web1" in args:
                self.calls.append(args)
                return self.err("failed to get domain 'web1'")
            if args[0] == "domname":
                self.calls.append(args)
                return self.ok("web1-prod\n") if args[1] == "1111-2222" else self.err("no domain")
            command = command[:4] + ["web1" if a == "1111-2222" else a for a in args]
        return super().__call__(command, **kw)


def test_a_renamed_domain_is_captured_by_its_recorded_uuid_into_its_old_folder(tmp_path):
    host = RenamedHost()
    assert capture(tmp_path, host, now=at())["state"] == "success"
    host.renamed = True

    result = capture(tmp_path, host, now=at())

    assert result["state"] == "success", result
    assert "the host now calls it 'web1-prod'" in result["evidence"]
    assert result["metrics"]["renamed_to"] == "web1-prod"
    runs = manifests(tmp_path, host)
    assert len(runs) == 2 and all(m["vm"] == "web1" for m in runs)
    assert runs[-1]["backup_type"] == "incremental"
    assert not (tmp_path / "repository" / "web1-prod").exists()


def test_a_renamed_domain_whose_new_name_has_backups_is_not_captured_twice(tmp_path):
    host = RenamedHost()
    capture(tmp_path, host, now=at())
    (tmp_path / "repository" / "web1-prod").mkdir()
    host.renamed = True
    result = capture(tmp_path, host, now=at())
    assert result["state"] == "failed" and "has backups of its own" in result["detail"]


def test_a_domain_that_is_simply_gone_fails_as_before(tmp_path):
    host = RenamedHost()
    host.renamed = True   # no runs here, so no recorded UUID to look up
    result = capture(tmp_path, host, now=at())
    assert result["state"] == "failed" and not any(c[0] == "domname" for c in host.calls)


def test_a_sites_checkpoints_carry_its_name():
    assert lc.checkpoint_prefix("KVM-ACME-KVM") == "bootfact-kvm-acme-kvm-"
    assert lc.checkpoint_prefix("") == "bootfact-"


def test_two_sites_on_one_host_keep_their_incrementals(tmp_path):
    """Found 2026-10-23: the KVM release's walk-through (KVM-ACME-KVM) and ACME-KVM
    both back up a1-test on acme-kvm; each capture dropped every bootfact-*
    checkpoint but its own newest, so each deleted the other's base and both
    would have taken a full every night."""
    host = FakeHost()
    host.write("vda", 1)
    one, two = tmp_path / "one", tmp_path / "two"
    for root in (one, two):
        root.mkdir()
    types = {one: [], two: []}
    for turn in range(3):
        for root, site in ((one, "ACME-KVM"), (two, "KVM-ACME-KVM")):
            host.write("vda", 10 + turn)
            result = capture(root, host, site=site, now=at())
            assert result["state"] == "success", result
            types[root].append(result["metrics"]["backup_type"])
    assert types[one] == types[two] == ["full", "incremental", "incremental"]
    assert sorted(n.rsplit("-", 1)[0] for n in host.checkpoints) == ["bootfact-acme-kvm", "bootfact-kvm-acme-kvm"]
    assert rebuilt(one, host, "vda") == rebuilt(two, host, "vda") == bytes(host.disks["vda"])


def test_another_sites_running_backup_is_not_aborted(tmp_path):
    host = FakeHost()
    host.job = {"images": {}, "dirty": {}, "port": 10809, "frozen_at_start": False}
    host.checkpoints["bootfact-other-site-20261018T000000Z"] = {"vda": set()}
    result = capture(tmp_path, host, now=at())
    assert result["state"] == "failed" and "being backed up by something else" in result["detail"]
    assert host.job is not None and not any(c[0] == "domjobabort" for c in host.calls)
    assert "bootfact-other-site-20261018T000000Z" in host.checkpoints


def test_a_checkpoint_named_before_sites_is_used_then_dropped_only_if_ours(tmp_path):
    """The agents' first run after the update: the newest run records a checkpoint
    without the site in its name. It is still the base of an incremental, and is
    dropped after; one this site's runs do not record (another site's) stays."""
    host = FakeHost()
    host.write("vda", 1)
    first = capture(tmp_path, host, site="", now=at())
    legacy = first["metrics"]["checkpoint"]
    assert lc._LEGACY_CHECKPOINT.match(legacy)
    host.checkpoints["bootfact-20261001T000000Z"] = {"vda": set()}
    host.write("vda", 2)
    second = capture(tmp_path, host, now=at())
    assert second["metrics"]["backup_type"] == "incremental"
    assert legacy not in host.checkpoints and "bootfact-20261001T000000Z" in host.checkpoints
    assert second["metrics"]["checkpoint"].startswith("bootfact-acme-kvm-")


def test_an_unchanged_full_is_stored_once_and_survives_its_twins_removal(tmp_path):
    """A raw disk is a full every night; unchanged, it is a hard link to the stored
    one, not a second copy - and removing the older run leaves the newer whole."""
    host = FakeHost(disks={"vda": "qcow2", "vdb": "raw"})
    host.write("vdb", 2)
    host.write("vdb", 9)
    capture(tmp_path, host, now=at())
    host.write("vda", 1)
    capture(tmp_path, host, now=at())
    (first_dir, first), (second_dir, second) = lc.stored_runs(tmp_path, host.name)
    old = first_dir / next(d["image"] for d in first["disks"] if d["key"] == "vdb")
    new_disk = next(d for d in second["disks"] if d["key"] == "vdb")
    new = second_dir / new_disk["image"]
    assert new_disk["backup_type"] == "full" and new_disk["identical_to"] == str(old)
    assert new.stat().st_ino == old.stat().st_ino
    first_disk = next(d for d in first["disks"] if d["key"] == "vdb")
    assert new_disk["bytes_stored"] == first_disk["bytes_stored"] > 0, "the data it holds, for restore's room check"
    assert next(d for d in second["disks"] if d["key"] == "vda")["identical_to"] is None
    # The guest changes the raw disk: the next full is stored as written.
    host.write("vdb", 3)
    capture(tmp_path, host, now=at())
    third_dir, third = lc.stored_runs(tmp_path, host.name)[-1]
    changed = next(d for d in third["disks"] if d["key"] == "vdb")
    assert changed["identical_to"] is None
    assert (third_dir / changed["image"]).stat().st_ino != old.stat().st_ino
    # The older twin removed (as retention removes a run): the newer copy is whole.
    import shutil

    shutil.rmtree(first_dir)
    assert rebuilt_run(second_dir, second, "vdb", tmp_path) == bytes(host_before(host, "vdb"))


def rebuilt_run(run_dir, data, target, tmp_path):
    disk = next(d for d in data["disks"] if d["key"] == target)
    out = tmp_path / f"rebuilt-run-{target}.raw"
    diskchain.rebuild(diskchain.disk_chain(run_dir, disk), out, disk["size"])
    return out.read_bytes()


def host_before(host, target):
    """The raw disk as the second run saw it: block 3 was written after."""
    data = bytearray(host.disks[target])
    data[3 * BLOCK:4 * BLOCK] = bytes(BLOCK)
    return data


def test_an_unchanged_guest_keeps_its_boot_verdict_and_says_nothing_was_stored(tmp_path):
    """Every disk a link of the same stored run - that run's verdict is about these
    bytes, so it is carried (retention may remove the older run), and the job says the
    full was not stored again."""
    host = FakeHost(disks={"vdb": "raw"})
    host.write("vdb", 4)
    capture(tmp_path, host, now=at())
    first_dir, _ = lc.stored_runs(tmp_path, host.name)[0]
    (first_dir / "bootcheck.json").write_text(json.dumps({"status": "passed", "run": first_dir.name}))
    result = capture(tmp_path, host, now=at())
    second_dir, _ = lc.stored_runs(tmp_path, host.name)[-1]
    assert json.loads((second_dir / "bootcheck.json").read_text())["status"] == "passed"
    assert result["metrics"]["bytes_linked"] == result["metrics"]["bytes_stored"] > 0
    assert "0.0 MiB stored" in result["detail"] and "hard-linked" in result["detail"]
    # A changed guest carries nothing.
    host.write("vdb", 5)
    capture(tmp_path, host, now=at())
    third_dir, _ = lc.stored_runs(tmp_path, host.name)[-1]
    assert not (third_dir / "bootcheck.json").exists()
