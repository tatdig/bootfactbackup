"""The VM agents' signed update channel (Hardening 4, step 4b).

The Docker agent's apply script now also takes the VM agents' bundle (top
directory agent-update, its install.sh), and never applies that kind unsigned.
"""
import subprocess as sp
import tarfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
APPLY = REPO / "deploy" / "docker" / "vmbackup-agent-update-apply"


def _sums(b):
    sp.run("find . -type f ! -name SHA256SUMS ! -name SHA256SUMS.sig | sort | xargs sha256sum > SHA256SUMS",
           shell=True, cwd=b, check=True)


def _tree(root, name, top="agent-update", installer="install.sh", body="echo installed-by-bundle"):
    b = root / name / top
    b.mkdir(parents=True)
    (b / installer).write_text(f"#!/bin/bash\n{body}\n")
    (b / "vmbackup").mkdir()
    (b / "vmbackup" / "x.py").write_text("X = 1\n")
    _sums(b)
    return b


@pytest.fixture
def channel(tmp_path):
    keys = tmp_path / "keys"
    keys.mkdir()
    for k in ("manager", "intruder"):
        sp.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(keys / k)], check=True)
    signers = tmp_path / "allowed_signers"
    signers.write_text('bootfact-update namespaces="bootfact-update" '
                       + " ".join((keys / "manager.pub").read_text().split()[:2]) + "\n")
    updates = tmp_path / "updates"
    updates.mkdir()
    script = tmp_path / "apply"
    script.write_text(APPLY.read_text().replace("/var/lib/vmbackup/updates", str(updates))
                      .replace("/var/log/vmbackup", str(tmp_path / "log"))
                      .replace("/etc/vmbackup/docker-agent.args", str(tmp_path / "absent.args"))
                      .replace("/etc/vmbackup/update-allowed-signers", str(signers))
                      .replace("mktemp -d /root/vmbackup-update.XXXXXX", f"mktemp -d {tmp_path}/work.XXXXXX"))
    counter = iter(range(10, 99))

    class Channel:
        root = tmp_path

        def sign(self, b, key="manager"):
            sp.run(["ssh-keygen", "-q", "-Y", "sign", "-f", str(keys / key), "-n", "bootfact-update",
                    str(b / "SHA256SUMS")], check=True)

        def apply(self, *trees):
            bundle = updates / f"bundle-20261015T2000{next(counter)}Z-0000abcd.tgz"
            with tarfile.open(bundle, "w:gz") as tar:
                for b in trees:
                    tar.add(b, arcname=b.name)
            done = sp.run(["bash", str(script), str(bundle)], capture_output=True, text=True)
            return done.returncode, done.stdout + done.stderr

        def unpin(self):
            signers.unlink()

    return Channel()


def test_a_signed_vm_agent_bundle_runs_its_install_sh(channel):
    b = _tree(channel.root, "good")
    channel.sign(b)
    code, out = channel.apply(b)
    assert code == 0 and "signature verified" in out and "installed-by-bundle" in out, out


@pytest.mark.parametrize("key", [None, "intruder"])
def test_unsigned_or_foreign_vm_agent_bundles_are_refused(channel, key):
    b = _tree(channel.root, f"bad-{key}")
    if key:
        channel.sign(b, key)
    code, out = channel.apply(b)
    assert code == 2 and "refused" in out and "installed-by-bundle" not in out, out


def test_a_changed_install_sh_breaks_the_signature(channel):
    b = _tree(channel.root, "tampered")
    channel.sign(b)
    (b / "install.sh").write_text("#!/bin/bash\necho owned\n")
    _sums(b)                                    # sums redone, signature kept
    code, out = channel.apply(b)
    assert code == 2 and "does not verify" in out and "owned" not in out, out


def test_a_vm_agent_bundle_is_never_applied_without_a_pin(channel):
    """The Docker kind keeps its transition warning; the VM kind has none."""
    b = _tree(channel.root, "unpinned")
    channel.unpin()
    code, out = channel.apply(b)
    assert code == 2 and "so no bundle can be checked for its signer" in out and "installed-by-bundle" not in out, out


def test_only_one_known_top_directory_is_taken(channel):
    a = _tree(channel.root, "one")
    other = _tree(channel.root, "two", top="something-else")
    for b in (a, other):
        channel.sign(b)
    code, out = channel.apply(other)
    assert code == 2 and "not an agent bundle" in out, out
    code, out = channel.apply(a, other)
    assert code == 2 and "not an agent bundle" in out and "installed-by-bundle" not in out, out


def test_a_docker_bundle_still_needs_its_settings(channel):
    b = _tree(channel.root, "docker", top="docker-agent", installer="install-agent.sh")
    channel.sign(b)
    code, out = channel.apply(b)
    assert code == 2 and "absent.args is missing" in out, out


@pytest.mark.skipif(not (REPO / ".git").exists(), reason="builds from a commit, so needs a git checkout")
def test_the_vm_agent_bundle_is_signed_whole_and_carries_the_channel(tmp_path):
    key = tmp_path / "signing"
    sp.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    out = tmp_path / "bundle.tgz"
    sp.run(["bash", str(REPO / "deploy/agent/build-agent-update.sh"), "HEAD", str(out)], check=True,
           capture_output=True, env={"PATH": "/usr/bin:/bin", "SIGNING_KEY": str(key)})
    x = tmp_path / "x"
    with tarfile.open(out) as bundle:
        bundle.extractall(x)
    b = x / "agent-update"
    sums = (b / "SHA256SUMS").read_text()
    for name in ("install.sh", "vmbackup-agent-update-forced", "vmbackup-agent-update-apply"):
        assert f"./{name}\n" in sums, name
    signers = tmp_path / "signers"
    signers.write_text('bootfact-update namespaces="bootfact-update" '
                       + " ".join((tmp_path / "signing.pub").read_text().split()[:2]) + "\n")
    with open(b / "SHA256SUMS", "rb") as data:
        verify = sp.run(["ssh-keygen", "-Y", "verify", "-f", str(signers), "-I", "bootfact-update",
                         "-n", "bootfact-update", "-s", str(b / "SHA256SUMS.sig")], stdin=data,
                        capture_output=True)
    assert verify.returncode == 0, verify.stderr
    assert sp.run(["sha256sum", "--quiet", "-c", "SHA256SUMS"], cwd=b).returncode == 0


def test_bundles_refresh_the_channel_scripts_but_not_its_pin_or_rule():
    install = (REPO / "deploy/agent/agent-update-install.sh").read_text()
    assert "vmbackup-agent-update-apply" in install and "vmbackup-agent-update-forced" in install
    assert "update-allowed-signers" not in install
    # It mends the manager's report and dispatch keys (2026-12-03) and nothing else
    # there: the update key's own line is never written, only read for its from=
    # (test_agent_manager_keys.py checks it comes through unchanged).
    mend = install.split("for keys in", 1)[1].split("\ndone\n", 1)[0]
    assert "update-forced" not in mend and "update-allowed" not in mend
    # The agent's half, which enable-signed-updates.sh runs over SSH and a KVM
    # release's agent runs at its first boot.
    enable = (REPO / "deploy/agent/agent-enable-updates.sh").read_text()
    assert 'command="/usr/local/bin/vmbackup-agent-update-forced"' in enable and "restrict," in enable
    assert "chmod 0444" in enable and "visudo -cqf" in enable
    assert 'REMOTE=$(cat "$REPO/deploy/agent/agent-enable-updates.sh")' in (
        REPO / "deploy/agent/enable-signed-updates.sh").read_text()


def test_update_agents_uses_the_signed_channel_by_default():
    script = (REPO / "deploy/update-agents.sh").read_text()
    assert '< "$BUNDLE"' in script and "agent-deploy" not in script and "install.sh'" not in script
    assert "update-signing.key ] ||" in script


@pytest.mark.parametrize("member", ["link", "dotdot"])
def test_a_bundle_with_a_link_or_an_escaping_name_is_refused_before_unpacking(channel, member, tmp_path):
    """Review 2026-10-27: the bundle is unpacked as root before its signature can be
    checked, so its members are listed and refused first."""
    import io
    import time

    b = _tree(tmp_path, "evil")
    channel.sign(b)
    bundle = channel.root / "updates" / "bundle-20261027T200000Z-0000beef.tgz"
    with tarfile.open(bundle, "w:gz") as tar:
        tar.add(b, arcname=b.name)
        if member == "link":
            info = tarfile.TarInfo("agent-update/vmbackup/escape")
            info.type, info.linkname = tarfile.SYMTYPE, "/etc"
            tar.addfile(info)
        else:
            data = b"x"
            info = tarfile.TarInfo("agent-update/../../outside")
            info.size, info.mtime = len(data), time.time()
            tar.addfile(info, io.BytesIO(data))
    script = channel.root / "apply"
    done = sp.run(["bash", str(script), str(bundle)], capture_output=True, text=True)
    assert done.returncode == 2 and "refused" in done.stdout + done.stderr, done.stdout + done.stderr
    assert "installed-by-bundle" not in done.stdout and not (channel.root / "outside").exists()


def test_a_signed_desk_bundle_runs_its_install_sh_and_never_unsigned(channel):
    """An Operator Desktop VM takes its updates on the agents' channel, kind desk-update."""
    b = _tree(channel.root, "desk", top="desk-update")
    code, out = channel.apply(b)
    assert code == 2 and "refused" in out and "installed-by-bundle" not in out, out
    channel.sign(b)
    code, out = channel.apply(b)
    assert code == 0 and "signature verified" in out and "installed-by-bundle" in out, out
    channel.unpin()
    code, out = channel.apply(b)
    assert code == 2 and "so no bundle can be checked for its signer" in out, out


@pytest.mark.skipif(not (REPO / ".git").exists(), reason="builds from a commit, so needs a git checkout")
def test_the_desk_bundle_is_laid_out_as_the_release_and_installs_with_the_saved_options(tmp_path):
    key = tmp_path / "signing"
    sp.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    out = tmp_path / "desk.tgz"
    sp.run(["bash", str(REPO / "deploy/restore-workstation/build-desk-update.sh"), "HEAD", str(out)], check=True,
           capture_output=True, env={"PATH": "/usr/bin:/bin", "SIGNING_KEY": str(key)})
    x = tmp_path / "x"
    with tarfile.open(out) as bundle:
        bundle.extractall(x)
    b = x / "desk-update"
    # What install-desk.sh --source takes: the release's layout.
    for name in ("install.sh", "SHA256SUMS.sig", "deploy/restore-workstation/install-desk.sh",
                 "deploy/restore-workstation/vmbackup-browse", "backend/vmbackup/offsite.py",
                 "backend/vmbackup/util.py", "backend/vmbackup/_build.py"):
        assert (b / name).is_file(), name
    assert sp.run(["sha256sum", "--quiet", "-c", "SHA256SUMS"], cwd=b).returncode == 0
    # Every file install-desk.sh reads from its source is in the bundle (the icon was
    # not, and the first update on the KVM desk stopped at it).
    import re
    script = (REPO / "deploy/restore-workstation/install-desk.sh").read_text()
    for path in re.findall(r'"\$SRC/([^"$]+)"', script):
        assert (b / path).exists(), path
    install = (b / "install.sh").read_text()
    assert 'mapfile -t settings < "$ARGS"' in install and '--source "$HERE" "${settings[@]}"' in install
    assert "systemctl is-active --quiet vmbackup-scan.service" in install, "never under a running scan"


def test_install_desk_keeps_its_options_for_an_update_but_not_the_source(tmp_path):
    text = (REPO / "deploy/restore-workstation/install-desk.sh").read_text()
    loop = text[text.index("SETTINGS=()"):text.index("done\n", text.index("SETTINGS=()")) + 5]
    probe = tmp_path / "probe.sh"
    probe.write_text(loop + 'printf "%s\\n" "${SETTINGS[@]}"\n')
    done = sp.run(["bash", str(probe), "--source", "/root/bootfact", "--user", "desk", "--fetch-key",
                   "ssh-ed25519 AAAA x", "--repo", "S=1.2.3.4:/srv"], capture_output=True, text=True)
    assert done.stdout.splitlines() == ["--user", "desk", "--fetch-key", "ssh-ed25519 AAAA x", "--repo", "S=1.2.3.4:/srv"]
    assert "/etc/vmbackup-desk/install.args" in text and 'mountpoint -q "$point" || mount "$point"' in text


def test_the_kvm_desk_is_on_the_channel_and_update_agents_reaches_it():
    firstboot = (REPO / "deploy/kvm/desk-firstboot.sh").read_text()
    assert "agent-enable-updates.sh\" sbupdate" in firstboot and "useradd --system" in firstboot
    installer = (REPO / "deploy/kvm/bootfact-kvm-install.sh").read_text()
    assert '"$work/desk-seed/update.pub"' in installer and '"$work/desk-seed/update-signing.pub"' in installer
    assert 'update_user: "sbupdate"' in (REPO / "deploy/kvm/manager-firstboot.sh").read_text()
    update = (REPO / "deploy/update-agents.sh").read_text()
    assert "build-desk-update.sh" in update and "desk.update_user" in update
