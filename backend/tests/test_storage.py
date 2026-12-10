"""Choosing where backups are stored.

The three modes exist because there are three ways an operator has a share
available, and they are *not* interchangeable: the appliance mounts two of them
and must not mount the third, and a path that is not a mount point is the
difference between writing to a 5 TB share and filling the appliance's own disk
while reporting success. Most of what is here pins that distinction down.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from vmbackup import storage
from vmbackup.config import load_config
from vmbackup.db import Database
from vmbackup.errors import (
    BadRequestError,
    ConflictError,
    UnavailableError,
)


# ---------------------------------------------------------------------------
# parsing and validation
# ---------------------------------------------------------------------------


def test_an_nfs_location_is_split_into_server_and_export():
    assert storage.parse_nfs_uri("10.20.30.2:/lab_storage") == (
        "10.20.30.2",
        "/lab_storage",
    )
    assert storage.parse_nfs_uri("nfs://nas.local/backups") == (
        "nas.local",
        "/backups",
    )


def test_a_location_without_a_colon_is_refused():
    with pytest.raises(BadRequestError, match="server:/export"):
        storage.parse_nfs_uri("/just/a/path")


@pytest.mark.parametrize("value", ["bad host", "-leading", "", "host;semi"])
def test_an_unusable_server_is_refused(value):
    with pytest.raises(BadRequestError):
        storage.validate_server(value)


@pytest.mark.parametrize(
    "value",
    ["relative/path", "/with space", "/a/../b", "/colon:inside", ""],
)
def test_an_unusable_export_is_refused(value):
    with pytest.raises(BadRequestError):
        storage.validate_export(value)


def test_a_trailing_slash_on_an_export_is_normalised():
    assert storage.validate_export("/backups/") == "/backups"


def test_extra_mount_options_are_checked_before_they_reach_mount():
    assert storage.validate_nfs_options("vers=3,rsize=65536") == "vers=3,rsize=65536"
    assert storage.validate_nfs_options("") == ""
    with pytest.raises(BadRequestError, match="mount option"):
        storage.validate_nfs_options("vers=3; rm -rf /")


def test_the_mount_point_name_is_filesystem_safe():
    assert storage.slug_for("lab_storage") == "lab_storage"
    assert storage.slug_for("10.20.30.2:/lab storage") == "10.20.30.2-lab-storage"
    assert storage.slug_for("///") == "target"


# ---------------------------------------------------------------------------
# building a target
# ---------------------------------------------------------------------------


def build_config(config_path: Path, **overrides):
    config = load_config(str(config_path))
    # Never the real /mnt: these tests mount nothing, and a test that creates
    # directories outside its own tmp_path is a test that vandalises the host.
    overrides.setdefault("mount_root", str(config_path.parent / "mnt"))
    if overrides:
        from dataclasses import replace

        config = replace(config, storage=replace(config.storage, **overrides))
    return config


def test_an_nfs_target_is_mounted_under_the_mount_root(config_path: Path):
    config = build_config(config_path)

    target = storage.build_target(config, mode="nfs", uri="10.0.0.5:/backups")

    assert target.mode == "nfs"
    assert target.server == "10.0.0.5"
    assert target.export == "/backups"
    assert target.mount_point == str(
        Path(config.storage.mount_root) / "10.0.0.5-backups"
    )
    assert target.repository == str(Path(target.mount_point) / "repository")
    assert target.appliance_mounted is True


def test_a_path_target_is_used_exactly_as_given(config_path: Path, monkeypatch):
    config = build_config(config_path)
    monkeypatch.setattr(storage.os.path, "ismount", lambda path: True)

    target = storage.build_target(config, mode="path", path="/mnt/backup")

    assert target.mode == "path"
    assert target.mount_point == "/mnt/backup"
    assert target.repository == "/mnt/backup/repository"
    assert target.appliance_mounted is False, "we did not mount it, so we must not unmount it"


def test_a_directory_that_is_not_a_mount_point_is_refused(
    config_path: Path, monkeypatch
):
    """The failure this prevents is writing to the appliance's own disk."""
    config = build_config(config_path)
    monkeypatch.setattr(storage.os.path, "ismount", lambda path: False)

    with pytest.raises(BadRequestError, match="storage.repository"):
        storage.build_target(config, mode="path", path="/backup-local/repository")


def test_a_relative_path_target_is_refused(config_path: Path):
    config = build_config(config_path)

    with pytest.raises(BadRequestError, match="absolute"):
        storage.build_target(config, mode="path", path="relative/dir")


def test_an_unknown_mode_is_refused(config_path: Path):
    config = build_config(config_path)

    with pytest.raises(BadRequestError, match="Unknown storage mode"):
        storage.build_target(config, mode="ftp", path="/x")


# ---------------------------------------------------------------------------
# mounting
# ---------------------------------------------------------------------------


def target_for(config, name: str = "lab_storage") -> storage.StorageTarget:
    mount_point = Path(config.storage.mount_root) / name
    return storage.StorageTarget(
        mode="datastore",
        datastore=name,
        server="10.20.30.2",
        export="/" + name,
        mount_point=str(mount_point),
        repository=str(mount_point / "repository"),
        appliance_mounted=True,
    )


def test_mount_builds_an_argument_list_and_never_a_shell(config_path: Path, monkeypatch):
    config = build_config(config_path, nfs_options="vers=3")
    target = target_for(config)
    Path(target.mount_point).mkdir(parents=True)

    monkeypatch.setattr(storage, "host_mount_prefix", lambda: [])
    monkeypatch.setattr(storage.shutil, "which", lambda name: "/usr/bin/mount")
    calls = []
    state = {"mounted": False}

    def fake_run(command, **kwargs):
        calls.append(command)
        state["mounted"] = True
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(storage.subprocess, "run", fake_run)
    # Not mounted before, mounted after: that is what makes mount() actually run
    # the command rather than deciding there is nothing to do.
    monkeypatch.setattr(storage.os.path, "ismount", lambda path: state["mounted"])

    storage.mount(config, target)

    assert calls == [
        [
            "mount",
            "-t",
            "nfs",
            "-o",
            "rw,nolock,vers=3",
            "10.20.30.2:/lab_storage",
            target.mount_point,
        ]
    ]


class RecordingLogger:
    """A LoggerLike that keeps what it was told, so a warning can be asserted."""

    def __init__(self):
        self.warnings = []

    def debug(self, message):
        pass

    def info(self, message):
        pass

    def warning(self, message):
        self.warnings.append(message)

    def error(self, message):
        pass


def mount_with(config, monkeypatch):
    """Run storage.mount() against a fake `mount`, returning (logger, calls)."""
    target = target_for(config)
    Path(target.mount_point).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "host_mount_prefix", lambda: [])
    monkeypatch.setattr(storage.shutil, "which", lambda name: "/usr/bin/mount")
    calls = []
    state = {"mounted": False}

    def fake_run(command, **kwargs):
        calls.append(command)
        state["mounted"] = True
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(storage.subprocess, "run", fake_run)
    monkeypatch.setattr(storage.os.path, "ismount", lambda path: state["mounted"])
    logger = RecordingLogger()
    storage.mount(config, target, log=logger)
    return logger, calls


def test_mounting_at_a_version_with_a_measured_read_fault_warns(
    config_path: Path, monkeypatch
):
    """vers=4.1 is a property of the server, but it has a measured fault here.

    Measured 2026-09-24: `qemu-img convert` failed every time on 4.1 and succeeded
    cold on 4.2 for the same file. The operator is told where the mount is
    attempted, not only in a document — and the mount is still attempted, because
    a server that answers only 4.1 leaves no choice.
    """
    config = build_config(config_path, nfs_options="vers=4.1")

    logger, calls = mount_with(config, monkeypatch)

    assert any("4.1" in message and "EIO" in message for message in logger.warnings), (
        logger.warnings
    )
    assert calls, "a warning must not stop the mount being attempted"


def test_the_recommended_version_mounts_without_a_warning(config_path: Path, monkeypatch):
    config = build_config(config_path, nfs_options="vers=4.2")

    logger, _calls = mount_with(config, monkeypatch)

    assert logger.warnings == []


def test_mounting_over_a_non_empty_directory_is_refused(config_path: Path, monkeypatch):
    """The files underneath would vanish, and our writes would land on local disk."""
    config = build_config(config_path)
    target = target_for(config)
    Path(target.mount_point).mkdir(parents=True)
    (Path(target.mount_point) / "something").write_text("x", encoding="utf-8")

    monkeypatch.setattr(storage.shutil, "which", lambda name: "/usr/bin/mount")
    monkeypatch.setattr(storage.os.path, "ismount", lambda path: False)
    called = []
    monkeypatch.setattr(
        storage.subprocess, "run", lambda *a, **k: called.append(a) or None
    )

    with pytest.raises(UnavailableError, match="already holds"):
        storage.mount(config, target)
    assert called == []


def test_a_failing_mount_reports_what_mount_said(config_path: Path, monkeypatch):
    config = build_config(config_path)
    target = target_for(config)
    Path(target.mount_point).mkdir(parents=True)

    monkeypatch.setattr(storage.shutil, "which", lambda name: "/usr/bin/mount")
    monkeypatch.setattr(
        storage.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(
            returncode=32, stdout="", stderr="mount.nfs: access denied"
        ),
    )
    monkeypatch.setattr(storage.os.path, "ismount", lambda path: False)

    with pytest.raises(UnavailableError, match="access denied"):
        storage.mount(config, target)


def test_a_mount_point_outside_the_managed_root_is_never_touched(
    config_path: Path, monkeypatch
):
    """A mistyped record must not turn into an umount of something the host needs."""
    config = build_config(config_path)
    target = storage.StorageTarget(
        mode="datastore",
        datastore="x",
        server="10.0.0.1",
        export="/x",
        mount_point="/etc",
        repository="/etc/repository",
        appliance_mounted=True,
    )

    with pytest.raises(BadRequestError, match="outside the appliance's mount root"):
        storage.mount(config, target)


def test_the_appliance_does_not_mount_a_share_the_operator_mounted(
    config_path: Path,
):
    config = build_config(config_path)
    target = storage.StorageTarget(
        mode="path",
        mount_point="/mnt/backup",
        repository="/mnt/backup/repository",
        appliance_mounted=False,
    )

    with pytest.raises(BadRequestError, match="yourself"):
        storage.mount(config, target)


def test_the_appliance_does_not_unmount_a_share_it_did_not_mount(
    config_path: Path,
):
    config = build_config(config_path)
    target = storage.StorageTarget(
        mode="path",
        mount_point="/mnt/backup",
        repository="/mnt/backup/repository",
        appliance_mounted=False,
    )

    with pytest.raises(BadRequestError, match="outside the appliance"):
        storage.unmount(config, target)


def test_ensure_mounted_refuses_when_a_share_of_the_operators_is_gone(
    config_path: Path, monkeypatch
):
    config = build_config(config_path)
    target = storage.StorageTarget(
        mode="path",
        mount_point="/mnt/backup",
        repository="/mnt/backup/repository",
        appliance_mounted=False,
    )
    monkeypatch.setattr(storage.os.path, "ismount", lambda path: False)

    with pytest.raises(UnavailableError, match="not a mount point"):
        storage.ensure_mounted(config, target)


# ---------------------------------------------------------------------------
# probing
# ---------------------------------------------------------------------------


def test_probe_reports_a_plain_directory_as_not_mounted(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(storage.os.path, "ismount", lambda path: False)
    target = storage.StorageTarget(
        mode="path", mount_point=str(tmp_path), repository=str(tmp_path / "repository")
    )

    findings = storage.probe(target)

    assert findings["exists"] is True
    assert findings["mounted"] is False
    assert findings["free_bytes"] is not None


def test_a_write_probe_refuses_an_unmounted_directory(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(storage.os.path, "ismount", lambda path: False)
    target = storage.StorageTarget(
        mode="path", mount_point=str(tmp_path), repository=str(tmp_path / "repository")
    )

    findings = storage.probe(target, write=True)

    assert findings["writable"] is False
    assert any("not a mount point" in problem for problem in findings["problems"])
    assert not (tmp_path / "repository").exists(), "nothing may be created there"


def test_a_write_probe_creates_the_repository_and_marks_the_share(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(storage.os.path, "ismount", lambda path: True)
    target = storage.StorageTarget(
        mode="path", mount_point=str(tmp_path), repository=str(tmp_path / "repository")
    )

    findings = storage.probe(target, write=True)

    assert findings["problems"] == []
    assert findings["writable"] is True
    assert (tmp_path / "repository").is_dir()
    marker = tmp_path / storage.MARKER_NAME
    assert marker.is_file()
    assert "vmbackup-storage" in marker.read_text(encoding="utf-8")


def test_a_probe_that_fails_takes_a_fresh_mount_back_down(
    config_path: Path, monkeypatch
):
    """Leaving a share mounted that we cannot use would look ready to the next reader."""
    config = build_config(config_path)
    target = target_for(config)
    Path(target.mount_point).mkdir(parents=True)

    monkeypatch.setattr(storage, "ensure_mounted", lambda *a, **k: True)
    monkeypatch.setattr(
        storage,
        "probe",
        lambda *a, **k: {"problems": ["not writable"]},
    )
    unmounted = []
    monkeypatch.setattr(
        storage, "unmount", lambda config, target, **k: unmounted.append(target)
    )

    with pytest.raises(UnavailableError, match="not writable"):
        storage.apply_target(config, target)

    assert unmounted == [target]


# ---------------------------------------------------------------------------
# resolving what the appliance uses
# ---------------------------------------------------------------------------


def test_without_a_target_the_configured_repository_is_used(config_path: Path):
    config = build_config(config_path)
    database = Database(str(config.api.database))
    try:
        assert storage.active_target(database) is None
        assert storage.repository_root(config, database) == config.storage.repository
        assert storage.effective_config(config, database) is config
    finally:
        database.close()


def test_a_target_replaces_the_repository_and_is_remounted(
    config_path: Path, monkeypatch
):
    config = build_config(config_path)
    database = Database(str(config.api.database))
    try:
        target = target_for(config)
        database.set_storage_target(target.as_dict())
        monkeypatch.setattr(storage, "ensure_mounted", lambda *a, **k: False)

        effective = storage.effective_config(config, database)

        assert effective.storage.repository == target.repository
        # Staging follows the repository onto the share: left behind on the
        # appliance's own disk it would turn the engine's final move into a copy,
        # writing every backup twice.
        assert effective.storage.staging == str(
            Path(target.mount_point) / storage.STAGING_DIRNAME
        )
    finally:
        database.close()


def test_staging_already_on_the_target_filesystem_is_left_alone(
    config_path: Path, monkeypatch
):
    """An operator who pointed staging at the share itself keeps their choice."""
    config = build_config(config_path)
    database = Database(str(config.api.database))
    try:
        target = target_for(config)
        database.set_storage_target(target.as_dict())
        monkeypatch.setattr(storage, "ensure_mounted", lambda *a, **k: False)
        # target_for() puts the mount under the same tmp filesystem as staging.
        Path(target.repository).mkdir(parents=True, exist_ok=True)

        effective = storage.effective_config(config, database)

        assert effective.storage.staging == config.storage.staging
    finally:
        database.close()


def test_staging_moves_beside_the_repository_across_filesystems(
    config_path: Path, monkeypatch
):
    config = build_config(config_path)
    database = Database(str(config.api.database))
    try:
        target = target_for(config)
        database.set_storage_target(target.as_dict())
        monkeypatch.setattr(storage, "ensure_mounted", lambda *a, **k: False)
        Path(target.repository).mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(storage, "_same_filesystem", lambda *a: False)

        effective = storage.effective_config(config, database)

        assert effective.storage.staging == str(
            Path(target.mount_point) / storage.STAGING_DIRNAME
        )
    finally:
        database.close()


def test_an_unreachable_target_raises_rather_than_falling_back(
    config_path: Path, monkeypatch
):
    """Falling back would write a backup to the appliance's own disk."""
    config = build_config(config_path)
    database = Database(str(config.api.database))
    try:
        database.set_storage_target(target_for(config).as_dict())

        def refuse(*args, **kwargs):
            raise UnavailableError("share is gone")

        monkeypatch.setattr(storage, "ensure_mounted", refuse)

        with pytest.raises(UnavailableError, match="share is gone"):
            storage.effective_config(config, database)
    finally:
        database.close()


def test_counting_images_outside_the_active_repository(config_path: Path):

    config = build_config(config_path)
    database = Database(str(config.api.database))
    try:
        database.create_job(
            job_id="j1", vm="w11", moid="vm-1", status="success", verify=True
        )
        database.upsert_disk(
            "j1", disk_key="2000", status="success",
            image="/backup-local/repository/w11/run/disk.raw", size_bytes=1,
        )
        database.create_job(
            job_id="j2", vm="w11", moid="vm-1", status="success", verify=True
        )
        database.upsert_disk(
            "j2", disk_key="2000", status="success",
            image="/mnt/vmbackup/lab/repository/w11/run/disk.raw", size_bytes=1,
        )

        # A restore records the image it rebuilt in its own staging directory.
        # That is not part of the repository, so it must not be counted as
        # history living on another share.
        database.create_job(
            job_id="r1", vm="w11", moid="vm-1", status="success", verify=True,
            kind="restore",
        )
        database.upsert_disk(
            "r1", disk_key="2000", status="success",
            image="/backup-local/staging/w11-disk2000.raw", size_bytes=1,
        )

        assert database.count_images_outside("/mnt/vmbackup/lab/repository") == 1
        assert database.count_images_outside("/backup-local/repository") == 1
        assert database.count_images_outside("/nowhere") == 2
    finally:
        database.close()


def test_an_unreadable_target_record_falls_back_to_the_config(config_path: Path):
    config = build_config(config_path)
    database = Database(str(config.api.database))
    try:
        database.set_setting("storage.target", "not json")
        assert storage.active_target(database) is None
        assert storage.repository_root(config, database) == config.storage.repository
    finally:
        database.close()


# ---------------------------------------------------------------------------
# the host mount namespace
# ---------------------------------------------------------------------------


def test_no_prefix_when_there_is_no_separate_namespace(monkeypatch):
    """The CLI, and a service without the hardening, behave exactly as before."""
    monkeypatch.setattr(storage.os, "readlink", lambda path: "mnt:[4026531840]")

    assert storage.host_mount_prefix() == []


def test_a_mount_is_made_in_the_host_namespace_when_they_differ(monkeypatch):
    """Otherwise the operator, the CLI and `mount` cannot see the share at all."""
    monkeypatch.setattr(storage.shutil, "which", lambda name: "/usr/bin/nsenter")
    monkeypatch.setattr(
        storage.os,
        "readlink",
        lambda path: "mnt:[1]" if path == "/proc/1/ns/mnt" else "mnt:[2]",
    )

    assert storage.host_mount_prefix() == ["nsenter", "--mount=/proc/1/ns/mnt", "--"]


def test_without_nsenter_the_difference_is_reported_not_ignored(monkeypatch):
    """Mounting in the wrong namespace is worse than refusing: it looks mounted."""
    monkeypatch.setattr(storage.shutil, "which", lambda name: None)
    monkeypatch.setattr(
        storage.os,
        "readlink",
        lambda path: "mnt:[1]" if path == "/proc/1/ns/mnt" else "mnt:[2]",
    )

    with pytest.raises(UnavailableError, match="nsenter"):
        storage.host_mount_prefix()


def test_the_mount_command_is_run_where_the_host_can_see_it(config_path: Path, monkeypatch):
    config = build_config(config_path)
    target = target_for(config)
    Path(target.mount_point).mkdir(parents=True)

    monkeypatch.setattr(
        storage, "host_mount_prefix", lambda: ["nsenter", "--mount=/proc/1/ns/mnt", "--"]
    )
    monkeypatch.setattr(storage.shutil, "which", lambda name: "/usr/bin/mount")
    calls = []
    state = {"mounted": False}

    def fake_run(command, **kwargs):
        calls.append(command)
        state["mounted"] = True
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(storage.subprocess, "run", fake_run)
    monkeypatch.setattr(storage.os.path, "ismount", lambda path: state["mounted"])

    storage.mount(config, target)

    assert calls[0][:3] == ["nsenter", "--mount=/proc/1/ns/mnt", "--"]
    assert calls[0][3] == "mount"


def test_an_unmount_also_goes_through_the_host_namespace(config_path: Path, monkeypatch):
    config = build_config(config_path)
    target = target_for(config)

    monkeypatch.setattr(
        storage, "host_mount_prefix", lambda: ["nsenter", "--mount=/proc/1/ns/mnt", "--"]
    )
    monkeypatch.setattr(storage.os.path, "ismount", lambda path: True)
    calls = []
    monkeypatch.setattr(
        storage.subprocess,
        "run",
        lambda command, **kwargs: (
            calls.append(command)
            or SimpleNamespace(returncode=0, stdout="", stderr="")
        ),
    )

    storage.unmount(config, target)

    assert calls[0][:3] == ["nsenter", "--mount=/proc/1/ns/mnt", "--"]
    assert calls[0][3] == "umount"


def test_a_mount_that_never_appears_is_reported(monkeypatch):
    """A successful exit from the host namespace is not proof this one can see it."""
    monkeypatch.setattr(storage.os.path, "ismount", lambda path: False)

    assert storage._wait_for_mount(Path("/nowhere"), timeout=0.1) is False


# ---------------------------------------------------------------------------
# adoption: re-pointing history after the repository has been copied
# ---------------------------------------------------------------------------


def seed_backup(
    database, config, *, job_id: str, vm: str, old_root: Path, label: str = "20250101T000000Z-aaaa",
    size: int = 4096, copy: bool = True,
):
    """A recorded backup in ``old_root``, optionally copied into the repository.

    Mirrors what the engine writes: an image, an extents list and the captured
    definition, all under ``<root>/<vm>/<label>/``.
    """
    run = old_root / storage.slug_for(vm) / label
    run.mkdir(parents=True, exist_ok=True)
    image = run / f"{vm}-{label}-disk2000.raw"
    image.write_bytes(b"x" * size)
    extents = run / "extents-disk2000.txt"
    extents.write_text("0 4096\n", encoding="utf-8")
    config_dir = run / "vm-config"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "vm-definition.json").write_text("{}", encoding="utf-8")

    database.create_job(
        job_id=job_id, vm=vm, moid="vm-1", status="success", verify=True
    )
    database.upsert_disk(
        job_id, disk_key="2000", status="success",
        image=str(image), size_bytes=size, extents_file=str(extents),
    )
    database.update_job(job_id, vm_config_dir=str(config_dir))

    if copy:
        new_run = Path(config.storage.repository) / storage.slug_for(vm) / label
        new_run.mkdir(parents=True, exist_ok=True)
        (new_run / image.name).write_bytes(b"x" * size)
        (new_run / extents.name).write_text("0 4096\n", encoding="utf-8")
        (new_run / "vm-config").mkdir(exist_ok=True)
        (new_run / "vm-config" / "vm-definition.json").write_text("{}", encoding="utf-8")
    return str(image)


def test_the_tail_is_found_whatever_the_old_root_was():
    """Adoption must work from a local path, another share, or a stale target."""
    tail = storage.repository_tail("w11", "/backup-local/repository/w11/run-1/a.raw")
    assert tail == "w11/run-1/a.raw"
    assert storage.repository_tail(
        "w11", "/mnt/vmbackup/lab/repository/w11/run-1/a.raw"
    ) == "w11/run-1/a.raw"
    # A VM name with characters that are slugged in the directory name.
    assert storage.repository_tail(
        "dc-kvm.lab_", "/old/repo/dc-kvm.lab_/run-1/a.raw"
    ) == "dc-kvm.lab_/run-1/a.raw"
    assert storage.repository_tail("w11", "/nowhere/else/a.raw") is None


def test_a_complete_copy_is_adoptable(config_path: Path):
    config = build_config(config_path)
    database = Database(str(config.api.database))
    try:
        seed_backup(
            database, config, job_id="j1", vm="w11",
            old_root=Path(config_path.parent) / "oldrepo", copy=True,
        )

        plan = storage.adopt_plan(config, database)

        assert plan["pending"] == 3, "image, extents list and vm-config for one disk"
        assert plan["broken"] == []
        assert plan["adoptable"] is True
        assert all(entry["to"].startswith(plan["repository"]) for entry in plan["entries"])
    finally:
        database.close()


def test_nothing_pending_when_the_paths_are_already_here(config_path: Path):
    config = build_config(config_path)
    database = Database(str(config.api.database))
    try:
        seed_backup(
            database, config, job_id="j1", vm="w11",
            old_root=Path(config.storage.repository), copy=False,
        )

        plan = storage.adopt_plan(config, database)

        assert plan["entries"] == []
        assert plan["adoptable"] is False
    finally:
        database.close()


def test_one_missing_file_refuses_the_whole_adoption(config_path: Path):
    """Half a repository re-pointed is worse than none: the old copy still works."""
    config = build_config(config_path)
    database = Database(str(config.api.database))
    try:
        image = seed_backup(
            database, config, job_id="j1", vm="w11",
            old_root=Path(config_path.parent) / "oldrepo", copy=True,
        )
        # The copy died partway: the image never arrived.
        copied = Path(config.storage.repository) / storage.slug_for("w11") / "20250101T000000Z-aaaa"
        (copied / Path(image).name).unlink()

        plan = storage.adopt_plan(config, database)
        assert plan["adoptable"] is False
        assert len(plan["broken"]) == 1
        assert "not there" in plan["broken"][0]["problems"][0]

        with pytest.raises(UnavailableError, match="Copy the repository across first"):
            storage.adopt(config, database)

        # And nothing moved.
        after = {row["path"] for row in database.repository_paths()}
        assert image in after
    finally:
        database.close()


def test_a_truncated_copy_is_refused_by_size(config_path: Path):
    config = build_config(config_path)
    database = Database(str(config.api.database))
    try:
        seed_backup(
            database, config, job_id="j1", vm="w11",
            old_root=Path(config_path.parent) / "oldrepo", size=4096, copy=True,
        )
        copied = Path(config.storage.repository) / storage.slug_for("w11") / "20250101T000000Z-aaaa"
        # Present but the wrong length: the failure a plain existence check misses.
        (copied / "w11-20250101T000000Z-aaaa-disk2000.raw").write_bytes(b"x" * 10)

        plan = storage.adopt_plan(config, database)

        assert plan["adoptable"] is False
        assert "incomplete" in plan["broken"][0]["problems"][0]
    finally:
        database.close()


def test_adoption_repoints_every_path_and_reports_what_it_did(config_path: Path):
    config = build_config(config_path)
    database = Database(str(config.api.database))
    try:
        seed_backup(
            database, config, job_id="j1", vm="w11",
            old_root=Path(config_path.parent) / "oldrepo", copy=True,
        )

        result = storage.adopt(config, database)

        assert result["adopted"] == 3
        assert result["counts"] == {
            "image": 1, "extents_file": 1, "vm_config_dir": 1, "parent_image": 0,
        }
        # Everything now reads from the repository, and nothing points at the old root.
        paths = [row["path"] for row in database.repository_paths()]
        assert paths and all(path.startswith(config.storage.repository) for path in paths)
        assert storage.adopt_plan(config, database)["entries"] == []
    finally:
        database.close()


def test_a_dry_run_changes_nothing(config_path: Path):
    config = build_config(config_path)
    database = Database(str(config.api.database))
    try:
        seed_backup(
            database, config, job_id="j1", vm="w11",
            old_root=Path(config_path.parent) / "oldrepo", copy=True,
        )

        result = storage.adopt(config, database, dry_run=True)

        assert result["adopted"] == 0
        assert result["dry_run"] is True
        assert result["pending"] == 3
        assert any(
            row["path"].startswith(str(Path(config_path.parent) / "oldrepo"))
            for row in database.repository_paths()
        ), "the dry run must not have moved anything"
    finally:
        database.close()


def test_a_dry_run_reports_an_incomplete_copy_instead_of_refusing(config_path: Path):
    """Asking what would happen is how an operator checks a half-finished copy."""
    config = build_config(config_path)
    database = Database(str(config.api.database))
    try:
        image = seed_backup(
            database, config, job_id="j1", vm="w11",
            old_root=Path(config_path.parent) / "oldrepo", copy=True,
        )
        copied = Path(config.storage.repository) / storage.slug_for("w11") / "20250101T000000Z-aaaa"
        (copied / Path(image).name).unlink()

        plan = storage.adopt(config, database, dry_run=True)

        assert plan["dry_run"] is True
        assert plan["adoptable"] is False
        assert len(plan["broken"]) == 1
        assert plan["adopted"] == 0
        assert Path(image).exists(), "the dry run must not have touched the old copy"
    finally:
        database.close()


def test_adoption_waits_for_the_queue(config_path: Path):
    config = build_config(config_path)
    database = Database(str(config.api.database))
    try:
        seed_backup(
            database, config, job_id="j1", vm="w11",
            old_root=Path(config_path.parent) / "oldrepo", copy=True,
        )
        database.create_job(job_id="j2", vm="w12", moid="vm-2", status="running", verify=True)

        with pytest.raises(ConflictError, match="queued or running"):
            storage.adopt(config, database)
    finally:
        database.close()


def test_adopting_with_nothing_recorded_says_so(config_path: Path):
    config = build_config(config_path)
    database = Database(str(config.api.database))
    try:
        result = storage.adopt(config, database)

        assert result["adopted"] == 0
        assert result["entries"] == []
    finally:
        database.close()


def test_a_path_already_gone_is_refused_until_it_is_acknowledged(config_path: Path):
    """A gap in history is not a failed copy, and it must not block for ever.

    An appliance whose run directories were removed by hand has rows whose files
    no longer exist anywhere. Refusing on those would make adoption impossible;
    skipping them silently would hide a real hole.
    """
    config = build_config(config_path)
    database = Database(str(config.api.database))
    try:
        image = seed_backup(
            database, config, job_id="j1", vm="w11",
            old_root=Path(config_path.parent) / "oldrepo", copy=True,
        )
        second = seed_backup(
            database, config, job_id="j2", vm="w12",
            old_root=Path(config_path.parent) / "oldrepo2", copy=False,
            label="20250102T000000Z-bbbb",
        )
        # The first backup is complete at both ends; the second is gone at the
        # source as well — its run directory was removed by hand long ago.
        assert Path(image).is_file()
        shutil.rmtree(Path(second).parent)

        plan = storage.adopt_plan(config, database)
        assert plan["ready"] == 3, "the whole of the first backup"
        assert plan["broken"] == []
        assert len(plan["missing_source"]) == 3, "image, extents and vm-config"

        with pytest.raises(UnavailableError, match="allow_missing_source"):
            storage.adopt(config, database)

        result = storage.adopt(config, database, allow_missing_source=True)

        assert result["adopted"] == 3
        assert len(result["missing_source"]) == 3
        # The acknowledged gaps still name where they were written.
        assert any(
            row["path"].startswith(str(Path(config_path.parent) / "oldrepo2"))
            for row in database.repository_paths()
        )
    finally:
        database.close()


def test_a_missing_source_is_not_adoptable_on_its_own(config_path: Path):
    """Nothing to move means nothing was adopted, not a silent success."""
    config = build_config(config_path)
    database = Database(str(config.api.database))
    try:
        image = seed_backup(
            database, config, job_id="j2", vm="w12",
            old_root=Path(config_path.parent) / "oldrepo2", copy=False,
            label="20250102T000000Z-bbbb",
        )
        shutil.rmtree(Path(image).parent)

        result = storage.adopt(config, database, allow_missing_source=True)

        assert result["adopted"] == 0
        assert result["adoptable"] is False
    finally:
        database.close()
