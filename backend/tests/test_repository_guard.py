"""The repository's mount comes from site.yaml, never from a path written into
a unit, so a storage move edits nothing but the declaration."""

from __future__ import annotations

import importlib.util
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
UNITS = ("intake", "jobs", "bootcheck", "schedule")


def test_the_repository_units_require_the_guard_and_name_no_mount():
    for unit in UNITS:
        text = (REPO / f"deploy/systemd/vmbackup-{unit}.service").read_text()
        assert "RequiresMountsFor=" not in text, unit
        # The job runner only wants it: a dead share must not stop the storage move.
        wanted = "Wants" if unit == "jobs" else "Requires"
        assert f"{wanted}=vmbackup-repository-mount.service" in text, unit
        assert "After=vmbackup-repository-mount.service" in text, unit
    assert "Requires=vmbackup-repository-mount.service" not in \
        (REPO / "deploy/systemd/vmbackup-jobs.service").read_text()


def test_the_guard_runs_at_every_start_outside_any_sandbox():
    """It must mount in the machine's namespace (a sandboxed unit's mount stays in
    its own), and must not stay active: restarting an active unit that others
    Require restarts them too - the storage move itself, mid-job."""
    text = (REPO / "deploy/systemd/vmbackup-repository-mount.service").read_text()
    assert "Type=oneshot" in text and "mount-repository" in text
    for setting in ("RemainAfterExit=yes", "ProtectSystem=", "PrivateMounts=", "PrivateTmp="):
        assert setting not in text, setting


def test_an_update_puts_existing_agents_on_the_guard_only_where_a_mount_is_declared():
    install = (REPO / "deploy/agent/agent-update-install.sh").read_text()
    guard = install[install.index("vmbackup-repository-mount.service"):]
    assert "install -m 0644 vmbackup-repository-mount.service /etc/systemd/system/" in guard
    assert "sed -i '/^RequiresMountsFor=/d'" in guard, "an empty RequiresMountsFor= does not clear it"
    assert "mount:" in guard.split("for unit in")[0], "only with a declared mount for the guard to check"
    assert guard.index("50-repository.conf") < install.index("systemctl daemon-reload")
    bundle = (REPO / "deploy/agent/build-agent-update.sh").read_text()
    every = bundle[bundle.index("EVERY=("):bundle.index("OTHERS=(")]
    for unit in ("vmbackup-repository-mount.service", "repository-guard.conf", "repository-guard-jobs.conf"):
        assert f"deploy/systemd/{unit}" in every, unit
    assert "repository-guard-jobs.conf" in guard and "Wants=" in (REPO / "deploy/systemd/repository-guard-jobs.conf").read_text()
    assert "vmbackup-repository-mount.service" in (REPO / "deploy/kvm/agent-firstboot.sh").read_text()


def test_the_intake_follows_the_declared_root_over_a_stale_argument(tmp_path, capsys):
    spec = importlib.util.spec_from_file_location("site_intake_e24", REPO / "deploy/agent/site-intake.py")
    intake = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(intake)
    config = tmp_path / "site.yaml"
    config.write_text('storage:\n  nas: "n:/b"\n  mount: "/mnt/new"\n  root: "/mnt/new/vmbackup"\n')
    assert intake.effective_root("/mnt/msshare/vmbackup", config) == Path("/mnt/new/vmbackup")
    assert "is not the declared repository" in capsys.readouterr().err
    assert intake.effective_root("/mnt/x", tmp_path / "none.yaml") == Path("/mnt/x")


def test_the_intake_does_nothing_without_its_share(tmp_path, monkeypatch, capsys):
    """Before anything is created under the root: it used to mkdir the root, which on
    an absent share made a repository on the machine's own disk."""
    spec = importlib.util.spec_from_file_location("site_intake_e24b", REPO / "deploy/agent/site-intake.py")
    intake = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(intake)
    config = tmp_path / "site.yaml"
    root = tmp_path / "share" / "vmbackup"
    config.write_text(f'storage:\n  nas: "n:/b"\n  mount: "{tmp_path / "share"}"\n  root: "{root}"\n')
    monkeypatch.setattr(intake, "use_package", lambda *_a, **_k: None)
    code = intake.main(["--incoming", str(tmp_path / "in"), "--schedule-config", str(config),
                        "--root", str(root), "--report-file", str(tmp_path / "report.json")])
    assert code == 1 and "is not mounted" in capsys.readouterr().err
    assert not root.exists() and not (tmp_path / "in").exists()


def test_the_docker_units_require_the_guard_and_name_no_mount():
    for unit in ("intake", "jobs", "scrub"):
        text = (REPO / f"deploy/docker/vmbackup-{unit}.service").read_text()
        assert "RequiresMountsFor=" not in text and "@MOUNT@" not in text, unit
        wanted = "Wants" if unit == "jobs" else "Requires"
        assert f"{wanted}=vmbackup-repository-mount.service" in text, unit
    for unit in ("jobs", "scrub"):
        assert "--root" not in (REPO / f"deploy/docker/vmbackup-{unit}.service").read_text(), \
            "an explicit --root beats site.yaml in site-jobs.py: the runner must read the declaration"
    install = (REPO / "deploy/docker/install-agent.sh").read_text()
    assert "install -m 0644 vmbackup-repository-mount.service /etc/systemd/system/" in install
    bundle = (REPO / "deploy/docker/build-bundle.sh").read_text()
    assert bundle.count("vmbackup-repository-mount.service") == 2


def test_a_docker_update_keeps_the_storage_a_move_switched(tmp_path):
    """An update re-runs install-agent.sh with the settings it was installed with; the
    storage block of site.yaml - which a storage job switches - must win over them."""
    import re
    import subprocess

    install = (REPO / "deploy/docker/install-agent.sh").read_text()
    block = install[install.index("# Where the repository is, once there is a site.yaml"):
                    install.index("# The repository is the share's root")]
    site = tmp_path / "site.yaml"
    script = block.replace("/etc/vmbackup/site.yaml", str(site))
    probe = ('NAS=198.51.100.55:/mnt/tank/vmbackup-docker\nMOUNT=/mnt/vmbackup-docker\n'
             + script + '\necho "RESULT $NAS $MOUNT"\n')
    site.write_text('site: ACME-DOCKER\nstorage:\n  nas: "10.0.0.9:/mnt/new"\n  mount: "/mnt/new-docker/"\n  root: "/mnt/new-docker"\n')
    out = subprocess.run(["bash", "-c", probe], capture_output=True, text=True)
    assert "RESULT 10.0.0.9:/mnt/new /mnt/new-docker" in out.stdout, out
    assert "keeping 10.0.0.9:/mnt/new at /mnt/new-docker from site.yaml" in out.stdout
    # Installed with --local, moved to a share by a storage job since (ultrareview
    # 2026-12-03): the saved --local must not put the backups back on the old disk.
    local = ('LOCAL=/mnt/disk\nNAS=""\nMOUNT=/mnt/disk\n' + script
             + '\necho "RESULT $NAS $MOUNT local=$LOCAL"\n')
    out = subprocess.run(["bash", "-c", local], capture_output=True, text=True)
    assert "RESULT 10.0.0.9:/mnt/new /mnt/new-docker local=\n" in out.stdout, out
    assert "given --local /mnt/disk" in out.stdout
    site.write_text('site: ACME-DOCKER\nstorage:\n  nas: ""\n  mount: "/mnt/disk"\n  root: "/mnt/disk"\n')
    out = subprocess.run(["bash", "-c", local], capture_output=True, text=True)
    assert "RESULT  /mnt/disk local=/mnt/disk\n" in out.stdout, "still on its own disk: --local stands"
    site.write_text("site: ACME-DOCKER\n")
    out = subprocess.run(["bash", "-c", probe], capture_output=True, text=True)
    assert "RESULT 198.51.100.55:/mnt/tank/vmbackup-docker /mnt/vmbackup-docker" in out.stdout, \
        "no storage declared yet (a first install): the given settings"
    assert re.search(r"^ROOT=\$MOUNT$", install, re.M)


def test_the_intake_prunes_to_the_number_the_report_promises(tmp_path):
    """Review 2026-10-27: the report said vmware.keep_chains, the prune used --keep 2."""
    spec = importlib.util.spec_from_file_location("site_intake_keep", REPO / "deploy/agent/site-intake.py")
    intake = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(intake)
    site = tmp_path / "site.yaml"
    site.write_text("hypervisor: vmware\nvmware:\n  keep_chains: 4\n")
    assert intake.pruning_keep(2, "vmware", site) == 4
    assert intake._retention_default("vmware", {"vmware": {"keep_chains": 4}}) == 4
    site.write_text("hypervisor: vmware\nvmware:\n  host: vc\n")
    assert intake.pruning_keep(3, "vmware", site) == 3, "no number in the file: the unit's"
    assert intake.pruning_keep(2, "hyperv", tmp_path / "none.yaml") == 2
