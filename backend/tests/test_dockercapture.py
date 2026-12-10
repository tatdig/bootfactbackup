"""Capturing a Docker project on the docker agent (the project's design notes, phase 2).

A fake ``docker`` CLI answers with the shapes the real one does, and a fake
archiver stands in for ``tar | zstd``: what is under test is which files a run
holds, what its manifest says about them, and that verify and retention treat
it like any other run.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from vmbackup import dockercapture, sitejobs
from vmbackup.dockercapture import capture_docker, combined_digest

HYPERV = Path(__file__).resolve().parent.parent.parent / "deploy" / "hyperv"
AGENT_DIR = Path(__file__).resolve().parent.parent.parent / "deploy" / "agent"


def a_container(cid, name, *, project=None, service="", image="gitea/gitea:1.22",
                image_id=None, state="running", mounts=(), working_dir=""):
    labels = {}
    if project:
        labels = {
            "com.docker.compose.project": project,
            "com.docker.compose.project.working_dir": working_dir,
            "com.docker.compose.project.config_files": f"{working_dir}/compose.yaml",
            "com.docker.compose.service": service,
        }
    return {
        "Id": cid, "Name": "/" + name, "Image": image_id or f"sha256:{cid}",
        "Config": {"Image": image, "Labels": labels},
        "State": {"Status": state},
        "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}},
        "Mounts": list(mounts),
    }


class FakeDocker:
    """``docker ps / inspect / volume inspect / image inspect``, from fixed data."""

    def __init__(self, containers, volumes=(), images=()):
        self.containers, self.volumes, self.images = containers, list(volumes), list(images)

    def __call__(self, argv, **kwargs):
        def answer(value):
            return SimpleNamespace(returncode=0, stdout=json.dumps(value), stderr="")

        if argv[:2] == ["docker", "ps"]:
            return SimpleNamespace(returncode=0, stderr="",
                                   stdout="\n".join(c["Id"] for c in self.containers))
        if argv[:3] == ["docker", "volume", "inspect"]:
            return answer([v for v in self.volumes if v["Name"] in argv[3:]])
        if argv[:3] == ["docker", "image", "inspect"]:
            return answer([i for i in self.images if i["Id"] in argv[3:]])
        if argv[:2] == ["docker", "inspect"]:
            wanted = set(argv[2:])
            return answer([c for c in self.containers
                           if c["Id"] in wanted or c["Name"].lstrip("/") in wanted])
        raise AssertionError(argv)


class FakeArchiver:
    """Writes an archive whose bytes say what was archived; ``codes`` sets tar's exit."""

    def __init__(self, codes=None):
        self.calls, self.codes = [], dict(codes or {})

    def __call__(self, producer, out: Path):
        self.calls.append((producer, out.name))
        out.write_bytes(("\0".join(producer)).encode() * 3)
        return self.codes.get(out.name, 0), ""


@pytest.fixture
def host(tmp_path):
    """A compose project with a named volume, a bind mount, the socket, and two images."""
    volume_dir = tmp_path / "docker" / "volumes" / "gitea_data" / "_data"
    volume_dir.mkdir(parents=True)
    (volume_dir / "repo.git").write_text("objects")
    bind = tmp_path / "srv" / "gitea" / "db"
    bind.mkdir(parents=True)
    workdir = tmp_path / "srv" / "gitea"
    (workdir / "compose.yaml").write_text("services: {}\n")
    (workdir / ".env").write_text("DB_PASSWORD=secret\n")
    logs = tmp_path / "srv" / "gitea" / "logs"
    logs.mkdir()

    containers = [
        a_container("a1", "gitea-server-1", project="gitea", service="server",
                    image="gitea/gitea:1.22", image_id="sha256:pulled", working_dir=str(workdir),
                    mounts=[{"Type": "volume", "Name": "gitea_data", "Destination": "/data", "RW": True},
                            {"Type": "bind", "Source": "/var/run/docker.sock",
                             "Destination": "/var/run/docker.sock", "RW": False},
                            {"Type": "bind", "Source": str(logs), "Destination": "/logs", "RW": True}]),
        a_container("a2", "gitea-db-1", project="gitea", service="db", image="gitea-db:local",
                    image_id="sha256:built", working_dir=str(workdir),
                    mounts=[{"Type": "bind", "Source": str(bind), "Destination": "/var/lib/mysql", "RW": True}]),
        a_container("b1", "portainer", image="portainer/portainer-ce", image_id="sha256:pulled2"),
    ]
    volumes = [{"Name": "gitea_data", "Mountpoint": str(volume_dir)}]
    images = [
        {"Id": "sha256:pulled", "RepoTags": ["gitea/gitea:1.22"],
         "RepoDigests": ["gitea/gitea@sha256:abc"]},
        {"Id": "sha256:built", "RepoTags": ["gitea-db:local"], "RepoDigests": []},
    ]
    return SimpleNamespace(docker=FakeDocker(containers, volumes, images), root=tmp_path / "share",
                           bind=bind, logs=logs, workdir=workdir)


def capture(host, project="gitea", *, archiver=None, site=None, when=None, keep=None):
    archiver = archiver or FakeArchiver()
    result = capture_docker(project, root=host.root, site_name="ACME-DOCKER", site=site or {},
                            run=host.docker, archiver=archiver, keep=keep,
                            now=when or datetime(2026, 10, 4, 1, 0, tzinfo=timezone.utc))
    return result, archiver


def the_run(host, result, project="gitea"):
    run_dir = host.root / "repository" / project / result["metrics"]["run"]
    return run_dir, json.loads((run_dir / "manifest.json").read_text())


def test_a_project_is_its_definition_its_data_and_its_unregistered_images(host):
    result, archiver = capture(host)

    assert result["state"] == "success", result
    run_dir, manifest = the_run(host, result)
    keys = [d["key"] for d in manifest["disks"]]
    assert keys == ["definition", "volume:gitea_data", f"bind:{host.logs}", f"bind:{host.bind}",
                    "image:gitea-db:local"]
    # Every file named is there, with its own digest; the run's is the digest of those.
    for disk in manifest["disks"]:
        assert (run_dir / disk["image"]).is_file()
        assert len(disk["sha256"]) == 64
    assert manifest["sha256"] == combined_digest(manifest["disks"])
    assert (manifest["hypervisor"], manifest["source"], manifest["consistency"]) == \
        ("docker", "docker", "crash")
    assert manifest["vm"] == "gitea" and manifest["site"] == "ACME-DOCKER"
    assert manifest["hash_kind"] == "file" and manifest["backup_type"] == "full"
    # The socket is never archived; a pulled image is kept by digest, a built one saved.
    producers = [" ".join(p) for p, _ in archiver.calls]
    assert not any("docker.sock" in p for p in producers)
    kept = {i["id"]: i["kept"] for i in manifest["images"]}
    assert kept == {"sha256:pulled": "digest", "sha256:built": "saved"}
    assert ["docker", "save", "gitea-db:local"] in [p for p, _ in archiver.calls]
    # Nothing is left half-made beside the run.
    assert not (host.root / "staging" / "gitea").exists()
    assert manifest["compose_files"] == [str(host.workdir / "compose.yaml"), str(host.workdir / ".env")]


def test_the_definition_holds_the_inspects_and_the_compose_files(host):
    seen = {}

    class Peek(FakeArchiver):
        def __call__(self, producer, out):
            if out.name == "definition.tar.zst":
                tree = Path(producer[producer.index("--directory") + 1])
                seen.update({str(p.relative_to(tree)): p.read_text()
                             for p in tree.rglob("*") if p.is_file()})
            return super().__call__(producer, out)

    result, _ = capture(host, archiver=Peek())
    assert result["state"] == "success"
    assert {"containers/gitea-server-1.json", "containers/gitea-db-1.json",
            "volumes/gitea_data.json", "compose/compose.yaml", "compose/.env",
            "project.json"} <= set(seen)
    assert "DB_PASSWORD=secret" in seen["compose/.env"]


def test_a_mount_the_site_excludes_is_recorded_not_silently_missing(host):
    site = {"docker": {"projects": {"gitea": {"exclude": [str(host.logs)]}}}}
    result, archiver = capture(host, site=site)
    _, manifest = the_run(host, result)
    assert f"bind:{host.logs}" not in [d["key"] for d in manifest["disks"]]
    assert manifest["excluded"] == [{"type": "bind", "source": str(host.logs),
                                     "reason": "excluded by site.yaml"}]


def test_files_changing_while_read_is_a_warning_on_a_crash_consistent_run(host):
    result, _ = capture(host, archiver=FakeArchiver({"volume-gitea_data.tar.zst": 1}))
    assert result["state"] == "success"
    assert "1 warning" in result["evidence"]
    _, manifest = the_run(host, result)
    assert manifest["warnings"] == ["gitea_data: files changed while they were read (crash-consistent)"]
    # A live copy is a note, not a part left out.
    assert manifest["skipped"] == [] and result["metrics"]["skipped"] == []


def test_a_tar_that_fails_fails_the_capture_and_leaves_no_run(host):
    result, _ = capture(host, archiver=FakeArchiver({"volume-gitea_data.tar.zst": 2}))
    assert result["state"] == "failed" and "gitea_data could not be archived" in result["detail"]
    assert list((host.root / "repository" / "gitea").iterdir()) == []
    assert not (host.root / "staging" / "gitea").exists()


def test_an_unchanged_saved_image_is_linked_and_retention_keeps_whole_runs(host):
    first, _ = capture(host, when=datetime(2026, 10, 4, 1, tzinfo=timezone.utc))
    second, archiver = capture(host, when=datetime(2026, 10, 5, 1, tzinfo=timezone.utc))
    old_dir, _ = the_run(host, first)
    new_dir, manifest = the_run(host, second)
    assert ["docker", "save", "gitea-db:local"] not in [p for p, _ in archiver.calls]
    name = "image-gitea-db_local.tar.zst"
    assert os.stat(old_dir / name).st_ino == os.stat(new_dir / name).st_ino
    assert "hard link" in next(i["kept"] for i in manifest["images"] if i["id"] == "sha256:built")

    third, _ = capture(host, when=datetime(2026, 10, 6, 1, tzinfo=timezone.utc), keep=2)
    runs = sorted(p.name for p in (host.root / "repository" / "gitea").iterdir())
    assert runs == sorted([second["metrics"]["run"], third["metrics"]["run"]])
    assert third["metrics"]["pruned"] == [first["metrics"]["run"]]


def test_a_mount_missing_from_the_host_is_a_part_left_out(host):
    """The run succeeds with what is there, and says what is not in it."""
    import shutil

    shutil.rmtree(host.logs)
    result, _ = capture(host)
    assert result["state"] == "success"
    _, manifest = the_run(host, result)
    assert manifest["skipped"] == [f"bind {host.logs}: {host.logs} is not on the host"]
    assert result["metrics"]["skipped"] == manifest["skipped"]
    assert "1 part(s) not in the backup" in result["evidence"]


def test_a_standalone_container_is_its_own_project(host):
    result, _ = capture(host, "portainer")
    _, manifest = the_run(host, result, "portainer")
    assert manifest["kind"] == "container"
    assert [d["key"] for d in manifest["disks"]] == ["definition"]
    assert manifest["warnings"] == ["image portainer/portainer-ce could not be inspected"]
    # An image nobody can describe is not in the backup.
    assert manifest["skipped"] == ["image portainer/portainer-ce could not be inspected"]
    assert result["metrics"]["skipped"] == manifest["skipped"]
    assert "1 part(s) not in the backup" in result["evidence"]


def test_an_unknown_project_names_what_the_host_has(host):
    result, _ = capture(host, "nextcloud")
    assert result["state"] == "failed"
    assert "no project or container named 'nextcloud'" in result["detail"]
    assert "gitea, portainer" in result["detail"]


def test_keep_comes_from_the_project_then_the_site_then_two():
    site = {"docker": {"keep": 5, "projects": {"gitea": {"keep": 3}}}}
    assert dockercapture.keep_for(site, "gitea") == 3
    assert dockercapture.keep_for(site, "other") == 5
    assert dockercapture.keep_for({}, "gitea") == 2


def test_a_docker_site_declares_capture_only_with_its_tools(monkeypatch):
    present = {"docker", "tar", "zstd"}
    monkeypatch.setattr(sitejobs.shutil, "which", lambda tool: tool if tool in present else None)
    site = {"hypervisor": "docker"}
    assert "capture" in sitejobs.job_kinds_for("docker", site=site)
    assert "capture" not in sitejobs.job_kinds_for("docker")  # no declaration, no claim
    # The restore check (vmbackup.dockerrestore) is a restore started in isolation.
    assert "bootcheck" in sitejobs.job_kinds_for("docker", site=site)
    # A ready Docker agent brings a project back beside the running one (vmbackup.dockerrestore).
    assert "restore" in sitejobs.job_kinds_for("docker", site=site)
    assert "restore" not in sitejobs.job_kinds_for("docker")

    present.discard("zstd")
    ready, reason = sitejobs.capture_readiness(site)
    assert not ready and reason.startswith("zstd is not installed")
    assert "capture" not in sitejobs.job_kinds_for("docker", site=site)


@pytest.fixture
def jobs_script():
    spec = importlib.util.spec_from_file_location("vmbackup_site_jobs_docker", AGENT_DIR / "site-jobs.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_verify_rereads_every_file_of_a_docker_run(host, jobs_script):
    result, _ = capture(host)
    run_dir, manifest = the_run(host, result)
    args = SimpleNamespace(root=str(host.root))

    good = jobs_script.verify_image("gitea", {}, args)
    assert good["state"] == "success", good
    assert good["metrics"]["files"] == len(manifest["disks"])

    victim = run_dir / "volume-gitea_data.tar.zst"
    victim.write_bytes(victim.read_bytes()[:-1] + b"X")
    bad = jobs_script.verify_image("gitea", {}, args)
    assert bad["state"] == "failed"
    assert "volume-gitea_data.tar.zst: digest" in bad["evidence"]

    (run_dir / "definition.tar.zst").unlink()
    worse = jobs_script.verify_image("gitea", {}, args)
    assert "definition.tar.zst: missing" in worse["evidence"]


def test_the_runner_sends_a_docker_capture_to_the_project_capture(jobs_script, monkeypatch):
    seen = {}
    monkeypatch.setattr(jobs_script, "capture_project",
                        lambda vm, params, args, progress=None: seen.setdefault("vm", vm) and
                        {"state": "success", "evidence": "", "detail": "", "metrics": {}})
    args = SimpleNamespace(hypervisor="docker")
    result = jobs_script.execute({"kind": "capture", "params": {"vm": "gitea"}}, args)
    assert result["state"] == "success" and seen == {"vm": "gitea"}


def test_a_mount_inside_another_is_archived_once_inside_the_outer(host, tmp_path):
    outer = tmp_path / "var" / "data" / "mc0"
    (outer / "mysql").mkdir(parents=True)
    host.docker.containers.append(a_container(
        "c1", "mc0", image="mc:1", image_id="sha256:pulled2",
        mounts=[{"Type": "bind", "Source": str(outer), "Destination": "/data", "RW": True},
                {"Type": "bind", "Source": str(outer / "mysql"), "Destination": "/db", "RW": True}]))
    result, archiver = capture(host, "mc0")
    _, manifest = the_run(host, result, "mc0")
    assert [d["key"] for d in manifest["disks"]] == ["definition", f"bind:{outer}"]
    assert manifest["excluded"] == [{"type": "bind", "source": str(outer / "mysql"),
                                     "reason": f"inside {outer}, archived there"}]


DOCKER_DEPLOY = HYPERV.parent / "docker"
#: This estate's own project settings (the public release has only the neutral default).
ESTATE_PROJECTS = DOCKER_DEPLOY / "estate/projects.yaml"
estate = pytest.mark.skipif(not ESTATE_PROJECTS.exists(), reason="this estate's settings are not in this tree")


def test_the_installer_fences_both_keys_and_the_units_need_the_share():
    installer = (DOCKER_DEPLOY / "install-agent.sh").read_text()
    # Both keys only from the manager, each forced to one thing.
    assert 'from="%s",command="cat /var/lib/vmbackup/report.json"' in installer
    assert 'from="%s",command="/usr/local/bin/vmbackup-agent-jobs-forced"' in installer
    assert "no-pty" in installer
    # A docker: block the operator has is kept across a re-install.
    assert 'docker = old.get("docker")' in installer
    for unit in ("vmbackup-intake.service", "vmbackup-jobs.service"):
        text = (DOCKER_DEPLOY / unit).read_text()
        # The share, through the guard that mounts what site.yaml declares.
        assert "vmbackup-repository-mount.service" in text and "RequiresMountsFor" not in text
    # The capture keeps its own runs; the report pass must not prune them.
    assert "--keep 0" in (DOCKER_DEPLOY / "vmbackup-intake.service").read_text()
    bundle = (DOCKER_DEPLOY / "build-bundle.sh").read_text()
    assert "site-jobs.py" in bundle and "dispatch.key.pub" in bundle


def test_the_job_unit_lets_a_restore_set_setgid_modes():
    """docker-gitlab's restore check failed on 2026-10-28: RestrictSUIDSGID made the
    kernel refuse its volume root's setgid mode (rwxr-sr-x) as tar restored it."""
    lines = [l.strip() for l in (DOCKER_DEPLOY / "vmbackup-jobs.service").read_text().splitlines()]
    assert not any(l.startswith("RestrictSUIDSGID") for l in lines)


@estate
def test_the_seeded_settings_exclude_the_pool_logs():
    import yaml

    settings = yaml.safe_load(ESTATE_PROJECTS.read_text())
    site = {"docker": settings}
    assert dockercapture.project_settings(site, "docker-compose-webapp")["exclude"] == \
        ["docker-compose-webapp_mc_logs"]
    assert dockercapture.keep_for(site, "docker-gitlab") == 2


def test_compose_v1_names_its_files_relative_to_the_project_directory(host):
    for container in host.docker.containers[:2]:
        container["Config"]["Labels"]["com.docker.compose.project.config_files"] = "compose.yaml"
    result, _ = capture(host)
    _, manifest = the_run(host, result)
    assert manifest["compose_files"] == [str(host.workdir / "compose.yaml"), str(host.workdir / ".env")]
    assert manifest["warnings"] == []


# ---------------------------------------------------------------------------
# consistency modes (phase 3)
# ---------------------------------------------------------------------------


class Recording(FakeDocker):
    """FakeDocker that also answers pause/unpause/stop/start and logs everything."""

    def __init__(self, base: FakeDocker, events, fail=()):
        super().__init__(base.containers, base.volumes, base.images)
        self.events, self.fail = events, set(fail)

    def __call__(self, argv, **kwargs):
        if argv[:2] in (["docker", "pause"], ["docker", "unpause"], ["docker", "stop"], ["docker", "start"]):
            self.events.append(" ".join(a for a in argv[1:] if a not in ("-t", "60")))
            code = 1 if argv[1] in self.fail else 0
            return SimpleNamespace(returncode=code, stdout="", stderr="refused" if code else "")
        return super().__call__(argv, **kwargs)


class LoggingArchiver(FakeArchiver):
    def __init__(self, events, codes=None):
        super().__init__(codes)
        self.events = events

    def __call__(self, producer, out):
        self.events.append(f"archive {out.name}")
        return super().__call__(producer, out)


def with_mode(host, events, settings, *, fail=(), codes=None, project="gitea"):
    site = {"docker": {"projects": {project: settings}}}
    return capture_docker(project, root=host.root, site_name="ACME-DOCKER", site=site,
                          run=Recording(host.docker, events, fail),
                          archiver=LoggingArchiver(events, codes),
                          now=datetime(2026, 10, 5, 2, tzinfo=timezone.utc))


def test_dump_mode_streams_each_dump_into_the_run_before_the_data(host):
    events = []
    settings = {"mode": "dump", "dumps": [
        {"service": "db", "user": "mysql", "command": "exec mariadb-dump --all-databases",
         "file": "all-databases.sql"}]}
    result = with_mode(host, events, settings)
    assert result["state"] == "success", result
    assert "databases dumped" in result["evidence"]
    _, manifest = the_run(host, result)
    assert manifest["consistency"] == "dump" and manifest["mode"] == "dump"
    assert manifest["dumps"] == [{"service": "db", "container": "gitea-db-1",
                                  "file": "dump-all-databases.sql.zst"}]
    assert "dump:db" in [d["key"] for d in manifest["disks"]]
    assert events.index("archive dump-all-databases.sql.zst") < events.index("archive volume-gitea_data.tar.zst")


def test_the_dump_runs_inside_the_container_as_the_configured_user(host):
    events, seen = [], []

    class Peek(LoggingArchiver):
        def __call__(self, producer, out):
            seen.append(producer)
            return super().__call__(producer, out)

    site = {"docker": {"projects": {"gitea": {"mode": "dump", "dumps": [
        {"service": "db", "user": "mysql", "command": "exec mariadb-dump -A", "file": "db.sql"}]}}}}
    capture_docker("gitea", root=host.root, site_name="ACME-DOCKER", site=site,
                   run=Recording(host.docker, events), archiver=Peek(events))
    assert ["docker", "exec", "-u", "mysql", "gitea-db-1", "sh", "-c", "exec mariadb-dump -A"] in seen


def test_a_failed_dump_keeps_the_run_crash_consistent_and_fails_the_job(host):
    events = []
    settings = {"mode": "dump", "dumps": [{"service": "db", "command": "exec pg_dumpall", "file": "db.sql"}]}
    result = with_mode(host, events, settings, codes={"dump-db.sql.zst": 1})
    assert result["state"] == "failed" and "kept crash-consistent" in result["evidence"]
    assert "dump of 'db' failed (exit 1)" in result["detail"]
    _, manifest = the_run(host, result)
    assert manifest["consistency"] == "crash" and manifest["dumps"] == []
    assert [item.split(" (")[0] for item in manifest["skipped"]] == ["dump of 'db' failed"]
    assert not any(d["key"].startswith("dump:") for d in manifest["disks"])


def test_pause_mode_pauses_the_running_containers_only_while_their_data_is_read(host):
    events = []
    result = with_mode(host, events, {"mode": "pause"})
    assert result["state"] == "success" and "paused while read" in result["evidence"]
    pause = events.index("pause gitea-server-1 gitea-db-1")
    unpause = events.index("unpause gitea-server-1 gitea-db-1")
    data = [i for i, e in enumerate(events) if e.startswith("archive volume-") or e.startswith("archive bind-")]
    assert pause < min(data) and max(data) < unpause
    assert events.index("archive definition.tar.zst") < pause  # the definition needs no freeze
    _, manifest = the_run(host, result)
    assert manifest["consistency"] == "pause"
    assert manifest["held"]["how"] == "paused" and manifest["held"]["containers"] == ["gitea-server-1", "gitea-db-1"]
    assert not dockercapture.held_marker(host.root, "gitea").exists()


def test_a_failure_while_paused_still_unpauses(host):
    events = []
    result = with_mode(host, events, {"mode": "pause"}, codes={"volume-gitea_data.tar.zst": 2})
    assert result["state"] == "failed"
    assert events[-1] == "unpause gitea-server-1 gitea-db-1"
    assert not dockercapture.held_marker(host.root, "gitea").exists()


def test_stop_mode_stops_and_starts_again(host):
    events = []
    result = with_mode(host, events, {"mode": "stop"})
    assert result["state"] == "success" and "stopped while read" in result["evidence"]
    stop, start = events.index("stop gitea-server-1 gitea-db-1"), events.index("start gitea-server-1 gitea-db-1")
    data = [i for i, e in enumerate(events) if e.startswith(("archive volume-", "archive bind-"))]
    assert stop < min(data) and max(data) < start
    # Saving a locally built image needs no freeze: it comes after the restart.
    assert events.index("archive image-gitea-db_local.tar.zst") > start


def test_containers_a_crashed_capture_left_paused_are_resumed_by_the_next(host):
    marker = dockercapture.held_marker(host.root, "gitea")
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps({"how": "paused", "containers": ["gitea-server-1"]}))
    events = []
    result = with_mode(host, events, {})
    assert events[0] == "unpause gitea-server-1"
    assert "earlier capture left containers held; they were resumed" in result["evidence"] + result["detail"]
    assert not marker.exists()


def test_an_unknown_mode_is_crash_consistent():
    assert dockercapture.mode_for({"mode": "freeze"}) == "crash"
    assert dockercapture.mode_for({}) == "crash"


@estate
def test_the_seeded_modes_are_the_decided_ones():
    import yaml

    projects = yaml.safe_load(ESTATE_PROJECTS.read_text())["projects"]
    assert {name for name, p in projects.items() if p.get("mode") == "dump"} == \
        {"docker-gitlab", "docker-phpipam", "docker-compose-webapp"}
    assert {name for name, p in projects.items() if p.get("mode") == "pause"} == \
        {"docker-registry", "cpuchain-live", "lucent-live", "nomad-live", "mc0"}
    for name in ("docker-gitlab", "docker-phpipam", "docker-compose-webapp"):
        dumps = projects[name]["dumps"]
        assert dumps and all(d.get("command") and d.get("file") and d.get("service") for d in dumps)
    assert "--reseed-projects" in (DOCKER_DEPLOY / "install-agent.sh").read_text()


# ---------------------------------------------------------------------------
# the host's own files (the rebuild kit)
# ---------------------------------------------------------------------------


def test_host_files_are_listed_only_when_configured(host):
    from vmbackup import inventory

    empty = FakeDocker([], [], [])  # no containers: nothing to size
    plain = inventory.site_inventory("docker", {}, run=empty)
    assert plain["error"] == "" and plain["vms"] == []
    site = {"docker": {"host": {"paths": ["/etc/hosts", "relative/is-ignored"]}}}
    listed = inventory.site_inventory("docker", site, run=empty)
    entry = next(v for v in listed["vms"] if v["name"] == "host-files")
    assert entry["kind"] == "host" and entry["paths"] == ["/etc/hosts"]


def test_host_files_are_one_archive_and_a_missing_path_is_a_warning(host, tmp_path):
    kit = tmp_path / "kit"
    (kit / "docker-cpuchain").mkdir(parents=True)
    (kit / "docker-cpuchain" / "Dockerfile").write_text("FROM debian\n")
    (kit / "docker-tools.sh").write_text("#!/bin/sh\n")
    site = {"docker": {"host": {"paths": [f"{kit}/docker-*", f"{kit}/docker-tools.sh",
                                          f"{kit}/not-there"]}}}
    archiver = FakeArchiver()
    result = capture_docker("host-files", root=host.root, site_name="ACME-DOCKER", site=site,
                            run=host.docker, archiver=archiver)
    assert result["state"] == "success", result
    assert result["metrics"]["paths"] == 2 and "not-there: nothing there" in result["detail"]
    assert result["metrics"]["skipped"] == [f"{kit}/not-there: nothing there"]
    assert "1 path(s) not in the backup" in result["evidence"]
    producer, name = archiver.calls[0]
    assert name == "host-files.tar.zst" and producer[-2:] == [
        f"{kit}/docker-cpuchain".lstrip("/"), f"{kit}/docker-tools.sh".lstrip("/")]
    assert producer[producer.index("--directory") + 1] == "/"
    run_dir = host.root / "repository" / "host-files" / result["metrics"]["run"]
    manifest = json.loads((run_dir / "manifest.json").read_text())
    assert manifest["kind"] == "host" and manifest["disks"][0]["key"] == "host"
    assert manifest["sha256"] == combined_digest(manifest["disks"])


@estate
def test_the_seeded_host_paths_cover_the_rebuild_kit():
    import yaml

    paths = yaml.safe_load(ESTATE_PROJECTS.read_text())["host"]["paths"]
    assert {"/root/docker-*", "/root/Docker-*", "/root/.docker",
            "/etc/NetworkManager/system-connections", "/etc/apt/sources.list.d"} <= set(paths)


def test_the_definition_is_archived_without_sparse_members(tmp_path):
    """Staged on the NAS, a small JSON can look sparse; ratarmount cannot read such members."""
    tree = tmp_path / "definition"
    tree.mkdir()
    assert "--sparse" not in dockercapture._tar_argv(tree, sparse=False)
    assert "--sparse" in dockercapture._tar_argv(tree), "volumes keep their holes"
    assert dockercapture._tar_argv(tree, sparse=False)[-3:] == ["--directory", str(tree), "."]


def test_retention_never_prunes_the_newest_run_with_a_real_dump(host):
    """Dump OK, then two failed dumps with keep=2: the OK run must survive."""
    settings = {"mode": "dump", "keep": 2,
                "dumps": [{"service": "db", "command": "exec pg_dumpall", "file": "db.sql"}]}
    site = {"docker": {"projects": {"gitea": settings}}}
    results = []
    for day, codes in ((4, None), (5, {"dump-db.sql.zst": 1}), (6, {"dump-db.sql.zst": 1})):
        results.append(capture_docker("gitea", root=host.root, site_name="ACME-DOCKER", site=site,
                                      run=Recording(host.docker, []), archiver=LoggingArchiver([], codes),
                                      now=datetime(2026, 10, day, 2, tzinfo=timezone.utc)))
    good = results[0]["metrics"]["run"]
    assert results[0]["state"] == "success" and [r["state"] for r in results[1:]] == ["failed", "failed"]
    runs = sorted(p.name for p in (host.root / "repository" / "gitea").iterdir())
    assert good in runs and len(runs) == 3, runs
    # A fourth run with a good dump: the old one is no longer the newest dump, and goes.
    fourth = capture_docker("gitea", root=host.root, site_name="ACME-DOCKER", site=site,
                            run=Recording(host.docker, []), archiver=LoggingArchiver([], None),
                            now=datetime(2026, 10, 7, 2, tzinfo=timezone.utc))
    runs = sorted(p.name for p in (host.root / "repository" / "gitea").iterdir())
    assert good not in runs and fourth["metrics"]["run"] in runs and len(runs) == 2



def test_two_updates_in_one_second_get_different_bundle_files():
    import subprocess as sp

    forced = Path(__file__).resolve().parents[2] / "deploy" / "docker" / "vmbackup-agent-update-forced"
    source = forced.read_text()
    assert 'bundle=$DIR/bundle-$stamp-$nonce.tgz' in source and "/dev/urandom" in source
    assert sp.run(["bash", "-n", str(forced)]).returncode == 0
    nonce = sp.run(["bash", "-c", "od -An -N4 -tx1 /dev/urandom | tr -d ' \\n'"],
                   capture_output=True, text=True).stdout
    assert len(nonce) == 8 and all(c in "0123456789abcdef" for c in nonce)


def test_the_apply_script_takes_only_a_delivered_bundle(tmp_path):
    """realpath + exact name: a glob would also take .../bundle-/../elsewhere.tgz."""
    import subprocess as sp

    apply = Path(__file__).resolve().parents[2] / "deploy" / "docker" / "vmbackup-agent-update-apply"
    updates = tmp_path / "updates"
    (updates / "bundle-").mkdir(parents=True)
    script = tmp_path / "apply"
    script.write_text(apply.read_text().replace("/var/lib/vmbackup/updates", str(updates))
                      .replace("/var/log/vmbackup", str(tmp_path / "log"))
                      .replace("/etc/vmbackup/docker-agent.args", str(tmp_path / "absent.args")))
    good = updates / "bundle-20261009T162126Z-0a1b2c3d.tgz"
    _pack(_bundle_tree(tmp_path, "good"), good)
    outside = tmp_path / "elsewhere.tgz"
    outside.write_bytes(b"x")
    old_style = updates / "bundle-20261009T162126Z.tgz"
    old_style.write_bytes(b"x")
    link = updates / "bundle-20261009T162127Z-0a1b2c3e.tgz"
    link.symlink_to(outside)

    def verdict(arg):
        done = sp.run(["bash", str(script), str(arg)], capture_output=True, text=True)
        return done.returncode, done.stdout + done.stderr

    code, out = verdict(good)
    assert code == 2 and "absent.args is missing" in out, out      # passed every path check
    for bad in (f"{updates}/bundle-/../../elsewhere.tgz", old_style, link, outside):
        code, out = verdict(bad)
        assert code == 2 and "refused" in out and "is missing" not in out, (bad, out)


def test_a_hold_past_the_limit_resumes_the_containers_and_fails_the_run(host):
    """A read that hangs (a NAS gone quiet) must not keep the service paused."""
    import threading

    events, killed = [], []
    released = threading.Event()

    class Hanging(LoggingArchiver):
        def __call__(self, producer, out):
            if out.name.startswith("volume-"):
                self.events.append(f"archive {out.name}")
                # Blocks until the watchdog stops the archiver's processes.
                assert released.wait(10), "the watchdog never stopped the archiver"
                return 137, "killed"
            return super().__call__(producer, out)

    def stop_children():
        killed.append(True)
        released.set()

    site = {"docker": {"projects": {"gitea": {"mode": "pause", "max_hold_seconds": 1}}}}
    result = capture_docker("gitea", root=host.root, site_name="ACME-DOCKER", site=site,
                            run=Recording(host.docker, events), archiver=Hanging(events),
                            now=datetime(2026, 10, 5, 2, tzinfo=timezone.utc), stop_children=stop_children)
    assert result["state"] == "failed" and "longer than the 1s limit" in result["detail"], result
    assert events.count("unpause gitea-server-1 gitea-db-1") == 1, events     # one resume only
    assert killed == [True]
    assert not dockercapture.held_marker(host.root, "gitea").exists()
    assert list((host.root / "repository" / "gitea").iterdir()) == []      # no half run kept


def test_the_hold_limit_comes_from_the_project_then_the_site_then_900():
    site = {"docker": {"max_hold_seconds": 600, "projects": {"a": {"max_hold_seconds": 120}, "b": {}}}}
    assert dockercapture.max_hold_for(site, "a") == 120
    assert dockercapture.max_hold_for(site, "b") == 600
    assert dockercapture.max_hold_for({}, "c") == dockercapture.DEFAULT_MAX_HOLD == 900


def test_stop_children_kills_this_process_s_children():
    import subprocess as sp

    child = sp.Popen(["sleep", "30"])
    try:
        assert child.pid in dockercapture._stop_children()
        assert child.wait(5) == -9
    finally:
        if child.poll() is None:
            child.kill()


def _two_services(condition="service_started"):
    db = a_container("d1", "app-db-1", project="app", service="db", image="postgres:16", working_dir="/srv/app")
    server = a_container("s1", "app-server-1", project="app", service="server", working_dir="/srv/app")
    server["Config"]["Labels"]["com.docker.compose.depends_on"] = f"db:{condition}:false"
    db["State"]["Health"] = {"Status": "healthy"}
    return FakeDocker([server, db])           # listed dependent first, as docker may


def test_stop_mode_stops_dependents_first_and_starts_dependencies_first(tmp_path):
    events = []
    site = {"docker": {"projects": {"app": {"mode": "stop"}}}}
    result = capture_docker("app", root=tmp_path, site_name="ACME-DOCKER", site=site,
                            run=Recording(_two_services(), events), archiver=LoggingArchiver(events),
                            now=datetime(2026, 10, 5, 2, tzinfo=timezone.utc))
    assert result["state"] == "success", result
    held = [e for e in events if e.startswith(("stop", "start"))]
    assert held == ["stop app-server-1", "stop app-db-1", "start app-db-1", "start app-server-1"]


def test_a_service_healthy_dependency_is_waited_for(monkeypatch):
    statuses = iter(["starting", "starting", "healthy"])

    def run(argv, **kwargs):
        if argv[:2] == ["docker", "inspect"]:
            return SimpleNamespace(returncode=0, stderr="",
                                   stdout=json.dumps([{"State": {"Health": {"Status": next(statuses)}}}]))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(dockercapture.time, "sleep", lambda s: None)
    assert dockercapture._wait_healthy(run, "app-db-1") == ""
    containers = [{"name": "app-server-1", "service": "server",
                   "depends_on": [{"service": "db", "condition": "service_healthy"}]},
                  {"name": "app-db-1", "service": "db", "depends_on": []}]
    assert dockercapture._needed_healthy(containers) == ["app-db-1"]
    assert [[c["name"] for c in level] for level in dockercapture._levels(containers)] == \
        [["app-db-1"], ["app-server-1"]]


def test_a_dependency_cycle_or_no_labels_keeps_one_call_as_listed():
    loop = [{"name": "a", "service": "a", "depends_on": [{"service": "b", "condition": "service_started"}]},
            {"name": "b", "service": "b", "depends_on": [{"service": "a", "condition": "service_started"}]}]
    assert [[c["name"] for c in level] for level in dockercapture._levels(loop)] == [["a", "b"]]
    plain = [{"name": "x", "service": "x"}, {"name": "y", "service": "y"}]
    assert [[c["name"] for c in level] for level in dockercapture._levels(plain)] == [["x", "y"]]


def test_a_stale_marker_resumes_in_dependency_order(tmp_path):
    events = []
    marker = dockercapture.held_marker(tmp_path, "app")
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps({"how": "stopped", "containers": ["app-server-1", "app-db-1"],
                                  "levels": [["app-db-1"], ["app-server-1"]], "wait_healthy": []}))
    capture_docker("app", root=tmp_path, site_name="ACME-DOCKER", site={},
                   run=Recording(_two_services(), events), archiver=LoggingArchiver(events),
                   now=datetime(2026, 10, 5, 2, tzinfo=timezone.utc))
    starts = [e for e in events if e.startswith("start")]
    assert starts[:2] == ["start app-db-1", "start app-server-1"]


def _bundle_tree(tmp_path, name, installer="echo installed-by-bundle"):
    import subprocess as sp

    b = tmp_path / name / "docker-agent"
    b.mkdir(parents=True)
    (b / "install-agent.sh").write_text(f"#!/bin/bash\n{installer}\n")
    sp.run("find . -type f ! -name SHA256SUMS ! -name SHA256SUMS.sig | sort | xargs sha256sum > SHA256SUMS",
           shell=True, cwd=b, check=True)
    return b


def _pack(b, out):
    import subprocess as sp

    sp.run(["tar", "czf", str(out), "-C", str(b.parent), "docker-agent"], check=True)


def test_the_apply_script_runs_only_bundles_the_manager_signed(tmp_path):
    """Review item 6: SHA256SUMS in the bundle proves nothing alone; its signature does."""
    import subprocess as sp

    keys = tmp_path / "keys"
    keys.mkdir()
    for k in ("manager", "intruder"):
        sp.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(keys / k)], check=True)
    signers = tmp_path / "allowed_signers"
    signers.write_text('bootfact-update namespaces="bootfact-update" '
                       + " ".join((keys / "manager.pub").read_text().split()[:2]) + "\n")
    updates = tmp_path / "updates"
    updates.mkdir()
    (tmp_path / "agent.args").write_text("--site X\n")
    apply = Path(__file__).resolve().parents[2] / "deploy" / "docker" / "vmbackup-agent-update-apply"
    script = tmp_path / "apply"
    script.write_text(apply.read_text().replace("/var/lib/vmbackup/updates", str(updates))
                      .replace("/var/log/vmbackup", str(tmp_path / "log"))
                      .replace("/etc/vmbackup/docker-agent.args", str(tmp_path / "agent.args"))
                      .replace("/etc/vmbackup/update-allowed-signers", str(signers))
                      .replace("mktemp -d /root/vmbackup-update.XXXXXX", f"mktemp -d {tmp_path}/work.XXXXXX"))

    def sign(b, key):
        sp.run(["ssh-keygen", "-q", "-Y", "sign", "-f", str(keys / key), "-n", "bootfact-update",
                str(b / "SHA256SUMS")], check=True)

    def apply_bundle(b, n):
        bundle = updates / f"bundle-20261009T1700{n:02d}Z-0000000{n}.tgz"
        _pack(b, bundle)
        done = sp.run(["bash", str(script), str(bundle)], capture_output=True, text=True)
        return done.returncode, done.stdout + done.stderr

    good = _bundle_tree(tmp_path, "good")
    sign(good, "manager")
    code, out = apply_bundle(good, 1)
    assert code == 0 and "signature verified" in out and "installed-by-bundle" in out, out

    unsigned = _bundle_tree(tmp_path, "unsigned")
    code, out = apply_bundle(unsigned, 2)
    assert code == 2 and "not signed" in out and "installed-by-bundle" not in out, out

    stranger = _bundle_tree(tmp_path, "stranger")
    sign(stranger, "intruder")
    code, out = apply_bundle(stranger, 3)
    assert code == 2 and "does not verify" in out and "installed-by-bundle" not in out, out

    tampered = _bundle_tree(tmp_path, "tampered")
    sign(tampered, "manager")
    (tampered / "install-agent.sh").write_text("#!/bin/bash\necho owned\n")
    sp.run("find . -type f ! -name SHA256SUMS ! -name SHA256SUMS.sig | sort | xargs sha256sum > SHA256SUMS",
           shell=True, cwd=tampered, check=True)          # sums redone, signature kept
    code, out = apply_bundle(tampered, 4)
    assert code == 2 and "does not verify" in out and "owned" not in out, out

    # An agent not yet pinned takes nothing, its own bundle included: run, it would
    # pin the key it carries, and the manager's genuine bundles would be refused.
    signers.unlink()
    for n, key in ((5, None), (6, "intruder")):
        planted = _bundle_tree(tmp_path, f"unpinned-{n}")
        (planted / "update-signing.key.pub").write_text((keys / "intruder.pub").read_text())
        sp.run("find . -type f ! -name SHA256SUMS ! -name SHA256SUMS.sig | sort | xargs sha256sum > SHA256SUMS",
               shell=True, cwd=planted, check=True)
        if key:
            sign(planted, key)
        code, out = apply_bundle(planted, n)
        assert code == 2 and "is missing" in out and "installed-by-bundle" not in out, out


def test_the_installer_pins_the_signing_key_and_the_builder_signs():
    root = Path(__file__).resolve().parents[2] / "deploy" / "docker"
    install = (root / "install-agent.sh").read_text()
    assert "/etc/vmbackup/update-allowed-signers" in install and "chmod 0444" in install
    build = (root / "build-bundle.sh").read_text()
    assert "ssh-keygen -q -Y sign" in build and "-n bootfact-update" in build
    assert "! -name SHA256SUMS.sig" in build


def test_a_restored_copy_is_not_listed_as_something_the_host_runs():
    """A restore's containers carry vmbackup.restored-from (vmbackup.dockerrestore):
    listed, they would show as a new, unscheduled project (2026-10-27)."""
    from vmbackup.inventory import docker_vms

    running = a_container("aa", "portainer", image="portainer/portainer-ce")
    copy = a_container("bb", "portainer-restoretest2-portainer", image="portainer/portainer-ce", state="created")
    copy["Config"]["Labels"] = {"vmbackup.restored-from": "portainer/20261027T040107Z-1e380c71"}
    listed = docker_vms({}, run=FakeDocker([running, copy]), measure=False)
    assert [entry["name"] for entry in listed] == ["portainer"]


def test_bootfacts_own_manager_is_not_offered_as_a_project():
    """The manager container and its database carry vmbackup.role (deploy/container's
    compose.yaml): offered, a restore check would start a second manager, and
    backup.sh already copies it (seen on the first real Docker host, 2026-10-31)."""
    from vmbackup.inventory import docker_vms

    app = a_container("aa", "pgapp-db-1", image="postgres:16-alpine")
    manager = a_container("bb", "bootfact-manager-1", image="bootfact-manager:abc")
    database = a_container("cc", "bootfact-db-1", image="mariadb:11.4")
    manager["Config"]["Labels"] = {"com.docker.compose.project": "bootfact", "vmbackup.role": "manager"}
    database["Config"]["Labels"] = {"com.docker.compose.project": "bootfact", "vmbackup.role": "manager-database"}
    listed = docker_vms({}, run=FakeDocker([app, manager, database]), measure=False)
    assert [entry["name"] for entry in listed] == ["pgapp-db-1"]
    compose = yaml.safe_load((DOCKER_DEPLOY.parent / "container/compose.yaml").read_text())
    assert {s["labels"]["vmbackup.role"] for s in compose["services"].values()} == {"manager", "manager-database"}


def test_the_default_settings_name_no_project_and_no_path():
    """What a new Docker host is seeded with: nothing of this estate, every mode explained."""
    import yaml

    settings = yaml.safe_load((DOCKER_DEPLOY / "projects.yaml").read_text())
    assert settings == {"keep": 2, "projects": {}, "host": {"paths": []}}
    text = (DOCKER_DEPLOY / "projects.yaml").read_text()
    for mode in ("mode: dump", "mode: pause", "mode: stop", "exclude:"):
        assert mode in text, mode


def test_the_installer_names_no_site_and_takes_a_share_or_a_disk(tmp_path):
    installer = (DOCKER_DEPLOY / "install-agent.sh").read_text()
    head = installer[:installer.index("HERE=")]
    assert "ACME-" not in head and "TrueNAS" not in installer
    assert not re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", head), "an address written in as a default"
    for required in ("--site is required", "--manager-from is required",
                     "--nas HOST:/export or --local PATH is required", "--nas and --local are alternatives",
                     "is not a mount point"):
        assert required in installer, required
    script = tmp_path / "install-agent.sh"
    script.write_text(installer)
    for args, said in ((["--manager-from", "10.0.0.5", "--nas", "n:/x"], "--site is required"),
                       (["--site", "S", "--nas", "n:/x"], "--manager-from is required"),
                       (["--site", "S", "--manager-from", "10.0.0.5"], "--local PATH is required"),
                       (["--site", "S", "--manager-from", "10.0.0.5", "--nas", "n:/x", "--local", "/srv/b"],
                        "alternatives")):
        done = subprocess.run(["bash", str(script), *args], capture_output=True, text=True)
        assert done.returncode == 2 and said in done.stderr, (args, done.stderr)
    # An update re-runs it with what it was installed with: the disk or the share.
    assert 'where="--local $LOCAL"' in installer and 'where="--nas $NAS --mount $MOUNT"' in installer
