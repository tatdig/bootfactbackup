"""The Operator Desktop for a Docker site, as a container (the project's design notes, step 6d).

Containerfile.desk builds it with systemd as its first process, so the desk's own
units and timers are a desk VM's; desk-setup.sh runs install-desk.sh --docker at
every start; compose.desk.yaml joins it to the manager's Compose project with the
agent's repository read-only (and nothing beyond Docker's defaults: no capability,
no device, the default AppArmor and seccomp); add-desk.sh puts it
together and tells the manager. These pin what must not drift; the container itself
is proved on a Docker host.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
CONTAINER = REPO / "deploy/container"
ADD_DESK = REPO / "deploy/docker/add-desk.sh"


def test_the_image_runs_the_supervisor_and_carries_what_a_docker_desk_needs():
    text = (CONTAINER / "Containerfile.desk").read_text()
    assert 'CMD ["/usr/bin/python3", "/usr/local/sbin/bootfact-desk-supervise"]' in text
    install = text.split("RUN", 1)[1].split("RUN useradd")[0]
    for package in ("xrdp", "xfce4", "openssh-server", "clamav-freshclam", "osslsigncode", "python3-pil",
                    "iproute2", "zstd"):
        assert package in install, package
    for unwanted in ("systemd", "fuse", "libguestfs", "nbdkit", "qemu-utils"):
        assert unwanted not in install, f"{unwanted}: the desk runs with Docker's defaults"
    assert "rm -f /etc/ssh/ssh_host_*" in text, "no host key built in: every desk makes its own"
    assert "/usr/local/sbin/systemctl" in text and "/usr/local/sbin/systemd-run" in text


def test_the_setup_runs_install_desk_for_docker_with_the_managers_keys_at_every_start():
    setup = (CONTAINER / "desk-setup.sh").read_text()
    assert subprocess.run(["bash", "-n", str(CONTAINER / "desk-setup.sh")]).returncode == 0
    assert "--docker" in setup and "install-desk.sh" in setup
    assert '--manager-from "$BOOTFACT_MANAGER_IP"' in setup
    assert "chpasswd" in setup


def test_the_desk_gets_docker_defaults_and_nothing_added():
    """It reads every backup of the site (decided 2026-11-01): no capability, the default
    AppArmor and seccomp, no device - so no systemd and no FUSE in it."""
    compose = yaml.safe_load((CONTAINER / "compose.desk.yaml").read_text())
    desk = compose["services"]["desk"]
    for key in ("privileged", "cap_add", "devices", "security_opt", "cgroup", "tmpfs", "pid", "ipc", "userns_mode"):
        assert key not in desk, key
    assert desk["labels"]["vmbackup.role"] == "desk", "the Docker agent never offers it as a project"
    repo = next(v for v in desk["volumes"] if v.startswith("${BOOTFACT_DESK_REPO"))
    assert repo.endswith(":ro") and ":/mnt/repo/${BOOTFACT_DESK_SITE" in repo
    assert "./desk:/etc/bootfact-desk:ro" in desk["volumes"]
    assert {"desk-browse:/mnt/browse", "desk-work:/run/vmbackup-scan"} <= set(desk["volumes"]), \
        "unpacked archives go to disk volumes, not to the container's own layer"
    assert desk["networks"]["bootfact"]["ipv4_address"] == "${BOOTFACT_DESK_IP:-172.30.77.3}"
    assert desk["ports"] == ["${BOOTFACT_DESK_SSH_PORT:-2222}:22"], \
        "its SSH alone: every desk is reached through a tunnel key, RDP never published"


def test_add_desk_refuses_without_a_site_and_is_valid_bash():
    assert subprocess.run(["bash", "-n", str(ADD_DESK)]).returncode == 0
    done = subprocess.run(["bash", str(ADD_DESK)], capture_output=True, text=True)
    assert done.returncode == 2 and "--here NAME (or --remote NAME) is required" in done.stderr
    done = subprocess.run(["bash", str(ADD_DESK), "--here", "SITE-A", "--ssh-port", "x"], capture_output=True, text=True)
    assert done.returncode == 2 and "--ssh-port: a port number" in done.stderr


#: The least config.py accepts: add-desk.sh has the manager read what it writes.
MANAGER_CONFIG = ('storage:\n  staging: "/srv/staging"\n  repository: "/srv/repository"\n'
                  'sites:\n  SITE-A:\n    host: "172.30.77.1"\n    user: "backupagent"\n')


def test_the_desk_entry_add_desk_writes_is_one_the_manager_accepts(tmp_path):
    from vmbackup.config import _parse_desks

    program, _remove = _desk_programs()
    config = tmp_path / "config.yaml"
    config.write_text(MANAGER_CONFIG)
    program = program.replace('Path("/etc/vmbackup/config.yaml")', f'Path("{config}")')
    run = lambda *argv: subprocess.run(["python3", "-c", program, *argv], capture_output=True, text=True)
    done = run("SITE-A", "172.30.77.3", "192.0.2.196", "2222")
    assert done.returncode == 0, done.stderr
    desk = _parse_desks(yaml.safe_load(config.read_text())["desks"])["bootfact-desk"]
    assert desk.host == "172.30.77.3" and desk.user == "root" and desk.mounts == {"SITE-A": "SITE-A"}
    assert desk.access_id_file == "/etc/vmbackup/desk-access.key"
    assert (desk.operator_host, desk.operator_port) == ("192.0.2.196", 2222), "where operators' launchers tunnel to"
    assert "already a desk" in run("SITE-A", "172.30.77.3", "192.0.2.196", "2222").stdout, "again: nothing changes"
    moved = run("SITE-A", "172.30.77.3", "192.0.2.200", "2223")
    assert moved.returncode == 0 and "operators reach it at 192.0.2.200:2223" in moved.stdout, moved.stderr
    desk = _parse_desks(yaml.safe_load(config.read_text())["desks"])["bootfact-desk"]
    assert (desk.host, desk.operator_host, desk.operator_port) == ("172.30.77.3", "192.0.2.200", 2223)
    assert config.read_text().count("operator_host") == 1


def test_add_desk_pins_the_desks_host_key_and_waits_for_its_setup():
    text = ADD_DESK.read_text()
    assert "/etc/ssh/ssh_host_ed25519_key.pub" in text and "known_hosts" in text
    assert "cat /run/bootfact-desk/setup" in text
    assert 'set_env COMPOSE_FILE "$DIR/compose.yaml:$DIR/compose.desk.yaml"' in text, \
        "absolute: compose reads a relative COMPOSE_FILE from the shell's directory"
    assert text.index("compose up -d desk") < text.rindex('say "the desk on the manager"')


def test_add_desk_makes_its_password_without_a_pipe_pipefail_ends():
    """tr </dev/urandom | head: head's exit is SIGPIPE to tr, and under set -euo
    pipefail that ended add-desk.sh with 141 on the Docker host (2026-11-01)."""
    text = ADD_DESK.read_text()
    assert "secrets.choice" in text
    assert "</dev/urandom | head" not in text.replace("# Not tr </dev/urandom | head", "")


def test_a_desks_operator_port_must_be_a_port(tmp_path):
    import pytest
    from vmbackup.config import ConfigError, _parse_desks

    base = {"host": "172.30.77.3", "user": "root", "mounts": {"S": "S"}}
    assert _parse_desks({"d": base})["d"].operator_port == 22, "unchanged desks keep port 22"
    with pytest.raises(ConfigError):
        _parse_desks({"d": dict(base, operator_port=70000)})


def _supervisor():
    import importlib.util

    spec = importlib.util.spec_from_file_location("desk_supervise", CONTAINER / "desk-supervise.py")
    module = importlib.util.module_from_spec(spec)
    import sys

    sys.modules["desk_supervise"] = module   # its dataclasses look themselves up there
    spec.loader.exec_module(module)
    return module


def test_the_supervisor_runs_what_systemd_runs_on_a_desk_vm(tmp_path, monkeypatch):
    sup = _supervisor()
    names = [name for name, _ in sup.SERVICES]
    assert names == ["sshd", "xrdp-sesman", "xrdp", "freshclam"]
    assert all("--nodaemon" in argv or "-D" in argv or "--foreground" in argv for _, argv in sup.SERVICES)
    assert ("scan", ["/usr/local/bin/vmbackup-scan", "nightly"], 900, None) in sup.PERIODIC
    env = tmp_path / "desk.env"
    env.write_text('BOOTFACT_MANAGER_IP=172.30.77.2\nDESK_FETCH_KEY="ssh-ed25519 AAAAx"\n# comment\n')
    monkeypatch.setattr(sup, "CONF", env)
    got = sup.desk_env()
    assert got["BOOTFACT_MANAGER_IP"] == "172.30.77.2" and got["DESK_FETCH_KEY"] == "ssh-ed25519 AAAAx"
    import time as _time
    noon = _time.mktime((2026, 11, 1, 12, 0, 0, 0, 0, -1))
    assert sup.seconds_to_next(None, "09:30", noon) == 21.5 * 3600
    assert sup.seconds_to_next(3600, None, noon) == 3600


def test_the_systemctl_stand_in_answers_from_the_supervisors_pid_files(tmp_path):
    shim = (CONTAINER / "desk-systemctl").read_text().replace("R=/run/bootfact-desk", f"R={tmp_path}")
    script = tmp_path / "systemctl"
    script.write_text(shim)
    run = lambda *a: subprocess.run(["bash", str(script), *a], capture_output=True, text=True)
    sleeper = subprocess.Popen(["sleep", "30"])
    try:
        (tmp_path / "xrdp.pid").write_text(f"{sleeper.pid}\n")
        assert run("is-active", "xrdp").stdout.strip() == "active"
        assert run("is-active", "--quiet", "ssh").returncode == 3, "not running: inactive"
        assert run("is-enabled", "clamav-freshclam").stdout.strip() == "enabled"
        assert run("cat", "clamav-daemon.service").returncode != 0, "no unit: vmbackup-scan uses clamscan"
        assert run("enable", "--now", "vmbackup-scan.timer").returncode == 0
        assert run("isolate", "rescue.target").returncode != 0, "anything else is refused by name"
        (tmp_path / "units").mkdir()
        (tmp_path / "units" / "vmbackup-scan-menu.pid").write_text(f"{sleeper.pid}\n")
        assert run("is-active", "--quiet", "vmbackup-scan-menu").returncode == 0
    finally:
        sleeper.kill()
    assert subprocess.run(["bash", "-n", str(CONTAINER / "desk-systemd-run")]).returncode == 0


def test_the_warning_about_unpacking_onto_the_hosts_disk_is_where_people_read():
    """The desk unpacks backups into Docker volumes on the host's own disk (2026-11-01):
    the guide and add-desk.sh say so, with the free space."""
    guide = (REPO / "docs/DOCKER.md").read_text()
    section = guide[guide.index("## 4. The Operator Desktop"):guide.index("## 5. Update it")]
    assert "It unpacks backups onto this host's disk" in section and "/var/lib/docker" in section
    assert "Close backups when you are done" in section
    text = ADD_DESK.read_text()
    assert "DockerRootDir" in text and "onto this host" in text


def _desk_programs():
    """add-desk.sh's two Python programs: the one that adds the desk, the one that removes it."""
    text = ADD_DESK.read_text()
    found, at = [], 0
    while "<<'PY'\n" in text[at:]:
        start = text.index("<<'PY'\n", at) + len("<<'PY'\n")
        end = text.index("\nPY\n", start)
        found.append(text[start:end])
        at = end
    remove = next(p for p in found if "Take bootfact-desk out" in p)
    add = next(p for p in found if "Add the desk to config.yaml" in p)
    return add, remove


def test_removing_the_desk_takes_its_entry_out_and_keeps_the_rest(tmp_path):

    add, remove = _desk_programs()
    config = tmp_path / "config.yaml"
    config.write_text(MANAGER_CONFIG + "journals:\n  enabled: true\n")
    for program in (add, remove):
        program = program.replace('Path("/etc/vmbackup/config.yaml")', f'Path("{config}")')
        args = ["SITE-A", "172.30.77.3", "192.0.2.196", "2222"] if program is not remove else []
        done = subprocess.run(["python3", "-c", program, *args], capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
    left = yaml.safe_load(config.read_text())
    assert "desks" not in left or not left["desks"], config.read_text()
    assert left["sites"]["SITE-A"]["host"] == "172.30.77.1" and left["journals"]["enabled"] is True
    assert "bootfact-desk" not in config.read_text()


def test_remove_is_refused_with_a_site_name_that_is_not_needed_and_data_needs_remove():
    done = subprocess.run(["bash", str(ADD_DESK), "--here", "SITE-A", "--delete-data"], capture_output=True, text=True)
    assert done.returncode == 2 and "--delete-data goes with --remove" in done.stderr
    text = ADD_DESK.read_text()
    block = text[text.index('if [ "$REMOVE" -eq 1 ]; then'):]
    assert "compose rm -s -f desk" in block and "/^COMPOSE_FILE=/d; /^BOOTFACT_DESK_/d" in block
    assert 'if [ "$DELETE_DATA" -eq 1 ]; then' in block, "the volumes go only when asked"


def test_an_upgrade_and_the_refresh_rebuild_the_desk_and_back_returns_it():
    text = (CONTAINER / "upgrade.sh").read_text()
    assert "desk_image=%s" in text, "--back knows the desk's image too"
    assert 'DESK_IMAGE=$(desk_image "$DIR/bootfact.new" "$VERSION")' in text
    assert 'install -m 0644 "$DIR/bootfact/deploy/container/compose.desk.yaml" "$DIR/compose.desk.yaml"' in text
    refresh = text[text.index('if [ "$REFRESH" -eq 1 ]; then'):]
    assert 'desk_image "$DIR/bootfact" "$CURRENT"' in refresh and "bootfact-desk:$old" in refresh
    back = text[text.index('if [ "$BACK" -eq 1 ]; then'):text.index('if [ "$REFRESH" -eq 1 ]; then')]
    assert 'set_env BOOTFACT_DESK_IMAGE "$PREVIOUS_DESK_IMAGE"' in back
    assert subprocess.run(["bash", "-n", str(CONTAINER / "build-desk-image.sh")]).returncode == 0


def test_the_managers_backup_carries_the_desks_host_keys_and_restore_puts_them_back():
    backup = (CONTAINER / "backup.sh").read_text()
    assert "desk-volumes.tgz" in backup and "_desk-ssh:/v/ssh:ro" in backup
    assert "./compose.desk.yaml ./desk" in backup
    restore = (CONTAINER / "restore.sh").read_text()
    assert "build-desk-image.sh" in restore and "desk-volumes.tgz" in restore
    assert 'COMPOSE_FILE=$DIR/compose.yaml:$DIR/compose.desk.yaml' in restore, "this folder's paths"


REMOTE_DESK = ('  desk-DOCKER-B:\n    host: "198.51.100.30"\n    port: 2222\n    user: "root"\n'
               '    mounts:\n      DOCKER-B: "DOCKER-B"\n    access_id_file: "/etc/vmbackup/desk-access.key"\n'
               '    operator_host: "198.51.100.30"\n    operator_port: 2222\n    launcher_port: 13389\n')


def _run_program(program, config, *argv, python="python3", env=None):
    program = program.replace('Path("/etc/vmbackup/config.yaml")', f'Path("{config}")')
    return subprocess.run([python, "-c", program, *argv], capture_output=True, text=True, env=env)


def test_a_remote_desk_registered_first_keeps_its_launcher_port_and_its_operator_address(tmp_path):
    """Ultrareview 2026-12-03: the local desk took 13389 beside a remote desk holding
    it (a config the manager refuses), and moving the local desk's operator address
    deleted every desk's operator lines."""
    from vmbackup.config import _parse_desks

    add, _remove = _desk_programs()
    config = tmp_path / "config.yaml"
    config.write_text(MANAGER_CONFIG + 'desks:\n' + REMOTE_DESK)
    done = _run_program(add, config, "SITE-A", "172.30.77.3", "192.0.2.196", "2222")
    assert done.returncode == 0, done.stderr
    desks = _parse_desks(yaml.safe_load(config.read_text())["desks"])
    assert desks["bootfact-desk"].launcher_port == 13390 and desks["desk-DOCKER-B"].launcher_port == 13389
    moved = _run_program(add, config, "SITE-A", "172.30.77.3", "192.0.2.200", "2223")
    assert moved.returncode == 0, moved.stderr
    desks = _parse_desks(yaml.safe_load(config.read_text())["desks"])
    assert (desks["bootfact-desk"].operator_host, desks["bootfact-desk"].operator_port) == ("192.0.2.200", 2223)
    assert (desks["desk-DOCKER-B"].operator_host, desks["desk-DOCKER-B"].operator_port) == ("198.51.100.30", 2222)
    assert desks["bootfact-desk"].launcher_port == 13390


def test_the_desk_is_not_added_to_a_config_the_manager_would_refuse(tmp_path):
    add, _remove = _desk_programs()
    config = tmp_path / "config.yaml"
    before = 'sites:\n  SITE-A:\n    host: "172.30.77.1"\n'   # no storage: load_config refuses it
    config.write_text(before)
    env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": str(REPO / "backend")}
    done = _run_program(add, config, "SITE-A", "172.30.77.3", "192.0.2.196", "2222", python=sys.executable, env=env)
    assert done.returncode != 0 and "the manager would refuse the new config" in done.stderr, done
    assert config.read_text() == before and not (tmp_path / "config.yaml.new").exists()


def test_removing_the_local_desk_keeps_the_access_key_a_remote_desk_uses(tmp_path):
    _add, remove = _desk_programs()
    key = tmp_path / "desk-access.key"
    remove = remove.replace('Path("/etc/vmbackup/desk-access.key")', f'Path("{key}")')
    config = tmp_path / "config.yaml"
    local = ('  bootfact-desk:\n    host: "172.30.77.3"\n    user: "root"\n    mounts:\n      SITE-A: "SITE-A"\n'
             f'    access_id_file: "{key}"\n')
    for desks, kept in ((local + REMOTE_DESK.replace("/etc/vmbackup/desk-access.key", str(key)), True), (local, False)):
        key.write_text("private\n")
        key.with_name(key.name + ".pub").write_text("public\n")
        config.write_text("desks:\n" + desks)
        done = _run_program(remove, config)
        assert done.returncode == 0, done.stderr
        assert key.exists() == kept and key.with_name(key.name + ".pub").exists() == kept, desks
        assert ("desk-DOCKER-B use it too" in done.stdout) == kept
