"""The manager's report and dispatch keys on an agent (2026-12-03, review of 0.2.2).

A KVM install's report key went into the agent's authorized_keys as ssh-keygen
made it, with no options: a shell as the agent's admin account, from anywhere.
vmbackup-agent-init now writes both keys' options itself, whatever the key file
holds, and an agent update mends the lines an older init wrote.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
INIT = REPO / "deploy/agent/vmbackup-agent-init"
UPDATE = REPO / "deploy/agent/agent-update-install.sh"
FIRSTBOOT = REPO / "deploy/kvm/agent-firstboot.sh"

FETCH = "ssh-ed25519 AAAAC3fetch"
DISPATCH = "ssh-ed25519 AAAAC3dispatch"
MANAGER = "192.0.2.10"
REPORT = 'command="cat /var/lib/vmbackup/report.json"'
JOBS = 'command="/usr/local/bin/vmbackup-agent-jobs-forced"'


def authorize(tmp_path: Path, key_file_text: str, command: str, comment: str, manager: str) -> str:
    """Run the init's authorize_key on a key file, into tmp_path's home; the keys it leaves."""
    text = INIT.read_text()
    body = text[text.index("REPORT_COMMAND="):]
    body = body[:body.index("\n}\n") + 3].replace("/home/$AGENT_USER", str(tmp_path / "home"))
    (tmp_path / "home/.ssh").mkdir(parents=True, exist_ok=True)
    key = tmp_path / "key.pub"
    key.write_text(key_file_text)
    script = ("set -euo pipefail\ndie() { echo \"$*\" >&2; exit 1; }\n"
              "install() { if [[ $1 == -d ]]; then mkdir -p \"${@: -1}\"; else cp \"${@: -2:1}\" \"${@: -1}\"; fi; }\n"
              f"AGENT_USER=nobody MANAGER_FROM='{manager}'\n{body}\n"
              f"authorize_key '{key}' '{command}' {comment}\n")
    done = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return (tmp_path / "home/.ssh/authorized_keys").read_text()


def test_a_bare_report_key_is_forced_to_cat_the_report_and_pinned(tmp_path):
    keys = authorize(tmp_path, f"{FETCH} bootfact manager report fetch\n",
                     "cat /var/lib/vmbackup/report.json", "vmbackup-report-key", MANAGER)
    assert keys == f'restrict,{REPORT},from="{MANAGER}" {FETCH} vmbackup-report-key\n'


def test_options_in_the_key_file_are_replaced_and_a_rerun_mends_rather_than_adds(tmp_path):
    (tmp_path / "home/.ssh").mkdir(parents=True)
    (tmp_path / "home/.ssh/authorized_keys").write_text(f"{DISPATCH}\nssh-ed25519 AAAAadmin admin\n")
    keys = authorize(tmp_path, f'{REPORT},no-pty {DISPATCH} x\n',
                     "/usr/local/bin/vmbackup-agent-jobs-forced", "vmbackup-dispatch-key", MANAGER)
    lines = keys.splitlines()
    assert "ssh-ed25519 AAAAadmin admin" in lines
    assert [line for line in lines if DISPATCH in line] == [
        f'restrict,{JOBS},from="{MANAGER}" {DISPATCH} vmbackup-dispatch-key']


def test_without_an_address_the_key_is_still_forced(tmp_path):
    keys = authorize(tmp_path, f"{FETCH} c\n", "cat /var/lib/vmbackup/report.json", "vmbackup-report-key", "")
    assert keys == f"restrict,{REPORT} {FETCH} vmbackup-report-key\n"


def test_the_kvm_install_gives_the_init_the_managers_address():
    assert re.search(r'--manager-from "\$MANAGER_IP"', FIRSTBOOT.read_text())


def mend(tmp_path: Path, before: str) -> str:
    text = UPDATE.read_text()
    start = text.index("for keys in /home/operator/.ssh/authorized_keys")
    block = text[start:text.index("\ndone\n", start) + 6]
    home = tmp_path / "home/operator/.ssh"
    home.mkdir(parents=True)
    (home / "authorized_keys").write_text(before)
    block = (block.replace("/home/operator/", f"{tmp_path}/home/operator/")
                  .replace("/home/admin/", f"{tmp_path}/home/admin/")
                  .replace('-o "$owner" -g "$owner" ', ""))
    (tmp_path / "backup").mkdir()
    done = subprocess.run(["bash", "-c", f"set -euo pipefail\nBACKUP='{tmp_path}/backup'\n{block}"],
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return (home / "authorized_keys").read_text()


KVM_AGENT = (
    "ssh-ed25519 AAAAadmin admin@build\n"
    f"{FETCH} bootfact manager report fetch\n"
    f"{JOBS},no-agent-forwarding,no-port-forwarding,no-pty,no-user-rc,no-X11-forwarding {DISPATCH}\n"
    f'restrict,from="{MANAGER}",command="/usr/local/bin/vmbackup-journal-share" ssh-ed25519 AAAAj vmbackup-journals-key\n'
    f'restrict,from="{MANAGER}",command="/usr/local/bin/vmbackup-agent-update-forced" ssh-ed25519 AAAAu vmbackup-update-key\n'
)


def test_an_update_mends_a_kvm_agents_keys_from_the_journal_keys_address(tmp_path):
    after = mend(tmp_path, KVM_AGENT).splitlines()
    assert after[0] == "ssh-ed25519 AAAAadmin admin@build"
    assert after[1] == f'restrict,{REPORT},from="{MANAGER}" {FETCH} vmbackup-report-key'
    assert after[2].startswith(f'from="{MANAGER}",{JOBS},')
    # The journal and update keys, the signed channel's pin among them, come through as they were.
    assert after[3:] == KVM_AGENT.splitlines()[3:]
    assert (tmp_path / "backup/operator-authorized_keys").read_text() == KVM_AGENT


def test_an_update_leaves_mended_keys_alone(tmp_path):
    once = mend(tmp_path, KVM_AGENT)
    again = mend(tmp_path / "again", once)
    assert again == once
    assert list((tmp_path / "again/backup").iterdir()) == []


def test_a_manager_address_that_could_add_an_option_is_refused():
    """--manager-from goes into authorized_keys inside quotes: anything but
    addresses could close the quote and add an option of its own (review 2026-12-03)."""
    text = INIT.read_text()
    check = text[text.index('[[ -z "$MANAGER_FROM" ||'):]
    check = check[:check.index("\n", check.index("|| die")) + 1]
    for value, ok in (("10.0.0.2", True), ("10.0.0.0/24,fd00::2", True),
                      ('10.0.0.2",command="/bin/sh', False), ("manager.lab", False)):
        done = subprocess.run(["bash", "-c", "die() { exit 3; }\n" + check],
                              env={"PATH": "/usr/bin:/bin", "MANAGER_FROM": value})
        assert (done.returncode == 0) is ok, value
