"""Which commit runs where (vmbackup.build).

The version string was "0.1.1" on every machine whatever it ran, so on
2026-10-14 an agent update could only be confirmed by waiting for a capture.
Now each installer stamps the commit into the package, agents report it, and
the manager shows it beside its own - and its upgrade proves the running API
loaded it.
"""

from __future__ import annotations

import subprocess
import sys
import tarfile
import types
from pathlib import Path

import pytest

from tests.test_agent_schedules import AGENT, agent_client, agent_report  # noqa: F401
from vmbackup import build

REPO = Path(__file__).resolve().parents[2]


def test_unbuilt_code_says_it_does_not_know(monkeypatch):
    monkeypatch.setitem(sys.modules, "vmbackup._build", None)     # import fails, as with no file
    assert build.code_version() == {"commit": "", "built_utc": ""}


def test_built_code_reports_the_commit_it_was_stamped_with(monkeypatch):
    stamped = types.ModuleType("vmbackup._build")
    exec(build.module_text("3e1a0ebe78d4818b9a75c7541fe8ab9463bdd24a", "2026-10-14T22:59:07Z"), stamped.__dict__)
    monkeypatch.setitem(sys.modules, "vmbackup._build", stamped)
    assert build.code_version() == {"commit": "3e1a0ebe78d4818b9a75c7541fe8ab9463bdd24a",
                                    "built_utc": "2026-10-14T22:59:07Z"}
    assert build.short("3e1a0ebe78d4818b9a75c7541fe8ab9463bdd24a") == "3e1a0ebe78"


def test_the_stamp_is_never_committed():
    assert "backend/vmbackup/_build.py" in (REPO / ".gitignore").read_text()


@pytest.mark.skipif(not (REPO / ".git").exists(), reason="builds from a commit, so needs a git checkout")
@pytest.mark.parametrize("builder, top", [("deploy/agent/build-agent-update.sh", "agent-update")])
def test_an_agent_bundle_carries_its_commit_under_its_checksums(tmp_path, builder, top):
    out = tmp_path / "bundle.tgz"
    subprocess.run(["bash", str(REPO / builder), "HEAD", str(out)], check=True, capture_output=True)
    head = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    with tarfile.open(out) as bundle:
        stamp = bundle.extractfile(f"{top}/vmbackup/_build.py").read().decode()
        sums = bundle.extractfile(f"{top}/SHA256SUMS").read().decode()
    assert f"COMMIT = '{head}'" in stamp
    assert "./vmbackup/_build.py" in sums, "an installer that checks every file checks this one too"


def test_the_docker_bundle_stamps_before_it_signs():
    script = (REPO / "deploy/docker/build-bundle.sh").read_text()
    assert script.index("_build.py") < script.index("> SHA256SUMS")


def test_the_health_endpoint_says_which_commit_is_running(agent_client):  # noqa: F811
    client, _app = agent_client
    body = client.get("/api/v1/health").json()
    assert set(body["code"]) == {"commit", "built_utc"}


def test_the_agents_page_gets_each_agents_commit_and_the_managers(agent_client):  # noqa: F811
    client, app = agent_client
    report = agent_report("2026-10-14T06:00:00Z")
    report["code"] = {"commit": "a" * 40, "built_utc": "2026-10-14T22:00:00Z"}
    app.state.context.require_database().record_site_report(AGENT, report)
    listed = client.get("/api/v1/sites").json()
    site = next(s for s in listed["sites"] if s["name"] == AGENT)
    assert site["code_commit"] == "a" * 40 and site["code_built_utc"] == "2026-10-14T22:00:00Z"
    assert set(listed["manager_code"]) == {"commit", "built_utc"}


def test_an_agent_that_does_not_report_its_code_reads_empty(agent_client):  # noqa: F811
    client, app = agent_client
    app.state.context.require_database().record_site_report(AGENT, agent_report("2026-10-14T06:00:00Z"))
    site = next(s for s in client.get("/api/v1/sites").json()["sites"] if s["name"] == AGENT)
    assert site["code_commit"] == ""


def test_the_report_carries_the_code_version():
    source = (REPO / "deploy/agent/site-intake.py").read_text()
    assert '"code": _code_version(),' in source


def test_the_upgrade_script_is_sound_and_explains_itself():
    script = REPO / "deploy/upgrade-manager.sh"
    assert subprocess.run(["bash", "-n", str(script)]).returncode == 0
    usage = subprocess.run(["bash", str(script), "--help"], capture_output=True, text=True).stdout
    assert "--check" in usage and "--backend-only" in usage
    text = script.read_text()
    # It proves the *running* API loaded the commit, and refuses an unrecorded state.
    assert '[ "${NOW#* }" = "$COMMIT" ]' in text and "uncommitted changes" in text
    # A rollback restores the package exactly - a leftover _build.py would name the wrong commit.
    assert "rsync -a --delete $B/vmbackup-pkg/ $PKG/" in text and "cp -a $B/vmbackup-pkg/." not in text
    bad = subprocess.run(["bash", str(script), "--nonsense"], capture_output=True, text=True)
    assert bad.returncode == 2


def test_the_agent_update_script_is_sound():
    script = REPO / "deploy/update-agents.sh"
    assert subprocess.run(["bash", "-n", str(script)]).returncode == 0
    text = script.read_text()
    # One failure does not stop the others; the Docker agent goes through its signed channel.
    assert 'FAILED+=("$NAME")' in text and "push-update.sh" in text and "uncommitted changes" in text


def test_the_real_cli_is_put_on_roots_path_and_anything_there_is_moved_aside_not_deleted():
    """Until 2026-10-14 /usr/local/sbin/vmbackup was the first prototype, which hid the CLI."""
    for path in ("deploy/upgrade-manager.sh", "deploy/install.sh"):
        text = (REPO / path).read_text()
        assert "/usr/local/sbin/vmbackup" in text and "vmbackup-prototype." in text, path
        assert "rm -f /usr/local/sbin/vmbackup" not in text and 'rm "$LINK"' not in text, path


def test_the_secret_rotation_script_is_sound_and_never_prints_a_secret():
    script = REPO / "deploy/rotate-secrets.sh"
    assert subprocess.run(["bash", "-n", str(script)]).returncode == 0
    text = script.read_text()
    assert "--check" in text and "token_hex(32)" in text
    # Proved, not assumed: the old API token must be refused, the new one accepted.
    assert '= "401" ] || fail "the API still accepts the old token"' in text
    # A secret is only ever written to a file or passed to a command, never echoed.
    for line in text.splitlines():
        if line.lstrip().startswith(("say ", "echo ", "printf ")):
            assert "$VALUE" not in line and "$OLD" not in line and "cat \"$API_TOKEN\"" not in line, line


def test_the_secret_rotation_puts_no_secret_on_a_command_line():
    """2026-12-04 review: argv is in /proc for every local account and in the execve audit
    records the manager's journal keeps - the rotated values were all there."""
    text = (REPO / "deploy/rotate-secrets.sh").read_text()
    assert "--password=" not in text and 'mysql -e "ALTER' not in text
    assert '-H "X-API-Token' not in text and '-H "X-Monitor-Token' not in text
    assert 'mysql <<<"ALTER USER' in text and "-H @<(header X-API-Token" in text
    # The Zabbix agent's script is tried only where monitoring was set up.
    assert '[ -x "$MONITOR_SCRIPT" ] && id -u zabbix' in text


def test_a_rerun_of_install_sh_leaves_the_config_folders_mode_alone():
    """install-web.sh makes /etc/vmbackup 0710 root:apache; install -d re-modes a folder that
    exists, so a re-run of install.sh made it listable (2026-12-04 review)."""
    text = (REPO / "deploy/install.sh").read_text()
    for line in text.splitlines():
        if 'install -d' in line and '"${CONFIG_DIR}"' in line and "${CONFIG_DIR}/" not in line:
            assert line.lstrip().startswith('[[ -d "${CONFIG_DIR}" ]] ||'), line


def test_the_release_says_how_this_manager_was_installed_and_whether_it_is_signed(tmp_path):
    """What the Help page shows: read from this machine alone (2026-11-12: nothing
    calls home, so the admin compares it with the project's page)."""
    pinned, host_command, marker = tmp_path / "release-signers", tmp_path / "host-command", tmp_path / ".dockerenv"
    where = {"pinned": pinned, "host_command": host_command, "container_markers": (marker,)}

    assert build.release(**where)["install"] == "manager"
    assert build.release(**where)["signed"] is False        # a development build pins no key
    pinned.write_text("release@bootfact.org ...\n")
    assert build.release(**where)["signed"] is True

    host_command.write_text("#!/bin/bash\n")
    assert build.release(**where)["install"] == "kvm"

    host_command.unlink()
    marker.touch()
    # In a container the pin is on the Docker host (upgrade.sh): not claimed either way.
    assert build.release(**where) | {"commit": "", "built_utc": ""} == \
        {"commit": "", "built_utc": "", "install": "container", "signed": None}
    assert set(build.release(**where)) == {"commit", "built_utc", "install", "signed"}


def test_the_version_is_stated_once_per_place_and_the_same():
    """pyproject.toml names the release file (build-bundle.sh) and the documents'
    0.2.2; the package reports it; the agent's report script, which runs before
    the package is on its path, states it again."""
    import re
    from pathlib import Path

    import vmbackup

    repo = Path(__file__).resolve().parents[2]
    project = re.search(r'^version = "([^"]+)"$', (repo / "backend/pyproject.toml").read_text(), re.M).group(1)
    intake = re.search(r'"--version", default="([^"]+)"', (repo / "deploy/agent/site-intake.py").read_text()).group(1)
    assert project == vmbackup.__version__ == intake


def test_the_agent_update_ends_with_a_fleet_overview(tmp_path):
    """The update ends with a short overview of what was updated. Each machine's
    line: kind, name, what it last reported running, and what happened - updated,
    already on it, FAILED, or skipped as frozen."""
    import re

    script = (REPO / "deploy/update-agents.sh").read_text()
    said = re.search(r"^said\(\) \{.*?^\}", script, re.M | re.S).group(0)
    printing = re.search(r'^echo "Fleet overview.*?^done$', script, re.M | re.S).group(0)
    harness = tmp_path / "overview.sh"
    harness.write_text(
        'set -u; SHORT=8b7554d\n'
        'declare -A BEFORE=([agent:ACME-DESK]=b351ba2 [agent:ACME-DOCKER]=8b7554d)\n'
        'OVERVIEW=("agent|ACME-PVE|dadbdd9|skipped: frozen")\n'
        + said + "\n"
        + 'said agent ACME-DESK updated; said agent ACME-DOCKER updated; said desk ACME-RESTORE FAILED\n'
        + printing + "\n")
    out = subprocess.run(["bash", str(harness)], capture_output=True, text=True, check=True).stdout
    lines = [" ".join(line.split()) for line in out.splitlines()]
    assert "Fleet overview, to 8b7554d:" in lines[0]
    assert "agent ACME-PVE dadbdd9 skipped: frozen" in lines
    assert "agent ACME-DESK b351ba2 updated" in lines
    assert "agent ACME-DOCKER 8b7554d already on it, sent again" in lines
    assert "desk ACME-RESTORE unknown FAILED" in lines
    assert "if name not in config.sites:" in script, "a retired site's record is no machine to update"
