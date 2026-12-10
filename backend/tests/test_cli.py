"""The parts of E2 that reach the command line.

`vmbackup verify --record` exists so an operator who runs the check by hand can
satisfy the appliance's scrub schedule. Without it, a manual check and the
scheduled one tell different stories: the operator sees a clean report while
monitoring keeps insisting the repository has not been verified.
"""

from __future__ import annotations

import json
import os

import pytest

from pathlib import Path

from vmbackup import holes
from vmbackup.cli import EXIT_FAILURE, EXIT_OK, main
from vmbackup.config import load_config
from vmbackup.db import Database
from vmbackup.scrub import STATUS_OK
from vmbackup.util import utcnow_iso

MB = 1024 * 1024


def history(config_path: Path) -> Database:
    """Open the history database the fixture's config points at."""
    from vmbackup.config import load_config

    return Database(load_config(str(config_path)).api.database)


def test_verify_record_writes_a_scrub_row(config_path: Path, capsys):
    """A manual sweep must count as the scheduled sweep having run."""
    assert main(["--config", str(config_path), "verify", "--record"]) == EXIT_OK

    db = history(config_path)
    try:
        record = db.latest_scrub()
    finally:
        db.close()

    assert record is not None, "no scrub row was written"
    assert record["status"] == STATUS_OK
    assert record["actor"] == "cli"
    # An empty repository checks nothing, and that is the honest record.
    assert record["checked"] == 0
    assert record["finished_utc"] is not None


def test_verify_without_record_writes_nothing(config_path: Path):
    """The default stays a read-only diagnostic, as documented."""
    assert main(["--config", str(config_path), "verify"]) == EXIT_OK

    db = history(config_path)
    try:
        assert db.latest_scrub() is None
    finally:
        db.close()


def test_verify_record_refuses_to_claim_a_single_vm_was_the_repository(
    config_path: Path, capsys
):
    """One VM's images are not the repository, so the schedule must stay owed."""
    code = main(["--config", str(config_path), "verify", "--vm", "w11", "--record"])

    assert code == EXIT_FAILURE
    assert "cannot be combined with --vm" in capsys.readouterr().err

    db = history(config_path)
    try:
        assert db.latest_scrub() is None, "a refused run must not leave a record"
    finally:
        db.close()


def test_verify_record_counts_a_failure_as_failed(config_path: Path, monkeypatch, capsys):
    """A sweep that blew up must not be recorded as a clean result."""
    def explode(*args, **kwargs):
        raise OSError("the repository is not mounted")

    monkeypatch.setattr("vmbackup.verify.verify_repository", explode)

    assert main(["--config", str(config_path), "verify", "--record"]) == EXIT_FAILURE
    # Reported as an error, not as a traceback.
    assert "not mounted" in capsys.readouterr().err

    db = history(config_path)
    try:
        record = db.latest_scrub()
    finally:
        db.close()

    # The run raised, so the row must be closed out as failed rather than left
    # looking like it is still in progress.
    assert record is not None, "an interrupted sweep must still leave a record"
    assert record["status"] == "failed"
    assert "not mounted" in (record["error"] or "")


def test_doctor_reports_the_scrub_state(config_path: Path, capsys):
    """The section an operator reads to answer "is anything verifying this?"."""
    main(["--config", str(config_path), "doctor"])

    out = capsys.readouterr().out
    assert "Integrity scrub" in out
    # The fixture config has no scrub section, so the shipped default applies.
    assert "switched off" in out or "scheduled" in out


def test_doctor_reports_a_scrub_that_found_problems(config_path: Path, capsys):
    db = history(config_path)
    try:
        scrub_id = db.start_scrub()
        db.finish_scrub(
            scrub_id,
            status="problems",
            checked=2,
            problems=1,
            counts={"ok": 1, "missing": 1},
            problem_images=[{"vm": "w11", "disk_key": "2000", "status": "missing"}],
        )
    finally:
        db.close()

    main(["--config", str(config_path), "doctor"])

    out = capsys.readouterr().out
    assert "found 1 bad image" in out


# ---------------------------------------------------------------------------
# vmbackup notify
# ---------------------------------------------------------------------------


def webhook_config(config_path: Path, url: str = "https://hooks.example.invalid/x") -> Path:
    """Append an enabled webhook transport to the fixture config."""
    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + "\nnotify:\n  enabled: true\n  webhook:\n    enabled: true\n"
        + f'    url: "{url}"\n',
        encoding="utf-8",
    )
    return config_path


def test_notify_reports_a_disabled_pipeline(config_path: Path, capsys):
    """The default state is "nothing will be sent", stated plainly."""
    assert main(["--config", str(config_path), "notify"]) == EXIT_FAILURE

    out = capsys.readouterr().out
    assert "Nothing will be sent" in out


def test_notify_test_sends_through_the_configured_transport(
    config_path: Path, monkeypatch, capsys
):
    webhook_config(config_path)
    delivered: list = []
    monkeypatch.setattr(
        "vmbackup.notify.send_webhook", lambda *a, **kw: delivered.append(kw)
    )

    assert main(["--config", str(config_path), "notify", "--test"]) == EXIT_OK

    assert len(delivered) == 1
    assert "test" in delivered[0]["subject"]
    out = capsys.readouterr().out
    assert "PASS" in out
    assert "webhook" in out


def test_notify_test_fails_loudly_when_the_transport_refuses(
    config_path: Path, monkeypatch, capsys
):
    """A test that quietly "passes" while nothing arrives is the worst outcome."""
    from vmbackup.notify import NotificationError

    webhook_config(config_path)

    def refuse(*args, **kwargs):
        raise NotificationError("connection refused")

    monkeypatch.setattr("vmbackup.notify.send_webhook", refuse)

    assert main(["--config", str(config_path), "notify", "--test"]) == EXIT_FAILURE

    out = capsys.readouterr().out
    assert "FAIL" in out
    assert "connection refused" in out


def test_notify_print_renders_without_sending(config_path: Path, monkeypatch, capsys):
    webhook_config(config_path)
    delivered: list = []
    monkeypatch.setattr(
        "vmbackup.notify.send_webhook", lambda *a, **kw: delivered.append(kw)
    )

    assert main(["--config", str(config_path), "notify", "--print"]) == EXIT_OK

    out = capsys.readouterr().out
    assert "Subject:" in out
    assert "Protection state at" in out
    assert delivered == [], "--print must not send anything"


def test_notify_list_shows_the_outbox(config_path: Path, capsys):
    webhook_config(config_path)
    config = load_config(str(config_path))
    database = Database(config.api.database)
    try:
        identifier = database.enqueue_notification(
            event="test", subject_id="x", transport="webhook",
            subject="hello", body="world",
        )
        database.mark_notification_failed(
            identifier, error="relay said no", next_attempt_utc=None, final=True
        )
    finally:
        database.close()

    main(["--config", str(config_path), "notify", "--list"])

    out = capsys.readouterr().out
    assert "hello" in out
    assert "relay said no" in out


def test_doctor_reports_notifications_as_a_gap(config_path: Path, capsys):
    """Silence from a backup appliance must never be ambiguous."""
    main(["--config", str(config_path), "doctor"])

    out = capsys.readouterr().out
    assert "Notifications" in out
    assert "switched off" in out


# ---------------------------------------------------------------------------
# where backups are stored
# ---------------------------------------------------------------------------


def test_storage_reports_the_configured_repository_by_default(config_path: Path, capsys):
    assert main(["--config", str(config_path), "storage"]) == EXIT_OK

    out = capsys.readouterr().out
    assert "Repository :" in out
    assert "Target     : none" in out
    assert "Mounted    : yes" in out


def test_storage_json_carries_the_pieces_the_ui_needs(config_path: Path, capsys):
    assert main(["--config", str(config_path), "storage", "--json"]) == EXIT_OK

    body = json.loads(capsys.readouterr().out)
    assert body["target"] is None
    assert body["repository"] == body["default_repository"]
    assert body["images_outside"] == 0


def test_storage_clear_says_when_there_was_nothing_to_clear(config_path: Path, capsys):
    assert main(["--config", str(config_path), "storage", "--clear"]) == EXIT_OK

    assert "No storage target was set" in capsys.readouterr().out


def test_an_nfs_target_is_recorded_and_shown(config_path: Path, capsys, monkeypatch):
    from vmbackup import storage

    monkeypatch.setattr(storage, "apply_target", lambda config, target, **k: {})

    assert (
        main(["--config", str(config_path), "storage", "--nfs", "10.0.0.5:/backups"])
        == EXIT_OK
    )
    assert "Backups now go to" in capsys.readouterr().out

    assert main(["--config", str(config_path), "storage", "--json"]) == EXIT_OK
    body = json.loads(capsys.readouterr().out)
    assert body["mode"] == "nfs"
    assert body["target"]["server"] == "10.0.0.5"
    assert body["appliance_mounted"] is True
    assert body["repository"].startswith(body["target"]["mount_point"])


def test_two_storage_sources_at_once_are_refused(config_path: Path, capsys):
    code = main(
        [
            "--config", str(config_path), "storage",
            "--nfs", "10.0.0.5:/backups",
            "--path", "/mnt/other",
        ]
    )

    assert code == EXIT_FAILURE
    assert "Choose one of" in capsys.readouterr().err


def test_a_path_the_operator_did_not_mount_is_refused(config_path: Path, capsys):
    code = main(
        ["--config", str(config_path), "storage", "--path", "/var/tmp"]
    )

    assert code == EXIT_FAILURE
    assert "mount point" in capsys.readouterr().err


def test_remount_without_a_target_says_so(config_path: Path, capsys):
    code = main(["--config", str(config_path), "storage", "--remount"])

    assert code == EXIT_FAILURE
    assert "nothing to mount" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# adopting a repository that has been copied to the chosen storage
# ---------------------------------------------------------------------------


def seed_copied_backup(config_path: Path, tmp_path: Path, *, copy: bool = True) -> str:
    """A recorded backup on an old root, optionally copied into the repository."""
    config = load_config(str(config_path))
    label = "20250101T000000Z-aaaa"
    run = tmp_path / "old" / "w11" / label
    run.mkdir(parents=True, exist_ok=True)
    image = run / f"w11-{label}-disk2000.raw"
    image.write_bytes(b"x" * 4096)

    if copy:
        copied = Path(config.storage.repository) / "w11" / label
        copied.mkdir(parents=True, exist_ok=True)
        (copied / image.name).write_bytes(b"x" * 4096)

    database = Database(config.api.database)
    try:
        database.create_job(
            job_id="j-adopt", vm="w11", moid="vm-29", status="success", verify=True
        )
        database.upsert_disk(
            "j-adopt", disk_key="2000", status="success",
            image=str(image), size_bytes=4096,
        )
    finally:
        database.close()
    return str(image)


def test_storage_adopt_reports_nothing_to_do_on_a_fresh_appliance(config_path: Path, capsys):
    assert main(["--config", str(config_path), "storage", "--adopt"]) == EXIT_OK

    assert "Nothing to adopt" in capsys.readouterr().out


def test_storage_adopt_dry_run_lists_the_mapping(config_path: Path, capsys, tmp_path):
    old = seed_copied_backup(config_path, tmp_path)

    assert (
        main(["--config", str(config_path), "storage", "--adopt", "--dry-run"])
        == EXIT_OK
    )

    out = capsys.readouterr().out
    assert "would be re-pointed" in out
    assert old in out

    db = history(config_path)
    try:
        assert db.repository_paths()[0]["path"] == old, "the dry run must change nothing"
    finally:
        db.close()


def test_storage_adopt_repoints_and_says_what_it_did(config_path: Path, capsys, tmp_path):
    old = seed_copied_backup(config_path, tmp_path)

    assert main(["--config", str(config_path), "storage", "--adopt"]) == EXIT_OK

    out = capsys.readouterr().out
    assert "Adopted 1 path(s)" in out
    assert "keep the old copy" in out.lower()

    db = history(config_path)
    try:
        moved = db.repository_paths()[0]["path"]
        assert moved != old
        assert moved.startswith(load_config(str(config_path)).storage.repository)
    finally:
        db.close()


def test_storage_adopt_refuses_an_incomplete_copy(config_path: Path, capsys, tmp_path):
    seed_copied_backup(config_path, tmp_path, copy=False)

    code = main(["--config", str(config_path), "storage", "--adopt"])

    assert code == EXIT_FAILURE
    assert "Copy the repository across first" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# extents: the map that makes reading an image cost the data
# ---------------------------------------------------------------------------


def seed_image(config_path: Path, *, size: int = 8 * MB) -> Path:
    """A sparse stored image with a current digest, in the fixture's repository."""
    from vmbackup.digest import DIGEST_KIND_CURRENT, digest_for_kind

    config = load_config(str(config_path))
    run = Path(config.storage.repository) / "w11" / "job-mapped"
    run.mkdir(parents=True, exist_ok=True)
    image = run / "w11-disk2000.raw"
    with image.open("wb") as handle:
        handle.truncate(size)
        handle.write(b"payload" * 1024)
        handle.seek(5 * MB)
        handle.write(b"more" * 1024)

    db = Database(config.api.database)
    try:
        db.create_job(job_id="job-mapped", vm="w11", moid="vm-1", status="success",
                      verify=True, backup_type="full")
        db.upsert_disk("job-mapped", disk_key="2000", status="success", image=str(image),
                       size_bytes=size, sha256=digest_for_kind(image, DIGEST_KIND_CURRENT),
                       hash_kind=DIGEST_KIND_CURRENT, backup_type="full")
    finally:
        db.close()
    return image


@pytest.fixture
def lying_holes(monkeypatch):
    """The share this appliance uses: SEEK_DATA reports whole files as data.

    Without this the test filesystem answers for itself, every image has a usable
    map from the kernel, and the report has nothing to complain about — which is
    the honest answer on a local disk and the wrong one here.
    """
    real_lseek = os.lseek

    def lying_lseek(fd, offset, whence):
        if whence == os.SEEK_DATA:
            return 0
        if whence == os.SEEK_HOLE:
            return real_lseek(fd, 0, os.SEEK_END)
        return real_lseek(fd, offset, whence)

    monkeypatch.setattr(holes.os, "lseek", lying_lseek)


def test_extents_reports_what_is_unmapped(config_path: Path, capsys, lying_holes):
    """Silence would leave an operator guessing why the sweep takes all night."""
    seed_image(config_path)

    assert main(["--config", str(config_path), "extents"]) == EXIT_FAILURE

    output = capsys.readouterr().out
    assert "With a recorded map: 0" in output
    assert "Unmapped           : 1" in output
    assert "--scan" in output


def test_extents_scan_builds_the_map_and_then_reports_it(
    config_path: Path, capsys, lying_holes
):
    seed_image(config_path)

    assert main(["--config", str(config_path), "extents", "--scan"]) == EXIT_OK

    output = capsys.readouterr().out
    assert "Mapped 1 of 1 image(s)" in output
    # Two runs of data — the head and the write at 5 MiB — behind 8 MiB apparent.
    assert "2 extent(s)" in output

    assert main(["--config", str(config_path), "extents"]) == EXIT_OK
    output = capsys.readouterr().out
    assert "With a recorded map: 1" in output
    assert "Unmapped           : 0" in output

    # And a second scan has nothing to do.
    assert main(["--config", str(config_path), "extents", "--scan"]) == EXIT_OK
    assert "Scanning 0 image(s)" in capsys.readouterr().out


def test_extents_scan_json_is_machine_readable(config_path: Path, capsys, lying_holes):
    seed_image(config_path)

    assert main(["--config", str(config_path), "extents", "--scan", "--json"]) == EXIT_OK

    payload = json.loads(capsys.readouterr().out)
    assert payload["mapped"] == 1
    assert payload["images"][0]["runs"] == 2
    assert payload["images"][0]["apparent_bytes"] == 8 * MB


def test_verify_says_what_it_actually_read(config_path: Path, capsys, lying_holes):
    """The payoff has to be visible, or nobody knows the maps are working."""
    seed_image(config_path)
    main(["--config", str(config_path), "extents", "--scan"])
    capsys.readouterr()

    assert main(["--config", str(config_path), "verify"]) == EXIT_OK

    output = capsys.readouterr().out
    assert "[recorded," in output, output
    assert "holes were skipped" in output


def test_verify_no_map_reads_everything_and_agrees(
    config_path: Path, capsys, lying_holes
):
    """The dumb check must reach the same verdict as the fast one."""
    image = seed_image(config_path)
    main(["--config", str(config_path), "extents", "--scan"])
    capsys.readouterr()

    assert main(["--config", str(config_path), "verify", "--no-map"]) == EXIT_OK

    output = capsys.readouterr().out
    assert "[whole image," in output
    assert "holes were skipped" not in output
    # The apparent size, not the data.
    assert f"{image.stat().st_size / 1024 / 1024:.1f} MiB" in output


def test_doctor_reports_space_the_repository_is_holding(config_path: Path, capsys, monkeypatch):
    """E18/E22: the figures that inform a storage decision, named not summarised."""
    import vmbackup.cli as cli_module
    from vmbackup.db import Database

    config = load_config(str(config_path))
    db = Database(config.api.database)
    try:
        for job, digest in (("job-a", "same"), ("job-b", "same")):
            image = Path(config.storage.repository) / "w11" / job / "disk2000.raw"
            image.parent.mkdir(parents=True, exist_ok=True)
            with image.open("wb") as handle:
                handle.truncate(8 * 1024 * 1024)
                handle.write(b"payload" * 512)
            db.create_job(job_id=job, vm="w11", moid="vm-1", status="running",
                          verify=True, backup_type="full")
            db.upsert_disk(job, disk_key="2000", status="success", image=str(image),
                           size_bytes=8 * 1024 * 1024, sha256=digest,
                           backup_type="full")
            db.update_job(job, status="success", finished_utc="2026-09-21T00:00:00Z")
    finally:
        db.close()

    # No vSphere session needed: this section reads the database and a few stats.
    doctor = cli_module._Doctor()
    cli_module._doctor_waste(doctor, config, str(config.api.database))

    output = capsys.readouterr().out
    assert "Space held in the repository" in output
    assert "stored 2 times with the same content" in output
    assert "'w11'" in output


def test_doctor_accepts_the_api_token_mode_the_web_interface_needs(
    config_path: Path, capsys, monkeypatch
):
    """0640 root:<web group> is the design, not a finding.

    `deploy/install.sh` sets it on purpose and records why: the PHP frontend reads
    the file on every request, and the one time a deployment forced 0600 the
    interface reported "Could not load ... the API token file". The check used to
    expect 0600 for every credential file, so it warned on every run about a state
    the installer creates — a warning whose remedy is an outage.
    """
    import os
    import vmbackup.cli as cli_module

    config = load_config(str(config_path))
    token = Path(config.api.token_file)
    token.write_text("deadbeef\n", encoding="utf-8")
    os.chmod(token, 0o640)
    os.chmod(config.vsphere.password_file, 0o600)   # not the subject of this test
    # The web tier's own configuration sits beside the token; the group that owns
    # it is the group PHP runs as. The live appliance is
    # `-rw-r----- root apache /etc/vmbackup/api.token`, and a test running as
    # root gets gid 0 for both files, which takes the "root-only in practice"
    # branch instead — so the live arrangement is stated rather than inherited.
    (token.parent / "web-config.php").write_text("<?php\n", encoding="utf-8")
    monkeypatch.setattr(
        cli_module,
        "_secret_facts",
        lambda path: (0o600, 0) if str(path).endswith("esxi.pass") else (0o640, 48),
    )
    monkeypatch.setattr(cli_module, "_web_tier_group", lambda _path: 48)
    monkeypatch.setattr(cli_module, "_group_name", lambda _gid: "apache")

    doctor = cli_module._Doctor()
    cli_module._doctor_secrets(doctor, config)

    output = capsys.readouterr().out
    assert "the web tier that reads it on every request" in output, output
    assert "expected 0600" not in output
    assert doctor.warnings == 0
    assert doctor.failures == 0


def test_doctor_fails_when_the_web_interface_cannot_read_the_api_token(
    config_path: Path, capsys
):
    """The incident install.sh's comment records, caught before a user reports it."""
    import os
    import vmbackup.cli as cli_module

    config = load_config(str(config_path))
    token = Path(config.api.token_file)
    token.write_text("deadbeef\n", encoding="utf-8")
    os.chmod(token, 0o600)          # root-only: what this check used to recommend
    (token.parent / "web-config.php").write_text("<?php\n", encoding="utf-8")

    doctor = cli_module._Doctor()
    cli_module._doctor_secrets(doctor, config)

    output = capsys.readouterr().out
    assert "the web interface cannot read" in output, output
    assert doctor.failures == 1


def test_doctor_fails_on_a_world_readable_api_token(config_path: Path, capsys):
    """Group read is designed; world read is an exposure, and this token is total."""
    import os
    import vmbackup.cli as cli_module

    config = load_config(str(config_path))
    token = Path(config.api.token_file)
    token.write_text("deadbeef\n", encoding="utf-8")
    os.chmod(token, 0o644)

    doctor = cli_module._Doctor()
    cli_module._doctor_secrets(doctor, config)

    output = capsys.readouterr().out
    assert "world-readable" in output, output
    assert "delete every backup" in output
    assert doctor.failures == 1


def test_doctor_warns_when_a_group_can_read_the_token_and_nothing_needs_it(
    config_path: Path, capsys, monkeypatch
):
    """A group read with no web tier to justify it is worth saying out loud."""
    import vmbackup.cli as cli_module

    config = load_config(str(config_path))
    token = Path(config.api.token_file)
    token.write_text("deadbeef\n", encoding="utf-8")
    monkeypatch.setattr(cli_module, "_web_tier_group", lambda _path: None)
    monkeypatch.setattr(
        cli_module,
        "_secret_facts",
        lambda path: (0o600, 0) if str(path).endswith("esxi.pass") else (0o640, 4242),
    )
    monkeypatch.setattr(cli_module, "_group_name", lambda _gid: "unexpected")

    doctor = cli_module._Doctor()
    cli_module._doctor_secrets(doctor, config)

    output = capsys.readouterr().out
    assert "readable by group 'unexpected'" in output, output
    assert "0600 is tighter" in output
    assert doctor.warnings == 1
    assert doctor.failures == 0


def test_doctor_leaves_the_vsphere_password_at_root_only(config_path: Path, capsys):
    """The other half of the same check, where 0600 is the right answer."""
    import os
    import vmbackup.cli as cli_module

    config = load_config(str(config_path))
    Path(config.vsphere.password_file).write_text("hunter2\n", encoding="utf-8")
    os.chmod(config.vsphere.password_file, 0o640)
    token = Path(config.api.token_file)
    token.write_text("deadbeef\n", encoding="utf-8")
    os.chmod(token, 0o600)

    doctor = cli_module._Doctor()
    cli_module._doctor_secrets(doctor, config)

    output = capsys.readouterr().out
    assert "vSphere password file" in output and "0600 is enough" in output, output
    assert doctor.warnings == 1
    assert doctor.failures == 0


def test_doctor_reports_rebuilt_images_a_killed_check_left(
    config_path: Path, capsys
):
    """The `finally` cannot run after a SIGKILL, and nothing else reported these.

    Measured live: a killed check had left 120 GiB apparent / 5.2 GiB on disk
    under the staging root — the filesystem a backup refuses to fill — and every
    report of leftover scaffolding was about vSphere objects only.
    """
    import vmbackup.cli as cli_module

    config = load_config(str(config_path))
    root = Path(config.storage.staging) / "bootcheck" / "w11"
    root.mkdir(parents=True)
    (root / "w11-disk2000.raw").write_bytes(b"x" * 8192)

    doctor = cli_module._Doctor()
    cli_module._doctor_staging(doctor, config, str(config.api.database))

    output = capsys.readouterr().out
    assert "Rebuilt images from boot checks" in output
    assert "bootcheck/w11" in output, output
    assert "did not finish" in output
    assert doctor.warnings == 1
    assert doctor.failures == 0


def test_doctor_leaves_a_running_checks_images_alone(config_path: Path, capsys):
    """The directory of a check that is in flight is being written to right now."""
    import vmbackup.cli as cli_module
    from vmbackup.db import Database

    config = load_config(str(config_path))
    root = Path(config.storage.staging) / "bootcheck" / "w11"
    root.mkdir(parents=True)
    (root / "w11-disk2000.raw").write_bytes(b"x" * 8192)

    db = Database(config.api.database)
    try:
        db.start_bootcheck(
            vm="w11", at_job=None, datastore="bkp_Vol", actor="cli", throwaway=None
        )
    finally:
        db.close()

    doctor = cli_module._Doctor()
    cli_module._doctor_staging(doctor, config, str(config.api.database))

    output = capsys.readouterr().out
    assert "no rebuilt images were left behind" in output, output
    assert doctor.warnings == 0


def test_a_plain_copy_of_the_history_is_stale_and_a_snapshot_is_not(
    config_path: Path, tmp_path: Path, capsys
):
    """The defect, and the fix, in one test.

    The database is in WAL mode: a `cp` of the .db file gives a database that
    opens cleanly and is missing everything committed since the last checkpoint —
    the failure mode that looks like success. Found while building the E4 proof,
    where a copy taken for isolation did not hold rows written minutes earlier.
    """
    import shutil
    import sqlite3

    from vmbackup.db import Database

    config = load_config(str(config_path))
    db = Database(config.api.database)
    # Copied *while the writer is running*, which is the situation the defect is
    # about: the row is committed, and it lives in the -wal file. Closing first
    # would checkpoint it and hide the whole problem.
    db.create_job(job_id="job-1", vm="w11", moid="vm-1", status="success",
                  verify=True, backup_type="full")
    try:
        plain = tmp_path / "copied.db"
        shutil.copy(config.api.database, str(plain))
        copied = sqlite3.connect(str(plain))
        try:
            stale = copied.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        except sqlite3.OperationalError:
            # A database young enough that its *schema* is still in the -wal file
            # copies to a file with no tables at all. Older, busier ones copy to a
            # complete-looking database missing the most recent rows; both are the
            # same defect, and the second is the one that fools people.
            stale = 0
        finally:
            copied.close()
    finally:
        db.close()

    snapshot = tmp_path / "snapshot.db"
    assert main(["--config", str(config_path), "db", "--snapshot", str(snapshot)]) == EXIT_OK

    fresh = sqlite3.connect(str(snapshot))
    try:
        complete = fresh.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    finally:
        fresh.close()

    assert stale == 0, "the copy is expected to miss the row; that is the trap"
    assert complete == 1
    assert "consistent copy" in capsys.readouterr().out
    # The history is handled like the appliance's own bundle handles it.
    assert oct(snapshot.stat().st_mode)[-3:] == "600"


def test_a_snapshot_will_not_overwrite_without_force(config_path: Path, tmp_path: Path, capsys):
    target = tmp_path / "snapshot.db"
    target.write_text("something else", encoding="utf-8")

    assert main(["--config", str(config_path), "db", "--snapshot", str(target)]) == EXIT_FAILURE

    assert "--force" in capsys.readouterr().err
    assert target.read_text(encoding="utf-8") == "something else"

    assert main(
        ["--config", str(config_path), "db", "--snapshot", str(target), "--force"]
    ) == EXIT_OK
    assert target.read_bytes()[:15] == b"SQLite format 3"


def test_the_sites_command_records_a_report_fetched_from_a_site(
    config_path: Path, tmp_path: Path, capsys
):
    """The pull direction: this appliance's API is loopback-only, so a report can
    arrive as a file somebody fetched from the site rather than as a POST."""
    import json

    from vmbackup.cli import main as cli_main

    report = {
        "site": "ACME-DESK",
        "agent_version": "0.1.1",
        "hypervisor": "hyperv",
        "generated_utc": utcnow_iso(),
        "vms": 1,
        "runs": 2,
        "repository": {"stored_bytes": 2007482880, "free_bytes": 1200000000000,
                       "total_bytes": 7900000000000},
        "last_error": "",
    }
    path = tmp_path / "ACME-DESK-report.json"
    path.write_text(json.dumps(report), encoding="utf-8")

    # The site has to be configured for its figures to be shown at all: an
    # ingested report from a name the manager does not carry is recorded, and
    # reported as pending.
    add_site(config_path, "ACME-DESK")

    assert cli_main(["--config", str(config_path), "sites", "--ingest", str(path)]) == 0
    assert "Recorded the report from 'ACME-DESK'" in capsys.readouterr().out

    assert cli_main(["--config", str(config_path), "sites"]) == 0
    output = capsys.readouterr().out
    assert "ACME-DESK" in output
    assert "2 run(s)" in output
    assert "1 VM(s)" in output


def test_the_sites_command_refuses_a_report_that_names_no_site(
    config_path: Path, tmp_path: Path, capsys
):
    """A report with no name cannot be stored under one, and guessing is how a
    site's figures end up attributed to another."""
    import json

    from vmbackup.cli import main as cli_main

    path = tmp_path / "nameless.json"
    path.write_text(json.dumps({"vms": 1, "runs": 2}), encoding="utf-8")

    assert cli_main(["--config", str(config_path), "sites", "--ingest", str(path)]) == 1
    assert "does not say which site" in capsys.readouterr().err


def site_report(**overrides) -> dict:
    """A site's report, the shape `site-intake.py` writes."""
    report = {
        "site": "ACME-DESK",
        "agent_version": "0.1.1",
        "hypervisor": "hyperv",
        # Now, not a fixed date: the site's age decides whether it reads as
        # `active` or `stale`, so a frozen default makes these tests fail two
        # days after they were written. Staleness tests pass an old stamp.
        "generated_utc": utcnow_iso(),
        "vms": 1,
        "runs": 1,
        "repository": {"stored_bytes": 2013542400, "free_bytes": 1210000000000,
                       "total_bytes": 7820000000000},
        "last_error": "",
    }
    report.update(overrides)
    return report


def add_site(config_path: Path, name: str, host: str = "203.0.113.198") -> None:
    """Add a site to the config, which is what makes it this manager's agent.

    The registry's allow-list is the manager's own configuration, not the
    database: a name that reports without being configured is `pending` and is
    deliberately shown without figures, because "0 VM(s)" printed about a
    stranger would read as an agent that is merely empty. So a test about a
    site's figures has to configure it, exactly as a deployment does.
    """
    text = config_path.read_text(encoding="utf-8")
    if f"sites:\n  {name}:" in text or f"\n  {name}:\n" in text:
        return
    config_path.write_text(
        text + f'sites:\n  {name}:\n    host: "{host}"\n    user: "admin"\n',
        encoding="utf-8",
    )


def record(config_path: Path, report: dict) -> None:
    from vmbackup.config import load_config

    add_site(config_path, str(report["site"]))
    database = Database(load_config(str(config_path)).api.database)
    try:
        database.record_site_report(str(report["site"]), report)
    finally:
        database.close()


def test_the_sites_listing_says_whether_the_images_boot(
    config_path: Path, capsys
):
    """The figures and the verdict are two different claims, so both are shown.

    "1.9 GiB stored" and "it boots" are not the same statement, and only one of
    them can be made by looking at a digest.
    """
    from vmbackup.cli import main as cli_main

    record(config_path, site_report(bootchecks={
        "never": 0, "passed": 1, "failed": 0, "inconclusive": 0,
        "checked": 1, "unproved_newest": 0,
    }))

    assert cli_main(["--config", str(config_path), "sites"]) == EXIT_OK
    output = capsys.readouterr().out
    assert "boot: last verdict passed (1/1 checked, 0 held image(s) unproved)" in output


def test_the_sites_listing_calls_an_older_agents_silence_unknown(
    config_path: Path, capsys
):
    """No boot-check block is not the same as no failures.

    An agent that predates the feature says nothing about booting, and printing
    "boot: ok" on its behalf would be the appliance claiming a guarantee nobody
    made.
    """
    from vmbackup.cli import main as cli_main

    record(config_path, site_report())

    assert cli_main(["--config", str(config_path), "sites"]) == EXIT_OK
    assert "boot: not reported by this site's agent" in capsys.readouterr().out


def test_doctor_fails_on_a_site_whose_image_did_not_boot(config_path: Path, capsys):
    """The one thing a digest cannot tell you, and the reason a site checks at all."""
    import vmbackup.cli as cli_module
    from vmbackup.config import load_config

    record(config_path, site_report(bootchecks={
        "never": 0, "passed": 0, "failed": 1, "inconclusive": 0,
        "checked": 1, "unproved_newest": 0,
    }))
    # After recording, for the same reason as the test below: recording a report
    # is what adds the site it came from to the configuration.
    config = load_config(str(config_path))

    doctor = cli_module._Doctor()
    cli_module._doctor_sites(doctor, config, str(config.api.database))

    output = capsys.readouterr().out
    assert "did not boot" in output, output
    assert doctor.failures == 1, output


def test_doctor_says_when_nothing_at_a_site_has_been_proved_to_boot(
    config_path: Path, capsys
):
    """Never checked is stated, not alarmed: a young site is normally unproved."""
    import vmbackup.cli as cli_module
    from vmbackup.config import load_config

    record(config_path, site_report(bootchecks={
        "never": 1, "passed": 0, "failed": 0, "inconclusive": 0,
        "checked": 0, "unproved_newest": 1,
    }))
    # Loaded after the report is recorded, because recording a report is what
    # makes the site a configured one it is recorded *from*.
    config = load_config(str(config_path))

    doctor = cli_module._Doctor()
    cli_module._doctor_sites(doctor, config, str(config.api.database))

    output = capsys.readouterr().out
    assert "no boot check recorded" in output, output
    assert "nothing there has been proved to boot" in output
    assert doctor.failures == 0 and doctor.warnings == 0, output


def test_the_sites_command_fetches_a_configured_site(
    config_path: Path, tmp_path: Path, capsys, monkeypatch
):
    """`sites --fetch` is what the timer runs: read the report, record it.

    The far end is a machine this appliance does not administer, so the fetch is
    stubbed here — what is under test is that the report is recorded, the age
    shown, and the exit status tells a timer whether the attempt worked.
    """
    import subprocess

    from vmbackup.cli import main as cli_main
    from vmbackup import sites as sites_module

    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + """
sites:
  ACME-DESK:
    host: "203.0.113.198"
    user: "admin"
""",
        encoding="utf-8",
    )

    report = site_report()
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps(report).encode(), b"")

    monkeypatch.setattr(sites_module.subprocess, "run", fake_run)

    assert cli_main(["--config", str(config_path), "sites", "--fetch"]) == EXIT_OK
    output = capsys.readouterr().out
    assert "Fetched 'ACME-DESK': 1 VM(s), 1 run(s)" in output
    assert "boot:" in output
    assert calls, "ssh was never invoked"
    assert calls[0][-2] == "admin@203.0.113.198"


def test_a_failed_fetch_exits_non_zero_so_a_timer_shows_it(
    config_path: Path, capsys, monkeypatch
):
    """The timer's unit state is the only place anything watches this appliance's
    own work, so a site that could not be read has to reach it."""
    import subprocess

    from vmbackup.cli import main as cli_main
    from vmbackup import sites as sites_module

    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + """
sites:
  ACME-DESK:
    host: "203.0.113.198"
    user: "admin"
""",
        encoding="utf-8",
    )

    def fake_run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 255, b"", b"Connection refused\n")

    monkeypatch.setattr(sites_module.subprocess, "run", fake_run)

    assert cli_main(["--config", str(config_path), "sites", "--fetch"]) == EXIT_FAILURE
    captured = capsys.readouterr()
    assert "FAILED to fetch 'ACME-DESK'" in captured.err
    assert "Connection refused" in captured.err


def test_fetching_with_no_sites_configured_says_so(config_path: Path, capsys):
    """Not an error: pushing is the design, and the timer is off in that case."""
    from vmbackup.cli import main as cli_main

    assert cli_main(["--config", str(config_path), "sites", "--fetch"]) == EXIT_OK
    assert "No sites are configured to fetch from" in capsys.readouterr().out


def test_fetching_a_site_that_is_not_configured_fails_loudly(
    config_path: Path, capsys
):
    from vmbackup.cli import main as cli_main

    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + """
sites:
  ACME-DESK:
    host: "203.0.113.198"
    user: "admin"
""",
        encoding="utf-8",
    )

    assert cli_main(
        ["--config", str(config_path), "sites", "--fetch", "NOPE"]
    ) == EXIT_FAILURE
    assert "no site named 'NOPE' is configured" in capsys.readouterr().err


def test_doctor_reports_the_fetch_key_of_a_configured_site(
    config_path: Path, capsys, monkeypatch
):
    """A private key another account can read is an account that can fetch as root."""
    import os

    import vmbackup.cli as cli_module
    from vmbackup.config import load_config

    key = config_path.parent / "site-fetch.key"
    key.write_text("not a real key\n", encoding="utf-8")
    os.chmod(key, 0o600)
    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + f"""
sites:
  ACME-DESK:
    host: "203.0.113.198"
    user: "admin"
    id_file: "{key}"
""",
        encoding="utf-8",
    )
    config = load_config(str(config_path))

    doctor = cli_module._Doctor()
    cli_module._doctor_sites(doctor, config, str(config.api.database))
    output = capsys.readouterr().out
    assert "fetch key for 'ACME-DESK' is root-only (mode 600)" in output, output
    assert doctor.failures == 0, output

    os.chmod(key, 0o644)
    doctor = cli_module._Doctor()
    cli_module._doctor_sites(doctor, config, str(config.api.database))
    output = capsys.readouterr().out
    assert "readable beyond root" in output, output
    assert doctor.failures == 1, output


def test_doctor_fails_when_a_configured_sites_key_is_gone(
    config_path: Path, capsys
):
    """A site that cannot be fetched is a config that lies about what it does."""
    import vmbackup.cli as cli_module
    from vmbackup.config import load_config

    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + """
sites:
  ACME-DESK:
    host: "203.0.113.198"
    user: "admin"
    id_file: "/nonexistent/site-fetch.key"
""",
        encoding="utf-8",
    )
    config = load_config(str(config_path))

    doctor = cli_module._Doctor()
    cli_module._doctor_sites(doctor, config, str(config.api.database))

    output = capsys.readouterr().out
    assert "fetch key is missing" in output, output
    assert doctor.failures == 1, output


# --- the registry, as the operator sees it ----------------------------------


def test_doctor_fails_when_a_stranger_is_reporting(
    config_path: Path, capsys
):
    """An agent this appliance never configured is talking to it.

    It is shown as a failure rather than a curiosity because the only way a name
    it does not carry can report at all is by holding the shared site token —
    which is either a misconfiguration or a credential that should not be out
    there. It is given no work either way.
    """
    import vmbackup.cli as cli_module
    from vmbackup.config import load_config

    database = Database(load_config(str(config_path)).api.database)
    try:
        database.record_site_report("STRANGER", site_report(site="STRANGER"))
    finally:
        database.close()

    config = load_config(str(config_path))
    doctor = cli_module._Doctor()
    cli_module._doctor_sites(doctor, config, str(config.api.database))

    output = capsys.readouterr().out
    assert "not one of this manager's configured sites" in output, output
    assert "given no work" in output, output
    assert doctor.failures == 1, output


def test_doctor_says_a_configured_agent_has_never_reported(config_path: Path, capsys):
    """Expected and silent, which is only visible because two lists are compared."""
    import vmbackup.cli as cli_module
    from vmbackup.config import load_config

    add_site(config_path, "NEVER-SEEN")
    config = load_config(str(config_path))
    doctor = cli_module._Doctor()
    cli_module._doctor_sites(doctor, config, str(config.api.database))

    output = capsys.readouterr().out
    assert "configured but has never reported" in output, output
    # A warning, not a failure: an appliance that has just been told about a site
    # is not broken until that site fails to appear.
    assert doctor.failures == 0 and doctor.warnings == 1, output


def test_the_sites_listing_shows_what_an_agent_accepts(config_path: Path, capsys):
    """The capability that decides what may be sent where, on the operator's screen."""
    from vmbackup.cli import main as cli_main

    record(config_path, site_report(
        identity={"name": "ACME-DESK", "kind": "agent", "version": "0.1.1",
                  "protocol": 1},
        capabilities={"job_kinds": ["verify"]},
    ))

    assert cli_main(["--config", str(config_path), "sites"]) == EXIT_OK
    output = capsys.readouterr().out
    assert "active" in output, output
    assert "accepts: verify" in output, output


def test_the_sites_listing_does_not_pretend_a_stranger_is_an_empty_agent(
    config_path: Path, capsys
):
    """`0 VM(s)` printed about a stranger would read as an agent that is merely empty."""
    from vmbackup.cli import main as cli_main
    from vmbackup.config import load_config

    database = Database(load_config(str(config_path)).api.database)
    try:
        database.record_site_report("STRANGER", site_report(site="STRANGER"))
    finally:
        database.close()

    assert cli_main(["--config", str(config_path), "sites"]) == EXIT_OK
    output = capsys.readouterr().out
    assert "STRANGER" in output
    assert "reporting, but not one of this manager's configured sites" in output
    assert "0 VM(s)" not in output




def test_doctor_asks_for_no_scratch_datastore_in_a_build_without_the_engine(
    config_path: Path, capsys, monkeypatch
):
    """A build without the old engine cannot boot-check here, so it does not ask
    for a datastore to do it on; the full build still does."""
    from vmbackup import vcenter

    monkeypatch.setattr(vcenter, "available", lambda: False)
    main(["--config", str(config_path), "doctor"])
    out = capsys.readouterr().out
    assert "boot checks run on the agents" in out
    assert "set bootcheck.datastore" not in out

    monkeypatch.setattr(vcenter, "available", lambda: True)
    main(["--config", str(config_path), "doctor"])
    assert "set bootcheck.datastore" in capsys.readouterr().out
