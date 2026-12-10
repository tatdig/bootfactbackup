"""An Operator Desktop on a Docker host whose manager runs elsewhere (add-desk.sh --remote).

The Docker host runs the desk as a Compose project of its own, with the manager's
two public keys from a file remote-desk.sh made on the manager; the manager then
takes the desk with remote-desk.sh register: its entry in config.yaml, its host
key pinned at [host]:port, the first exchange. These run the manager's half
against a scratch config and pin the host's half; the whole is proved on a host.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
REMOTE_DESK = REPO / "deploy/docker/remote-desk.sh"
ADD_DESK = REPO / "deploy/docker/add-desk.sh"
HOST_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHNpdGVib3VuZC1kZXNrLWhvc3Qta2V5LXRlc3Q"

root_only = pytest.mark.skipif(os.geteuid() != 0, reason="remote-desk.sh runs as root")


@pytest.fixture
def manager(tmp_path):
    config = tmp_path / "config.yaml"
    # A manager with a desk already: the new one needs a launcher port of its own.
    config.write_text(f'storage:\n  staging: "{tmp_path}/staging"\n  repository: "{tmp_path}/repository"\n'
                      'sites:\n  DOCKER-B:\n    host: "198.51.100.30"\n    user: "backupagent"\n'
                      'desks:\n  bootfact-desk:\n    host: "172.30.77.3"\n    user: "root"\n'
                      '    mounts:\n      DOCKER-B: "DOCKER-B"\n')
    for name in ("site-fetch.key", "desk-access.key"):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(tmp_path / name)], check=True)
    cli = tmp_path / "vmbackup"
    cli.write_text("#!/bin/sh\necho 'desk desk-DOCKER-B: ok - 0 verdict(s)'\n")
    cli.chmod(0o755)
    env = {"PATH": os.environ["PATH"], "VMBACKUP_CONFIG": str(config), "VMBACKUP_PYTHON": sys.executable,
           "VMBACKUP_CLI": str(cli), "KNOWN_HOSTS": str(tmp_path / "known_hosts"),
           "FETCH_KEY_FILE": str(tmp_path / "site-fetch.key"), "ACCESS_KEY_FILE": str(tmp_path / "desk-access.key"),
           "VMBACKUP_API_UNIT": "bootfact-test-no-such.service"}
    return tmp_path, env


def run(env, *argv, cwd=None):
    return subprocess.run(["bash", str(REMOTE_DESK), *argv], capture_output=True, text=True, env=env, cwd=cwd)


@root_only
def test_the_keys_file_holds_the_two_public_keys_and_nothing_private(manager):
    tmp, env = manager
    done = run(env, "keys", "DOCKER-B", cwd=tmp)
    assert done.returncode == 0, done.stderr
    text = (tmp / "bootfact-desk-DOCKER-B.keys").read_text()
    assert text.count('="ssh-ed25519 ') == 2 and "PRIVATE" not in text
    assert "add-desk.sh --remote DOCKER-B --manager-from" in done.stdout
    assert run(env, "keys", "NOT-A-SITE", cwd=tmp).returncode != 0


@root_only
def test_register_adds_a_desk_the_manager_accepts_and_pins_its_key_at_host_and_port(manager):
    from vmbackup.config import _parse_desks

    tmp, env = manager
    args = ["register", "DOCKER-B", "--host", "198.51.100.30", "--port", "2222", "--host-key", HOST_KEY]
    done = run(env, *args)
    assert done.returncode == 0, done.stdout + done.stderr
    desks = _parse_desks(yaml.safe_load((tmp / "config.yaml").read_text())["desks"])
    desk = desks["desk-DOCKER-B"]
    assert (desk.host, desk.port, desk.user, desk.mounts) == ("198.51.100.30", 2222, "root", {"DOCKER-B": "DOCKER-B"})
    # Found live (2026-11-02): two desks on one launcher port made the config invalid.
    assert desk.launcher_port == 13390 and desks["bootfact-desk"].launcher_port == 13389
    assert (desk.operator_host, desk.operator_port) == ("198.51.100.30", 2222)
    assert desk.access_id_file == str(tmp / "desk-access.key")
    assert (tmp / "known_hosts").read_text() == f"[198.51.100.30]:2222 {HOST_KEY}\n"
    assert "the manager fetched the desk's summary" in done.stdout
    # Again: nothing changes. Another host for the same desk, or another key at the
    # same place, is refused rather than silently taken.
    again = run(env, *args)
    assert again.returncode == 0 and "already there" in again.stdout
    assert (tmp / "known_hosts").read_text().count("198.51.100.30") == 1
    moved = run(env, "register", "DOCKER-B", "--host", "198.51.100.31", "--host-key", HOST_KEY)
    assert moved.returncode != 0 and "remove DOCKER-B first" in moved.stderr + moved.stdout
    other = HOST_KEY[:-4] + "AAAA"
    assert "another key" in run(env, *args[:-1], other).stderr


@root_only
def test_register_needs_a_real_host_key_and_remove_takes_the_desk_out(manager):
    tmp, env = manager
    assert "--host-key" in run(env, "register", "DOCKER-B", "--host", "198.51.100.30", "--host-key",
                               "ssh-rsa AAAA; rm -rf /").stderr
    assert run(env, "register", "DOCKER-B", "--host", "198.51.100.30", "--host-key", HOST_KEY).returncode == 0
    done = run(env, "remove", "DOCKER-B")
    assert done.returncode == 0, done.stderr
    left = yaml.safe_load((tmp / "config.yaml").read_text())
    assert list(left["desks"]) == ["bootfact-desk"] and left["sites"]["DOCKER-B"]["host"] == "198.51.100.30"


def test_add_desk_remote_needs_the_managers_address_and_its_keys_file():
    if os.geteuid() != 0:
        pytest.skip("add-desk.sh runs as root")
    done = subprocess.run(["bash", str(ADD_DESK), "--remote", "DOCKER-B", "--dir", "/nonexistent-sb"],
                          capture_output=True, text=True)
    assert done.returncode == 1 and "--manager-from ADDRESS" in done.stderr
    done = subprocess.run(["bash", str(ADD_DESK), "--remote", "DOCKER-B", "--manager-from", "198.51.100.10",
                           "--keys", "/nonexistent-sb.keys", "--dir", "/nonexistent-sb"], capture_output=True, text=True)
    assert done.returncode == 1 and "--keys FILE" in done.stderr


def test_the_remote_desk_is_the_same_container_in_a_project_of_its_own():
    local = yaml.safe_load((REPO / "deploy/container/compose.desk.yaml").read_text())
    remote = yaml.safe_load((REPO / "deploy/container/compose.desk-remote.yaml").read_text())
    assert remote["name"] == "bootfact-desk" and "networks" not in remote["services"]["desk"]
    # Its own image name: neither mode's clean-up may remove the other's images
    # (found live: a remote desk's removal took the local desk's --back image).
    assert remote["services"]["desk"]["image"] == "bootfact-desk-remote:${BOOTFACT_DESK_IMAGE:-local}"
    text = ADD_DESK.read_text()
    remote_block = text[text.index('if [ "$REMOTE" -eq 1 ]; then'):text.index('DIR=${DIR:-/opt/bootfact-docker}')]
    assert "bootfact-desk " not in remote_block and "bootfact-desk:" not in remote_block
    assert "DESK_IMAGE_NAME=bootfact-desk-remote" in remote_block
    for key in ("volumes", "ports", "labels", "environment", "hostname"):
        assert remote["services"]["desk"][key] == local["services"]["desk"][key], key
    assert remote["volumes"] == local["volumes"]
    # Docker's defaults, as the local desk: nothing added.
    for key in ("cap_add", "privileged", "devices", "security_opt"):
        assert key not in remote["services"]["desk"]


def test_add_desk_remote_checks_the_release_and_prints_the_managers_command():
    text = ADD_DESK.read_text()
    block = text[text.index('if [ "$REMOTE" -eq 1 ]; then'):text.index('DIR=${DIR:-/opt/bootfact-docker}')]
    assert 'release_sums "$RELEASE" strict' in block and "release_signature" in block
    assert "compose.desk-remote.yaml" in block and "BOOTFACT_MANAGER_IP=%s" in block
    assert "remote-desk.sh register %s --host %s --port %s" in block
    assert "wait_ready" in block and "password_and_room" in block


# -- updates, and the alarm on a desk left behind -----------------------------------

@pytest.mark.skipif(not (REPO / ".git").exists(), reason="builds from a commit, so needs a git checkout")
def test_the_bundle_is_a_checked_release_that_rebuilds_the_desk_with_its_saved_options(tmp_path):
    import tarfile

    key = tmp_path / "signing"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    out = tmp_path / "desk-remote.tgz"
    subprocess.run(["bash", str(REPO / "deploy/docker/build-desk-remote-bundle.sh"), "HEAD", str(out)], check=True,
                   capture_output=True, env={"PATH": "/usr/bin:/bin", "SIGNING_KEY": str(key)})
    x = tmp_path / "x"
    with tarfile.open(out) as bundle:
        assert {name.split("/")[0] for name in bundle.getnames()} == {"desk-remote"}
        bundle.extractall(x)
    b = x / "desk-remote"
    for name in ("install.sh", "SHA256SUMS.sig", "deploy/docker/add-desk.sh", "deploy/container/Containerfile.desk",
                 "deploy/container/compose.desk-remote.yaml", "backend/vmbackup/_build.py"):
        assert (b / name).is_file(), name
    # The release add-desk.sh checks, strictly: every file listed, nothing else.
    check = subprocess.run(["bash", "-c", f'. "{REPO}/deploy/source.sh"; release_sums "{b}" strict'],
                           capture_output=True, text=True)
    assert check.returncode == 0, check.stderr
    install = (b / "install.sh").read_text()
    assert 'mapfile -t settings < "$ARGS"' in install and '"${settings[@]}" --dir "$DIR" --via-update' in install


def test_an_update_needs_the_options_the_desk_was_added_with(tmp_path):
    done = subprocess.run(["bash", str(REPO / "deploy/docker/desk-remote-install.sh")], capture_output=True, text=True,
                          env={"PATH": "/usr/bin:/bin", "DESK_REMOTE_DIR": str(tmp_path)})
    assert done.returncode == 2 and "install.args is missing" in done.stdout
    text = ADD_DESK.read_text()
    assert "printf '%s\\n' --remote \"$NAME\" --manager-from \"$MANAGER_FROM\" --ssh-port \"$SSH_PORT\" > \"$DIR/install.args\"" in text
    # No keys file then: the keys the desk holds.
    assert 'if [ -z "$KEYS" ] && [ -f "$DIR/desk/desk.env" ]; then KEYS=$DIR/desk/desk.env; fi' in text
    assert "checked by the manager's signature on the update" in text


def test_the_docker_hosts_channel_applies_it_signed_only_and_update_agents_sends_it():
    apply = (REPO / "deploy/docker/vmbackup-agent-update-apply").read_text()
    assert "agent-update|desk-update|desk-remote) INSTALLER=install.sh ;;" in apply
    assert '[ -f "$SIGNERS" ] || { echo "refused:' in apply, "no bundle comes unsigned, the agent's own neither"
    push = (REPO / "deploy/update-agents.sh").read_text()
    assert "site = config.sites.get(desk.update_site) if desk.update_site else None" in push
    assert "build-desk-remote-bundle.sh" in push
    assert 'f\'    update_site: "{site}"\\n\'' in REMOTE_DESK.read_text()


@root_only
def test_a_registered_remote_desk_is_updated_through_its_sites_host(manager):
    from vmbackup.config import _parse_desks

    tmp, env = manager
    assert run(env, "register", "DOCKER-B", "--host", "198.51.100.30", "--host-key", HOST_KEY).returncode == 0
    desk = _parse_desks(yaml.safe_load((tmp / "config.yaml").read_text())["desks"])["desk-DOCKER-B"]
    assert desk.update_site == "DOCKER-B"


def test_a_desk_on_another_release_than_the_managers_is_a_problem_after_a_day():
    from datetime import datetime, timezone

    from vmbackup import desks

    now = datetime(2026, 11, 9, 12, tzinfo=timezone.utc).timestamp()
    manager = {"commit": "a" * 40, "built_utc": "2026-11-07T12:00:00Z"}
    assert desks.release_problem({"release": {"commit": "a" * 40}}, now, manager) == ""
    behind = desks.release_problem({"release": {"commit": "b" * 40}}, now, manager)
    assert behind == "it runs bbbbbbbbbb, the manager aaaaaaaaaa for over 2 day(s): update-agents.sh updates it"
    assert "does not report its release" in desks.release_problem({"verdicts": []}, now, manager)
    # The day update-agents.sh has after an upgrade, and a manager that does not
    # know its own commit (a checkout never built): nothing is claimed.
    fresh = dict(manager, built_utc="2026-11-09T06:00:00Z")
    assert desks.release_problem({"release": {"commit": "b" * 40}}, now, fresh) == ""
    assert desks.release_problem({"release": {"commit": "b" * 40}}, now, {"commit": "", "built_utc": ""}) == ""


def test_the_manager_counts_desks_left_behind(tmp_path):
    import json
    from datetime import datetime, timezone

    from vmbackup import desks
    from vmbackup.config import DeskConfig

    out = tmp_path / "desks"
    out.mkdir()
    for name, commit in (("A", "a" * 40), ("B", "b" * 40)):
        (out / f"{name}.json").write_text(json.dumps({"desk": name, "fetched_utc": "2026-11-09T11:55:00Z",
                                                      "summary": {"generated_utc": "2026-11-09T11:30:00Z",
                                                                  "release": {"commit": commit}}}))
    desk = DeskConfig(name="x", host="h", user="root", mounts={})
    state = desks.desks_state({"A": desk, "B": desk}, out_dir=out, now=datetime(2026, 11, 9, 12, tzinfo=timezone.utc)
                              .timestamp(), manager_build={"commit": "a" * 40, "built_utc": "2026-11-01T00:00:00Z"})
    assert state["outdated"] == 1 and state["outdated_detail"].startswith("B: it runs bbbbbbbbbb")
    # What brings it up to date, by its kind (found live: a Docker manager's own desk
    # was told update-agents.sh, which does not update it).
    assert state["outdated_detail"].endswith("a desk VM: enable-desk-updates.sh once, then update-agents.sh "
                                             "updates it; a desk beside a Docker manager: that manager's "
                                             "upgrade.sh rebuilds it")
    remote = DeskConfig(name="x", host="h", user="root", mounts={}, update_site="DOCKER-B")
    assert desks.update_how(remote) == "update-agents.sh updates it"


def test_a_desk_not_mounting_a_configured_repository_is_a_problem():
    from vmbackup import desks

    mounts = {"vmware": "ACME-VMWARE", "docker": "ACME-DOCKER"}
    assert desks.mount_problem({"mounts": {"vmware": True, "docker": True, "offsite": True}}, mounts) == ""
    # Found live: ACME-RESTORE-VMW was configured for ACME-DOCKER and had no share for it.
    assert desks.mount_problem({"mounts": {"vmware": True, "docker": False}}, mounts) == (
        "it does not mount ACME-DOCKER's repository (/mnt/repo/docker): its backups are not scanned")
    # No folder for it at all is the same; a folder the configuration does not name is no one's.
    both = desks.mount_problem({"mounts": {"offsite": False}}, mounts)
    assert "ACME-DOCKER's" in both and "ACME-VMWARE's" in both
    # A summary from before mounts were reported claims nothing.
    assert desks.mount_problem({"verdicts": []}, mounts) == ""
    assert desks.mount_problem({"mounts": None}, mounts) == ""


def test_the_manager_counts_desks_not_mounting_and_shows_and_alerts_them(tmp_path, monkeypatch):
    import json
    from datetime import datetime, timezone

    from vmbackup import desks, notify
    from vmbackup.config import DeskConfig

    out = tmp_path / "desks"
    out.mkdir()
    for name, reported in (("A", {"vmware": True}), ("B", {"vmware": False}), ("OLD", None)):
        summary = {"generated_utc": "2026-11-09T11:30:00Z"}
        if reported is not None:
            summary["mounts"] = reported
        (out / f"{name}.json").write_text(json.dumps({"desk": name, "fetched_utc": "2026-11-09T11:55:00Z",
                                                      "summary": summary}))
    desk = DeskConfig(name="x", host="h", user="root", mounts={"vmware": "ACME-VMWARE"})
    configured = {"A": desk, "B": desk, "OLD": desk, "NEVER": desk}
    state = desks.desks_state(configured, out_dir=out, now=datetime(2026, 11, 9, 12, tzinfo=timezone.utc).timestamp(),
                              manager_build={"commit": "", "built_utc": ""})
    assert state["unmounted"] == 1
    assert state["unmounted_detail"] == "B: it does not mount ACME-VMWARE's repository (/mnt/repo/vmware): its backups are not scanned"

    queued = []
    monkeypatch.setattr(notify, "transports_for", lambda config, database: ["smtp"])
    monkeypatch.setattr(notify, "_queue", lambda database, transports, **kw: (queued.append(kw), ["smtp"])[1])
    rows = [{"machine": "desk B", "state": {}, "problem": state["desks"][1]["mount_problem"], "kind": "mount"}]
    sent = notify.ingest_system_scans(None, None, now=datetime(2026, 11, 9, tzinfo=timezone.utc), rows=rows)
    assert sent == ["desk B:mount:2026-11-09"]
    assert "a restore desk does not mount a repository" in queued[0]["short"][0]
    assert queued[0]["body"].startswith("The desk B: it does not mount ACME-VMWARE's repository")

    # The dashboard's appliance table and the monitor summary both carry it.
    api = (REPO / "backend/vmbackup/api.py").read_text()
    assert '("mount_problem", "mount")' in api and '"desks_unmounted": desks_monitor["unmounted"]' in api
    assert "'mount'" in (REPO / "frontend/src/Views/_protection_card.php").read_text()
    template = yaml.safe_load((REPO / "deploy/monitoring/zabbix_template.yaml").read_text())
    items = {i["key"]: i for i in template["zabbix_export"]["templates"][0]["items"]}
    assert items["vmbackup.desks.unmounted"]["triggers"][0]["priority"] == "WARNING"
    assert items["vmbackup.desks.unmounted_detail"]["preprocessing"][0]["parameters"] == ["$.summary.desks_unmounted_detail"]


def test_each_desk_records_its_release_and_its_summary_carries_it():
    install = (REPO / "deploy/restore-workstation/install-desk.sh").read_text()
    assert '"$SRC/backend/vmbackup/_build.py" > /etc/vmbackup-desk/release.json.new' in install
    assert '"release": release(),' in (REPO / "deploy/restore-workstation/vmbackup-scan").read_text()
    template = yaml.safe_load((REPO / "deploy/monitoring/zabbix_template.yaml").read_text())
    items = {i["key"]: i for i in template["zabbix_export"]["templates"][0]["items"]}
    assert items["vmbackup.desks.outdated"]["triggers"][0]["priority"] == "WARNING"


# -- a desk VM put on the update channel afterwards (enable-desk-updates.sh) ---------

ENABLE = REPO / "deploy/restore-workstation/enable-desk-updates.sh"


def _derive_program(tmp_path):
    text = ENABLE.read_text()
    start = text.index("python3 - \"$FETCH_KEY\" \"$ACCESS_KEY\" <<'PY'\n") + len("python3 - \"$FETCH_KEY\" \"$ACCESS_KEY\" <<'PY'\n")
    program = text[start:text.index("\nPY\n", start)]
    for real in ("/etc/sudoers.d/50-vmbackup-desk", "/etc/fstab", "/proc/self/mounts", "/root/.ssh/authorized_keys"):
        program = program.replace(f'"{real}"', f'"{tmp_path}/{Path(real).name}"')
    return program


def test_a_desk_from_before_saved_options_has_them_worked_out_from_itself(tmp_path):
    # A neutral account: the export renames a quoted "admin" but not one in a sudoers line,
    # so the published test contradicted itself (found by --release --prove, 2026-11-03).
    (tmp_path / "50-vmbackup-desk").write_text("# the desk account's programs\ndeskuser ALL=(root) NOPASSWD: /usr/local/bin/vmbackup-browse\n")
    (tmp_path / "fstab").write_text("UUID=1 / ext4 defaults 0 1\n"
                                    "nas01:/mnt/pool/ACME-VMWARE /mnt/repo/ACME-VMWARE nfs4 ro,nofail 0 0\n"
                                    "/srv/scratch/offsite /mnt/repo/offsite none bind,ro 0 0\n")
    (tmp_path / "authorized_keys").write_text(
        'restrict,from="10.20.30.10",command="/usr/local/bin/vmbackup-scan exchange" ssh-ed25519 AAAA vmbackup-manager:scan-verdicts\n')
    done = subprocess.run(["python3", "-c", _derive_program(tmp_path), "ssh-ed25519 FETCH", "ssh-ed25519 ACCESS"],
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == ["--user", "deskuser", "--repo", "ACME-VMWARE=nas01:/mnt/pool/ACME-VMWARE",
                                        "--manager-from", "10.20.30.10", "--fetch-key", "ssh-ed25519 FETCH",
                                        "--access-key", "ssh-ed25519 ACCESS"]


def test_it_refuses_rather_than_guess_options_it_cannot_find(tmp_path):
    (tmp_path / "fstab").write_text("UUID=1 / ext4 defaults 0 1\n")
    done = subprocess.run(["python3", "-c", _derive_program(tmp_path), "ssh-ed25519 FETCH", ""],
                          capture_output=True, text=True)
    assert done.returncode != 0 and "cannot work out its options" in done.stderr


def test_enabling_sets_up_the_same_channel_as_a_kvm_desk_and_marks_the_desk():
    text = ENABLE.read_text()
    assert 'bash "$STAGE/agent-enable-updates.sh" sbupdate "$UPDATE_KEY" "$SIGNING_KEY" "$FROM" "$STAGE"' in text
    first = (REPO / "deploy/kvm/desk-firstboot.sh").read_text()
    assert "useradd --system --create-home --home-dir /var/lib/bootfact-update --shell /bin/bash sbupdate" in first
    assert "useradd --system --create-home --home-dir /var/lib/bootfact-update --shell /bin/bash sbupdate" in text
    assert "lambda m: m.group(1) + '    update_user: \"sbupdate\"\\n'" in text and "load_config(str(candidate))" in text
    assert 'if [ "$MODE" = plan ]; then' in text, "--plan changes nothing"
    assert subprocess.run(["bash", "-n", str(ENABLE)]).returncode == 0


def test_a_share_mounted_but_not_in_fstab_is_found_too(tmp_path):
    # ACME-RESTORE-VMW (2026-11-02): its docker share was not in fstab, so the plan
    # left it out, and an update would have installed the desk without it.
    (tmp_path / "50-vmbackup-desk").write_text("admin ALL=(root) NOPASSWD: /usr/local/bin/vmbackup-browse\n")
    (tmp_path / "fstab").write_text("nas01:/vmware /mnt/repo/vmware nfs ro 0 0\n")
    (tmp_path / "mounts").write_text("nas01:/vmware /mnt/repo/vmware nfs4 ro 0 0\n"
                                     "docker01.lab:/srv/backups /mnt/repo/docker nfs4 ro 0 0\n"
                                     "systemd-1 /mnt/repo/other autofs rw 0 0\n")
    (tmp_path / "authorized_keys").write_text('from="10.0.0.1" ssh-ed25519 AAAA vmbackup-manager:scan-verdicts\n')
    done = subprocess.run(["python3", "-c", _derive_program(tmp_path), "ssh-ed25519 F", ""], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines()[2:6] == ["--repo", "docker=docker01.lab:/srv/backups", "--repo", "vmware=nas01:/vmware"]


def test_it_refuses_when_a_site_the_manager_knows_has_no_share():
    text = ENABLE.read_text()
    check = text[text.index("for site in ${MOUNTS//,/ }; do"):]
    assert "refused: the manager's config has /mnt/repo/$site on this desk" in check
    # After both branches: saved options are checked as much as worked-out ones.
    assert text.index("for site in ${MOUNTS//,/ }; do") > text.index("  DERIVED=1\nfi\n")


def test_a_share_given_by_the_administrator_is_added_or_replaces_the_sites():
    text = ENABLE.read_text()
    start = text.index("for repo in ${ADD//,/ }; do")
    loop = text[start:text.index("\ndone\n", start) + 6]
    script = ('settings=(--user admin --repo vmware=nas:/vmware --manager-from 10.0.0.1 --repo docker=old:/x)\n'
              'ADD="docker=10.20.30.10:/mnt/tank/vmbackup-docker"\n' + loop + 'printf "%s\\n" "${settings[@]}"\n')
    done = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines()[-8:] == ["--user", "admin", "--repo", "vmware=nas:/vmware", "--manager-from", "10.0.0.1",
                                             "--repo", "docker=10.20.30.10:/mnt/tank/vmbackup-docker"]
    bad = subprocess.run(["bash", str(ENABLE), "X", "--add-repo", "docker=x;rm -rf /"], capture_output=True, text=True,
                         env={"PATH": "/usr/bin:/bin", "LOGIN_USER": "a", "LOGIN_KEY": "/dev/null"})
    assert bad.returncode == 2 and "--add-repo SITE=NAS:/export" in bad.stderr


def test_a_desk_the_manager_stopped_hearing_from_is_alerted(tmp_path, monkeypatch):
    # Found live: ACME-RESTORE lost its address on 2026-11-12 and every fetch failed for
    # nine days; only a monitoring trigger said so, and nobody was sent it.
    import json
    from datetime import datetime, timezone

    from vmbackup import desks, notify
    from vmbackup.config import DeskConfig

    out = tmp_path / "desks"
    out.mkdir()
    for name, fetched, generated in (("FRESH", "2026-11-21T11:55:00Z", "2026-11-21T05:30:00Z"),
                                      ("GONE", "2026-11-12T16:30:00Z", "2026-11-12T05:30:00Z"),
                                      ("IDLE", "2026-11-21T11:55:00Z", "2026-11-19T05:30:00Z")):
        (out / f"{name}.json").write_text(json.dumps({"desk": name, "fetched_utc": fetched,
                                                      "summary": {"generated_utc": generated}}))
    desk = DeskConfig(name="x", host="h", user="root", mounts={})
    configured = {name: desk for name in ("FRESH", "GONE", "IDLE", "NEVER")}
    state = desks.desks_state(configured, out_dir=out, now=datetime(2026, 11, 21, 12, tzinfo=timezone.utc).timestamp(),
                              manager_build={"commit": "", "built_utc": ""})
    problems = {r["name"]: r["stale_problem"] for r in state["desks"]}
    assert problems == {
        "FRESH": "",
        "GONE": "the manager has not reached it for 8 days: an infected backup there would raise no alarm",
        "IDLE": "its malware-scan summary is 2 days old: its nightly scan has stopped",
        "NEVER": "the manager has never fetched its malware-scan verdicts",
    }
    assert state["stale"] == 3

    queued = []
    monkeypatch.setattr(notify, "transports_for", lambda config, database: ["smtp"])
    monkeypatch.setattr(notify, "_queue", lambda database, transports, **kw: (queued.append(kw), ["smtp"])[1])
    rows = [{"machine": "desk GONE", "state": {}, "problem": problems["GONE"], "kind": "stale"}]
    sent = notify.ingest_system_scans(None, None, now=datetime(2026, 11, 21, tzinfo=timezone.utc), rows=rows)
    assert sent == ["desk GONE:stale:2026-11-21"]
    assert "a restore desk has stopped reporting" in queued[0]["short"][0]
    assert queued[0]["body"].startswith("The desk GONE: the manager has not reached it for 8 days")
    assert "Sent once a day while it lasts." in queued[0]["body"]

    # The dashboard's appliance table carries it too.
    api = (REPO / "backend/vmbackup/api.py").read_text()
    assert '("stale_problem", "stale")' in api
    assert "'stale'" in (REPO / "frontend/src/Views/_protection_card.php").read_text()
