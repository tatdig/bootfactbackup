"""Docker restore, step 1: a project's data and images back beside the running one."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from vmbackup import dockerrestore as dr
from vmbackup.digest import file_digest

NOW = datetime(2026, 10, 27, 22, 0, tzinfo=timezone.utc)


def a_run(root: Path, project="docker-phpipam", kind="compose", damage=False) -> Path:
    run_dir = root / "repository" / project / "20261027T040000Z-abcd1234"
    run_dir.mkdir(parents=True)
    files = {"definition.tar.zst": ("definition", {}),
             "volume-docker-phpipam_db.tar.zst": ("volume:docker-phpipam_db",
                                                  {"type": "volume", "source": "docker-phpipam_db",
                                                   "destination": "/var/lib/mysql"}),
             "bind-srv_conf.tar.zst": ("bind:/srv/conf", {"type": "bind", "source": "/srv/conf",
                                                          "path": "/srv/conf", "destination": "/etc/app"}),
             "dump-db.dump.zst": ("dump:db", {}),
             "image-local_app_1.tar.zst": ("image:local/app:1", {"image_id": "sha256:aa"})}
    disks = []
    for name, (key, extra) in files.items():
        (run_dir / name).write_bytes(name.encode() * 10)
        disks.append({"key": key, "image": name, "sha256": file_digest(run_dir / name), **extra})
    if damage:
        (run_dir / "bind-srv_conf.tar.zst").write_bytes(b"rotted")
    (run_dir / "manifest.json").write_text(json.dumps({
        "source": "docker", "vm": project, "kind": kind, "created_utc": "2026-10-27T04:00:00Z",
        "consistency": "dump", "disks": disks,
        "images": [{"id": "sha256:bb", "kept": "digest", "repo_digests": ["mariadb@sha256:" + "c" * 64]},
                   {"id": "sha256:aa", "kept": "saved", "archive": "image-local_app_1.tar.zst"}]}))
    return run_dir


class FakeDocker:
    def __init__(self, existing=(), fail_on=""):
        self.calls, self.volumes, self.existing, self.fail_on = [], set(), set(existing), fail_on

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        line = " ".join(argv)
        code, out = 0, ""
        if argv[:3] == ["docker", "volume", "inspect"] and "--format" not in argv:
            code = 0 if argv[3] in self.existing | self.volumes else 1
        elif argv[:3] == ["docker", "volume", "create"]:
            self.volumes.add(argv[-1])
        elif argv[:3] == ["docker", "volume", "inspect"]:
            out = f"/var/lib/docker/volumes/{argv[-1]}/_data"
        elif argv[:3] == ["docker", "volume", "rm"]:
            self.volumes.discard(argv[3])
        if self.fail_on and self.fail_on in line:
            code = 1
        return subprocess.CompletedProcess(argv, code, out, "boom" if code else "")


def unpacked(log):
    def extractor(archive, destination):
        log.append((archive.name, str(destination)))
        return 0, ""
    return extractor


def test_a_plan_says_everything_and_writes_nothing(tmp_path):
    a_run(tmp_path)
    docker, log = FakeDocker(), []
    result = dr.restore_docker("docker-phpipam", {"plan": True}, root=tmp_path, run=docker,
                               extractor=unpacked(log), restores=tmp_path / "restores", now=NOW)
    assert result["state"] == "success" and result["metrics"]["plan"] is True
    for word in ("as new volume docker-phpipam-restored-20261027t220000z_docker-phpipam_db",
                 "/srv/conf into", "pulled by its digest", "loaded from its archive", "re-read against its digest"):
        assert word in result["detail"], word
    assert not log and not docker.volumes and not (tmp_path / "restores").exists()


def test_a_restore_brings_everything_back_as_new_things_and_maps_it(tmp_path):
    a_run(tmp_path)
    docker, log = FakeDocker(), []
    result = dr.restore_docker("docker-phpipam", {}, root=tmp_path, run=docker,
                               extractor=unpacked(log), restores=tmp_path / "restores", now=NOW)
    assert result["state"] == "success", result
    name = "docker-phpipam-restored-20261027t220000z"
    volume = f"{name}_docker-phpipam_db"
    assert docker.volumes == {volume}
    assert ("volume-docker-phpipam_db.tar.zst", f"/var/lib/docker/volumes/{volume}/_data") in log
    target = tmp_path / "restores" / name
    assert ("bind-srv_conf.tar.zst", str(target / "binds" / "srv_conf")) in log
    assert (target / "dumps" / "dump-db.dump.zst").is_file()
    assert ["docker", "pull", "mariadb@sha256:" + "c" * 64] in docker.calls
    assert any(c[:2] == ["sh", "-c"] and "docker load" in c[2] for c in docker.calls)
    mapped = json.loads((target / "RESTORED.json").read_text())
    assert {m["original"]: m["restored"] for m in mapped["mounts"]} == {
        "docker-phpipam_db": volume, "/srv/conf": str(target / "binds" / "srv_conf")}
    # The running project's own volume and folder are never named in a write.
    assert not any("/srv/conf" in str(dest) and "restores" not in str(dest) for _a, dest in log)
    assert not any(c[:3] == ["docker", "volume", "create"] and c[-1] == "docker-phpipam_db" for c in docker.calls)


def test_what_a_restore_refuses(tmp_path):
    a_run(tmp_path)
    restores = tmp_path / "restores"

    def go(params, **kw):
        return dr.restore_docker("docker-phpipam", params, root=tmp_path, run=kw.get("run", FakeDocker()),
                                 extractor=unpacked([]), restores=restores, now=NOW)

    assert "original's name" in go({"new_vm": "docker-phpipam"})["detail"]
    assert "not a usable project name" in go({"new_vm": "Bad Name"})["detail"]
    assert "has no datastore" in go({"datastore": "ds1"})["detail"]
    assert "next step" in go({"power_on": True})["detail"]
    clash = FakeDocker(existing={"r1_docker-phpipam_db"})
    assert "already exist" in go({"new_vm": "r1"}, run=clash)["detail"]
    (restores / "r2").mkdir(parents=True)
    assert "already exists" in go({"new_vm": "r2"})["detail"]
    assert "no backup of 'nothing'" in dr.restore_docker("nothing", {}, root=tmp_path, run=FakeDocker(),
                                                          restores=restores)["detail"]


def test_a_damaged_archive_stops_the_restore_before_anything_is_made(tmp_path):
    a_run(tmp_path, damage=True)
    docker, log = FakeDocker(), []
    result = dr.restore_docker("docker-phpipam", {}, root=tmp_path, run=docker,
                               extractor=unpacked(log), restores=tmp_path / "restores", now=NOW)
    assert result["state"] == "failed" and "does not match the digest" in result["detail"]
    assert not log and not docker.volumes and not (tmp_path / "restores").exists()


def test_a_restore_that_fails_part_way_removes_what_it_made(tmp_path):
    a_run(tmp_path)
    docker = FakeDocker(fail_on="docker pull")
    result = dr.restore_docker("docker-phpipam", {}, root=tmp_path, run=docker,
                               extractor=unpacked([]), restores=tmp_path / "restores", now=NOW)
    assert result["state"] == "failed" and "could not be pulled" in result["detail"]
    assert "never touched" in result["detail"]
    assert docker.volumes == set(), "the volume it created is removed"
    assert not (tmp_path / "restores" / "docker-phpipam-restored-20261027t220000z").exists()


def test_the_host_files_are_not_a_project_to_restore(tmp_path):
    a_run(tmp_path, project="host-files", kind="host")
    result = dr.restore_docker("host-files", {}, root=tmp_path, run=FakeDocker(), restores=tmp_path / "r")
    assert "Operator Desktop" in result["detail"]


def test_the_real_unpacker_keeps_owners_and_reads_what_the_capture_wrote(tmp_path):
    """Round trip through the capture's own tar and zstd."""
    import shutil

    if not shutil.which("zstd"):
        import pytest

        pytest.skip("zstd is not installed here")
    from vmbackup.dockercapture import _tar_argv, pipe_to_zstd

    data = tmp_path / "data"
    (data / "sub").mkdir(parents=True)
    (data / "sub" / "file.txt").write_text("hello")
    archive = tmp_path / "volume.tar.zst"
    code, _err = pipe_to_zstd(_tar_argv(data), archive)
    assert code == 0
    code, err = dr.extract(archive, tmp_path / "out")
    assert code == 0, err
    assert (tmp_path / "out" / "sub" / "file.txt").read_text() == "hello"


# --- step 2: the containers, recreated from their saved inspect, never started ------------

INSPECT = {
    "Id": "0123456789abcdef", "Name": "/docker-phpipam-db-1",
    "Config": {"Image": "mariadb:10.11", "Hostname": "0123456789ab", "User": "999",
               "Env": ["MYSQL_ROOT_PASSWORD=x", "TZ=UTC"], "Entrypoint": ["docker-entrypoint.sh", "--x"],
               "Cmd": ["mariadbd"], "WorkingDir": "/srv", "ExposedPorts": {"3306/tcp": {}},
               "Labels": {"com.docker.compose.project": "docker-phpipam", "app": "ipam"},
               "Healthcheck": {"Test": ["CMD-SHELL", "mysqladmin ping"], "Interval": 30000000000, "Retries": 3}},
    "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"},
                   "PortBindings": {"3306/tcp": [{"HostIp": "127.0.0.1", "HostPort": ""}],
                                    "80/tcp": [{"HostIp": "", "HostPort": "8080"}]},
                   "CapAdd": ["SYS_NICE"], "Ulimits": [{"Name": "nofile", "Soft": 1024, "Hard": 4096}],
                   "LogConfig": {"Type": "json-file", "Config": {"max-size": "10m"}}, "NetworkMode": "docker-phpipam_default"},
    "Mounts": [{"Type": "volume", "Name": "docker-phpipam_db", "Destination": "/var/lib/mysql", "RW": True},
               {"Type": "bind", "Source": "/srv/conf", "Destination": "/etc/app", "RW": False},
               {"Type": "bind", "Source": "/var/run/docker.sock", "Destination": "/var/run/docker.sock", "RW": True},
               {"Type": "bind", "Source": "/srv/excluded", "Destination": "/cache", "RW": True}],
    "NetworkSettings": {"Networks": {"docker-phpipam_default": {"Aliases": ["db", "0123456789ab"]},
                                     "proxy": {"Aliases": ["db"]}}},
}


def test_a_container_is_rebuilt_from_its_inspect_onto_the_copies():
    argv, extra, notes = dr.create_argv(
        INSPECT, "r-docker-phpipam-db-1", volumes={"docker-phpipam_db": "r_docker-phpipam_db"},
        binds={"/srv/conf": "/var/lib/vmbackup/restores/r/binds/srv_conf"},
        networks={"docker-phpipam_default": "r_docker-phpipam_default", "proxy": "r_proxy"},
        restored_from="docker-phpipam/run1")
    line = " ".join(argv)
    assert argv[:6] == ["docker", "create", "--name", "r-docker-phpipam-db-1", "--restart", "no"]
    assert "--label vmbackup.restart=unless-stopped" in line and "com.docker.compose" not in line
    assert "--env MYSQL_ROOT_PASSWORD=x" in line and "--user 999" in line and "--workdir /srv" in line
    assert "--hostname" not in line, "the auto-generated hostname is not carried"
    assert "--publish 127.0.0.1::3306/tcp" in line and "--publish 8080:80/tcp" in line
    assert "--health-cmd mysqladmin ping" in line and "--health-interval 30000ms" in line
    assert "--cap-add SYS_NICE" in line and "--ulimit nofile=1024:4096" in line and "--log-opt max-size=10m" in line
    assert "type=volume,source=r_docker-phpipam_db,target=/var/lib/mysql" in line
    assert "type=bind,source=/var/lib/vmbackup/restores/r/binds/srv_conf,target=/etc/app,readonly" in line
    assert "type=bind,source=/var/run/docker.sock,target=/var/run/docker.sock" in line, "plumbing as it was"
    assert "docker-phpipam_db," not in line.replace("r_docker-phpipam_db", ""), "never the original volume"
    assert "source=/srv/conf," not in line, "never the original folder"
    assert notes == ["/srv/excluded at /cache is not in the backup: left out"]
    assert "--network r_docker-phpipam_default --network-alias db" in line
    assert extra == [("r_proxy", ["db"])]
    assert "--entrypoint=docker-entrypoint.sh" in line
    assert argv[-4:] == ["--", "mariadb:10.11", "--x", "mariadbd"]


def test_a_restore_recreates_the_containers_stopped_and_cleans_them_up_on_failure(tmp_path):
    a_run(tmp_path)

    def with_definition(log):
        def extractor(archive, destination):
            log.append((archive.name, str(destination)))
            if archive.name == "definition.tar.zst":
                (destination / "containers").mkdir(parents=True)
                (destination / "containers" / "db.json").write_text(json.dumps(INSPECT))
            return 0, ""
        return extractor

    docker = FakeDocker()
    result = dr.restore_docker("docker-phpipam", {"new_vm": "r"}, root=tmp_path, run=docker,
                               extractor=with_definition([]), restores=tmp_path / "restores", now=NOW)
    assert result["state"] == "success", result
    created = [c for c in docker.calls if c[:2] == ["docker", "create"]]
    assert len(created) == 1 and "r-docker-phpipam-db-1" in created[0]
    assert not any(c[:2] == ["docker", "start"] for c in docker.calls), "never started"
    assert ["docker", "network", "create", "--label", "vmbackup.restored-from=docker-phpipam/20261027T040000Z-abcd1234",
            "r_docker-phpipam_default"] in docker.calls
    assert "NOT started" in result["detail"]
    assert "Left out: r-docker-phpipam-db-1: /srv/excluded at /cache is not in the backup" in result["detail"]
    mapped = json.loads((tmp_path / "restores" / "r" / "RESTORED.json").read_text())
    assert mapped["containers"] == ["r-docker-phpipam-db-1"] and "r_proxy" in mapped["networks"]

    failing = FakeDocker(fail_on="network connect")
    result = dr.restore_docker("docker-phpipam", {"new_vm": "r2"}, root=tmp_path, run=failing,
                               extractor=with_definition([]), restores=tmp_path / "restores", now=NOW)
    assert result["state"] == "failed" and "could not join" in result["detail"]
    assert ["docker", "rm", "--force", "r2-docker-phpipam-db-1"] in failing.calls
    assert ["docker", "network", "rm", "r2_docker-phpipam_default"] in failing.calls
    assert not failing.volumes and not (tmp_path / "restores" / "r2").exists()


# --- phase 5: the restore check ----------------------------------------------------------

def test_a_check_is_isolated_no_ports_no_host_plumbing_no_outside_network():
    host_mode = dict(INSPECT, HostConfig=dict(INSPECT["HostConfig"], NetworkMode="host"))
    argv, extra, notes = dr.create_argv(
        host_mode, "c-db", volumes={"docker-phpipam_db": "c_db"}, binds={"/srv/conf": "/r/conf"},
        networks={"host": "c_isolated"}, restored_from="p/r", isolated=True)
    line = " ".join(argv)
    assert "--publish" not in line
    assert "docker.sock" not in line and "the host's /var/run/docker.sock is not given to a check" in notes
    assert "--network c_isolated" in line and "--network host" not in line


HOSTILE = dict(INSPECT, HostConfig=dict(
    INSPECT["HostConfig"], Privileged=True, CapAdd=["SYS_NICE", "SYS_ADMIN"],
    SecurityOpt=["seccomp=unconfined", "no-new-privileges:true"], PidMode="host", IpcMode="host",
    Devices=[{"PathOnHost": "/dev/sda", "PathInContainer": "/dev/sda", "CgroupPermissions": "rwm"}]))


def test_a_check_never_reaches_into_the_host():
    """2c-restore review: a backup's own inspect must not make a check root on the host."""
    argv, _extra, notes = dr.create_argv(
        HOSTILE, "c-db", volumes={}, binds={}, networks={"bridge": "c_isolated", "default": "c_isolated",
                                                         "host": "c_isolated"},
        restored_from="p/r", isolated=True)
    line = " ".join(argv)
    for flag in ("--privileged", "--device", "SYS_ADMIN", "seccomp=unconfined", "--pid", "--ipc"):
        assert flag not in line, flag
    assert "--cap-add SYS_NICE" in line and "--security-opt no-new-privileges:true" in line
    said = next(n for n in notes if n.startswith("a check leaves out"))
    assert "privileged mode" in said and "/dev/sda" in said and "SYS_ADMIN" in said and "PID namespace" in said


def test_a_restore_carries_what_reaches_the_host_but_says_so():
    argv, _extra, notes = dr.create_argv(HOSTILE, "r-db", volumes={}, binds={}, networks={},
                                         restored_from="p/r")
    line = " ".join(argv)
    assert "--privileged" in line and "--device /dev/sda:/dev/sda:rwm" in line and "--pid host" in line
    assert any("look before starting it" in n and "privileged mode" in n for n in notes)


def test_an_image_or_a_mount_target_cannot_read_as_something_else():
    flagged = dict(INSPECT, Config=dict(INSPECT["Config"], Image="--volume=/:/host"))
    with pytest.raises(RuntimeError, match="not an image name"):
        dr.create_argv(flagged, "c-db", volumes={}, binds={}, networks={}, restored_from="p/r")
    injected = dict(INSPECT, Mounts=[
        {"Type": "volume", "Name": "docker-phpipam_db", "Destination": "/data,source=/", "RW": True},
        {"Type": "bind", "Source": "/srv/conf", "Destination": '/etc/app",source=/', "RW": True},
        {"Type": "tmpfs", "Destination": "/run,type=bind,source=/"}])
    argv, _extra, notes = dr.create_argv(
        injected, "c-db", volumes={"docker-phpipam_db": "c_db"}, binds={"/srv/conf": "/r/conf"},
        networks={}, restored_from="p/r")
    assert "--mount" not in argv and "source=/" not in " ".join(argv)
    assert sum("is not a plain path: left out" in n for n in notes) == 3


@pytest.mark.parametrize("change", [{"NetworkMode": "container:abc"}, {"NetworkMode": "none-such"}])
def test_a_check_container_with_no_network_of_its_own_is_on_the_internal_one(change):
    alone = dict(INSPECT, HostConfig=dict(INSPECT["HostConfig"], **change), NetworkSettings={"Networks": {}})
    argv, _extra, _notes = dr.create_argv(
        alone, "c-db", volumes={}, binds={}, networks={"bridge": "c_isolated", "host": "c_isolated"},
        restored_from="p/r", isolated=True)
    assert argv[argv.index("--network") + 1] == "c_isolated"


def test_a_manifest_names_files_inside_its_run_only(tmp_path):
    run_dir = a_run(tmp_path)
    manifest = json.loads((run_dir / "manifest.json").read_text())
    manifest["disks"][0]["image"] = "../../../../etc/hostname"
    (run_dir / "manifest.json").write_text(json.dumps(manifest))
    result = dr.restore_docker("docker-phpipam", {"new_vm": "r", "plan": True}, root=tmp_path, run=FakeDocker(),
                               restores=tmp_path / "restores", now=NOW)
    assert result["metrics"]["status"] == "refused" and "not a file name inside the run" in result["detail"]


class CheckDocker(FakeDocker):
    """The restore's docker, plus start / inspect (states) / exec / run (probe) / logs."""

    def __init__(self, states, exec_ok=True, **kw):
        super().__init__(**kw)
        self.states, self.exec_ok = states, exec_ok

    def __call__(self, argv, **kw):
        if argv[:2] == ["docker", "inspect"]:
            self.calls.append(argv)
            items = [{"Name": "/" + n, "State": {"Status": s[0], "ExitCode": s[1],
                                                  **({"Health": {"Status": s[2]}} if s[2] else {})},
                      "NetworkSettings": {"Networks": {f"{NAME}_isolated": {}}}}
                     for n, s in self.states.items() if n in argv[2:]]
            return subprocess.CompletedProcess(argv, 0, json.dumps(items), "")
        if argv[:2] in (["docker", "exec"], ["docker", "run"]):
            self.calls.append(argv)
            return subprocess.CompletedProcess(argv, 0 if self.exec_ok else 1, "", "" if self.exec_ok else "refused")
        if argv[:2] == ["docker", "logs"]:
            self.calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "ERROR: cannot reach the database\n", "")
        return super().__call__(argv, **kw)


NAME = "check-docker-phpipam-20261027t220000z"
DB = f"{NAME}-docker-phpipam-db-1"


CRON = f"{NAME}-docker-phpipam-cron-1"


def a_check(tmp_path, states, *, health="healthy", checks=None, exec_ok=True, cron="exited", **params):
    run_dir = a_run(tmp_path)
    manifest = json.loads((run_dir / "manifest.json").read_text())
    manifest["containers"] = [{"name": "docker-phpipam-db-1", "service": "db", "state": "running", "health": health},
                              {"name": "docker-phpipam-cron-1", "service": "cron", "state": cron, "health": ""}]
    (run_dir / "manifest.json").write_text(json.dumps(manifest))

    def extractor(archive, destination):
        if archive.name == "definition.tar.zst":
            (destination / "containers").mkdir(parents=True)
            (destination / "containers" / "db.json").write_text(json.dumps(INSPECT))
            (destination / "containers" / "cron.json").write_text(
                json.dumps(dict(INSPECT, Id="fedcba9876543210", Name="/docker-phpipam-cron-1")))
        return 0, ""

    docker = CheckDocker(states, exec_ok=exec_ok)
    ticks = iter(range(0, 10_000, 10))
    result = dr.check_docker("docker-phpipam", params, root=tmp_path, run=docker, extractor=extractor,
                             restores=tmp_path / "restores", now=NOW, checks=checks or {},
                             sleep=lambda _s: None, clock=lambda: next(ticks))
    return result, docker


def test_a_project_with_no_health_check_is_skipped_not_failed(tmp_path):
    """Check the containers with a health check, skip the others (2026-10-28) -
    with none to check, nothing is restored or started, and no verdict is written."""
    result, docker = a_check(tmp_path, {DB: ("running", 0, "")}, health="")
    assert result["state"] == "success" and result["metrics"]["status"] == "skipped"
    assert "skipped: no container of docker-phpipam has a health check (db)" in result["detail"]
    assert "site.yaml" in result["detail"]
    assert not docker.calls, "nothing restored, nothing started"
    assert not (tmp_path / "repository" / "docker-phpipam" / "20261027T040000Z-abcd1234" / "bootcheck.json").exists()


def test_the_report_and_the_check_skip_for_the_same_reason():
    running = {"containers": [{"name": "nohc-web-1", "service": "web", "state": "running", "health": ""}]}
    assert dr.skip_reason("nohc", running, {}).startswith("skipped: no container of nohc has a health check (web)")
    assert dr.skip_reason("nohc", running, {"web": "http://:80/"}) == ""
    assert dr.skip_reason("nohc", {"containers": []}, {}) == (
        "skipped: nothing was running in this project when it was backed up")


def with_definition(run_dir, inspects):
    """Give a run a real definition archive (tar + zstd) holding these inspects."""
    import io
    import shutil
    import tarfile

    if not shutil.which("zstd"):
        pytest.skip("zstd is not installed here")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for inspect in inspects:
            data = json.dumps(inspect).encode()
            member = tarfile.TarInfo(f"./containers/{inspect['Name'].lstrip('/')}.json")
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    archive = run_dir / "definition.tar.zst"
    archive.write_bytes(subprocess.run(["zstd", "-q", "-c"], input=buffer.getvalue(), capture_output=True,
                                       check=True).stdout)
    manifest = json.loads((run_dir / "manifest.json").read_text())
    next(d for d in manifest["disks"] if d["key"] == "definition")["sha256"] = file_digest(archive)
    (run_dir / "manifest.json").write_text(json.dumps(manifest))


PRIVILEGED = dict(INSPECT, HostConfig=dict(INSPECT["HostConfig"], Privileged=True,
                                           Devices=[{"PathOnHost": "/dev/sda", "PathInContainer": "/dev/sda"}]))
CRON_INSPECT = dict(INSPECT, Id="fedcba9876543210", Name="/docker-phpipam-cron-1")


@pytest.mark.parametrize("privileged", ["db", "cron"])
def test_a_project_that_needs_the_host_is_skipped_not_failed(tmp_path, privileged):
    """2026-12-04: a check never gives a container from a backup what reaches into
    the host, so a project whose running containers need it is skipped - before
    anything is restored, and the report says the same - rather than failed."""
    run_dir = tmp_path / "repository" / "docker-phpipam" / "20261027T040000Z-abcd1234"
    db = PRIVILEGED if privileged == "db" else INSPECT
    cron = dict(PRIVILEGED, Id=CRON_INSPECT["Id"], Name=CRON_INSPECT["Name"]) if privileged == "cron" else CRON_INSPECT

    def checked():
        a_run(tmp_path)
        manifest = json.loads((run_dir / "manifest.json").read_text())
        manifest["containers"] = [
            {"name": "docker-phpipam-db-1", "service": "db", "state": "running", "health": "healthy"},
            {"name": "docker-phpipam-cron-1", "service": "cron", "state": "running", "health": ""}]
        (run_dir / "manifest.json").write_text(json.dumps(manifest))
        with_definition(run_dir, [db, cron])
        return manifest

    manifest = checked()
    why = dr.skip_reason("docker-phpipam", manifest, {}, run_dir)
    assert why.startswith(f"skipped: {privileged} (") and "privileged mode" in why and "/dev/sda" in why, why
    assert dr.skip_reason("docker-phpipam", manifest, {}) == "", "without the run, the manifest alone"
    docker = CheckDocker({})
    result = dr.check_docker("docker-phpipam", {}, root=tmp_path, run=docker, restores=tmp_path / "restores",
                             now=NOW)
    assert result["metrics"]["status"] == "skipped" and result["detail"] == why
    assert not docker.calls and not (run_dir / "bootcheck.json").exists()


def test_a_container_not_running_at_backup_time_does_not_skip_the_project(tmp_path):
    run_dir = a_run(tmp_path)
    manifest = json.loads((run_dir / "manifest.json").read_text())
    manifest["containers"] = [
        {"name": "docker-phpipam-db-1", "service": "db", "state": "running", "health": "healthy"},
        {"name": "docker-phpipam-cron-1", "service": "cron", "state": "exited", "health": ""}]
    (run_dir / "manifest.json").write_text(json.dumps(manifest))
    with_definition(run_dir, [INSPECT, dict(PRIVILEGED, Id=CRON_INSPECT["Id"], Name=CRON_INSPECT["Name"])])
    assert dr.skip_reason("docker-phpipam", manifest, {}, run_dir) == ""


def test_containers_without_a_health_check_are_started_but_skipped(tmp_path):
    """The checked container may need the others (a web front needs its database),
    so they run; only the checked one is judged, and the rest are named."""
    result, docker = a_check(tmp_path, {DB: ("running", 0, "healthy"), CRON: ("exited", 1, "")}, cron="running")
    assert result["state"] == "success" and result["metrics"]["status"] == "passed", result
    assert ["docker", "start", CRON] in docker.calls and ["docker", "start", DB] in docker.calls
    assert "skipped (no health check): cron" in result["detail"], "named, and its exit is not judged"
    verdict = json.loads((tmp_path / "repository" / "docker-phpipam" / "20261027T040000Z-abcd1234"
                          / "bootcheck.json").read_text())
    assert verdict["status"] == "passed" and verdict["skipped"] == ["cron"]
    assert [c["name"] for c in verdict["containers"]] == [DB]


def test_the_images_own_health_check_proves_it_and_everything_is_removed(tmp_path):
    result, docker = a_check(tmp_path, {DB: ("running", 0, "healthy")})
    assert result["state"] == "success" and result["metrics"]["status"] == "passed", result
    assert "its image's health check" in result["detail"]
    assert ["docker", "start", DB] in docker.calls
    assert not any(c[:2] == ["docker", "start"] and "cron" in c[2] for c in docker.calls), \
        "a container stopped at backup time is not started"
    assert ["docker", "rm", "--force", DB] in docker.calls and not docker.volumes
    assert not any(c[:4] == ["docker", "network", "create", "--label"] for c in docker.calls), "every network internal"
    verdict = json.loads((tmp_path / "repository" / "docker-phpipam" / "20261027T040000Z-abcd1234"
                          / "bootcheck.json").read_text())
    assert verdict["status"] == "passed" and verdict["containers"][0]["proven_by"] == "its image's health check"


def test_a_site_command_check_proves_a_container_without_its_own(tmp_path):
    result, docker = a_check(tmp_path, {DB: ("running", 0, "")}, health="",
                             checks={"db": "mysqladmin ping -h 127.0.0.1"})
    assert result["metrics"]["status"] == "passed", result
    assert ["docker", "exec", DB, "sh", "-c", "mysqladmin ping -h 127.0.0.1"] in docker.calls


def test_an_http_check_probes_from_its_own_network_for_images_without_a_shell(tmp_path):
    result, docker = a_check(tmp_path, {DB: ("running", 0, "")}, health="",
                             checks={"docker-phpipam-db-1": "http://:9000/api/system/status"})
    assert result["metrics"]["status"] == "passed", result
    probe = next(c for c in docker.calls if c[:2] == ["docker", "run"])
    assert probe[:5] == ["docker", "run", "--rm", "--network", f"{NAME}_isolated"]
    assert probe[-1] == f"http://{DB}:9000/api/system/status" and dr.PROBE_IMAGE in probe


def test_a_check_that_never_succeeds_fails_with_what_it_said(tmp_path):
    result, _ = a_check(tmp_path, {DB: ("running", 0, "")}, health="", checks={"db": "false"},
                        exec_ok=False, timeout_seconds=60)
    assert result["metrics"]["status"] == "failed" and "not proven within 60s" in result["detail"]
    assert "refused" in result["detail"] and "cannot reach the database" in result["detail"]


def test_an_unhealthy_container_fails_and_can_be_kept(tmp_path):
    result, docker = a_check(tmp_path, {DB: ("running", 0, "unhealthy")}, keep_on_failure=True)
    assert result["state"] == "failed" and "unhealthy" in result["detail"]
    assert result["metrics"]["kept"] is True and not any(c[:3] == ["docker", "rm", "--force"] for c in docker.calls)


def test_which_containers_need_proof():
    manifest = {"containers": [{"name": "a", "service": "web", "state": "running", "health": "healthy"},
                               {"name": "b", "service": "db", "state": "running", "health": ""},
                               {"name": "c", "service": "cron", "state": "running", "health": ""},
                               {"name": "d", "service": "job", "state": "exited", "health": ""}]}
    required, missing = dr.checks_for(manifest, {"db": "pg_isready"})
    assert [(r["name"], r["how"]) for r in required] == [("a", "image"), ("b", "pg_isready")]
    assert missing == [{"name": "c", "service": "cron"}]


def test_a_docker_agent_declares_the_check_with_its_capture():
    from vmbackup import sitejobs

    kinds = sitejobs.job_kinds_for("docker", site={"hypervisor": "docker"})
    assert ("bootcheck" in kinds) == ("capture" in kinds)


def test_unhealthy_is_not_final_a_slow_starter_that_turns_healthy_passes(tmp_path):
    """docker-gitlab, 2026-12-01: "unhealthy" while its setup ran, after a pass the day
    before; Docker keeps checking, and the check waits for it up to its time limit."""
    import itertools

    healths = itertools.chain(["unhealthy"] * 5, itertools.repeat("healthy"))

    class Slow(CheckDocker):
        def __call__(self, argv, **kw):
            if argv[:2] == ["docker", "inspect"]:
                self.states = {DB: ("running", 0, next(healths))}
            return super().__call__(argv, **kw)

    run_dir = a_run(tmp_path)
    manifest = json.loads((run_dir / "manifest.json").read_text())
    manifest["containers"] = [{"name": "docker-phpipam-db-1", "service": "db", "state": "running", "health": "healthy"}]
    (run_dir / "manifest.json").write_text(json.dumps(manifest))

    def extractor(archive, destination):
        if archive.name == "definition.tar.zst":
            (destination / "containers").mkdir(parents=True)
            (destination / "containers" / "db.json").write_text(json.dumps(INSPECT))
        return 0, ""

    ticks = iter(range(0, 100_000, 10))
    result = dr.check_docker("docker-phpipam", {}, root=tmp_path, run=Slow({}), extractor=extractor,
                             restores=tmp_path / "restores", now=NOW, sleep=lambda _s: None,
                             clock=lambda: next(ticks))
    assert result["metrics"]["status"] == "passed", result


def test_a_container_still_unhealthy_at_the_limit_fails_and_one_that_exits_fails_at_once(tmp_path):
    assert dr.CHECK_TIMEOUT == 900, "as long as a VM's boot check"
    result, _ = a_check(tmp_path / "a", {DB: ("running", 0, "unhealthy")})
    assert result["state"] == "failed" and "not proven within 900s" in result["detail"] and "unhealthy" in result["detail"]
    result, docker = a_check(tmp_path / "b", {DB: ("exited", 1, "")}, health="healthy")
    assert result["state"] == "failed" and "exited (exit 1)" in result["detail"]
    assert sum(1 for c in docker.calls if c[:2] == ["docker", "inspect"]) == 1, "an exit is not waited out"
