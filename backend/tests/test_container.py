"""The manager in a container (the project's design notes, step 4, 2026-10-31).

For someone with only a Docker host: the manager and its database as a Compose
project, built from the checked release. What is pinned here is what the first
runs under podman showed matters - the database reading its secrets as its own
user, the web settings the template writes loading, the services and timers the
supervisor runs matching what systemd runs on a manager VM.
"""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
import time
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
CONTAINER = REPO / "deploy/container"


def supervise():
    spec = importlib.util.spec_from_file_location("supervise", CONTAINER / "supervise.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["supervise"] = module  # its dataclass looks itself up there
    spec.loader.exec_module(module)
    return module


def test_the_supervisor_runs_what_systemd_runs_on_a_manager_vm():
    module = supervise()
    services = {name: argv for name, argv in module.SERVICES}
    assert services["api"][1:] == ["serve", "--log-level", "info"]
    assert {"php-fpm", "httpd"} <= set(services)
    periodic = {name: (argv[1:], every, at) for name, argv, every, at in module.PERIODIC}
    for unit, (args, every, at) in {"sites": (["sites", "--fetch"], 900, None),
                                    "collect": (["dispatch", "--collect", "--active"], 60, None),
                                    "journals": (["journals", "--pull"], None, 20)}.items():
        assert periodic[unit] == (args, every, at), unit
        service = (REPO / f"deploy/systemd/vmbackup-{unit}.service").read_text()
        assert "vmbackup " + " ".join(args) in service, unit


def test_an_hourly_job_waits_for_its_minute():
    module = supervise()
    base = time.mktime((2026, 10, 31, 1, 5, 30, 0, 0, -1))
    assert module.seconds_to_next(None, 20, base) == 14 * 60 + 30
    assert module.seconds_to_next(None, 20, base + 15 * 60) == 3600 - 30


def test_the_supervisor_stops_the_web_tier_before_the_api():
    text = (CONTAINER / "supervise.py").read_text()
    assert "for service in reversed(services):" in text
    assert [name for name, _ in supervise().SERVICES][0] == "api"


def test_compose_mounts_what_the_release_holds_and_fixes_the_managers_address():
    compose = yaml.safe_load((CONTAINER / "compose.yaml").read_text())
    for volume in compose["services"]["db"]["volumes"]:
        source = volume.split(":")[0]
        if source.startswith("./bootfact/"):
            assert (REPO / source[len("./bootfact/"):]).exists(), source
    assert compose["services"]["manager"]["networks"]["bootfact"]["ipv4_address"].startswith("${BOOTFACT_MANAGER_IP:-")
    assert set(compose["secrets"]) == {"db-root.pass", "web-db.pass"}
    assert compose["services"]["db"]["environment"]["MARIADB_ROOT_PASSWORD_FILE"] == "/run/secrets/db-root.pass"


def test_the_application_account_may_not_change_the_schema():
    init = (CONTAINER / "db-init.sh").read_text()
    assert "GRANT SELECT, INSERT, UPDATE, DELETE ON \\`vmbackup\\`.*" in init
    assert "ALL PRIVILEGES" not in init and "/bootfact/schema.sql" in init


def test_the_secrets_are_readable_files_in_a_root_only_folder():
    """The database container reads them as its own user (found under podman: 0600 was 'Permission denied')."""
    install = (CONTAINER / "install.sh").read_text()
    assert 'install -d -m 0700 "$DIR/secrets"' in install and 'chmod 0644 "$DIR/secrets/$secret"' in install


def test_the_first_start_keeps_what_exists_and_makes_the_kvm_installers_keys():
    start = (CONTAINER / "manager-start.sh").read_text()
    for key in ("site-fetch", "dispatch", "journals", "docker-update", "update-signing"):
        assert key in start.split("for key in ")[1].split(";")[0], key
    for kept in ('[[ ! -f $CONFIG ]]', '[[ ! -f $CONF/$key.key ]]', '[[ -s $CONF/api.token ]]',
                 '[[ ! -f $CONF/web-config.php ]]', '[[ ! -f $CONF/tls/web.crt ]]', '[[ $users == 0 ]]'):
        assert kept in start, kept
    # The template's own comment names __UPPER__: only the five real ones are checked.
    assert "grep -q '__[A-Z_]*__'" not in start
    template = (REPO / "frontend/config/config.example.php").read_text()
    for placeholder in re.findall(r"__[A-Z_]+__", start):
        assert placeholder in template, placeholder


def test_the_image_is_built_from_the_release_and_keeps_pips_build_out_of_it():
    image = (CONTAINER / "Containerfile").read_text()
    assert "COPY . /opt/bootfact" in image and "--no-build-isolation --no-index /tmp/backend" in image
    assert "/etc/vmbackup/tls/web.crt" in image
    assert 'VOLUME ["/etc/vmbackup", "/var/lib/vmbackup", "/var/log/vmbackup"]' in image


def test_the_installer_checks_the_release_before_building_anything():
    install = (CONTAINER / "install.sh").read_text()
    assert install.index('release_sums "$RELEASE" strict') < install.index("build-image.sh")
    assert install.index('release_signature "$RELEASE"') < install.index("build-image.sh")
    assert "add --unsigned to install it anyway" in install
    assert 'install -m 0444 "$DIR/bootfact/deploy/release-signers" "$DIR/release-signers"' in install


def test_the_scripts_parse():
    for script in ("manager-start.sh", "install.sh", "db-init.sh"):
        subprocess.run(["bash", "-n", str(CONTAINER / script)], check=True)


def test_a_single_docker_host_is_warned_that_losing_it_could_lose_everything():
    """Said in the guide, and by both installers (2026-10-31)."""
    guide = (REPO / "docs/DOCKER.md").read_text()
    warning = guide[guide.index("> **Know this before you rely on it.**"):guide.index("## What you need")]
    assert "losing\n> that machine could lose everything" in warning
    for advice in ("--nas", "away from the building", "bootfact_config", "bootfact_db"):
        assert advice in warning, advice
    assert guide.index("Know this before you rely on it") < guide.index("## 1. Install the manager")
    assert "losing it could lose everything" in (CONTAINER / "install.sh").read_text()
    assert "a dead host takes them with it" in (REPO / "deploy/docker/install-agent.sh").read_text()
    compose = yaml.safe_load((CONTAINER / "compose.yaml").read_text())
    assert compose["name"] == "bootfact" and {"config", "state", "db"} <= set(compose["volumes"])


def site_adder(tmp_path):
    """add-site.sh's config.yaml edit, run against a copy (its path pointed at it)."""
    text = (REPO / "deploy/docker/add-site.sh").read_text()
    body = text[text.index("<<'PY'\n") + len("<<'PY'\n"):text.index("\nPY\n")]
    script = tmp_path / "adder.py"
    script.write_text(body.replace('Path("/etc/vmbackup/config.yaml")', f'Path("{tmp_path}/config.yaml")'))
    return script


def first_start_config() -> str:
    start = (CONTAINER / "manager-start.sh").read_text()
    return start[start.index("<<'YAML'\n") + len("<<'YAML'\n"):start.index("\nYAML\n")] + "\n"


def test_adding_the_site_keeps_the_config_as_written_and_adds_its_journal(tmp_path):
    (tmp_path / "config.yaml").write_text(first_start_config())
    script = site_adder(tmp_path)
    done = subprocess.run([sys.executable, str(script), "DOCKER-1", "172.30.77.1", "backupagent"],
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    text = (tmp_path / "config.yaml").read_text()
    config = yaml.safe_load(text)
    assert config["sites"]["DOCKER-1"]["host"] == "172.30.77.1"
    assert config["sites"]["DOCKER-1"]["dispatch_id_file"] == "/etc/vmbackup/dispatch.key"
    assert config["journals"]["hosts"] == {"DOCKER-1": "backupagent@172.30.77.1"}
    assert config["journals"]["enabled"] is True and "# The agents' journals" in text
    again = subprocess.run([sys.executable, str(script), "DOCKER-1", "172.30.77.1", "backupagent"],
                           capture_output=True, text=True)
    assert "already a site" in again.stdout and (tmp_path / "config.yaml").read_text() == text


def test_adding_the_site_pins_the_hosts_key_from_the_host_and_the_managers_address():
    text = (REPO / "deploy/docker/add-site.sh").read_text()
    assert "HOST_KEY=/etc/ssh/ssh_host_ed25519_key.pub" in text and "ssh-keyscan" not in text
    assert '--manager-from "$MANAGER_IP"' in text
    assert "MANAGER_IP=${MANAGER_IP:-172.30.77.2}" in text
    compose = (CONTAINER / "compose.yaml").read_text()
    assert "${BOOTFACT_MANAGER_IP:-172.30.77.2}" in compose and "${BOOTFACT_GATEWAY:-172.30.77.1}" in compose


def test_the_first_password_is_kept_root_only_and_never_logged():
    start = (CONTAINER / "manager-start.sh").read_text()
    made = start[start.index('if [[ $users == 0 ]]; then'):start.index("exec /usr/bin/python3.11")]
    assert "umask 077" in made and "first-admin.password" in made
    assert 'printf \'%s\\n\' "$out" |' in made and "grep -i password" not in made
    assert "$out\"\n" not in made.replace('printf \'%s\\n\' "$out" |', "")


def test_an_upgrade_is_checked_by_the_installed_copy_and_backed_up_before_anything_changes():
    upgrade = (CONTAINER / "upgrade.sh").read_text()
    # The installed copy: its own folder is the manager's, and the checks are its own.
    assert 'HERE=$(cd "$(dirname "$0")" && pwd)' in upgrade and 'DIR=$(cd "$HERE/../../.." && pwd)' in upgrade
    assert '. "$DIR/bootfact/deploy/source.sh"' in upgrade
    assert 'RELEASE_SIGNERS=$DIR/release-signers bash "$DIR/bootfact/deploy/verify-release.sh" "$NEW"' in upgrade
    upgrade = upgrade[upgrade.index('[ -n "$NEW" ] ||'):]   # the upgrade itself, not --back or --refresh
    order = [upgrade.index(step) for step in (
        "verify-release.sh", 'if [ "$CHECK" -eq 1 ]', 'say "a backup first"\nbash "$HERE/backup.sh"', "build-image.sh", "deploy/sql/schema.sql",
        'mv "$DIR/bootfact" "$DIR/bootfact.previous"', "compose up -d\nif ! wait_until_serving")]
    assert order == sorted(order)
    # It proves the new code runs and the web answers, and says how to go back if not.
    assert "from vmbackup import _build; print(_build.COMMIT)" in (CONTAINER / "upgrade.sh").read_text()
    assert "upgrade.sh --back" in upgrade.split("if ! wait_until_serving")[1]
    # The new release's keys are pinned only once the manager serves it, never by the check.
    served = upgrade.split("if ! wait_until_serving")[1]
    assert 'release_repin "$DIR/bootfact/deploy/release-signers" "$DIR/release-signers"' in served
    assert "release_repin" not in upgrade.split("if ! wait_until_serving")[0]


def test_going_back_restores_the_release_the_compose_file_and_the_image():
    upgrade = (CONTAINER / "upgrade.sh").read_text()
    back = upgrade[upgrade.index('if [ "$BACK" -eq 1 ]'):upgrade.index('if [ "$REFRESH" -eq 1 ]')]
    for step in ('mv "$DIR/bootfact.previous" "$DIR/bootfact"', 'mv -f "$DIR/compose.yaml.previous" "$DIR/compose.yaml"',
                 'set_env BOOTFACT_VERSION "$PREVIOUS"', 'set_env BOOTFACT_IMAGE "$PREVIOUS_IMAGE"',
                 'docker image inspect "bootfact-manager:$PREVIOUS_IMAGE"'):
        assert step in back, step


def test_the_backup_holds_what_the_manager_cannot_be_rebuilt_without():
    backup = (CONTAINER / "backup.sh").read_text()
    assert "src.backup(dst)" in backup, "the job history through SQLite's backup, not a copy of a live file"
    assert "--exclude=state/vmbackup.db" in backup and "--single-transaction" in backup
    for part in ("db.sql", "volumes.tgz", "project.tgz", "./secrets", "release-signers"):
        assert part in backup, part
    assert "( umask 077; tar cf" in backup
    restore = (CONTAINER / "restore.sh").read_text()
    assert "mv /v/state/vmbackup.db.backup /v/state/vmbackup.db" in restore
    assert restore.index('release_signature "$RELEASE" "$pinned"') < restore.index("build-image.sh")
    # A backup from before a key change does not bring the retired keys back (the rotation drill, 2026-11-13).
    assert restore.index('cp -a "$WORK/project/." "$DIR/"') \
        < restore.index('release_repin "$RELEASE/deploy/release-signers" "$DIR/release-signers"') \
        < restore.index("build-image.sh")
    assert "If the project changed its keys after the backup was made" in restore
    assert "already holds a manager" in restore and "exists already" in restore


def test_the_os_layer_is_refreshed_and_never_overwrites_the_running_image():
    """Found 2026-10-31: Docker reuses a saved OS layer, and an upgrade
    with no new release did nothing, so the distribution's fixes never arrived."""
    image = (CONTAINER / "Containerfile").read_text()
    assert "ARG OS_REFRESH" in image and image.index("ARG OS_REFRESH") < image.index("dnf upgrade -y --refresh")
    assert image.index("dnf upgrade -y --refresh") < image.index("COPY . /opt/bootfact")
    build = (CONTAINER / "build-image.sh").read_text()
    assert "docker build -q --pull --build-arg \"OS_REFRESH=$(date -u +%F)\"" in build
    assert "TAG=$VERSION-$(date -u +%Y%m%d%H%M)" in build
    compose = yaml.safe_load((CONTAINER / "compose.yaml").read_text())
    assert compose["services"]["manager"]["image"] == "bootfact-manager:${BOOTFACT_IMAGE:-local}"
    for script in ("install.sh", "upgrade.sh", "restore.sh"):
        text = (CONTAINER / script).read_text()
        assert "build-image.sh" in text and "docker build" not in text, script


def test_a_weekly_refresh_takes_todays_os_fixes_with_a_backup_and_a_way_back():
    upgrade = (CONTAINER / "upgrade.sh").read_text()
    refresh = upgrade[upgrade.index('if [ "$REFRESH" -eq 1 ]'):upgrade.index('[ -n "$NEW" ] ||')]
    order = [refresh.index(s) for s in ('release_sums "$DIR/bootfact"', 'bash "$HERE/backup.sh"',
                                        'build-image.sh', "remember 0", "compose pull -q db", "compose up -d",
                                        'wait_until_serving "$CURRENT"')]
    assert order == sorted(order)
    assert "--refresh" in upgrade.split("runs $VERSION already")[1].split("\n")[0]
    install = (CONTAINER / "install.sh").read_text()
    assert 'REFRESH_CMD="$DIR/bootfact/deploy/container/upgrade.sh --refresh"' in install and "ExecStart=$REFRESH_CMD" in install
    assert "OnCalendar=Sun *-*-* 12:00:00" in install and "Persistent=true" in install
    assert "--no-auto-refresh" in install
    backup = (CONTAINER / "backup.sh").read_text()
    assert "tail -n +5 | xargs -r rm -f --" in backup and '[ "$TO" = "$DIR/backups" ]' in backup


def refresh_block() -> str:
    install = (CONTAINER / "install.sh").read_text()
    return install[install.index('REFRESH_CMD="$DIR'):install.index("\ncat <<EOF\n\nThe Bootfact manager is running")]


def test_without_systemd_the_weekly_refresh_falls_back_to_cron(tmp_path):
    """A host without systemd (some NAS systems): cron, the same week and hour."""
    block = refresh_block()
    assert '[ -d /run/systemd/system ]' in block
    fake = tmp_path / "etc/cron.d"
    fake.mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("systemctl", "pgrep"):        # no systemd running; a cron daemon that is
        (bin_dir / name).write_text("#!/bin/sh\nexit 0\n" if name == "pgrep" else "#!/bin/sh\nexit 1\n")
        (bin_dir / name).chmod(0o755)
    script = "set -euo pipefail\nsay() { echo \"==> $*\"; }\nDIR=/opt/bootfact-docker AUTO_REFRESH=1\n" + \
        block.replace("/etc/cron.d", str(fake)).replace("/run/systemd/system", str(tmp_path / "no-systemd"))
    done = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                          env={"PATH": f"{bin_dir}:/usr/bin:/bin"})
    assert done.returncode == 0, done.stderr
    cron = (fake / "bootfact-refresh").read_text()
    assert "0 12 * * 0 root /opt/bootfact-docker/bootfact/deploy/container/upgrade.sh --refresh" in cron
    assert ">> /var/log/bootfact-refresh.log 2>&1" in cron and "PATH=" in cron
    assert "Sundays at 12:00 (" in done.stdout


def test_with_neither_systemd_nor_cron_the_install_says_what_to_run():
    block = refresh_block()
    assert "crontab -" in block and "# bootfact-refresh" in block
    assert "neither systemd nor cron here: run $REFRESH_CMD now and then" in block
    assert "no cron daemon seems to run here" in block


DOCKER_STUB = r'''#!/bin/bash
# A stand-in for docker: the image named in .env serves, unless it is the new one and BAD=1.
image=$(sed -n 's/^BOOTFACT_IMAGE=//p' "$DIR/.env")
case "$*" in
  *"exec -T manager /opt/vmbackup-venv/bin/python -c"*)
    if [ "${BAD:-0}" = 1 ] && [ "$image" != "$FIRST" ]; then exit 1; fi
    echo "$COMMIT" ;;
  *"notify --alert"*) shift $(( $# - 4 )); echo "ALERT: $2 | $4" >> "$LOG" ;;
  "image inspect -f {{.Id}} "*)
    if [ "${SAME:-0}" = 1 ] || { [ "${SAME_MANAGER:-0}" = 1 ] && [[ "${@: -1}" == bootfact-manager:* ]]; }; then
      echo same-id; else echo "id-${@: -1}"; fi ;;
  *) : ;;
esac
'''
CURL_STUB = r'''#!/bin/bash
image=$(sed -n 's/^BOOTFACT_IMAGE=//p' "$DIR/.env")
if [ "${BAD:-0}" = 1 ] && [ "$image" != "$FIRST" ]; then echo 502; else echo 303; fi
'''


def refresh_world(tmp_path, bad: bool, desk_build: str = ""):
    """An installed manager folder, with docker, curl, sleep and logger stood in for
    (and the desk's image build, given desk_build, the script that stands in for it)."""
    import hashlib
    import shutil

    folder = tmp_path / "bootfact-docker"
    release = folder / "bootfact"
    (release / "deploy/container").mkdir(parents=True)
    for name in ("upgrade.sh", "build-image.sh"):
        shutil.copy2(CONTAINER / name, release / "deploy/container" / name)
    shutil.copy2(REPO / "deploy/source.sh", release / "deploy/source.sh")
    (release / "deploy/container/backup.sh").write_text("echo backed up\necho ok\n")
    (release / "deploy/container/Containerfile").write_text("FROM scratch\n")
    if desk_build:
        (release / "deploy/container/build-desk-image.sh").write_text(desk_build)
    lines = [f"{hashlib.sha256(p.read_bytes()).hexdigest()}  ./{p.relative_to(release)}"
             for p in sorted(release.rglob("*")) if p.is_file()]
    (release / "SHA256SUMS").write_text("\n".join(lines) + "\n")
    (folder / "compose.yaml").write_text("name: bootfact\n")
    first = "c0ffee000000-202610250000"
    (folder / ".env").write_text(f"BOOTFACT_VERSION=c0ffee000000\nBOOTFACT_IMAGE={first}\nBOOTFACT_HTTPS_PORT=8443\n")
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for name, body in (("docker", DOCKER_STUB), ("curl", CURL_STUB), ("sleep", "#!/bin/sh\nexit 0\n"),
                       ("logger", '#!/bin/sh\necho "LOG: $*" >> "$LOG"\n'), ("id", "#!/bin/sh\necho 0\n")):
        (stubs / name).write_text(body)
        (stubs / name).chmod(0o755)
    env = {"PATH": f"{stubs}:/usr/bin:/bin", "DIR": str(folder), "FIRST": first, "COMMIT": "c0ffee000000" + "0" * 28,
           "LOG": str(tmp_path / "said.log"), "BAD": "1" if bad else "0", "BOOTFACT_WAIT_TRIES": "2"}
    return folder, env, first


def test_a_refresh_that_breaks_the_manager_is_undone_at_once_and_said(tmp_path):
    folder, env, first = refresh_world(tmp_path, bad=True)
    done = subprocess.run(["bash", str(folder / "bootfact/deploy/container/upgrade.sh"), "--refresh"],
                          capture_output=True, text=True, env=env)
    assert done.returncode != 0
    assert "failed and was undone" in done.stderr
    assert f"BOOTFACT_IMAGE={first}\n" in (folder / ".env").read_text(), "back on the image that served"
    said = (tmp_path / "said.log").read_text()
    assert "ALERT: the weekly refresh failed and was undone" in said
    assert "LOG: -t bootfact-refresh -p user.err" in said
    assert not (folder / "previous").exists()


def test_a_refresh_that_serves_is_kept_and_says_nothing(tmp_path):
    folder, env, first = refresh_world(tmp_path, bad=False)
    done = subprocess.run(["bash", str(folder / "bootfact/deploy/container/upgrade.sh"), "--refresh"],
                          capture_output=True, text=True, env=env)
    assert done.returncode == 0, done.stderr
    image = [l for l in (folder / ".env").read_text().splitlines() if l.startswith("BOOTFACT_IMAGE=")][0]
    assert image != f"BOOTFACT_IMAGE={first}" and image.startswith("BOOTFACT_IMAGE=c0ffee000000-")
    assert f"image={first}" in (folder / "previous").read_text(), "--back still knows the image before"
    assert not (tmp_path / "said.log").exists()


def test_a_desk_only_refresh_writes_its_own_way_back_over_an_upgrades(tmp_path):
    """The weekly case: nothing new for the manager, a new desk image. A "previous"
    left by the last upgrade must not stand in for this refresh's: --back would
    undo that upgrade, and the cleanup keep the old desk image, not the one running."""
    folder, env, first = refresh_world(tmp_path, bad=False, desk_build="echo desk-v2-new\n")
    with (folder / ".env").open("a") as f:
        f.write("BOOTFACT_DESK_IMAGE=desk-v2\n")
    (folder / "previous").write_text("version=0ld000000000\nimage=0ld-img\ndesk_image=desk-v1\nrelease_changed=1\n")
    done = subprocess.run(["bash", str(folder / "bootfact/deploy/container/upgrade.sh"), "--refresh"],
                          capture_output=True, text=True, env={**env, "SAME_MANAGER": "1"})
    assert done.returncode == 0, done.stderr
    assert "BOOTFACT_DESK_IMAGE=desk-v2-new\n" in (folder / ".env").read_text()
    previous = (folder / "previous").read_text()
    assert f"image={first}\n" in previous and "desk_image=desk-v2\n" in previous
    assert "release_changed=0\n" in previous, "--back must not undo the earlier upgrade"


def test_a_refresh_that_cannot_build_says_so():
    upgrade = (CONTAINER / "upgrade.sh").read_text()
    assert 'alert "the weekly refresh could not build the manager\'s image"' in upgrade


def agent_files(tmp_path, local=False):
    """site.yaml as install-agent.sh writes it (yaml.safe_dump: an empty share is ''),
    and an fstab with the share's line, or the local disk's."""
    site = tmp_path / "site.yaml"
    storage = ({"nas": "", "mount": "/srv/backups", "root": "/srv/backups"} if local else
               {"nas": "nas.example:/backups/docker", "mount": "/mnt/bootfact-docker", "root": "/mnt/bootfact-docker"})
    site.write_text(yaml.safe_dump({"site": "SITE-A", "hypervisor": "docker", "storage": storage,
                                    "docker": {"keep": 2}}, sort_keys=False))
    assert "nas: ''" in site.read_text() or not local
    fstab = tmp_path / "fstab"
    fstab.write_text("/var/lib/sb-backups.img /srv/backups ext4 loop,nofail 0 2\n" if local else
                     "nas.example:/backups/docker /mnt/bootfact-docker nfs vers=4,hard 0 0\n")
    args = tmp_path / "docker-agent.args"
    where = "--local /srv/backups" if local else "--nas nas.example:/backups/docker --mount /mnt/bootfact-docker"
    args.write_text(f"# install-agent.sh settings\n--site SITE-A --user backupagent --manager-from 172.30.77.2 {where}\n")
    return {"PATH": "/usr/bin:/bin", "BOOTFACT_SITE_YAML": str(site), "BOOTFACT_AGENT_ARGS": str(args),
            "BOOTFACT_FSTAB": str(fstab)}


def test_removing_the_agent_keeps_the_backups_unless_told_and_says_what_goes(tmp_path):
    script = REPO / "deploy/docker/remove-agent.sh"
    done = subprocess.run(["bash", str(script), "--check"], capture_output=True, text=True, env=agent_files(tmp_path))
    assert done.returncode == 0, done.stderr
    assert "site SITE-A (account backupagent)" in done.stdout
    assert "Kept: the backups in /mnt/bootfact-docker" in done.stdout
    assert "fstab     the line for nas.example:/backups/docker" in done.stdout
    assert "check only: nothing changed." in done.stdout
    told = subprocess.run(["bash", str(script), "--check", "--delete-backups"], capture_output=True, text=True,
                          env=agent_files(tmp_path))
    assert "BACKUPS   everything under /mnt/bootfact-docker - every backup of SITE-A" in told.stdout
    (tmp_path / "l").mkdir()
    local = subprocess.run(["bash", str(script), "--check"], capture_output=True, text=True,
                           env=agent_files(tmp_path / "l", local=True))
    # The bug the first real host showed: '' read as a share, the local disk unmounted.
    assert "fstab" not in local.stdout, "a --local disk is the user's own: its mount is left alone"
    assert "Kept: the backups in /srv/backups" in local.stdout and "''" not in local.stdout
    text = script.read_text()
    assert "yaml.safe_load" in text and 'if [ -n "$NFS_LINE" ]; then' in text


def test_deleting_backups_or_the_managers_data_waits_for_a_typed_answer(tmp_path):
    stubs = tmp_path / "bin"
    stubs.mkdir()
    calls = tmp_path / "calls"
    for name in ("systemctl", "docker", "userdel", "umount", "rm", "find", "crontab"):
        (stubs / name).write_text(f'#!/bin/sh\necho "{name} $*" >> "{calls}"\n')
        (stubs / name).chmod(0o755)
    (stubs / "id").write_text("#!/bin/sh\necho 0\n")
    (stubs / "id").chmod(0o755)
    env = agent_files(tmp_path) | {"PATH": f"{stubs}:/usr/bin:/bin"}
    agent = subprocess.run(["bash", str(REPO / "deploy/docker/remove-agent.sh"), "--delete-backups"],
                           input="SITE-B\n", capture_output=True, text=True, env=env)
    assert agent.returncode != 0 and "not confirmed: nothing removed" in agent.stderr
    folder = tmp_path / "bootfact-docker"
    (folder / "bootfact/deploy/container").mkdir(parents=True)
    import shutil
    shutil.copy2(CONTAINER / "remove.sh", folder / "bootfact/deploy/container/remove.sh")
    (folder / "compose.yaml").write_text("name: bootfact\n")
    manager = subprocess.run(["bash", str(folder / "bootfact/deploy/container/remove.sh"), "--delete-data"],
                             input="yes\n", capture_output=True, text=True, env=env)
    assert manager.returncode != 0 and "not confirmed: nothing removed" in manager.stderr
    assert not calls.exists(), "nothing was run before the answer"
    assert folder.exists()


def test_removing_the_manager_backs_up_first_and_keeps_its_data_unless_told():
    remove = (CONTAINER / "remove.sh").read_text()
    assert remove.index('bash "$HERE/backup.sh" --dir "$DIR" --to /root') < remove.index("compose down")
    assert "the last backup failed: nothing removed" in remove
    deleting = remove[remove.index('if [ "$DELETE_DATA" -eq 1 ]; then\n  say "the images'):]
    assert 'rm -rf "$DIR"' in deleting and "docker rmi" in deleting
    assert remove.count('rm -rf "$DIR"') == 1 and "compose down --volumes" in remove
    for refresh in ("bootfact-refresh.timer", "/etc/cron.d/bootfact-refresh", "# bootfact-refresh"):
        assert refresh in remove, refresh


def test_no_address_handed_out_on_its_own_can_be_the_managers():
    """The database, started first, took the manager's fixed address (the first real run)."""
    import ipaddress
    compose = yaml.safe_load((CONTAINER / "compose.yaml").read_text())
    ipam = compose["networks"]["bootfact"]["ipam"]["config"][0]
    default = lambda value: value.split(":-", 1)[1].rstrip("}")
    manager = ipaddress.ip_address(default(compose["services"]["manager"]["networks"]["bootfact"]["ipv4_address"]))
    dynamic = ipaddress.ip_network(default(ipam["ip_range"]))
    assert manager in ipaddress.ip_network(default(ipam["subnet"])) and manager not in dynamic
    assert "remove.sh --delete-data --no-backup, then this again" in (CONTAINER / "install.sh").read_text()


def test_a_refresh_with_nothing_new_keeps_the_image_and_ends_well(tmp_path):
    """The rebuilt image is the running one (a quiet week): no 'previous' is written,
    and the clean-up after must not trip over its absence (status 2 on a real host)."""
    folder, env, first = refresh_world(tmp_path, bad=False)
    done = subprocess.run(["bash", str(folder / "bootfact/deploy/container/upgrade.sh"), "--refresh"],
                          capture_output=True, text=True, env=env | {"SAME": "1"})
    assert done.returncode == 0, done.stderr
    assert "Nothing new in the OS since" in done.stdout and f"The manager runs {first}." in done.stdout
    assert f"BOOTFACT_IMAGE={first}\n" in (folder / ".env").read_text()
    assert not (folder / "previous").exists()


def test_a_backup_carries_the_image_and_a_restore_of_the_same_release_needs_no_build():
    """A restore that rebuilt waited ten minutes on a stalled package mirror (the first
    real host): the image travels in the backup, and is loaded when it fits."""
    backup = (CONTAINER / "backup.sh").read_text()
    assert 'docker save "bootfact-manager:$IMAGE" | gzip -1 > "$WORK/image.tar.gz"' in backup
    assert "--no-image) WITH_IMAGE=0" in backup and "image=%s" in backup
    restore = (CONTAINER / "restore.sh").read_text()
    loaded = restore.index("docker load -q")
    assert restore.index('= "$VERSION" ]') < loaded < restore.index("build-image.sh")
    assert 'if [ -z "$IMAGE" ]; then' in restore, "a backup without an image, or for another release, is built"


def test_docker_waits_for_the_supervisors_to_stop_what_they_hold():
    """Ultrareview 2026-12-03: no stop_grace_period, so Docker killed both supervisors
    after 10 s - the API mid-job, the desk's vmbackup-release before it closed anything."""
    import ast

    def grace(compose: str, service: str) -> int:
        value = yaml.safe_load((CONTAINER / compose).read_text())["services"][service]["stop_grace_period"]
        assert str(value).endswith("s"), value
        return int(str(value)[:-1])

    def services(script: str) -> list:
        tree = ast.parse((CONTAINER / script).read_text())
        node = next(n for n in tree.body if isinstance(n, ast.Assign) and n.targets[0].id == "SERVICES")
        return [e.elts[0].value for e in node.value.elts]

    supervise = (CONTAINER / "supervise.py").read_text()
    assert "timeout=60 if service.name == \"api\" else 15" in supervise
    assert grace("compose.yaml", "manager") > 60 + 15 * (len(services("supervise.py")) - 1)
    desk = (CONTAINER / "desk-supervise.py").read_text()
    assert 'vmbackup-release"], check=False, timeout=120)' in desk and "proc.wait(timeout=15)" in desk
    for compose in ("compose.desk.yaml", "compose.desk-remote.yaml"):
        assert grace(compose, "desk") > 120 + 15 * len(services("desk-supervise.py")), compose
