"""Updating what the public release installed (found 2026-10-30).

The release carried update-agents.sh but not the builder it calls, the KVM
installer never put its agent on the signed update channel, and every builder
and the manager's upgrade read a git checkout - which a KVM install does not
have: it leaves the release unpacked in /root/bootfact. What is pinned here:
a bundle builds from an unpacked release (checked against its SHA256SUMS, its
commit read from _build.py), without the other agents' parts when the release
has none, and the KVM install sets the channel up at first boot.
"""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
COMMIT = "c" * 40

#: What a release holds of the agent side (deploy/publish/export-codeberg.py,
#: RELEASE_INCLUDE): the other agents' folders are missing on purpose.
RELEASE_PARTS = ("backend/vmbackup", "deploy/agent", "deploy/clamav", "deploy/docker", "deploy/journals", "deploy/systemd",
                 "deploy/restore-workstation/vmbackup-chainview.py", "deploy/source.sh", "deploy/trust-ca.sh")
OTHER_AGENTS = ("windows-add.py", "setup-capture.sh", "linux-add.py", "vmbackup-linux-capture",
                "convert-vma-runs.py", "site-schedule.py", "agent-init-hypervisors.sh")


def write_sums(tree: Path) -> None:
    lines = [f"{hashlib.sha256(path.read_bytes()).hexdigest()}  ./{path.relative_to(tree)}"
             for path in sorted(tree.rglob("*")) if path.is_file() and path.name != "SHA256SUMS"]
    (tree / "SHA256SUMS").write_text("\n".join(lines) + "\n")


@pytest.fixture
def release(tmp_path) -> Path:
    tree = tmp_path / "bootfact"
    for part in RELEASE_PARTS:
        source, target = REPO / part, tree / part
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "_build.py"))
        else:
            shutil.copy2(source, target)
    (tree / "backend/vmbackup/_build.py").write_text(
        f'"""Written when this code was built; see vmbackup.build."""\nCOMMIT = \'{COMMIT}\'\n'
        "BUILT_UTC = '2026-10-30T20:00:00Z'\n")
    write_sums(tree)
    return tree


def build(script: str, source: Path, out: Path, **env):
    return subprocess.run(["bash", str(source / script), str(source), str(out)], capture_output=True, text=True,
                          env={"PATH": "/usr/bin:/bin", "SIGNING_KEY": "/nonexistent", **env})


def members(bundle: Path):
    with tarfile.open(bundle) as tar:
        return {name.split("/", 1)[1] for name in tar.getnames() if "/" in name}, tar


def test_a_vm_agent_bundle_builds_from_an_unpacked_release_without_the_other_agents(release, tmp_path):
    out = tmp_path / "agent.tgz"
    done = build("deploy/agent/build-agent-update.sh", release, out)
    assert done.returncode == 0, done.stderr
    assert f"from {COMMIT[:7]} (tree)" in done.stdout
    names, _ = members(out)
    for every in ("install.sh", "site-jobs.py", "site-intake.py", "site-bootcheck.py", "vmbackup-agent-init",
                  "vmbackup-agent-jobs-forced", "vmbackup-agent-update-apply", "vmbackup-chainview.py"):
        assert every in names, every
    assert not names & set(OTHER_AGENTS)
    with tarfile.open(out) as tar:
        stamp = tar.extractfile("agent-update/vmbackup/_build.py").read().decode()
    assert f"COMMIT = '{COMMIT}'" in stamp


@pytest.mark.skipif(not (REPO / ".git").exists(), reason="builds from a commit, so needs a git checkout")
def test_a_bundle_from_this_checkout_still_carries_the_other_agents_parts(tmp_path):
    out = tmp_path / "agent.tgz"
    subprocess.run(["bash", str(REPO / "deploy/agent/build-agent-update.sh"), "HEAD", str(out)], check=True,
                   capture_output=True, env={"PATH": "/usr/bin:/bin", "SIGNING_KEY": "/nonexistent"})
    names, _ = members(out)
    present = {part for part in OTHER_AGENTS if any((REPO / "deploy").glob(f"*/{part}"))}
    assert present <= names


def test_a_docker_bundle_builds_from_an_unpacked_release(release, tmp_path):
    key = tmp_path / "key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    out = tmp_path / "docker.tgz"
    done = build("deploy/docker/build-bundle.sh", release, out, FETCH_KEY=f"{key}.pub", DISPATCH_KEY=f"{key}.pub")
    assert done.returncode == 0, done.stderr
    names, _ = members(out)
    assert {"install-agent.sh", "site-jobs.py", "site-intake.py", "vmbackup/_build.py"} <= names


def test_a_release_that_does_not_match_its_sums_is_refused(release, tmp_path):
    (release / "deploy/agent/site-jobs.py").write_text("# changed after unpacking\n")
    done = build("deploy/agent/build-agent-update.sh", release, tmp_path / "agent.tgz")
    assert done.returncode != 0 and "does not match its own SHA256SUMS" in done.stderr


def test_a_release_that_does_not_say_its_commit_is_refused(release, tmp_path):
    (release / "backend/vmbackup/_build.py").write_text("COMMIT = ''\n")
    write_sums(release)
    done = build("deploy/agent/build-agent-update.sh", release, tmp_path / "agent.tgz")
    assert done.returncode != 0 and "does not say which commit" in done.stderr


def test_the_agent_installer_takes_the_other_agents_parts_only_when_the_bundle_has_them():
    install = (REPO / "deploy/agent/agent-update-install.sh").read_text()
    for part in ("windows-add.py", "linux-add.py", "convert-vma-runs.py"):
        assert f"if [ -f {part} ]" in install, part
    assert "vmbackup.vmwarecapture, vmbackup.windowspc" not in install


def test_update_agents_builds_each_bundle_only_when_needed_and_names_no_site():
    text = (REPO / "deploy/update-agents.sh").read_text()
    assert "ACME-" not in text and ".lab" not in text
    loop = text[text.index('for line in "${AGENTS[@]}"'):]
    assert loop.index('if [ "$KIND" = docker ]') < loop.index("build-agent-update.sh"), \
        "a Docker-only manager never needs the VM agents' builder"
    assert 'reported.get(name) == "docker"' in text
    assert "source_init" in text and 'push-update.sh" "$SOURCE"' in text


def test_the_upgrade_and_the_builders_read_a_release_as_well_as_a_checkout():
    for path in ("deploy/upgrade-manager.sh", "deploy/update-agents.sh", "deploy/agent/build-agent-update.sh",
                 "deploy/docker/build-bundle.sh"):
        text = (REPO / path).read_text()
        assert "deploy/source.sh" in text and "source_init" in text, path
        assert "rev-parse" not in text, path
    push = (REPO / "deploy/docker/push-update.sh").read_text()
    assert ".lab" not in push and "HOST=$2" in push


def test_the_upgrade_names_the_running_commit_once_and_the_agents_get_no_terminal():
    """Seen on the dev install test (acme-kvm, 2026-11-13): "running now: 75b0722e79
    75b0722e7956a5bd...", and ssh's "Pseudo-terminal will not be allocated" for each agent."""
    text = (REPO / "deploy/upgrade-manager.sh").read_text()
    line = next(l for l in text.splitlines() if l.startswith('say "  running now:'))
    for running, said in (("75b0722e7956a5bdc30e0beeb2b9095d5208873c", "  running now: 75b0722"),
                          ("", "  running now: unknown (before the code reported its commit)")):
        out = subprocess.run(["bash", "-c", "say() { printf '%s\\n' \"$*\"; }; RUNNING=$1; " + line, "_", running],
                             capture_output=True, text=True, check=True).stdout
        assert out == said + "\n", out
    agents = (REPO / "deploy/update-agents.sh").read_text()
    calls = re.findall(r"\bssh (-[^\n]*)", agents)
    assert calls and all(call.startswith("-T ") for call in calls), calls


def test_no_estate_address_is_the_default_for_the_update_key():
    text = (REPO / "deploy/agent/enable-signed-updates.sh").read_text()
    assert not re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", text), "an address written in as the default"
    assert "/etc/vmbackup/update-from" in text


def test_the_kvm_install_puts_its_agent_on_the_signed_channel():
    installer = (REPO / "deploy/kvm/bootfact-kvm-install.sh").read_text()
    assert '-f "$work/update.key"' in installer and '-f "$work/update-signing.key"' in installer
    assert 'cp "$work/update.key.pub" "$work/agent-seed/update.pub"' in installer
    assert '"$work/update-signing.key" "$work/update-signing.key.pub" "$work/manager-seed/"' in installer
    shred = installer[installer.index('shred -u "$work/libvirt.key"'):]
    assert '"$work/update.key" "$work/update-signing.key"' in shred.split("\n")[1]
    manager = (REPO / "deploy/kvm/manager-firstboot.sh").read_text()
    assert '"$SEED/update.key" /etc/vmbackup/docker-update.key' in manager
    assert '"$SEED/update-signing.key" /etc/vmbackup/update-signing.key' in manager
    assert "/etc/vmbackup/update-from" in manager
    agent = (REPO / "deploy/kvm/agent-firstboot.sh").read_text()
    assert 'deploy/agent/agent-enable-updates.sh" operator' in agent and '"$MANAGER_IP"' in agent
    # Set up before the agent is declared ready, so a failure stops the install.
    assert agent.index("agent-enable-updates.sh") < agent.rindex("BOOTFACT-AGENT-READY")


def test_the_release_carries_the_update_tools_and_proves_it_can_build_them():
    export = (REPO / "deploy/publish/export-codeberg.py").read_text()
    include = export[export.index("RELEASE_INCLUDE = ("):export.index("RELEASE_LEAVE_OUT")]
    for tool in ("build-agent-update.sh", "agent-update-install.sh", "enable-signed-updates.sh",
                 "agent-enable-updates.sh"):
        assert f'"deploy/agent/{tool}"' in include, tool
    kvm = (REPO / "deploy/kvm/build-bundle.sh").read_text()
    assert 'build-agent-update.sh" "$B"' in kvm and 'docker/build-bundle.sh" "$B"' in kvm


def test_the_managers_upgrade_takes_the_agents_and_desks_with_it():
    """One command takes the estate to the release: the agents and desks follow the
    manager once it is proved running, a partial upgrade or --manager-only leaves
    them, and the KVM update, which updates them itself, asks for the manager only."""
    text = (REPO / "deploy/upgrade-manager.sh").read_text()
    done = text.index('say "Done: the manager runs $SHORT."')
    agents = text.index('if ! "$REPO/deploy/update-agents.sh"; then')
    assert text.index("API restarted and serving") < done < agents, "the manager is proved running first"
    assert '--manager-only) AGENTS=0 ;;' in text
    assert 'if [ "$AGENTS" -eq 1 ] && [ "$BACKEND" -eq 1 ] && [ "$FRONTEND" -eq 1 ]; then' in text[done:]
    assert "exit 3" in text[agents:], "agents left behind are said, and the exit code says so"
    assert "then the agents and desks (deploy/update-agents.sh" in text[:done], "--check says they would follow"
    host = (REPO / "deploy/kvm/manager-host-command.sh").read_text()
    assert '"$NEW/deploy/upgrade-manager.sh" --manager-only ||' in host
    assert host.count("update-agents.sh") >= 1
