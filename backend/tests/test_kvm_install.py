"""The KVM release's host check (deploy/kvm/bootfact-kvm-install.sh --plan).

It reads a host and changes nothing. The host here is made of stand-ins: fake
virsh, QEMU, systemctl and friends on PATH, and /proc and /etc files written to a
temporary directory, so each verdict is proved without a KVM host.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "kvm" / "bootfact-kvm-install.sh"

GOOD_FLAGS = "flags\t\t: fpu vme sse4_2 popcnt ssse3 cx16 lm\n"
DOMAIN_XML = {
    "web": "<domain><devices><disk type='file' device='disk'><driver name='qemu' type='qcow2'/></disk>"
           "<disk type='file' device='cdrom'><driver name='qemu' type='raw'/></disk></devices></domain>",
    "db": "<domain><devices><disk type='block' device='disk'><driver name='qemu' type='raw'/></disk>"
          "</devices></domain>",
}


def stub(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text("#!/bin/bash\n" + body + "\n")
    path.chmod(0o755)


def a_host(tmp_path: Path, *, libvirt="11.10.0", qemu="10.1.0", flags=GOOD_FLAGS, mem_kib=5_800_000,
           kvm=True, firewalld=True, domains=("web", "db"), tools=("virt-install", "qemu-img")):
    root = tmp_path / "root"
    bin_dir = tmp_path / "bin"
    for d in (root / "usr" / "libexec", root / "usr" / "bin", bin_dir, root / "images"):
        d.mkdir(parents=True, exist_ok=True)
    (root / "os-release").write_text('NAME="Rocky Linux"\nPRETTY_NAME="Rocky Linux 9.8 (Blue Onyx)"\nID=rocky\n')
    (root / "cpuinfo").write_text(flags)
    (root / "meminfo").write_text(f"MemTotal: 8000000 kB\nMemAvailable: {mem_kib} kB\n")
    if kvm:
        (root / "kvm").write_text("")
    qemu_bin = root / "usr" / "libexec" / "qemu-kvm"
    qemu_bin.write_text(f"#!/bin/bash\necho 'QEMU emulator version {qemu} (qemu-kvm-{qemu})'\n")
    qemu_bin.chmod(0o755)
    helper = root / "usr" / "bin" / "virt-ssh-helper"
    helper.write_text("#!/bin/bash\n")
    helper.chmod(0o755)
    stub(bin_dir, "virsh", f"""case "$1" in
  --version) echo {libvirt};;
  list) printf '%s\\n' {' '.join(domains)};;
  dumpxml) case "$2" in {' '.join(f'{n}) echo "{x}";;' for n, x in DOMAIN_XML.items())} esac;;
  net-info|dominfo) exit 1;;
esac""")
    stub(bin_dir, "systemctl", f"exit {0 if firewalld else 3}")
    stub(bin_dir, "ip", "echo '5: br0: <BROADCAST> mtu 1500'")
    for tool in tools:
        stub(bin_dir, tool, "exit 0")
    env = dict(os.environ, PATH=f"{bin_dir}:/usr/bin:/bin", SB_ROOT=str(root), SB_UID="0",
               SB_OS_RELEASE=str(root / "os-release"), SB_CPUINFO=str(root / "cpuinfo"),
               SB_MEMINFO=str(root / "meminfo"), SB_KVM_DEVICE=str(root / "kvm"),
               SB_IMAGES_DIR=str(root / "images"))
    return env


def plan(env, *args):
    result = subprocess.run(["bash", str(SCRIPT), *(args or ("--plan",))], env=env, capture_output=True,
                            text=True, timeout=60)
    return result.returncode, result.stdout + result.stderr


def test_a_good_host_is_ready_and_nothing_is_changed(tmp_path):
    env = a_host(tmp_path)
    before = sorted(p.name for p in (tmp_path / "root").rglob("*"))
    code, out = plan(env)
    # The temporary disk may be small; the space check is its own test.
    assert "ok    Rocky Linux 9.8" in out and "ok    libvirt 11.10.0" in out and "ok    QEMU 10.1.0" in out
    assert "ok    firewalld is running" in out
    assert "ok    web: disks 1 qcow2: incremental backups" in out, "a CD-ROM is not a disk"
    assert "WARN  db: disks 1 raw: a raw disk is copied whole every night" in out
    assert "An install would:" in out
    assert sorted(p.name for p in (tmp_path / "root").rglob("*")) == before


@pytest.mark.parametrize("change, said", [
    ({"libvirt": "7.0.0"}, "FAIL  libvirt 7.0.0 is older than 8.0.0"),
    ({"qemu": "5.2.0"}, "FAIL  QEMU 5.2.0 is older than 6.2.0"),
    ({"kvm": False}, "FAIL  no "),
    ({"flags": "flags\t\t: fpu vme sse2 lm\n"}, "FAIL  the CPU lacks x86-64-v2 ( sse4_2 popcnt ssse3 cx16 )"),
    ({"mem_kib": 2_000_000}, "FAIL  memory: 1953 MiB available, the two VMs need 4608 MiB"),
    ({"tools": ("qemu-img",)}, "FAIL  virt-install is missing"),
])
def test_what_would_stop_an_install_is_a_fail_and_exit_1(tmp_path, change, said):
    code, out = plan(a_host(tmp_path, **change))
    assert said in out, out
    assert code == 1 and "Not ready:" in out


def test_little_memory_to_spare_is_a_warning(tmp_path):
    code, out = plan(a_host(tmp_path, mem_kib=4_900_000))
    assert "WARN  memory: 4785 MiB available" in out and "it fits, with little to spare" in out


def test_without_firewalld_nftables_is_used(tmp_path):
    env = a_host(tmp_path, firewalld=False)
    stub(tmp_path / "bin", "nft", "exit 0")
    code, out = plan(env)
    assert "ok    nftables: the agent's network gets its own table" in out
    assert "fence it with nftables" in out


def test_without_root_the_guests_are_not_read(tmp_path):
    env = dict(a_host(tmp_path), SB_UID="1000")
    code, out = plan(env)
    assert "WARN  not run as root" in out and "WARN  not checked (needs root and libvirt)" in out
    assert "web:" not in out


def test_an_install_needs_a_bundle_and_a_bad_argument_is_refused(tmp_path):
    env = a_host(tmp_path)
    code, out = plan(env, "--now")
    assert code == 2 and "unknown argument --now" in out
    result = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 2 and "--bundle FILE is required" in result.stderr
    code, out = plan(env, "--plan", "--backup-share", "nas")
    assert code == 2 and "--backup-share nas is not SERVER:/EXPORT" in out
    code, out = plan(env, "--plan", "--repo-size", "200")
    assert code == 2 and "unknown argument --repo-size" in out, "no backup disk on the host any more"
    code, out = plan(env, "--plan", "--site", "a b")
    assert code == 2 and "--site may hold" in out


def test_a_bundle_named_for_the_plan_is_checked(tmp_path):
    env = a_host(tmp_path, tools=("virt-install", "qemu-img", "curl", "ssh-keygen", "openssl", "xorriso"))
    not_a_bundle = tmp_path / "x.tgz"
    not_a_bundle.write_bytes(b"not a tarball")
    code, out = plan(env, "--plan", "--bundle", str(not_a_bundle))
    assert "is not a release bundle" in out and code == 1


def test_an_existing_install_stops_a_new_one(tmp_path):
    env = a_host(tmp_path)
    stub(tmp_path / "bin", "virsh", """case "$1" in
  --version) echo 11.10.0;; list) echo bootfact-agent;; dominfo) [[ $2 == bootfact-agent ]] && exit 0; exit 1;;
  net-info) exit 0;; dumpxml) echo '<domain/>';; esac""")
    code, out = plan(env)
    assert "FAIL  a guest named 'bootfact-agent' already exists" in out and code == 1


def test_the_managers_units_start_on_a_manager_without_the_production_disks():
    """A KVM release manager has no /backup-local: a ReadWritePaths entry that does
    not exist stops systemd from starting the service at all (226/NAMESPACE, the
    second walk-through), so each path outside /var must carry systemd's '-'."""
    units = SCRIPT.parents[1] / "systemd"
    for name in ("vmbackup-api.service", "vmbackup-sites.service", "vmbackup-collect.service", "vmbackup-journals.service",
                 "vmbackup-logging.service"):
        for line in (units / name).read_text().splitlines():
            if line.startswith("ReadWritePaths="):
                for path in line.split("=", 1)[1].split():
                    assert path.startswith(("-", "/var/")), f"{name}: {path} must be optional"


def test_a_fresh_install_copies_the_agents_logs_off_it():
    """The first dashboard of the walk-through warned 'logging: nothing copies its
    logs off the machine'. The install sets up what a sealed agent has: the
    manager's journal key, pinned on the agent to vmbackup-journal-share from the
    manager's address, and the agent listed in journals.hosts."""
    kvm = SCRIPT.parent
    install, agent, manager = ((kvm / n).read_text() for n in
                               ("bootfact-kvm-install.sh", "agent-firstboot.sh", "manager-firstboot.sh"))
    assert '-C "bootfact manager journals" -f "$work/journals.key"' in install
    assert 'cp "$work/journals.key.pub" "$work/agent-seed/journals.pub"' in install
    assert '"$work/journals.key" "$work/admin.password" "$work/manager-seed/"' in install
    assert '"$work/journals.key" "$work/agent-host"' in install, "the host's copy is shredded"
    assert 'restrict,from="%s",command="/usr/local/bin/vmbackup-journal-share"' in agent and '"$MANAGER_IP"' in agent
    assert "usermod --append --groups systemd-journal operator" in agent
    assert 'journals:\n  enabled: true' in manager and '$SITE: "operator@$AGENT_IP"' in manager
    assert 'install -m 0600 "$SEED/journals.key" /etc/vmbackup/journals.key' in manager
    assert " zstd" in manager, "the journal pull compresses with zstd"


def test_the_first_journal_copy_is_tried_until_the_agent_has_a_closed_file(tmp_path):
    """Install recording, 2026-11-10: the agent reports before it takes the journal
    key and closes its first file, so one copy straight after the report could find
    nothing, and the first dashboard said its journal was never copied here."""
    manager = (SCRIPT.parent / "manager-firstboot.sh").read_text()
    loop = manager[manager.index("for _ in $(seq 15); do"):manager.rindex('echo "BOOTFACT-READY"')]
    assert manager.index('say "the agent reported at') < manager.index("for _ in $(seq 15); do")
    assert "systemctl start vmbackup-journals.service" in loop and "sleep 20" in loop
    assert 'compgen -G "/var/lib/vmbackup/journals/$SITE/*/*.journal.zst" >/dev/null && break' in loop
    # It stops at the first file: run against a folder that has one, it starts the copy once.
    calls = tmp_path / "calls"
    (tmp_path / "bin").mkdir()
    stub(tmp_path / "bin", "systemctl", f'echo "$*" >> {calls}; mkdir -p {tmp_path}/j/S/m; touch {tmp_path}/j/S/m/a.journal.zst')
    stub(tmp_path / "bin", "sleep", "exit 0")
    body = loop[:loop.index("done") + 4].replace("/var/lib/vmbackup/journals", f"{tmp_path}/j")
    out = subprocess.run(["bash", "-euc", f"SITE=S\n{body}"], capture_output=True, text=True,
                         env={**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"})
    assert out.returncode == 0 and calls.read_text().count("start vmbackup-journals.service") == 1


def test_the_seed_disks_come_out_of_the_vms_before_they_are_shredded(tmp_path):
    """The walk-through host's first reboot (2026-10-26): libvirt would not autostart
    either VM, 'Cannot access storage file .../bootfact-agent-seed.iso': the install
    shredded the seed disks but left them in the VMs' definitions."""
    text = SCRIPT.read_text()
    assert text.index('eject_seed "$AGENT_NAME"; eject_seed "$MANAGER_NAME"') \
        < text.index('shred -u "$IMAGES_DIR/$AGENT_NAME-seed.iso"')
    function = text[text.index("eject_seed() {"):text.index("\n}\n", text.index("eject_seed() {")) + 3]
    calls = tmp_path / "calls"
    (tmp_path / "bin").mkdir()
    stub(tmp_path / "bin", "virsh", f"""echo "$*" >> {calls}
case "$1" in
  domblklist) printf ' Type Device Target Source\\n----\\n file disk vda /x.qcow2\\n file cdrom sda /x-seed.iso\\n';;
esac""")
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"}
    out = subprocess.run(["bash", "-c", function + 'eject_seed bootfact-agent'], env=env,
                         capture_output=True, text=True)
    assert out.returncode == 0 and "WARN" not in out.stdout
    assert "change-media bootfact-agent sda --eject --live --config --force" in calls.read_text()


def test_the_plan_says_whether_the_private_network_is_made_or_reused(tmp_path):
    """Walk-through, 2026-10-22: acme-kvm already had 'bootfact' (ACME-KVM's agent),
    and the plan still said it would 'make' it, with 'one key' in the account."""
    env = a_host(tmp_path)
    code, out = plan(env)
    assert "make the private network 'bootfact'" in out and "reuse" not in out
    stub(tmp_path / "bin", "virsh", """case "$1" in
  --version) echo 11.10.0;; list) echo web;; net-info) exit 0;; dominfo) exit 1;;
  dumpxml) echo "<domain><devices><disk type='file' device='disk'><driver name='qemu' type='qcow2'/></disk></devices></domain>";; esac""")
    code, out = plan(env)
    assert "reuse the private network 'bootfact'" in out and "make the private network" not in out
    assert "beside the keys already there" in out and "one key" not in out


def test_a_default_network_that_is_not_running_is_caught_by_the_plan(tmp_path):
    """Debian and Ubuntu define libvirt's NAT network 'default' but do not start it;
    without --bridge the VMs' first card needs it, so the plan says how to start it."""
    env = a_host(tmp_path)
    stub(tmp_path / "bin", "virsh", """case "$1" in
  --version) echo 11.10.0;; list) echo web;; dominfo) exit 1;;
  net-info) [[ $2 == default ]] && { printf 'Name: default\\nActive: no\\n'; exit 0; }; exit 1;;
  dumpxml) echo "<domain><devices><disk type='file' device='disk'><driver name='qemu' type='qcow2'/></disk></devices></domain>";; esac""")
    code, out = plan(env)
    assert "FAIL  libvirt's network 'default' is not running: virsh net-start default" in out and code == 1
    code, out = plan(env, "--plan", "--bridge", "br0")
    assert "network 'default' is not running" not in out


def test_the_plan_offers_the_lan_bridges_only_without_bridge(tmp_path):
    """Install recording, trial take 2026-11-10: with --bridge br0 given, the plan
    still said 'LAN bridges ...: br0 (--bridge NAME); otherwise libvirt's NAT
    network', as if the bridge had not been taken. Step 3 names it instead."""
    env = a_host(tmp_path)
    code, out = plan(env)
    assert "LAN bridges for the manager's web interface: br0 (--bridge NAME)" in out
    code, out = plan(env, "--plan", "--bridge", "br0", "--address", "192.0.2.50/24", "--agent-address", "192.0.2.51/24",
                     "--gateway", "192.0.2.1")
    assert "LAN bridges" not in out and "no LAN bridge" not in out and "on br0" in out


def test_virt_install_prints_only_its_errors():
    """Install recording, take 2026-11-10: virt-install's own lines ('WARNING
    Requested memory 2048 MiB is less than the recommended 3072 MiB', 'Starting
    install...', a progress bar) sat between the installer's steps. --quiet keeps
    its errors, which die_install points to ('fix what it says above')."""
    text = SCRIPT.read_text()
    calls = text.count("virt-install --import") + text.count("virt-install --quiet --import")
    # The three VMs of an install, and the manager again for --restore-manager.
    assert calls == 4 and text.count("virt-install --quiet --import") == 4



def test_the_manager_has_a_video_card_and_a_silent_console_is_said():
    """A Debian 13 host (2026-11-14, the soak): the Rocky 9 manager, made with
    --graphics none and so no video card, hung in its bootloader before printing a
    line, and the install waited 45 silent minutes. The bare image booted with a VGA
    card and hung without one; SeaBIOS's serial console instead (useserial) only
    rebooted it in a loop."""
    text = SCRIPT.read_text()
    install = text[text.index("install_now() {"):text.index("\neject_seed() {")]
    manager = install[install.index('--name "$MANAGER_NAME"'):]
    manager = manager[:manager.index("|| die_install")]
    assert "--graphics none --video vga" in manager
    for vm in ('"$AGENT_NAME"', '"$DESK_NAME"'):
        call = install[install.index(f"--name {vm}"):]
        assert "--video" not in call[:call.index("|| die_install")], vm
    waiting = text[text.index("wait_for() {"):text.index("\ninstall_now() {")]
    assert "nothing on its console in 5 minutes" in waiting and "[[ -s $log ]]" in waiting


def run_installer_functions(tmp_path: Path, names: tuple[str, ...], call: str, *, path: str | None = None):
    """Run the installer's functions alone (installer_function, below), consoles in tmp_path."""
    env = dict(os.environ, SB_NET="bootfact", CONSOLE_DIR=str(tmp_path))
    if path:
        env["PATH"] = path + ":" + env["PATH"]
    return subprocess.run(["bash", "-c", "set -uo pipefail\n" + installer_function(*names) + "\n" + call],
                          capture_output=True,
                          text=True, env=env, timeout=60)


def test_a_bridged_vms_address_is_read_from_its_console_when_libvirt_does_not_know_it(tmp_path):
    """A Debian 13 host, --bridge br0 with DHCP (2026-11-14): libvirt had no lease,
    no guest agent answered and the host had never talked to the manager over the
    LAN, so the done screen said only '<the manager's address: virsh domifaddr ...>'.
    cloud-init prints each card's address beside its MAC on the console at every
    boot; the newest one for the LAN card is the address."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub(bin_dir, "virsh", """case "$1" in
  domifaddr) echo ' Name       MAC address          Protocol     Address'; echo '----';
             [[ $4 == arp ]] && echo ' vnet3      52:54:00:e5:a8:14    ipv4         10.255.77.3/0';;
  domiflist) echo ' Interface   Type     Source      Model    MAC'; echo ' ----';
             echo ' vnet2       bridge   br0         virtio   52:54:00:c5:2e:21';
             echo ' vnet3       network  bootfact   virtio   52:54:00:e5:a8:14';;
esac""")
    row = "[   16.8] cloud-init[843]: ci-info: |  eth0  | True | {} | 255.255.255.0 | global | {} |\r\n"
    (tmp_path / "bootfact-manager-console.log").write_text(
        row.format("     203.0.113.140      ", "52:54:00:c5:2e:21")
        + row.format("        10.255.77.3       ", "52:54:00:e5:a8:14")
        + row.format(" fe80::5054:ff:fec5:2e21/64 ", "52:54:00:c5:2e:21")
        + "BOOTFACT-READY\r\n"
        + row.format("     203.0.113.142      ", "52:54:00:c5:2e:21"))
    done = run_installer_functions(tmp_path, ("lan_address",),
                              'echo "[$(lan_address bootfact-manager)] [$(lan_address bootfact-agent)]"',
                              path=str(bin_dir))
    assert done.stdout.strip() == "[203.0.113.142] []", done.stderr
    text = SCRIPT.read_text()
    assert text.count("domifaddr \"$MANAGER_NAME\"") == 0 and text.count("domifaddr \"$DESK_NAME\"") == 0, \
        "the done screen, the desk's line and --reset-admin-password all ask lan_address"


def test_a_new_password_says_nothing_where_sigpipe_is_ignored(tmp_path):
    """Run from a systemd unit (2026-11-14), which ignores SIGPIPE, 'tr ... </dev/urandom
    | head -c 20' printed 'tr: write error: Broken pipe' into the install's output."""
    done = run_installer_functions(tmp_path, ("new_password",),
                              "trap '' PIPE; for i in $(seq 50); do p=$(new_password); "
                              "[[ $p =~ ^[a-km-zA-HJ-NP-Z2-9]{20}$ ]] || echo bad; done")
    assert done.stdout == "" and done.stderr == ""

# --- the host's side of a support bundle (--support, --support-package) -----------

REPO = Path(__file__).resolve().parents[2]


def a_supported_host(tmp_path: Path):
    env = a_host(tmp_path, domains=("webshop", "bootfact-agent"))
    bin_dir = tmp_path / "bin"
    stub(bin_dir, "virsh", """case "$1" in
  list) printf 'webshop\\nbootfact-agent\\n';;
  domblklist) echo ' Type   Device   Target   Source'; echo ' file   disk     vda      /var/lib/libvirt/images/webshop.qcow2';;
  checkpoint-list) echo "bootfact-KVM-KVMHOST01-20261026T060000Z";;
  *) echo "virsh $*";;
esac""")
    stub(bin_dir, "hostname", '[[ $1 == -f ]] && echo kvmhost01.example.lan || echo kvmhost01')
    stub(bin_dir, "journalctl", "echo 'webshop: backup job from 203.0.113.20 by ops@example.lan'; "
                                "echo 'key ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExampleExampleExample ops'")
    for tool in ("uptime", "free", "df", "timedatectl", "nproc", "nft", "firewall-cmd", "getenforce"):
        stub(bin_dir, tool, f"echo {tool} on kvmhost01")
    work = tmp_path / "work" / "20261027T000000Z"
    work.mkdir(parents=True)
    (work / "bootfact").symlink_to(REPO)
    consoles = tmp_path / "consoles"
    consoles.mkdir()
    (consoles / "bootfact-agent-console.log").write_text("BOOTFACT-AGENT-READY on kvmhost01\n")
    env.update(SB_WORK_ROOT=str(tmp_path / "work"), SB_CONSOLE_DIR=str(consoles),
               SB_HOST_SETUP=str(bin_dir / "nft"))
    return env


def run_support(env, cwd, *args):
    result = subprocess.run(["bash", str(SCRIPT), *args], env=env, cwd=cwd, capture_output=True,
                            text=True, timeout=120)
    return result.returncode, result.stdout + result.stderr


def test_support_gathers_the_host_hides_its_names_and_packs_what_was_read(tmp_path):
    env = a_supported_host(tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    code, said = run_support(env, out, "--support")
    assert code == 0, said
    [folder] = [p for p in out.iterdir() if p.is_dir()]
    key = folder.with_name(folder.name + ".names.txt")
    assert folder.name.startswith("bootfact-support-host-") and key.is_file()
    everything = "\n".join(p.read_text() for p in folder.rglob("*") if p.is_file())
    for leaked in ("kvmhost01", "example.lan", "webshop", "203.0.113.20", "ops@", "AAAAC3Nz", "KVMHOST01",
                   os.uname().nodename):
        assert leaked not in everything, leaked
    assert "bootfact-agent" in everything and "vmname-1" in everything
    assert "BOOTFACT-AGENT-READY" in (folder / "host" / "console-bootfact-agent.txt").read_text()
    assert "--support-package" in (folder / "REVIEW.txt").read_text()
    assert "webshop" in key.read_text()

    (folder / "host" / "journal.txt").write_text("I added webshop back\n")
    code, said = run_support(env, out, "--support-package", str(folder))
    assert code == 1 and "webshop" in said and "not packed" in said

    (folder / "host" / "journal.txt").unlink()
    code, said = run_support(env, out, "--support-package", str(folder), "--no-seal")
    assert code == 0 and "1 removed" in said and "NOT sealed" in said, said
    code, said = run_support(env, out, "--support-package", str(folder))
    assert code == 0 and "sealed: only Bootfact support" in said, said
    assert folder.with_name(folder.name + ".tar.gz.p7m").is_file()
    assert key.is_file() and "never send it" in said, "the key stays: it reads support's answers back"


def test_support_after_a_good_install_uses_the_bundle_it_kept(tmp_path):
    """A good install deletes its unpacked copy and keeps <stamp>/bundle.tgz: --support
    without --bundle unpacks and checks that one (2026-12-04 review)."""
    env = a_supported_host(tmp_path)
    work = tmp_path / "work"
    (work / "20261027T000000Z" / "bootfact").unlink()
    code, said = run_support(env, tmp_path, "--support")
    assert code == 1 and "no installed bundle with the support code here" in said
    src = tmp_path / "src" / "bootfact"
    src.mkdir(parents=True)
    (src / "SHA256SUMS").write_text("0" * 64 + "  deploy/kvm/support-host.py\n")
    subprocess.run(["tar", "czf", str(work / "20261027T000000Z" / "bundle.tgz"), "-C", str(src.parent), "bootfact"],
                   check=True)
    (work / "installed.env").write_text("STAMP=20261027T000000Z\n")
    code, said = run_support(env, tmp_path, "--support")
    assert code == 1 and "checksums do not match" in said, said


def test_support_options_are_refused_elsewhere_and_need_root(tmp_path):
    env = a_supported_host(tmp_path)
    assert run_support(env, tmp_path, "--plan", "--keep-names")[0] == 2
    assert run_support(env, tmp_path, "--support", "--days", "0")[0] == 2
    code, said = run_support(dict(env, SB_UID="1000"), tmp_path, "--support")
    assert code == 1 and "as root" in said


def test_a_failed_install_leaves_what_support_needs_without_a_manager(tmp_path):
    """No manager, no bundle from it - the host keeps each run's output, keeps the
    consoles through --remove, and --support takes both."""
    env = a_supported_host(tmp_path)
    logs = tmp_path / "work" / "logs"
    code, said = plan(env)
    assert "kept in" in said
    runs = sorted(logs.glob("install-*.log"))
    assert len(runs) == 1, (said, list(tmp_path.rglob("*.log")))
    run = runs[0]
    assert "checking this host" in run.read_text()

    code, said = run_support(env, tmp_path, "--remove")
    assert code == 0, said
    [kept] = logs.glob("removed-*")
    assert (kept / "bootfact-agent-console.log").read_text().startswith("BOOTFACT-AGENT-READY")
    assert not (tmp_path / "consoles" / "bootfact-agent-console.log").exists()

    # After --remove the install's copy of the code is gone: the admin names the
    # bundle again (--bundle); here the same code is put back where it was.
    work = tmp_path / "work" / "20261027T000000Z"
    work.mkdir()
    (work / "bootfact").symlink_to(REPO)
    out = tmp_path / "out"
    out.mkdir()
    code, said = run_support(env, out, "--support")
    assert code == 0, said
    [folder] = [p for p in out.iterdir() if p.is_dir()]
    names = {p.name for p in (folder / "host").iterdir()}
    assert any(n.startswith("install-") for n in names), names
    assert f"{kept.name}-bootfact-agent-console.txt" in names


def test_the_password_and_secrets_never_reach_a_log_support_reads():
    """The run's log holds everything printed except the password block, and the VMs'
    first boot reaches the console (which --support reads) without a secret's line."""
    text = SCRIPT.read_text()
    block = text[text.index('cat >&"$screen" <<TEXT'):text.index("\nTEXT\n", text.index('cat >&"$screen" <<TEXT'))]
    assert "Password        $password" in block
    assert text.count("$password") == text.count("$password", text.index("local work stamp")), \
        "the password is used only inside the install"
    assert '[[ -n ${INSTALL_LOG:-} ]] && { screen=3;' in text and "exec 3>&1" in text
    runcmd = text[text.index("runcmd_block() {"):text.index("\n}\n", text.index("runcmd_block() {"))]
    assert "tee -p /var/log/bootfact-firstboot.log" in runcmd
    assert "grep --line-buffered -aviE 'password|passwd|token|secret|private key'" in runcmd
    assert "> /dev/ttyS0" in runcmd


def test_a_reply_reads_back_in_the_hosts_names_without_a_manager(tmp_path):
    """The host's key turns support's placeholders back into its own names."""
    env = a_supported_host(tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    assert run_support(env, out, "--support")[0] == 0
    [key] = out.glob("*.names.txt")
    placeholder = next(line.split()[0] for line in key.read_text().splitlines()
                       if line.strip() and not line.startswith("#") and line.split()[-1] == "webshop")
    reply = tmp_path / "reply.txt"
    reply.write_text(f"Start {placeholder} by hand, then vmname-99.\n")
    code, said = run_support(env, out, "--support-read", str(reply))
    assert code == 0, said
    assert "Start webshop by hand, then vmname-99." in said and "left as written: vmname-99" in said
    assert run_support(env, tmp_path, "--support-read", str(reply))[0] == 1, "no key here, none named"
    assert run_support(env, out, "--plan", "--key", str(key))[0] == 2, "--key only with --support-read"


# --- the Operator Desktop (--desk; the project's design notes, step 6c) -----------------------

KVM = SCRIPT.parent
TEMPLATE = SCRIPT.parents[1] / "restore-workstation" / "user-data.template"


def installer_function(*names: str) -> str:
    """The installer's own functions, to run alone (the script runs its checks when loaded)."""
    text = SCRIPT.read_text()
    out = []
    for name in names:
        start = text.index(f"\n{name}() {{") + 1
        out.append(text[start:text.index("\n}\n", start) + 3])
    return "\n".join(out)


# A desk mounts the backups from the NAS at its own fixed LAN address (2026-11-19).
DESK = ("--desk", "--bridge", "br0", "--address", "192.0.2.50/24", "--agent-address", "192.0.2.51/24", "--desk-address", "192.0.2.52/24",
        "--gateway", "192.0.2.1")


def test_the_plan_counts_the_desk_and_says_whether_it_runs_at_full_speed(tmp_path):
    env = a_host(tmp_path, mem_kib=10_000_000)
    (Path(env["SB_ROOT"]) / "sys/module/kvm_intel/parameters").mkdir(parents=True)
    (Path(env["SB_ROOT"]) / "sys/module/kvm_intel/parameters/nested").write_text("Y\n")
    code, out = plan(env, "--plan", *DESK)
    assert "the three VMs need 8704 MiB" in out, out
    assert "ok    nested virtualisation is on" in out
    assert "and bootfact-desk, the Operator Desktop" in out and "its account's password, once" in out
    (Path(env["SB_ROOT"]) / "sys/module/kvm_intel/parameters/nested").write_text("N\n")
    code, out = plan(env, "--plan", *DESK)
    assert "WARN  nested virtualisation is off" in out
    code, out = plan(env)
    assert "the two VMs need 4608 MiB" in out and "nested" not in out


def test_the_desks_scratch_is_checked(tmp_path):
    code, out = plan(a_host(tmp_path), "--plan", *DESK, "--desk-scratch", "5")
    assert code == 2 and "--desk-scratch must be a whole number of GiB, 10 or more" in out


def test_a_leftover_desk_stops_a_new_install(tmp_path):
    env = a_host(tmp_path)
    stub(tmp_path / "bin", "virsh", """case "$1" in
  --version) echo 11.10.0;; list) echo bootfact-desk;; dominfo) [[ $2 == bootfact-desk ]] && exit 0; exit 1;;
  net-info) exit 0;; dumpxml) echo '<domain/>';; esac""")
    code, out = plan(env)
    assert "FAIL  a guest named 'bootfact-desk' already exists" in out and code == 1


def test_the_desk_is_built_from_the_package_list_every_desk_is_built_from():
    listed = subprocess.run(["bash", "-c", installer_function("desk_packages") + f'\ndesk_packages "{TEMPLATE}"'],
                            capture_output=True, text=True, check=True).stdout.split()
    for wanted in ("xrdp", "xfce4", "libguestfs-tools", "qemu-utils", "nbdkit", "nfs-common", "ntfs-3g",
                   "qemu-guest-agent"):
        assert wanted in listed, wanted
    for unwanted in ("linux-cloud-tools-virtual", "linux-tools-virtual", "samba"):
        assert unwanted not in listed, unwanted
    assert all(not p.startswith("#") for p in listed)


def test_the_desks_cloud_config_has_its_account_its_host_key_and_its_first_boot(tmp_path):
    import yaml

    key, pub = tmp_path / "desk-host", tmp_path / "desk-host.pub"
    key.write_text("a stand-in for the desk's host key\n")
    pub.write_text("ssh-ed25519 AAAAhost root@bootfact-desk\n")
    script = (installer_function("desk_packages", "runcmd_block", "desk_user_data")
              + '\nDESK_NAME=bootfact-desk DESK_USER=desk ADMIN_KEY=""'
              + f'\ndesk_user_data "{TEMPLATE}" UTC \'$6$salt$hash\' "{key}" "{pub}"')
    text = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True).stdout
    assert text.startswith("#cloud-config\n")
    data = yaml.safe_load(text)
    account = next(u for u in data["users"] if isinstance(u, dict) and u["name"] == "desk")
    assert account["passwd"] == "$6$salt$hash" and account["lock_passwd"] is False
    assert "sudo" not in account, "the desk's own sudoers names what it may run as root"
    assert data["ssh_keys"]["ed25519_public"].startswith("ssh-ed25519 AAAAhost")
    assert "qemu-guest-agent" in data["packages"]
    assert any("deploy/kvm/desk-firstboot.sh" in " ".join(map(str, step)) for step in data["runcmd"])


def test_the_install_makes_the_desk_and_removal_takes_it_away():
    text = SCRIPT.read_text()
    install = text[text.index("install_now() {"):text.index("\neject_seed() {")]
    assert '--name "$DESK_NAME"' in install and "--cpu host-passthrough" in install
    assert "BOOTFACT-DESK-READY BOOTFACT-DESK-FAILED" in install
    assert install.index('wait_for "$AGENT_NAME"') < install.index('wait_for "$DESK_NAME"')
    secrets = next(part for part in install.split("shred -u") if '"$work/admin.password"' in part)
    assert '"$work/desk.password"' in secrets and '"$work/desk-access.key"' in secrets, \
        "the desk's password and the manager's desk key are shredded with the rest"
    removal = text[text.index("remove_install() {"):text.index("\n# --- a support bundle")]
    assert 'for vm in "$DESK_NAME" "$MANAGER_NAME" "$AGENT_NAME"' in removal
    for disk in ('"$IMAGES_DIR/$DESK_NAME.qcow2"', '"$IMAGES_DIR/$DESK_NAME-scratch.qcow2"',
                 '"$IMAGES_DIR/$DESK_NAME-seed.iso"'):
        assert disk in removal, disk


def test_the_agent_keeps_its_backups_on_the_share_never_on_a_disk_of_its_own():
    """Every VM has a fixed size, whatever it protects: the backups grow on the NAS."""
    boot = (KVM / "agent-firstboot.sh").read_text()
    assert '--nas "$BACKUP_SHARE" --nas-mount "$REPO_MOUNT"' in boot and "--local" not in boot
    assert "nfs-kernel-server" not in boot and "exports.d" not in boot, "nothing is exported from the agent"
    install = SCRIPT.read_text()
    assert "backups.qcow2,bus=virtio" not in install and "disk_setup" not in install and "fs_setup" not in install
    made = install[install.index("install_now() {"):install.index("\neject_seed() {")]
    assert "$AGENT_NAME-backups.qcow2" not in made, "the desk's scratch disk is the only one made empty, at a fixed size"


def test_the_managers_desk_entry_is_one_its_configuration_accepts(tmp_path):
    import yaml
    from vmbackup.config import _parse_desks

    text = (KVM / "manager-firstboot.sh").read_text()
    block = text[text.index('    cat >> "$CONFIG" <<YAML\n') + len('    cat >> "$CONFIG" <<YAML\n'):]
    block = block[:block.index("\nYAML\n")]
    filled = block.replace("$DESK_NAME", "bootfact-desk").replace("$DESK_IP", "10.255.77.4") \
                  .replace("$SITE", "KVM-HOST")
    desks = _parse_desks(yaml.safe_load(filled)["desks"])
    desk = desks["bootfact-desk"]
    assert desk.host == "10.255.77.4" and desk.user == "root" and desk.mounts == {"KVM-HOST": "KVM-HOST"}
    assert desk.access_id_file == "/etc/vmbackup/desk-access.key"


def test_the_desks_first_boot_waits_for_the_agent_then_installs_with_the_managers_keys():
    text = (KVM / "desk-firstboot.sh").read_text()
    assert subprocess.run(["bash", "-n", str(KVM / "desk-firstboot.sh")]).returncode == 0
    assert text.index('say "waiting for the agent') < text.index('run bash "$BUNDLE_DIR/deploy/restore-workstation/install-desk.sh"')
    install = text[text.index('run bash "$BUNDLE_DIR/deploy/restore-workstation/install-desk.sh"'):]
    install = install[:install.index("|| fail")]
    for option in ('--user "$DESK_USER"', '--scratch-gib "$DESK_SCRATCH_GIB"', '--repo "$SITE=$SHARE"',
                   '--manager-from "$MANAGER_IP"', "--fetch-key", "--access-key", "--operator-address auto"):
        assert option in install, option
    assert 'SHARE="$BACKUP_SHARE/vmbackup"' in text, "from the NAS, read-only, as other sites' desks"
    # When it gives up it says which: the NAS refused, or the folder is not there yet.
    assert "the NAS refused it" in text and "holds no repository folder" in text
    # Found on the 0.2.0 test install: vmbackup made as a dataset of its own on TrueNAS.
    assert "vmbackup is a dataset of its own on the NAS" in text
    assert "not a dataset or file\nsystem of its own" in (REPO / "docs/kvm/INSTALL.md").read_text()
    assert "this desk's root cannot read it" in text


def test_the_managers_first_backup_names_another_installations_backups():
    """Found on the 0.2.0 test install (2026-11-23): a reinstall onto the same export
    stopped on 'other-identity', in the appliance's words; it now says what to do."""
    text = (KVM / "manager-firstboot.sh").read_text()
    assert subprocess.run(["bash", "-n", str(KVM / "manager-firstboot.sh")]).returncode == 0
    said = text.index('grep -q "other-identity" "$STEP_LOG"')
    assert said < text.index('fail "the manager\'s first backup to $MANAGER_BACKUP_SHARE failed"')
    assert "give the install an empty export, or bring that manager back with --restore-manager" in text
    assert "already holds another installation's manager backups" in (REPO / "docs/kvm/INSTALL.md").read_text()


def test_removal_names_the_managers_backups_left_on_their_export():
    """A failed or removed install leaves its manager's backups, and a new install onto
    that export is refused (found on the 0.2.0 test install, 2026-11-23): --remove says so."""
    text = SCRIPT.read_text()
    assert "MANAGER_BACKUP_SHARE=%q" in text[text.index("Written now, not at the end"):text.index('> "$WORK_ROOT/installed.env"')]
    removal = text[text.index("remove_install() {"):text.index("\nreset_admin_password() {")]
    assert "s/^MANAGER_BACKUP_SHARE=//p" in removal
    assert "a new install there needs it empty," in removal and "--restore-manager brings this manager back" in removal


def test_the_host_command_finds_vmbackup_whatever_sshd_gives_it():
    """Found on the 0.2.0 test install (2026-11-24): run as sshd's forced command, the
    host command had no /usr/local/sbin on its PATH, and --restore-manager stopped at
    'vmbackup: command not found'."""
    text = (KVM / "manager-host-command.sh").read_text()
    path = text.index("PATH=${PATH:-/usr/bin:/bin}:/usr/local/sbin:")
    assert path < text.index("| vmbackup appliance --restore")
    assert text.index("set -uo pipefail") < path
    assert "/usr/local/sbin/vmbackup" in (REPO / "deploy/install.sh").read_text(), "where the install links it"


def test_the_restore_waits_past_an_agents_report_interval():
    """Found on the 0.2.0 test install (2026-11-24): the restore waited about five
    minutes, said "not since the restore", and the agent reported minutes later."""
    text = (KVM / "manager-host-command.sh").read_text()
    assert "for _ in $(seq 80); do" in text and "sleep 15" in text      # 20 minutes
    assert "OnUnitActiveSec=15min" in (REPO / "deploy/systemd/vmbackup-intake.timer").read_text()
    assert "no new report yet: an agent writes one every 15 minutes" in text
    assert text.count("no new report yet") == 2, "what it prints is what it waits on"


def test_the_agents_first_boot_makes_the_repository_the_desk_waits_for():
    """Found on the 0.2.0 test install (2026-11-23): with the backups on the share the
    folder came only with the first backup, and a new install with --desk timed out."""
    text = (KVM / "agent-firstboot.sh").read_text()
    assert subprocess.run(["bash", "-n", str(KVM / "agent-firstboot.sh")]).returncode == 0
    made = text.index('install -d -m 0700 "$REPO_MOUNT/vmbackup/repository"')
    assert text.index("run vmbackup-agent-init") < made
    desk = (KVM / "desk-firstboot.sh").read_text()
    assert "/run/bootfact-probe/repository" in desk, "what the desk waits for is what the agent makes"


def test_an_earlier_releases_backup_disk_is_left_alone(tmp_path):
    """It may hold the only copy of those backups: not used, never deleted here."""
    env = a_host(tmp_path)
    (Path(env["SB_IMAGES_DIR"]) / "bootfact-agent-backups.qcow2").write_text("")
    code, out = plan(env)
    assert "this release does" in out and "it is left as it is" in out
    removal = SCRIPT.read_text()
    removal = removal[removal.index("remove_install() {"):removal.index("\nreset_admin_password() {")]
    assert "backups.qcow2" in removal and 'rm -f "$IMAGES_DIR/$AGENT_NAME-backups.qcow2"' not in removal


def test_an_agent_is_set_up_with_units_that_name_no_mount(tmp_path):
    """No unit names the repository's mount since 2026-10-27, and under pipefail the
    grep that found nothing ended vmbackup-agent-init, silently, for every agent set
    up after that day (found by the first --desk install on acme-kvm, 2026-11-01)."""
    init = (SCRIPT.parents[1] / "agent" / "vmbackup-agent-init").read_text()
    start = init.index("\nretarget_units() {") + 1
    function = init[start:init.index("\n}\n", start) + 3].replace("/etc/systemd/system", str(tmp_path))
    for name in ("intake", "jobs", "bootcheck"):
        (tmp_path / f"vmbackup-{name}.service").write_text(
            f"[Service]\nExecStart=/usr/local/bin/site-{name} --root /old/root --report-file /x\n")
    script = ("set -euo pipefail\n"
              "log() { :; }\nwarn() { :; }\nsystemctl() { :; }\n"
              "NAS_MOUNT=/srv/bootfact ROOT_PATH=/srv/bootfact/vmbackup SITE=KVM-HOST HYPERVISOR=libvirt\n"
              + function + "\nretarget_units\necho retargeted\n")
    done = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert done.returncode == 0 and "retargeted" in done.stdout, done.stderr
    intake = (tmp_path / "vmbackup-intake.service").read_text()
    assert "--root /srv/bootfact/vmbackup" in intake and "--site-name KVM-HOST" in intake


# --- the host's way into the manager: --reset-admin-password (2026-11-12) -------------
# A KVM install's VMs have no way in for the host's owner unless --admin-key was given,
# so a lost administrator password had no way back but a reinstall.

HOST_COMMAND = SCRIPT.parent / "manager-host-command.sh"


def test_the_managers_cloud_config_gives_the_host_one_forced_command(tmp_path):
    import yaml

    pub = tmp_path / "host-command.key.pub"
    pub.write_text("ssh-ed25519 AAAAhostcmd bootfact host commands\n")
    script = (installer_function("manager_users_block")
              + f'\nHOST_COMMAND_USER=bootfact-host ADMIN_KEY=""\nmanager_users_block "{pub}" 10.255.77.1')
    data = yaml.safe_load(subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                                         check=True).stdout)
    names = [u if isinstance(u, str) else u["name"] for u in data["users"]]
    assert names == ["default", "bootfact-host"], "no bootfact-admin without --admin-key"
    account = data["users"][1]
    assert account["lock_passwd"] is True and "sudo" not in account, "its sudo rule names one command"
    (line,) = account["ssh_authorized_keys"]
    assert line.startswith('restrict,from="10.255.77.1",command="/usr/local/sbin/bootfact-host-command" '
                           "ssh-ed25519 AAAAhostcmd"), line

    admin = tmp_path / "admin.pub"
    admin.write_text("ssh-ed25519 AAAAadmin me@laptop\n")
    script = (installer_function("admin_keys") + installer_function("manager_users_block")
              + f'\nHOST_COMMAND_USER=bootfact-host ADMIN_KEY="{admin}"\nmanager_users_block "{pub}" 10.255.77.1')
    data = yaml.safe_load(subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                                         check=True).stdout)
    assert [u if isinstance(u, str) else u["name"] for u in data["users"]] == \
        ["default", "bootfact-admin", "bootfact-host"]


def test_an_admin_key_file_with_two_keys_and_a_colon_is_still_yaml(tmp_path):
    """2026-12-04 review: the file was pasted raw, so a second key or "Admin: me" broke the
    user-data and cloud-init applied none of it."""
    import yaml

    admin = tmp_path / "admin.pub"
    admin.write_text("# my keys\nssh-ed25519 AAAAone Admin: me\n\nssh-rsa AAAAtwo== o'brien@laptop")
    pub = tmp_path / "host-command.key.pub"
    pub.write_text("ssh-ed25519 AAAAhostcmd bootfact host commands\n")
    for block, call in (("admin_users_block", "admin_users_block"),
                        ("manager_users_block", f'manager_users_block "{pub}" 10.255.77.1')):
        script = (installer_function("admin_keys") + installer_function(block)
                  + f'\nHOST_COMMAND_USER=bootfact-host ADMIN_KEY="{admin}"\n{call}')
        data = yaml.safe_load(subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                                             check=True).stdout)
        admin_user = next(u for u in data["users"] if isinstance(u, dict) and u["name"] == "bootfact-admin")
        assert admin_user["ssh_authorized_keys"] == ["ssh-ed25519 AAAAone Admin: me",
                                                     "ssh-rsa AAAAtwo== o'brien@laptop"], block


def test_an_admin_key_file_that_is_not_keys_is_refused_before_anything(tmp_path):
    for content, said in (("", "holds no key"), ("# only a comment\n", "holds no key"),
                          # Split so the export's scan for private keys does not take it for one.
                          ("-----BEGIN OPENSSH " "PRIVATE KEY-----\n", "not an OpenSSH public key"),
                          ('from="10.0.0.1" ssh-ed25519 AAAAx me\n', "not an OpenSSH public key"),
                          ("ssh-ed25519 AAAAx\nssh-ed25519 AAAAy\x1b[2J\n", "not an OpenSSH public key")):
        admin = tmp_path / "admin.pub"
        admin.write_text(content)
        result = subprocess.run(["bash", str(SCRIPT), "--plan", "--admin-key", str(admin)],
                                capture_output=True, text=True, timeout=60)
        assert result.returncode == 2 and said in result.stderr, (content, result.stderr)


def test_the_install_keeps_the_hosts_key_and_pins_the_managers_and_removal_takes_them():
    text = SCRIPT.read_text()
    install = text[text.index("install_now() {"):text.index("\neject_seed() {")]
    assert 'manager_users_block "$work/host-command.key.pub" "$host_ip"' in install
    assert 'echo "  ed25519_public: $(cat "$work/manager-host.pub")"' in install, "the manager's host key is set"
    keep = install.index('install -m 0600 "$work/host-command.key" "$HOST_COMMAND_DIR/host-command.key"')
    shred = install.index('shred -u "$work/libvirt.key"')
    assert keep < shred, "kept before the work folder's keys are shredded"
    assert '"$manager_ip $(cut -d\' \' -f1,2 "$work/manager-host.pub")" > "$HOST_COMMAND_DIR/known_hosts"' in install
    assert '"$work/host-command.key" "$work/manager-host" 2>/dev/null' in install
    assert "MANAGER_IP=%q" in install
    removal = text[text.index("remove_install() {"):text.index("\nreset_admin_password() {")]
    assert 'rm -rf "$HOST_COMMAND_DIR"' in removal


def a_reset_host(tmp_path, *, running=True, ssh_status=0, keyed=True):
    env = a_host(tmp_path)
    work = tmp_path / "work"
    (work / "host-command").mkdir(parents=True)
    (work / "installed.env").write_text("AGENT_IP=10.255.77.3\nMANAGER_IP=10.255.77.4\nSTAMP=x\n")
    if keyed:
        (work / "host-command" / "host-command.key").write_text("a stand-in key\n")
        (work / "host-command" / "known_hosts").write_text("10.255.77.4 ssh-ed25519 AAAAmgr\n")
    bin_dir = tmp_path / "bin"
    stub(bin_dir, "virsh", f"""case "$1" in
  domstate) echo {'running' if running else 'shut off'};;
  domifaddr) echo ' vnet0  52:54:00:aa:bb:cc  ipv4  192.0.2.43/24';;
esac""")
    stub(bin_dir, "ssh", f'printf "%s\\n" "$@" > "{tmp_path}/ssh-args"; cat > "{tmp_path}/ssh-stdin"; '
                         f'echo "Reset the password for admin and set role admin."; exit {ssh_status}')
    env.update(SB_WORK_ROOT=str(work))
    return env


def test_reset_admin_password_sends_a_new_password_to_the_manager_and_shows_it_once(tmp_path):
    env = a_reset_host(tmp_path)
    code, out = plan(env, "--reset-admin-password")
    assert code == 0, out
    sent = (tmp_path / "ssh-stdin").read_text().strip()
    assert len(sent) == 20 and sent.isalnum()
    assert f"Password        {sent}" in out and "https://192.0.2.43/" in out
    args = (tmp_path / "ssh-args").read_text().split("\n")
    for wanted in ("StrictHostKeyChecking=yes", "BatchMode=yes", "IdentitiesOnly=yes",
                   f"UserKnownHostsFile={tmp_path}/work/host-command/known_hosts",
                   "bootfact-host@10.255.77.4", "reset-admin-password"):
        assert wanted in args, wanted
    assert sent not in " ".join(args), "the password goes on standard input, never on the command line"


def test_reset_admin_password_says_why_it_cannot(tmp_path):
    code, out = plan(a_reset_host(tmp_path / "a", keyed=False), "--reset-admin-password")
    assert code == 1 and "made before --reset-admin-password" in out and "Users page" in out
    code, out = plan(a_reset_host(tmp_path / "b", running=False), "--reset-admin-password")
    assert code == 1 and "is not running" in out
    code, out = plan(a_reset_host(tmp_path / "c", ssh_status=1), "--reset-admin-password")
    assert code == 1 and "did not take the new password, so it is unchanged" in out
    assert "Password " not in out
    env = a_reset_host(tmp_path / "d")
    env["SB_UID"] = "1000"
    code, out = plan(env, "--reset-admin-password")
    assert code == 1 and "must run as root" in out


def run_host_command(tmp_path, *, euid, asked="", arg=None, stdin=""):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    stub(bin_dir, "sudo", f'printf "%s\\n" "$@" > "{tmp_path}/sudo-args"')
    stub(bin_dir, "php", f'printf "%s\\n" "$@" > "{tmp_path}/php-args"; cat > "{tmp_path}/php-stdin"')
    env = dict(os.environ, PATH=f"{bin_dir}:/usr/bin:/bin", SB_EUID=str(euid), SSH_ORIGINAL_COMMAND=asked,
               BUNDLE_DIR=str(tmp_path / "bundle"), SB_LOCK=str(tmp_path / "lock"))
    result = subprocess.run(["bash", str(HOST_COMMAND), *([arg] if arg else [])], env=env, input=stdin,
                            capture_output=True, text=True, timeout=30)
    return result.returncode, result.stdout + result.stderr


def test_the_managers_host_command_runs_its_one_verb_and_nothing_else(tmp_path):
    code, out = run_host_command(tmp_path / "a", euid=1001, asked="reset-admin-password")
    assert code == 0 and (tmp_path / "a" / "sudo-args").read_text().split() == \
        ["-n", "/usr/local/sbin/bootfact-host-command", "reset-admin-password"]
    for asked in ("", "bash", "reset-admin-password; id", "reset-admin-password extra"):
        code, out = run_host_command(tmp_path / "b", euid=1001, asked=asked)
        assert code == 2 and "not something the host may ask" in out, asked
        assert not (tmp_path / "b" / "sudo-args").exists()

    code, out = run_host_command(tmp_path / "c", euid=0, arg="reset-admin-password", stdin="Abcdefghijkmnopq2345\n")
    assert code == 0, out
    assert (tmp_path / "c" / "php-args").read_text().split() == [
        f"{tmp_path}/c/bundle/deploy/create-admin.php", "--username", "admin", "--role", "admin",
        "--reset-password", "--password-stdin"]
    assert (tmp_path / "c" / "php-stdin").read_text() == "Abcdefghijkmnopq2345\n", "on standard input, never an argument"
    for bad in ("short\n", "has a space in it ok\n", "x' --role viewer'aaa\n", ""):
        code, out = run_host_command(tmp_path / "d", euid=0, arg="reset-admin-password", stdin=bad)
        assert code == 2 and not (tmp_path / "d" / "php-args").exists(), bad


def test_the_managers_first_boot_installs_the_host_command_with_its_own_sudo_rule():
    text = (SCRIPT.parent / "manager-firstboot.sh").read_text()
    assert 'bash "$BUNDLE_DIR/deploy/kvm/manager-host-command.sh" --install' in text


def test_the_host_commands_sudo_rule_names_each_request_exactly(tmp_path):
    sbin, sudoers = tmp_path / "sbin", tmp_path / "bootfact-host"
    sbin.mkdir()
    env = dict(os.environ, SB_EUID="0", SB_SBIN_DIR=str(sbin), SB_SUDOERS=str(sudoers))
    subprocess.run(["bash", str(HOST_COMMAND), "--install"], env=env, check=True, capture_output=True, text=True)
    assert (sbin / "bootfact-host-command").read_text() == HOST_COMMAND.read_text()
    rule = sudoers.read_text().strip()
    cmd = "/usr/local/sbin/bootfact-host-command"
    assert rule == ("bootfact-host ALL=(root) NOPASSWD: "
                    f"{cmd} reset-admin-password, {cmd} update-check, {cmd} update, "
                    f"{cmd} update-check --unsigned, {cmd} update --unsigned, {cmd} restore-manager")
    assert oct(sudoers.stat().st_mode & 0o777) == "0o440"


def test_the_host_may_ask_for_an_update_and_nothing_near_it(tmp_path):
    for asked, words in (("update", ["update"]), ("update-check", ["update-check"]),
                         ("update --unsigned", ["update", "--unsigned"]),
                         ("update-check --unsigned", ["update-check", "--unsigned"])):
        where = tmp_path / asked.replace(" ", "_")
        code, out = run_host_command(where, euid=1001, asked=asked)
        assert code == 0 and (where / "sudo-args").read_text().split() == \
            ["-n", "/usr/local/sbin/bootfact-host-command", *words], asked
    for asked in ("update --install", "--install", "update  --unsigned", "update;id", "update --unsigned x"):
        where = tmp_path / "no"
        code, out = run_host_command(where, euid=1001, asked=asked)
        assert code == 2 and not (where / "sudo-args").exists(), asked


def a_manager(tmp_path, *, pinned=True, verify_ok=True, check_ok=True, upgrade_ok=True, agents_ok=True):
    """A manager's release folder, and a new release bundle whose scripts record that they ran."""
    ran = tmp_path / "ran"
    current = tmp_path / "bootfact"
    (current / "deploy" / "kvm").mkdir(parents=True)
    (current / "VERSION").write_text("old\n")
    (current / "deploy" / "verify-release.sh").write_text(
        f'#!/bin/bash\necho "verify $1 with $RELEASE_SIGNERS" >> "{ran}"\necho signed\necho "Next: x"\n'
        f'exit {0 if verify_ok else 1}\n')
    (current / "deploy" / "verify-release.sh").chmod(0o755)
    (current / "deploy" / "source.sh").write_text(f'release_sums() {{ echo "sums $1 $2" >> "{ran}"; }}\n'
                                                f'release_repin() {{ echo "repin $1 $2" >> "{ran}"; }}\n')
    release = tmp_path / "release" / "bootfact"
    (release / "deploy" / "kvm").mkdir(parents=True)
    (release / "VERSION").write_text("new\n")
    for name, ok in (("upgrade-manager.sh", None), ("update-agents.sh", agents_ok)):
        body = f'#!/bin/bash\necho "{name} $*" >> "{ran}"\n'
        if name == "upgrade-manager.sh":
            body += (f'[[ $1 == --check ]] && exit {0 if check_ok else 1}\nexit {0 if upgrade_ok else 1}\n')
        else:
            body += f"exit {0 if ok else 1}\n"
        (release / "deploy" / name).write_text(body)
        (release / "deploy" / name).chmod(0o755)
    (release / "deploy" / "kvm" / "manager-host-command.sh").write_text(
        f'#!/bin/bash\necho "host-command $*" >> "{ran}"\n')
    bundle = tmp_path / "bundle.tgz"
    subprocess.run(["tar", "czf", str(bundle), "-C", str(release.parent), "bootfact"], check=True)
    pins = tmp_path / "release-signers"
    if pinned:
        pins.write_text("a pinned key\n")
    env = dict(os.environ, SB_EUID="0", BUNDLE_DIR=str(current), SB_NEW_DIR=str(tmp_path / "bootfact-new"),
               SB_PREVIOUS_DIR=str(tmp_path / "bootfact-previous"), SB_INCOMING_DIR=str(tmp_path / "incoming"),
               RELEASE_SIGNERS=str(pins), SB_LOCK=str(tmp_path / "lock"))
    return env, bundle, ran


def ask_manager(env, bundle, *words):
    with open(bundle, "rb") as stdin:
        result = subprocess.run(["bash", str(HOST_COMMAND), *words], env=env, stdin=stdin,
                                capture_output=True, text=True, timeout=60)
    return result.returncode, result.stdout + result.stderr


def test_an_update_is_checked_by_the_release_the_manager_has_then_applied_and_kept(tmp_path):
    env, bundle, ran = a_manager(tmp_path)
    code, out = ask_manager(env, bundle, "update")
    assert code == 0 and "Updated." in out, out
    steps = ran.read_text().splitlines()
    assert steps[0] == f"verify {tmp_path}/bootfact-new with {tmp_path}/release-signers"
    # The new release's keys are pinned only once it runs, by the old release's code.
    assert steps[1:] == ["upgrade-manager.sh --check", "upgrade-manager.sh --manager-only",
                         f"repin {tmp_path}/bootfact/deploy/release-signers {tmp_path}/release-signers",
                         "host-command --install", "update-agents.sh "], steps
    assert (tmp_path / "bootfact" / "VERSION").read_text() == "new\n"
    assert (tmp_path / "bootfact-previous" / "VERSION").read_text() == "old\n"
    assert not (tmp_path / "bootfact-new").exists() and not (tmp_path / "incoming").exists()
    assert "Next: " not in out, "the release check's own next step is the host's to take, not the reader's"


def test_an_update_check_changes_nothing(tmp_path):
    env, bundle, ran = a_manager(tmp_path)
    code, out = ask_manager(env, bundle, "update-check")
    assert code == 0 and "Checked: nothing was changed." in out, out
    assert ran.read_text().splitlines()[1:] == ["upgrade-manager.sh --check"]
    assert (tmp_path / "bootfact" / "VERSION").read_text() == "old\n"
    assert not (tmp_path / "bootfact-new").exists() and not (tmp_path / "bootfact-previous").exists()


@pytest.mark.parametrize("trouble, said, ran_after", [
    ({"verify_ok": False}, "did not pass the check above, so nothing of it ran", []),
    ({"check_ok": False}, "the manager's check stopped it: nothing was changed", ["upgrade-manager.sh --check"]),
    ({"upgrade_ok": False}, "the agent was not updated", ["upgrade-manager.sh --check", "upgrade-manager.sh --manager-only"]),
])
def test_an_update_stops_at_the_first_step_that_does_not_hold(tmp_path, trouble, said, ran_after):
    env, bundle, ran = a_manager(tmp_path, **trouble)
    code, out = ask_manager(env, bundle, "update")
    assert code == 1 and said in out, out
    assert ran.read_text().splitlines()[1:] == ran_after
    assert (tmp_path / "bootfact" / "VERSION").read_text() == "old\n", "the release it has stays"


def test_an_agent_update_that_fails_is_said_after_the_manager_is_updated(tmp_path):
    env, bundle, ran = a_manager(tmp_path, agents_ok=False)
    code, out = ask_manager(env, bundle, "update")
    assert code == 1 and "the manager is updated. Run --update again to retry" in out
    assert (tmp_path / "bootfact" / "VERSION").read_text() == "new\n"


def test_an_unsigned_bundle_only_for_a_manager_installed_from_a_development_build(tmp_path):
    env, bundle, ran = a_manager(tmp_path / "pinned")
    code, out = ask_manager(env, bundle, "update", "--unsigned")
    assert code == 0 and ran.read_text().startswith("verify "), "a pinned manager checks every bundle"
    env, bundle, ran = a_manager(tmp_path / "dev", pinned=False)
    code, out = ask_manager(env, bundle, "update")
    assert code == 1 and "add --unsigned to take a development build" in out and not ran.exists()
    code, out = ask_manager(env, bundle, "update", "--unsigned")
    assert code == 0 and "NOT SIGNED: a development build" in out, out
    assert ran.read_text().splitlines()[0] == f"sums {tmp_path}/dev/bootfact-new strict"


def test_a_bundle_that_does_not_unpack_runs_nothing(tmp_path):
    env, bundle, ran = a_manager(tmp_path)
    bundle.write_bytes(b"not a tarball")
    code, out = ask_manager(env, bundle, "update")
    assert code == 1 and "did not unpack" in out and not ran.exists()


def kept_for_update(tmp_path: Path, keys) -> None:
    """a_reset_host's WORK_ROOT, with what an install keeps for --update (STAMP=x)."""
    kept = a_kept_install(tmp_path / "release", keys) / "20261115T014349Z"
    (tmp_path / "work" / "x").mkdir(exist_ok=True)
    for name in ("bundle.tgz", "libvirt.key.pub"):
        (tmp_path / "work" / "x" / name).write_bytes((kept / name).read_bytes())


def test_the_host_sends_the_bundle_for_an_update_and_says_what_came_back(tmp_path, release_keys):
    env = a_reset_host(tmp_path)
    kept_for_update(tmp_path, release_keys)
    bundle = a_new_bundle(tmp_path, release_keys)
    code, out = plan(env, "--update", "--bundle", str(bundle))
    assert code == 0 and "Done." in out, out
    assert (tmp_path / "ssh-stdin").read_bytes() == bundle.read_bytes()
    assert "this host: Good" in out and "host-setup.sh --agent-key" in out and "--agent-ip 10.255.77.3" in out
    args = (tmp_path / "ssh-args").read_text().split("\n")
    assert "update" in args and "bootfact-host@10.255.77.4" in args and "StrictHostKeyChecking=yes" in args
    logs = list((tmp_path / "work" / "logs").glob("update-*.log"))
    assert logs and "Reset the password" in logs[0].read_text(), "what the manager said is kept for --support"

    code, out = plan(env, "--update", "--bundle", str(bundle), "--plan")
    assert code == 0 and "Ready: run the same without --plan" in out
    assert "would be made again from this release" in out and "host-setup.sh --agent-key" not in out
    assert "update-check" in (tmp_path / "ssh-args").read_text().split("\n")
    code, out = plan(env, "--update", "--bundle", str(bundle), "--unsigned")
    assert "update --unsigned" in (tmp_path / "ssh-args").read_text().split("\n")


def test_the_host_says_when_an_update_stopped(tmp_path, release_keys):
    env = a_reset_host(tmp_path, ssh_status=1)
    kept_for_update(tmp_path, release_keys)
    bundle = a_new_bundle(tmp_path, release_keys)
    code, out = plan(env, "--update", "--bundle", str(bundle))
    assert code == 1 and "Stopped: what the manager said is above" in out
    code, out = plan(a_reset_host(tmp_path / "k", keyed=False), "--update", "--bundle", str(bundle))
    assert code == 1 and "made before --update" in out
    code, out = plan(a_reset_host(tmp_path / "n"), "--update")
    assert code == 2 and "--update needs --bundle FILE" in out


# Fixed LAN addresses (2026-11-12): without them --bridge needs the LAN's DHCP server,
# and the manager's page moves when the lease does.
@pytest.mark.parametrize("args, said", [
    (["--address", "192.0.2.50/24", "--gateway", "192.0.2.1"], "they need --bridge"),
    (["--bridge", "br0", "--address", "192.0.2.50/24"], "need --gateway"),
    (["--bridge", "br0", "--address", "192.0.2.50", "--gateway", "192.0.2.1"], "with its prefix"),
    (["--bridge", "br0", "--address", "198.51.100.50/24", "--gateway", "192.0.2.1"], "not on 198.51.100.50/24's network"),
    (["--bridge", "br0", "--agent-address", "192.0.2.255/24", "--gateway", "192.0.2.1"], "broadcast"),
    (["--bridge", "br0", "--address", "10.255.77.9/24", "--gateway", "10.255.77.1"], "private network"),
    (["--bridge", "br0", "--address", "192.0.2.50/24", "--agent-address", "192.0.2.50/24",
      "--gateway", "192.0.2.1"], "must differ"),
    (["--bridge", "br0", "--address", "192.0.2.1/24", "--gateway", "192.0.2.1"], "router's address"),
    (["--bridge", "br0", "--address", "192.0.2.50/24", "--gateway", "192.0.2.1", "--dns", "1.1.1.1,dns"],
     "--dns dns is not"),
    (["--bridge", "br0", "--gateway", "192.0.2.1"], "go with --address"),
])
def test_a_fixed_address_that_cannot_work_is_a_usage_error(tmp_path, args, said):
    code, out = plan(a_host(tmp_path), "--plan", *args)
    assert code == 2 and said in out, out


def test_the_plan_checks_fixed_addresses_are_free_and_says_what_the_vms_get(tmp_path):
    env = a_host(tmp_path, mem_kib=10_000_000)   # room for the desk too
    stub(Path(env["PATH"].split(":")[0]), "ping", 'exit 1')      # nothing answers
    args = ("--plan", "--bridge", "br0", "--address", "192.0.2.50/24", "--agent-address", "192.0.2.51/24",
            "--gateway", "192.0.2.1", "--backup-share", "nas.example.org:/export/backups",
            "--desk", "--desk-address", "192.0.2.52/24")
    code, out = plan(env, *args)
    assert code == 0, out
    assert "ok    --address 192.0.2.50: nothing answers there" in out
    assert "ok    --desk-address 192.0.2.52: nothing answers there" in out
    assert "LAN addresses: the manager 192.0.2.50/24, the agent 192.0.2.51/24, the desk 192.0.2.52/24;" in out
    assert "nas.example.org:/export/backups must be read-write for 192.0.2.51, root not squashed: not checked" in out
    assert "ok    nas.example.org:/export/backups" not in out, "what the NAS allows is not seen from the host"
    assert "nas.example.org:/export/backups/vmbackup exported read-only to the desk's 192.0.2.52 alone" in out
    assert "gateway 192.0.2.1, DNS 192.0.2.1" in out        # the gateway answers DNS unless told
    stub(Path(env["PATH"].split(":")[0]), "ping", '[[ "$*" == *192.0.2.51* ]]')
    code, out = plan(env, *args)
    assert code == 1 and "FAIL  --agent-address 192.0.2.51: something on the LAN answers there already" in out


def test_the_lan_card_gets_the_fixed_address_or_asks_dhcp(tmp_path):
    import yaml

    fn = installer_function("network_block")
    run = lambda call: yaml.safe_load(subprocess.run(["bash", "-c", fn + "\n" + call], capture_output=True,
                                                     text=True, check=True).stdout)
    dhcp = run('network_block 52:54:00:00:00:01 52:54:00:00:00:02 10.255.77.4')
    assert dhcp["ethernets"]["lan"]["dhcp4"] is True
    fixed = run('network_block 52:54:00:00:00:01 52:54:00:00:00:02 10.255.77.4 192.0.2.50/24 192.0.2.1 '
                '192.0.2.1,9.9.9.9')
    lan = fixed["ethernets"]["lan"]
    assert lan["dhcp4"] is False and lan["addresses"] == ["192.0.2.50/24"]
    assert lan["routes"] == [{"to": "0.0.0.0/0", "via": "192.0.2.1"}]
    assert lan["nameservers"] == {"addresses": ["192.0.2.1", "9.9.9.9"]}
    assert lan["match"] == {"macaddress": "52:54:00:00:00:01"}
    assert fixed["ethernets"]["private"]["addresses"] == ["10.255.77.4/24"]


def test_the_done_screen_names_the_managers_fixed_address():
    text = SCRIPT.read_text()
    assert text.count("address=${MANAGER_ADDRESS%/*}${MANAGER_RESERVED}") == 2, "the install and the restore"
    assert "reserve it for the manager's MAC" not in text, "no address is left to the LAN's DHCP server"
    assert 'network_block "$agent_mac1" "$agent_mac2" "$agent_ip" ${AGENT_ADDRESS:+' in text


# --config FILE: the same options, from a
# file of plain "key: value" lines (install.conf), read by the installer itself.
def test_the_options_come_from_a_config_file_and_the_command_line_wins(tmp_path):
    env = a_host(tmp_path)
    stub(Path(env["PATH"].split(":")[0]), "ping", "exit 1")
    conf = tmp_path / "conf" / "install.conf"
    conf.parent.mkdir()
    conf.write_text("---\n# a comment\nbridge: br0   # the LAN\naddress: \"192.0.2.50/24\"\n"
                    "agent_address: '192.0.2.51/24'\ngateway: 192.0.2.1\ndns: [192.0.2.1, 9.9.9.9]\n"
                    "backup_share: nas:/export/a\nsite: KVM-MAIN\ndesk: false\r\n")
    code, out = plan(env, "--plan", "--config", str(conf))
    assert code == 0, out
    assert f"(the options from {conf}, and the command line's over them)" in out
    assert "the manager 192.0.2.50/24, the agent 192.0.2.51/24;" in out and "DNS 192.0.2.1, 9.9.9.9" in out
    assert "nas:/export/a must be read-write for 192.0.2.51" in out
    code, out = plan(env, "--plan", "--config", str(conf), "--backup-share", "nas:/export/b", "--address", "192.0.2.60/24")
    assert code == 0 and "nas:/export/b must be read-write" in out and "the manager 192.0.2.60/24" in out, out


def test_the_config_files_own_files_are_found_beside_it(tmp_path):
    fn = SCRIPT.read_text()
    start = fn.index("CONFIG_KEYS=")
    body = fn[start:fn.index("\nfor (( i = 1;", start)]
    conf = tmp_path / "site" / "install.conf"
    conf.parent.mkdir()
    conf.write_text("bundle: b.tgz\nadmin_key: /keys/a.pub\ndesk: yes\n")
    out = subprocess.run(["bash", "-c", body + f'\nread_config "{conf}"; echo "$BUNDLE|$ADMIN_KEY|$DESK"'],
                         capture_output=True, text=True, check=True).stdout.strip()
    assert out == f"{conf.parent}/b.tgz|/keys/a.pub|1"


@pytest.mark.parametrize("content, said", [
    ("bridge br0\n", 'line 1: not "key: value"'),
    ("bridge: br0\nbrdige: br0\n", "line 2: unknown key 'brdige'"),
    ("desk: maybe\n", "desk is true or false"),
    ("plan: true\n", "unknown key 'plan'"),              # only the install's options, never the actions
])
def test_a_config_file_that_cannot_be_read_right_is_a_usage_error(tmp_path, content, said):
    conf = tmp_path / "install.conf"
    conf.write_text(content)
    code, out = plan(a_host(tmp_path), "--plan", "--config", str(conf))
    assert code == 2 and said in out, out
    code, out = plan(a_host(tmp_path), "--plan", "--config", str(tmp_path / "missing.conf"))
    assert code == 2 and "can't be read" in out


def test_the_example_config_names_only_keys_the_installer_reads(tmp_path):
    import re
    keys = set(re.findall(r"(\w+):\w+", SCRIPT.read_text().split('CONFIG_KEYS="')[1].split('"')[0]))
    example = (KVM / "install.conf.example").read_text()
    named = set(re.findall(r"^#? ?([a-z_]+):", example, re.M))
    assert named == keys, named ^ keys
    env = a_host(tmp_path)
    bundle = re.search(r"^bundle: (\S+)", example, re.M).group(1)
    (tmp_path / bundle).write_text("")
    conf = tmp_path / "install.conf"
    conf.write_text(example)
    code, out = plan(env, "--plan", "--config", str(conf))
    assert code in (0, 1) and "unknown key" not in out and "line " not in out, out


# --- an update's host half (2026-11-15) ----------------------------------------
# --update replaced the manager and the agent and never ran host-setup.sh again, so
# a fix to the host's own layer (the scratch folder that failed the soak's first
# night) reached new installs only. The host now checks the bundle with the release
# it installed, then runs the new host-setup.sh with the install's settings.

def a_kept_install(tmp_path: Path, keys) -> Path:
    """WORK_ROOT as an install leaves it: installed.env, and the bundle it came from."""
    from tests.test_release_signing import make_release

    work_root = tmp_path / "work"
    (work_root / "20261115T014349Z").mkdir(parents=True)
    (work_root / "installed.env").write_text("AGENT_IP=10.255.77.2\nMANAGER_IP=10.255.77.3\nSTAMP=20261115T014349Z\n")
    (work_root / "20261115T014349Z/libvirt.key.pub").write_text("ssh-ed25519 AAAAagent bootfact agent\n")
    old = make_release(tmp_path / "old", [keys["release"], keys["backup"]], keys["release"])
    subprocess.run(["tar", "czf", str(work_root / "20261115T014349Z/bundle.tgz"), "-C", str(old.parent), "bootfact"],
                   check=True)
    return work_root


def a_new_bundle(tmp_path: Path, keys, *, sign_with: str | None = "release", tamper: bool = False) -> Path:
    from tests.test_release_signing import make_release, resum

    new = make_release(tmp_path / "new", [keys["release"], keys["backup"]], None)
    setup = new / "deploy/libvirt/host-setup.sh"
    setup.parent.mkdir(parents=True)
    setup.write_text('#!/bin/bash\necho "host-setup.sh $*"\n')
    resum(new, keys[sign_with] if sign_with else None)
    if tamper:
        (new / "deploy/upgrade-manager.sh").write_text("#!/bin/bash\necho changed\n")
    bundle = tmp_path / "new.tgz"
    subprocess.run(["tar", "czf", str(bundle), "-C", str(new.parent), "bootfact"], check=True)
    return bundle


@pytest.fixture
def release_keys(tmp_path):
    from tests.test_release_signing import keypair

    keydir = tmp_path / "keys"
    keydir.mkdir()
    return {name: keypair(keydir, name) for name in ("release", "backup", "attacker")}


def host_update(tmp_path: Path, work_root: Path, bundle: Path, call: str, unsigned: int = 0):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub(bin_dir, "systemctl", "exit 1")     # no firewalld: nftables
    stub(bin_dir, "nft", "exit 0")
    return run_installer_functions(
        tmp_path, ("die_install", "firewall_kind", "host_update_check", "host_update_setup"),
        f"WORK_ROOT={work_root}; BUNDLE={bundle}; UNSIGNED={unsigned}; mkdir -p {tmp_path}/checked\n{call}",
        path=str(bin_dir))


def test_an_update_runs_the_new_host_setup_with_the_installs_settings_once_this_host_checked_it(
        tmp_path, release_keys):
    work_root = a_kept_install(tmp_path, release_keys)
    bundle = a_new_bundle(tmp_path, release_keys)
    done = host_update(tmp_path, work_root, bundle,
                       f"host_update_check {tmp_path}/checked && host_update_setup {tmp_path}/checked")
    assert done.returncode == 0, done.stderr
    assert "this host: Good" in done.stdout and "by a key the installed release trusts" in done.stdout
    assert ("host-setup.sh --agent-key ssh-ed25519 AAAAagent bootfact agent --agent-ip 10.255.77.2 --add "
            "--firewall nftables") in done.stdout
    kept = work_root / "20261115T014349Z"
    assert (kept / "bundle.tgz").read_bytes() == bundle.read_bytes(), "the next update is checked with this one"
    assert (kept / "bundle-previous.tgz").exists()


@pytest.mark.parametrize("how", ["another key", "changed after signing", "not signed"])
def test_a_bundle_this_host_does_not_trust_runs_nothing_here(tmp_path, release_keys, how):
    work_root = a_kept_install(tmp_path, release_keys)
    bundle = a_new_bundle(tmp_path, release_keys, sign_with={"another key": "attacker", "not signed": None}.get(
        how, "release"), tamper=how == "changed after signing")
    before = (work_root / "20261115T014349Z/bundle.tgz").read_bytes()
    done = host_update(tmp_path, work_root, bundle,
                       f"host_update_check {tmp_path}/checked && host_update_setup {tmp_path}/checked")
    assert done.returncode != 0 and "REFUSED on this host" in done.stderr, done
    assert "host-setup.sh" not in done.stdout
    assert (work_root / "20261115T014349Z/bundle.tgz").read_bytes() == before


def test_a_development_build_is_taken_on_this_host_only_with_unsigned(tmp_path, release_keys):
    work_root = a_kept_install(tmp_path, release_keys)
    bundle = a_new_bundle(tmp_path, release_keys, sign_with=None)
    done = host_update(tmp_path, work_root, bundle, f"host_update_check {tmp_path}/checked", unsigned=1)
    assert done.returncode == 0 and "this host: NOT SIGNED" in done.stdout, done


def test_an_update_checks_on_this_host_before_the_manager_and_sets_the_host_up_after_it():
    text = SCRIPT.read_text()
    body = text[text.index("\nupdate_now() {"):text.index("\n}\n", text.index("\nupdate_now() {"))]
    assert body.index("host_update_check") < body.index('host_command "$request"') < body.index("host_update_setup")
    assert body.index('if [[ $PLAN -eq 1 ]]') < body.index("host_update_setup"), "--plan changes nothing here"


# --- the manager's own backup: --manager-backup-share and --manager-backup-recipient --
# The built-in backup is one of the two endorsed ways to keep the manager, the copy
# of its VM disk the other; the install sets the built-in one up.

def a_certificate(tmp_path: Path, *, with_key=False) -> Path:
    key, cert = tmp_path / "manager-backup.key", tmp_path / "manager-backup.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key),
                    "-out", str(cert), "-days", "2", "-subj", "/CN=Bootfact manager backup (test)"],
                   check=True, capture_output=True)
    if with_key:
        cert.write_text(cert.read_text() + key.read_text())
    return cert


def test_the_plan_warns_when_the_managers_own_backup_is_not_set_up(tmp_path):
    code, out = plan(a_host(tmp_path))
    assert "WARN  not set up: keep a copy of the manager's VM disk off this host" in out
    assert "--manager-backup-share and --manager-backup-recipient" in out


def test_the_plan_names_the_share_and_the_certificate_it_seals_to(tmp_path):
    env = a_host(tmp_path)
    cert = a_certificate(tmp_path)
    code, out = plan(env, "--plan", "--manager-backup-share", "nas.invalid:/export/manager",
                     "--manager-backup-recipient", str(cert))
    assert "ok    daily to nas.invalid:/export/manager, its accounts and secrets sealed to" in out
    assert "Bootfact manager backup (test)" in out and "SHA-256 " in out
    assert "WARN  nas.invalid does not answer on NFS (2049) from this host" in out
    assert "5. on the manager: back itself up daily at 03:30 to nas.invalid:/export/manager" in out


@pytest.mark.parametrize("args, said", [
    (["--manager-backup-share", "nas:/export"], "go together: without the certificate"),
    (["--manager-backup-recipient", "CERT"], "go together: without the certificate"),
    (["--manager-backup-share", "nas/export", "--manager-backup-recipient", "CERT"], "is not SERVER:/EXPORT"),
    (["--manager-backup-share", "nas:/export", "--manager-backup-recipient", "KEYED"], "holds a private key"),
    (["--manager-backup-share", "nas:/export", "--manager-backup-recipient", "JUNK"], "is not a PEM certificate"),
])
def test_the_managers_backup_options_are_refused_when_they_would_not_make_a_whole_backup(tmp_path, args, said):
    env = a_host(tmp_path)
    cert = a_certificate(tmp_path)
    (tmp_path / "keyed").mkdir()
    keyed = a_certificate(tmp_path / "keyed", with_key=True)
    junk = tmp_path / "junk.pem"
    junk.write_text("-----BEGIN CERTIFICATE-----\nnot one\n-----END CERTIFICATE-----\n")
    args = [{"CERT": str(cert), "KEYED": str(keyed), "JUNK": str(junk)}.get(a, a) for a in args]
    code, out = plan(env, "--plan", *args)
    assert code == 2 and said in out, out


def test_the_config_file_takes_the_managers_backup_options_and_finds_the_certificate_beside_it(tmp_path):
    fn = SCRIPT.read_text()
    start = fn.index("CONFIG_KEYS=")
    body = fn[start:fn.index("\nfor (( i = 1;", start)]
    conf = tmp_path / "site" / "install.conf"
    conf.parent.mkdir()
    conf.write_text("manager_backup_share: nas:/export/manager\nmanager_backup_recipient: backup.pem\n")
    out = subprocess.run(["bash", "-c", body + f'\nread_config "{conf}"; echo "$MANAGER_BACKUP_SHARE|$MANAGER_BACKUP_RECIPIENT"'],
                         capture_output=True, text=True, check=True).stdout.strip()
    assert out == f"nas:/export/manager|{conf.parent}/backup.pem"


def test_the_managers_backup_reaches_its_first_boot_and_its_configuration_accepts_it():
    import yaml
    install = SCRIPT.read_text()
    assert 'printf \'MANAGER_BACKUP_SHARE=%q\\n\' "$MANAGER_BACKUP_SHARE" > "$work/manager-seed/manager-backup.env"' in install
    assert 'install -m 0644 "$MANAGER_BACKUP_RECIPIENT" "$work/manager-seed/manager-backup-recipient.pem"' in install
    boot = (KVM / "manager-firstboot.sh").read_text()
    assert subprocess.run(["bash", "-n", str(KVM / "manager-firstboot.sh")]).returncode == 0
    marker = "# The manager's own backup (--manager-backup-share)"
    block = boot[boot.index(marker):]
    block = block[:block.index("\nYAML\n")]
    assert yaml.safe_load(block)["appliance_backup"] == {"enabled": True, "keep": 7}
    # The certificate where the backup looks for it by default, then the share as the
    # storage target, the API restarted to read it, and a first backup that must be whole.
    steps = boot[boot.index('say "the manager\'s own backup'):]
    order = [steps.index(s) for s in (
        'install -m 0644 "$SEED/manager-backup-recipient.pem" /etc/vmbackup/secrets-recipient.crt',
        'run vmbackup storage --nfs "$MANAGER_BACKUP_SHARE"', "systemctl restart vmbackup-api",
        "vmbackup appliance --backup", '! grep -q "WARNING:" "$STEP_LOG"')]
    assert order == sorted(order)
    assert boot.index('say "the manager\'s own backup') > boot.index('php "$BUNDLE_DIR/deploy/create-admin.php"'), \
        "after the web tier exists, so its accounts are in the first backup"
    assert 'NFS_PACKAGE=(nfs-utils)' in boot


# --- the release file's name (2026-11-19) ---------------------------------------


def test_the_release_file_is_named_for_its_version():
    """bootfact-<version>.tgz, not bootfact-kvm-bundle.tgz: the same file carries the
    Docker install, and each release's file names its own version."""
    repo = KVM.parents[1]
    build = (KVM / "build-bundle.sh").read_text()
    assert "OUT=${2:-bootfact-$VERSION.tgz}" in build and "backend/pyproject.toml" in build
    for doc in ("docs/kvm/INSTALL.md", "docs/kvm/README.md", "docs/DOCKER.md", "deploy/publish/FRONT-PAGE.md",
                "deploy/kvm/install.conf.example"):
        text = (repo / doc).read_text()
        assert "kvm-bundle" not in text, doc
        assert "bootfact-0.2.2.tgz" in text, doc
    export = (repo / "deploy/publish/export-codeberg.py").read_text()
    assert "text.replace(VERSION_MARK, version.group(1))" in export


# --- the manager made again from its own backup (--restore-manager, 2026-11-19) ---


def a_pair(folder: Path):
    folder.mkdir(parents=True, exist_ok=True)
    key, cert = folder / "secrets.key", folder / "secrets.crt"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key),
                    "-out", str(cert), "-days", "2", "-subj", "/CN=test"], check=True, capture_output=True)
    return key, cert


def restore_args(key, cert, *more):
    return ("--restore-manager", "--bundle", "/dev/null", "--manager-backup-share", "nas:/managers",
            "--manager-backup-recipient", str(cert), "--manager-backup-key", str(key), *more)


def test_restore_manager_checks_what_it_was_given_before_anything(tmp_path):
    key, cert = a_pair(tmp_path / "pair")
    other_key, _ = a_pair(tmp_path / "other")
    env = a_reset_host(tmp_path / "h")
    code, out = plan(env, "--manager-backup-key", str(key), "--bundle", "/dev/null")
    assert code == 2 and "--manager-backup-key goes with --restore-manager only" in out
    code, out = plan(env, "--restore-manager", "--bundle", "/dev/null", "--manager-backup-key", str(key))
    assert code == 2 and "needs --manager-backup-share and --manager-backup-recipient" in out
    code, out = plan(env, *restore_args(cert, cert))
    assert code == 2 and "holds no private key" in out
    code, out = plan(env, *restore_args(other_key, cert))
    assert code == 2 and "is not the private key of --manager-backup-recipient" in out
    code, out = plan(env, *restore_args(key, cert, "--plan"))
    assert code == 2 and "has no --plan" in out


def test_restore_manager_never_writes_over_a_manager_that_is_still_there(tmp_path):
    key, cert = a_pair(tmp_path / "pair")
    env = a_reset_host(tmp_path / "h")   # its virsh answers every domain as running
    code, out = plan(env, *restore_args(key, cert))
    assert code == 1 and "bootfact-manager still exists" in out and "virsh undefine bootfact-manager" in out
    stub(tmp_path / "h" / "bin", "virsh", "exit 1")
    disk = Path(env["SB_IMAGES_DIR"]) / "bootfact-manager.qcow2"
    disk.write_text("the lost manager's disk")
    code, out = plan(env, *restore_args(key, cert))
    assert code == 1 and "move it aside" in out and disk.read_text() == "the lost manager's disk"
    (tmp_path / "h" / "work" / "installed.env").unlink()
    disk.unlink()
    code, out = plan(env, *restore_args(key, cert))
    assert code == 1 and "no record of an install" in out


def test_restore_manager_sends_the_key_on_standard_input_only():
    install = SCRIPT.read_text()
    flow = install[install.index("restore_manager() {"):install.index("# --- a support bundle")]
    assert 'host_command restore-manager < "$MANAGER_BACKUP_KEY"' in flow
    assert "MANAGER_BACKUP_KEY" not in flow[flow.index('step "the manager\'s disk'):flow.index('step "the restore')], \
        "the key is never put on the seed disk"
    assert "RESTORE=1" in flow and "host_update_check" in flow, "the bundle is checked as an update's is"


# Split, as elsewhere: the export refuses anything that looks like a key.
FAKE_KEY = "-----BEGIN " + "PRIVATE KEY-----\nk\n"


def run_restore_request(tmp_path, *, pending=True, restored=0):
    bundle = tmp_path / "bundle"
    (bundle / "deploy").mkdir(parents=True)
    (bundle / "deploy" / "setup-database.sh").write_text(f'echo setup >> "{tmp_path}/calls"\n')
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub(bin_dir, "systemctl", f'echo "systemctl $*" >> "{tmp_path}/calls"; '
                               '[[ $1 == list-units ]] && echo "vmbackup-sites.timer loaded active waiting x"; exit 0')
    stub(bin_dir, "vmbackup", f'cat > "{tmp_path}/key-in"; echo "vmbackup $*" >> "{tmp_path}/calls"; exit {restored}')
    stub(bin_dir, "curl", 'echo \'{"sites": [{"name": "KVM-A", "last_report_utc": "2099-01-01T00:00:00Z"}]}\'')
    stub(bin_dir, "sleep", "exit 0")
    marker = tmp_path / "restore-pending"
    if pending:
        marker.write_text("2026-11-19T12:00:00Z\n")
    token = tmp_path / "api.token"
    token.write_text("t")
    text = HOST_COMMAND.read_text().replace("/etc/vmbackup/api.token", str(token))
    script = tmp_path / "host-command.sh"
    script.write_text(text)
    env = dict(os.environ, PATH=f"{bin_dir}:/usr/bin:/bin", SB_EUID="0", BUNDLE_DIR=str(bundle),
               SB_LOCK=str(tmp_path / "lock"), SB_RESTORE_PENDING=str(marker))
    result = subprocess.run(["bash", str(script), "restore-manager"], env=env, input=FAKE_KEY,
                            capture_output=True, text=True, timeout=30)
    calls = (tmp_path / "calls").read_text() if (tmp_path / "calls").exists() else ""
    return result.returncode, result.stdout + result.stderr, calls, marker


def test_the_restore_request_is_refused_by_a_manager_in_use(tmp_path):
    code, out, calls, _ = run_restore_request(tmp_path, pending=False)
    assert code == 1 and "was not made to be restored" in out and calls == ""


def test_the_restore_request_stops_starts_and_waits_for_the_agents(tmp_path):
    code, out, calls, marker = run_restore_request(tmp_path)
    assert code == 0, out
    assert (tmp_path / "key-in").read_text() == FAKE_KEY, "the key, on standard input"
    lines = calls.splitlines()
    assert lines.index("systemctl stop vmbackup-api vmbackup-sites.timer") \
        < lines.index("vmbackup appliance --restore --key-file -") < lines.index("setup") \
        < lines.index("systemctl restart vmbackup-api php-fpm httpd")
    assert "KVM-A: reported at 2099-01-01T00:00:00Z" in out and "Restored." in out
    assert not marker.exists(), "taken once"


def test_a_failed_restore_starts_the_manager_again_as_it_was(tmp_path):
    code, out, calls, marker = run_restore_request(tmp_path, restored=1)
    assert code == 1 and "as the install left it" in out
    assert "systemctl start vmbackup-api vmbackup-sites.timer" in calls and "setup" not in calls
    assert marker.exists(), "it can be asked again"


def test_a_manager_made_to_be_restored_takes_no_backup_and_waits_for_the_key():
    boot = (SCRIPT.parent / "manager-firstboot.sh").read_text()
    restore_end = boot[boot.index("if [[ $RESTORE -eq 1 ]]; then\n  # The share's bundles"):]
    assert "date -u +%Y-%m-%dT%H:%M:%SZ > /etc/vmbackup/restore-pending" in restore_end
    assert restore_end.index("exit 0") < restore_end.index("waiting for the agent's first report")
    assert 'if [[ -n $MANAGER_BACKUP_SHARE && $RESTORE -eq 0 ]]; then\n  # The first bundle now' in boot
    keys = boot[boot.index('if [[ $RESTORE -eq 0 ]]; then\n  say "the keys to the agent'):boot.index('say "installing the manager"')]
    assert 'install -m 0600 "$SEED/fetch.key"' in keys
    assert 'if [[ $RESTORE -eq 0 ]]; then\n  php "$BUNDLE_DIR/deploy/create-admin.php"' in boot


# --- the backups on a share, never on the host (2026-11-19) ------------------------


def test_an_install_without_a_backup_share_is_not_ready(tmp_path):
    code, out = plan(a_host(tmp_path))
    assert code == 1 and "FAIL  no --backup-share: the agent keeps the backups on an NFS export, never on this host" in out


def test_behind_nat_the_share_must_admit_this_host(tmp_path):
    code, out = plan(a_host(tmp_path), "--plan", "--backup-share", "nas:/export/a")
    assert "nas:/export/a must be read-write for this host's address" in out and "'insecure'" in out


def test_a_desk_needs_the_bridge_and_its_own_address(tmp_path):
    env = a_host(tmp_path)
    code, out = plan(env, "--plan", "--desk", "--backup-share", "nas:/export/a")
    assert code == 2 and "--desk needs --bridge and --desk-address" in out
    code, out = plan(env, "--plan", "--desk-address", "192.0.2.52/24", "--bridge", "br0", "--gateway", "192.0.2.1")
    assert code == 2 and "--desk-address, --desk-reserved and --desk-mac go with --desk" in out
    code, out = plan(env, "--plan", *DESK, "--address", "192.0.2.52/24")
    assert code == 2 and "must differ" in out


def test_on_the_lan_the_agent_has_a_fixed_address_the_nas_can_name(tmp_path):
    """Static or reserved, and given by whoever installs: never left to chance."""
    env = a_host(tmp_path)
    code, out = plan(env, "--plan", "--bridge", "br0", "--backup-share", "nas:/export/a")
    assert code == 2 and "--bridge needs --agent-address" in out
    code, out = plan(env, "--remove")
    assert "--bridge needs" not in out, "only an install asks for it"


@pytest.mark.parametrize("args, said", [
    (["--agent-reserved", "192.0.2.51", "--agent-mac", "52:54:00:12:34:56"], "it needs --bridge"),
    (["--bridge", "br0", "--agent-reserved", "192.0.2.51/24", "--agent-mac", "52:54:00:12:34:56"], "no prefix"),
    (["--bridge", "br0", "--agent-reserved", "10.255.77.9", "--agent-mac", "52:54:00:12:34:56"], "private network"),
    (["--bridge", "br0", "--agent-reserved", "192.0.2.51", "--agent-address", "192.0.2.51/24",
      "--gateway", "192.0.2.1", "--agent-mac", "52:54:00:12:34:56"], "not both"),
    (["--bridge", "br0", "--agent-reserved", "192.0.2.50", "--address", "192.0.2.50/24",
      "--gateway", "192.0.2.1", "--agent-mac", "52:54:00:12:34:56"], "already given to another"),
    (["--bridge", "br0", "--agent-reserved", "192.0.2.51"], "needs --agent-mac: reserve 192.0.2.51 for a MAC address such as 52:54:00:"),
    (["--bridge", "br0", "--agent-reserved", "192.0.2.51", "--agent-mac", "52:54:00:12:34"], "not a MAC address"),
    (["--bridge", "br0", "--agent-reserved", "192.0.2.51", "--agent-mac", "01:00:5e:00:00:01"], "multicast"),
    (["--bridge", "br0", "--agent-address", "192.0.2.51/24", "--gateway", "192.0.2.1",
      "--agent-mac", "52:54:00:12:34:56"], "--agent-mac goes with --agent-reserved"),
])
def test_a_reservation_that_cannot_work_is_a_usage_error(tmp_path, args, said):
    code, out = plan(a_host(tmp_path), "--plan", *args)
    assert code == 2 and said in out, out


def test_the_agent_can_have_a_reserved_address_instead_of_a_static_one(tmp_path):
    """A DHCP reservation names a MAC: it is chosen before the VM, and checked at first boot."""
    env = a_host(tmp_path)
    stub(Path(env["PATH"].split(":")[0]), "ping", "exit 1")
    code, out = plan(env, "--plan", "--bridge", "br0", "--agent-reserved", "192.0.2.51",
                     "--agent-mac", "52:54:00:AB:CD:EF", "--backup-share", "nas:/export/a",
                     "--manager-reserved", "192.0.2.50", "--manager-mac", "52:54:00:00:00:50")
    assert "--bridge needs" not in out and "usage" not in out.lower(), out
    assert "ok    --agent-reserved 192.0.2.51: nothing answers there" in out
    assert "the agent 192.0.2.51 from DHCP (reserved for 52:54:00:ab:cd:ef)" in out
    assert "nas:/export/a must be read-write for 192.0.2.51, root not squashed: not checked" in out
    assert "gateway" not in out.split("An install would:")[1].split("LAN addresses")[1].split("\n")[1]
    conf = tmp_path / "install.conf"
    conf.write_text("bridge: br0\nagent_reserved: 192.0.2.51\nagent_mac: 52:54:00:ab:cd:ef\nbackup_share: nas:/export/a\n"
                    "manager_reserved: 192.0.2.50\nmanager_mac: 52:54:00:00:00:50\n")
    code, out = plan(env, "--plan", "--config", str(conf))
    assert "reserved for 52:54:00:ab:cd:ef" in out, out
    text = SCRIPT.read_text()
    assert "agent_mac1=${AGENT_MAC:-$(new_mac)}" in text, "the VM gets the reserved MAC"
    assert '"${AGENT_ADDRESS:+${AGENT_ADDRESS%/*}}${AGENT_RESERVED}"' in text, "the first boot is told what to expect"


@pytest.mark.parametrize("args, said", [
    (["--desk-reserved", "192.0.2.52", "--desk-mac", "52:54:00:12:34:57"], "go with --desk"),
    (["--desk", "--desk-reserved", "192.0.2.52"], "--desk-reserved needs --desk-mac"),
    (["--desk", "--desk-reserved", "192.0.2.51", "--desk-mac", "52:54:00:12:34:57"], "already given to another"),
    (["--desk", "--desk-reserved", "192.0.2.52", "--desk-mac", "52:54:00:12:34:56"], "must differ"),
    (["--desk", "--desk-reserved", "192.0.2.52", "--desk-address", "192.0.2.52/24", "--gateway", "192.0.2.1",
      "--desk-mac", "52:54:00:12:34:57"], "not both"),
])
def test_a_desk_reservation_that_cannot_work_is_a_usage_error(tmp_path, args, said):
    agent = ["--bridge", "br0", "--agent-reserved", "192.0.2.51", "--agent-mac", "52:54:00:12:34:56",
             "--backup-share", "nas:/export/a", "--manager-reserved", "192.0.2.50", "--manager-mac", "52:54:00:00:00:50"]
    code, out = plan(a_host(tmp_path), "--plan", *agent, *args)
    assert code == 2 and said in out, out


def test_on_the_lan_the_manager_has_a_fixed_address_too(tmp_path):
    """Its web interface, monitoring and mail reach it there: never left to the LAN's DHCP."""
    env = a_host(tmp_path)
    stub(Path(env["PATH"].split(":")[0]), "ping", "exit 1")
    agent = ("--plan", "--bridge", "br0", "--agent-address", "192.0.2.51/24", "--gateway", "192.0.2.1",
             "--backup-share", "nas:/export/a")
    code, out = plan(env, *agent)
    assert code == 2 and "--bridge needs --address (and --gateway), or --manager-reserved" in out, out
    code, out = plan(env, "--restore-manager", "--bridge", "br0")
    assert code == 2 and "--bridge needs --address" in out, "a manager made again takes its address again"
    code, out = plan(env, *agent, "--manager-reserved", "192.0.2.50", "--manager-mac", "52:54:00:00:00:50")
    assert "ok    --manager-reserved 192.0.2.50: nothing answers there" in out, out
    assert "the manager 192.0.2.50 from DHCP (reserved for 52:54:00:00:00:50)" in out
    code, out = plan(env, *agent, "--manager-reserved", "192.0.2.50")
    assert code == 2 and "--manager-reserved needs --manager-mac" in out
    code, out = plan(env, *agent, "--manager-reserved", "192.0.2.51", "--manager-mac", "52:54:00:00:00:50")
    assert code == 2 and "already given to another" in out
    code, out = plan(env, *agent, "--address", "192.0.2.50/24", "--manager-reserved", "192.0.2.50",
                     "--manager-mac", "52:54:00:00:00:50")
    assert code == 2 and "--address or --manager-reserved, not both" in out
    code, out = plan(env, "--plan", "--bridge", "br0", "--agent-reserved", "192.0.2.51", "--agent-mac", "52:54:00:00:00:50",
                     "--manager-reserved", "192.0.2.50", "--manager-mac", "52:54:00:00:00:50")
    assert code == 2 and "must differ" in out
    text = SCRIPT.read_text()
    assert "manager_mac1=${MANAGER_MAC:-$(new_mac)}" in text and "mac1=${MANAGER_MAC:-$(new_mac)}" in text


def test_the_desk_can_have_a_reserved_address_too(tmp_path):
    env = a_host(tmp_path, mem_kib=10_000_000)
    stub(Path(env["PATH"].split(":")[0]), "ping", "exit 1")
    code, out = plan(env, "--plan", "--bridge", "br0", "--agent-reserved", "192.0.2.51", "--agent-mac", "52:54:00:12:34:56",
                     "--address", "192.0.2.50/24", "--gateway", "192.0.2.1", "--desk", "--desk-reserved", "192.0.2.52", "--desk-mac", "52:54:00:12:34:57",
                     "--backup-share", "nas:/export/a")
    assert "ok    --desk-reserved 192.0.2.52: nothing answers there" in out, out
    assert "the desk 192.0.2.52 from DHCP (reserved for 52:54:00:12:34:57)" in out
    assert "exported read-only to the desk's 192.0.2.52 alone" in out
    text = SCRIPT.read_text()
    assert "desk_mac1=${DESK_MAC:-$(new_mac)}" in text
    assert '"${DESK_ADDRESS:+${DESK_ADDRESS%/*}}${DESK_RESERVED}"' in text


@pytest.mark.parametrize("vm, private", [("agent", "HOST_IP=10.255.77.1"), ("desk", "DESK_IP=10.255.77.4"),
                                         ("manager", "MANAGER_IP=10.255.77.3")])
def test_a_first_boot_stops_when_the_lan_gave_another_address(tmp_path, vm, private):
    boot = (KVM / f"{vm}-firstboot.sh").read_text()
    check = boot[boot.index("lan_ips() {"):boot.index('say "checking the bundle"')]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub(bin_dir, "ip", "echo '2: enp1s0    inet 192.0.2.77/24 brd 192.0.2.255 scope global dynamic enp1s0'; "
                        "echo '3: enp2s0    inet 10.255.77.2/24 brd 10.255.77.255 scope global enp2s0'")
    stub(bin_dir, "sleep", "exit 0")
    script = ("say() { :; }\nfail() { echo \"FAILED: $*\"; exit 1; }\n" + private + "\n"
              + vm.upper() + "_LAN_IP=$1\n" + check + "echo PASSED\n")
    run = lambda want: subprocess.run(["bash", "-c", script, "-", want], capture_output=True, text=True,
                                      env=dict(os.environ, PATH=f"{bin_dir}:/usr/bin:/bin")).stdout
    assert "PASSED" in run("192.0.2.77")
    out = run("192.0.2.51")
    assert "FAILED: the LAN gave 192.0.2.77, not 192.0.2.51: check the DHCP reservation" in out, out
    assert "PASSED" in run(""), "behind NAT there is nothing to check"
