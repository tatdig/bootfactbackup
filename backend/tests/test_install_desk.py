"""deploy/restore-workstation/install-desk.sh: what every Operator Desktop gets.

Moved out of deploy-workstation's finishing script (2026-11-01, the project's design notes
step 6b), so a desk on vSphere, on a KVM host or in a container is installed by
one script. These pin what must never drift, as the finishing script's tests did:
above all that a repository is mounted only after the NAS has refused a write.
Running it for real changes the machine, so it is run here only on input it must
refuse before it changes anything.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
DESK = Path(__file__).resolve().parents[2] / "deploy/restore-workstation"
SCRIPT = DESK / "install-desk.sh"
TEXT = SCRIPT.read_text()


def test_it_is_valid_bash():
    assert subprocess.run(["bash", "-n", str(SCRIPT)]).returncode == 0
    assert TEXT.startswith("#!/bin/bash") and "set -euo pipefail" in TEXT


@pytest.mark.parametrize("args, said", [
    (["--repo", "no-share-here"], "--repo is SITE=NAS:/export"),
    (["--repo", "site=nas:relative"], "--repo is SITE=NAS:/export"),
    (["--scratch-gib", "lots"], "--scratch-gib takes a number"),
    (["--fetch-key", "ssh-ed25519 AAAA"], "--manager-from goes with the manager's keys"),
    (["--frobnicate"], "unknown option"),
])
def test_it_refuses_what_it_cannot_use_before_changing_anything(args, said, tmp_path):
    # A tree with what the script checks for, so the refusal is the input's alone.
    (tmp_path / "deploy/restore-workstation").mkdir(parents=True)
    (tmp_path / "deploy/restore-workstation/vmbackup-browse").write_text("")
    (tmp_path / "backend/vmbackup").mkdir(parents=True)
    (tmp_path / "backend/vmbackup/offsite.py").write_text("")
    done = subprocess.run(["bash", str(SCRIPT), "--source", str(tmp_path), "--user", "root", *args],
                          capture_output=True, text=True)
    assert done.returncode != 0
    assert said in done.stderr or "run as root" in done.stderr, done.stderr


def test_the_nas_must_refuse_a_write_before_the_repository_is_mounted():
    probe = TEXT.index("touch /run/rw-probe/.vmbackup-write-probe")
    refusal = TEXT.index("the NAS ACCEPTED a write")
    fstab = TEXT.index('LINE="$share $point nfs ro,')
    mount = TEXT.index('mount "$point"')
    assert probe < refusal < fstab < mount
    assert 'die "the NAS ACCEPTED' in TEXT, "an accepted write must stop the script"


def test_the_repository_line_is_read_only_and_cannot_run_anything():
    line = next(l for l in TEXT.splitlines() if l.strip().startswith('LINE="$share'))
    for option in ("ro", "nosuid", "nodev", "noexec", "nofail"):
        assert option in line.split(" nfs ")[1].split()[0].split(","), option


def test_the_scratch_disk_is_the_one_empty_disk_of_that_size():
    assert "SCRATCH_GIB * 1024 * 1024 * 1024" in TEXT and '$3=="disk" && $2==size' in TEXT
    assert 'if ! blkid "$DEV"' in TEXT, "a disk with a filesystem is never formatted"


def test_it_installs_the_tools_from_the_tree():
    for name, target in [("90-vmbackup-browse.rules", "/etc/udev/rules.d/90-vmbackup-browse.rules"),
                         ("vmbackup-chainview.py", "/usr/local/lib/vmbackup/vmbackup-chainview.py"),
                         ("vmbackup-browse", "/usr/local/bin/vmbackup-browse"),
                         ("vmbackup-browse-menu", "/usr/local/bin/vmbackup-browse-menu"),
                         ("vmbackup-desktop-setup", "/usr/local/bin/vmbackup-desktop-setup"),
                         ("vmbackup-copy-to-scratch", "/usr/local/bin/vmbackup-copy-to-scratch"),
                         ("vmbackup-offsite", "/usr/local/bin/vmbackup-offsite"),
                         ("vmbackup-scan", "/usr/local/bin/vmbackup-scan"),
                         ("vmbackup-wallpaper", "/usr/local/bin/vmbackup-wallpaper")]:
        assert f'"$DESK/{name}" {target}' in TEXT, name
        assert (DESK / name).is_file(), name
    assert "touch /etc/cloud/cloud-init.disabled" in TEXT and "TEST FINISHED OK" in TEXT
    assert 'chown "$DESK_USER:$DESK_USER" /srv/scratch' in TEXT


def test_computer_recovery_and_its_samba_only_where_the_tree_has_them():
    guarded = TEXT.split("if [[ -f $DESK/vmbackup-recovery ]]; then")
    assert len(guarded) == 3, "both the program and Samba are behind the same test"
    assert "/usr/local/bin/vmbackup-recovery" in guarded[1].split("fi")[0]
    assert "apt-get install -y -q samba" in guarded[2].split("fi")[0]
    assert TEXT.count("apt-get install -y -q samba") == 1


def test_clamd_is_installed_dormant_and_the_summary_renewed_hourly():
    assert "systemctl mask clamav-daemon.service clamav-daemon.socket" in TEXT
    # The service Requires the socket: a socket left masked makes clamd impossible to start.
    assert "unmask clamav-daemon.service clamav-daemon.socket" in TEXT
    assert "disable --now clamav-daemon.service clamav-daemon.socket" in TEXT
    assert "clamd_set MaxFileSize 400M" in TEXT and "clamd_set MaxScanSize 1000M" in TEXT
    assert "clamd_set CacheSize 1048576" in TEXT, "the default 65536 entries churn within one Windows server"
    assert "systemctl enable --now vmbackup-release.service vmbackup-scan.timer vmbackup-scan-summary.timer" in TEXT
    assert "OnCalendar=hourly" in (DESK / "vmbackup-scan-summary.timer").read_text()


def test_apt_never_restarts_the_desks_services():
    assert "/etc/needrestart/conf.d/90-vmbackup-desk.conf" in TEXT
    assert TEXT.index("90-vmbackup-desk.conf") < TEXT.index("apt-get install -y -q clamav")


def test_the_check_of_a_finding_has_what_it_needs():
    assert '"$DESK/microsoft-roots.pem" /usr/local/lib/vmbackup/microsoft-roots.pem' in TEXT
    assert "osslsigncode" in TEXT


def test_the_launcher_wears_bootfacts_mark():
    assert '"$SRC/deploy/branding/bootfact-mark.svg" /usr/share/icons/hicolor/scalable/apps/bootfact-backup.svg' in TEXT


def test_the_fetch_key_is_roots_pinned_to_one_command_and_the_managers_address():
    assert "/root/.ssh/.ak.tmp" in TEXT
    assert 'restrict,from=\\"$MANAGER_FROM\\",command=\\"/usr/local/bin/vmbackup-scan exchange\\"' in TEXT


def test_the_sudoers_rule_is_checked_before_it_is_used_and_names_the_desk_account():
    assert TEXT.index("visudo -cf /etc/sudoers.d/.50-vmbackup-desk.new") < \
        TEXT.index("mv /etc/sudoers.d/.50-vmbackup-desk.new /etc/sudoers.d/50-vmbackup-desk")
    rule = subprocess.run(["sed", "-E", "s/^[a-z_][a-z0-9_-]* ALL=/someone ALL=/",
                           str(DESK / "50-vmbackup-desk.sudoers")], capture_output=True, text=True).stdout
    assert [l for l in rule.splitlines() if l and not l.startswith("#")][0].startswith("someone ALL=(root)")


def test_new_desks_get_the_tunnel_keys():
    assert '"$DESK/vmbackup-desk-access" /usr/local/sbin/vmbackup-desk-access 0755' in TEXT
    assert '/usr/local/sbin/vmbackup-desk-access-setup "$MANAGER_FROM" "$ACCESS_KEY"' in TEXT


def test_a_docker_desk_has_no_disk_images_to_prove():
    assert "--docker) DOCKER=1" in TEXT
    guarded = [part.split("\nfi")[0] for part in TEXT.split("if [[ $DOCKER -eq 0 ]]; then")[1:]]
    assert any("libguestfs-test-tool" in part for part in guarded)
    assert any("udevadm control --reload" in part for part in guarded)
    assert any("apt-get install -y -q clamav" in part for part in guarded), "the image has its packages"


def test_ratarmount_is_where_browse_finds_it_whatever_the_desk_account():
    assert 'ln -sfn "$HOME_DIR/.local/bin/ratarmount" /usr/local/bin/ratarmount' in TEXT
    assert '"/usr/local/bin/ratarmount"' in (DESK / "vmbackup-browse").read_text()


def test_every_managed_desk_puts_rdp_behind_the_tunnel_once():
    """All desks are reached the same way (decided 2026-11-01): a tunnel key and the
    launcher, never RDP on the network."""
    block = TEXT[TEXT.index('if [[ -n $ACCESS_KEY ]]; then\n  /usr/local/sbin/vmbackup-desk-access-setup'):]
    block = block[:block.index("\nfi\n")]
    assert 'vmbackup-desk-access-setup --rdp-behind-tunnel "$DESK_USER"' in block
    assert "grep -qx 'port=tcp://.:3389' /etc/xrdp/xrdp.ini" in block, "already behind it: not again"
    assert '> /etc/vmbackup-desk/operator-address' in block


def test_the_operator_address_is_an_address_or_auto(tmp_path):
    (tmp_path / "deploy/restore-workstation").mkdir(parents=True)
    (tmp_path / "deploy/restore-workstation/vmbackup-browse").write_text("")
    (tmp_path / "backend/vmbackup").mkdir(parents=True)
    (tmp_path / "backend/vmbackup/offsite.py").write_text("")
    done = subprocess.run(["bash", str(SCRIPT), "--source", str(tmp_path), "--user", "root",
                           "--operator-address", "lan"], capture_output=True, text=True)
    assert done.returncode != 0
    assert "--operator-address is an IPv4 address or auto" in done.stderr or "run as root" in done.stderr


def test_the_modules_the_desk_is_given_are_enough_for_its_offsite_fetch(tmp_path):
    """vmbackup-offsite imports offsite and s3lite from the copies install-desk.sh puts on
    the desk, and nothing else of the manager's: they must load on their own (util was
    missing, so no release desk could fetch an offsite copy)."""
    text = (REPO / "deploy/restore-workstation/install-desk.sh").read_text()
    names = re.search(r"^for name in (__init__ [a-z0-9_ ]+); do$", text, re.M).group(1).split()
    assert "offsite" in names and "s3lite" in names
    package = tmp_path / "vmbackup"
    package.mkdir()
    for name in names:
        shutil.copy(REPO / "backend/vmbackup" / f"{name}.py", package / f"{name}.py")
    # -S: not the vmbackup installed in this environment, only the desk's copies.
    done = subprocess.run([sys.executable, "-I", "-S", "-c",
                           f"import sys; sys.path.insert(0, {str(tmp_path)!r}); "
                           "from vmbackup import offsite, s3lite; offsite.newest_chain; offsite.restore_run; "
                           f"assert offsite.__file__.startswith({str(tmp_path)!r}), offsite.__file__"],
                          capture_output=True, text=True, cwd=tmp_path)
    assert done.returncode == 0, done.stderr


def test_a_desks_repositories_are_mounted_soft_and_an_older_line_is_replaced(tmp_path):
    """2026-11-28, ACME-RESTORE: its network gone, an open backup's nbdkit hung in a
    read on the hard (default) mount and held the shutdown until the VM was killed.
    The read-only repositories are mounted soft with a timeout, and a desk update
    replaces the older line for the folder rather than adding a second one."""
    script = (Path(__file__).resolve().parents[2] / "deploy/restore-workstation/install-desk.sh").read_text()
    step = re.search(r'^  LINE="\$share \$point nfs .*?^  fi$', script, re.M | re.S).group(0)
    assert "soft,timeo=150,retrans=3" in step and "hard" not in step
    fstab = tmp_path / "fstab"
    fstab.write_text(
        "UUID=abc / ext4 defaults 0 1\n"
        "nas:/old /mnt/repo/hyv nfs ro,nosuid,nodev,noexec,vers=4.2,_netdev,nofail,x-systemd.automount 0 0\n"
        "nas:/other /mnt/repo/vmw nfs ro,vers=4.2 0 0\n")
    harness = tmp_path / "step.sh"
    harness.write_text("set -e\nshare=nas:/old; point=/mnt/repo/hyv\n"
                       + step.replace("/etc/fstab", str(fstab)) + "\n")
    for _ in range(2):                                   # an update runs it again
        subprocess.run(["bash", str(harness)], check=True)
    lines = fstab.read_text().splitlines()
    hyv = [line for line in lines if " /mnt/repo/hyv " in line]
    assert len(hyv) == 1 and "soft,timeo=150,retrans=3" in hyv[0], hyv
    assert "UUID=abc / ext4 defaults 0 1" in lines and any(" /mnt/repo/vmw " in line for line in lines)
