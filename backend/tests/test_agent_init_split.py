"""vmbackup-agent-init without the agents the public release leaves out (2026-10-31).

The init sets up a libvirt agent by itself; the Hyper-V, Proxmox, vSphere and
Windows computers' options, the WinRM credential and check, and their schedules
are in deploy/hyperv/agent-init-hypervisors.sh, which it loads where it exists:
beside it in a checkout, or installed by an update bundle built here.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
INIT = REPO / "deploy/agent/vmbackup-agent-init"
PART = REPO / "deploy/hyperv/agent-init-hypervisors.sh"
#: The public release has no part: what is checked of it there is only the init alone.
with_part = pytest.mark.skipif(not PART.exists(), reason="the other hypervisors' part is not in this tree")


def run_help(init: Path) -> str:
    done = subprocess.run(["bash", str(init), "--help"], capture_output=True, text=True,
                          env={"PATH": "/usr/bin:/bin"})
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_the_init_itself_knows_no_winrm_and_no_other_agent():
    text = INIT.read_text()
    for private in ("winrm", "WinRM", "hvcreds", "host-password", "windows-add", "--push-key", "--schedule",
                    "site-schedule.py --dry-run", "5986"):
        assert private not in text, private


def test_alone_it_offers_libvirt_and_refuses_the_rest_with_a_sentence(tmp_path):
    alone = tmp_path / "vmbackup-agent-init"
    shutil.copy2(INIT, alone)
    out = run_help(alone)
    assert "--hypervisor NAME" in out and "libvirt" in out
    assert "--host-user" not in out and "--schedule" not in out and "WinRM" not in out
    assert "SITE-A" in out and "ACME-" not in out
    unknown = subprocess.run(["bash", str(alone), "--schedule", "23:00"], capture_output=True, text=True)
    assert unknown.returncode != 0 and "unknown option: --schedule" in unknown.stderr


@with_part
def test_with_its_part_the_other_hypervisors_options_are_back():
    out = run_help(INIT)
    for option in ("--host-user", "--host-password-file", "--schedule", "--vm", "--push-key",
                   "--skip-host-check", "hyperv | kvm | vmware | windows"):
        assert option in out, option


@with_part
def test_the_part_has_every_hook_the_init_calls():
    init, part = INIT.read_text(), PART.read_text()
    for hook in ("hv_usage", "hv_option", "hv_validate", "hv_setup", "hv_site_config", "hv_schedules",
                 "hv_check", "hv_next_steps"):
        assert hook in init, hook
        assert f"{hook}() {{" in part, hook
    assert 'import winrm' in part and "/root/.hvcreds" in part


@with_part
def test_a_libvirt_agent_never_takes_the_other_hypervisors_options():
    part = PART.read_text()
    libvirt = part[part.index('if [[ "$HYPERVISOR" == "libvirt" ]]; then'):part.index("# A windows agent")]
    assert "--schedule and --vm do not apply to a libvirt agent" in libvirt
    assert "--push-key does not apply to a libvirt agent" in libvirt


def test_an_update_bundle_carries_the_part_where_it_exists_and_installs_it():
    build = (REPO / "deploy/agent/build-agent-update.sh").read_text()
    others = build[build.index("OTHERS=("):build.index("PARTS=(")]
    assert "deploy/hyperv/agent-init-hypervisors.sh" in others
    install = (REPO / "deploy/agent/agent-update-install.sh").read_text()
    assert "if [ -f agent-init-hypervisors.sh ]" in install
    assert "/usr/local/lib/vmbackup/agent-init-hypervisors.sh" in install
    assert "/usr/local/lib/vmbackup/agent-init-hypervisors.sh" in INIT.read_text()
    kvm = (REPO / "deploy/kvm/build-bundle.sh").read_text()
    assert "agent-init-hypervisors" in kvm


def test_a_libvirt_agent_is_not_told_a_pool_its_host_may_not_have():
    """vmbackup-agent-init wrote restore_pool: "default" for every libvirt agent, and on
    a host without that pool (Debian 13, acme-kvm, 2026-11-16) every boot check failed."""
    text = INIT.read_text()
    block = text[text.index('    echo "libvirt:"'):text.index('  echo "schedules:"')]
    assert "restore_pool" not in "".join(line for line in block.splitlines(True) if "echo" in line)
