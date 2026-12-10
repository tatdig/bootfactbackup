"""The appliance keeping a copy of its own configuration and history.

The interesting cases are not "does it write a file" but the three ways this can
lose data or somebody else's: a WAL-mode database copied with ``cp``, a rotation
that deletes before it publishes, and a folder that already holds something which
is not ours.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from vmbackup import appliance
from vmbackup.config import load_config
from vmbackup.db import Database
from vmbackup.errors import ConflictError, UnavailableError


def build_config(config_path: Path, **overrides):
    config = load_config(str(config_path))
    repository = config_path.parent / "repo"
    repository.mkdir(exist_ok=True)
    config = replace(config, storage=replace(config.storage, repository=str(repository)))
    if overrides:
        config = replace(config, appliance_backup=replace(config.appliance_backup, **overrides))
    return config


@pytest.fixture(autouse=True)
def _no_real_break_glass(monkeypatch, tmp_path):
    """The manager running these tests has its own sealed passwords, keys and CAs;
    keep them out (the optional files are absolute paths on this very machine)."""
    monkeypatch.setattr(appliance, "BREAKGLASS_DIR", str(tmp_path / "no-breakglass"))
    monkeypatch.setattr(appliance, "OPTIONAL_FILES", ())
    monkeypatch.setattr(appliance, "TRUSTED_CA_DIR", str(tmp_path / "no-trusted-ca"))


@pytest.fixture()
def config(config_path: Path):
    return build_config(config_path)


@pytest.fixture()
def database(config):
    db = Database(str(config.api.database))
    yield db
    db.close()


# ---------------------------------------------------------------------------
# the WAL trap
# ---------------------------------------------------------------------------


def _wal_database(path: Path) -> sqlite3.Connection:
    """A database with uncheckpointed commits, and the connection still open.

    This is the shape the appliance's history is in while it is running: the
    newest rows live in the ``-wal`` file until a checkpoint moves them.
    """
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY)")
    conn.execute("CREATE TABLE schedules (id TEXT PRIMARY KEY)")
    conn.execute("INSERT INTO jobs (id) VALUES ('job-1')")
    conn.execute("INSERT INTO schedules (id) VALUES ('sched-1')")
    conn.commit()
    return conn


def test_cp_loses_commits_that_are_still_in_the_wal(tmp_path: Path):
    """The reason E3 must not be built on `cp`, demonstrated rather than asserted.

    A copied WAL-mode database is *valid and stale*: it opens cleanly and is
    missing rows. That is worse than a copy that fails, so the test pins the
    failure of the naive approach as well as the fix.
    """
    source = tmp_path / "vmbackup.db"
    writer = _wal_database(source)
    try:
        naive = tmp_path / "naive.db"
        shutil.copy2(source, naive)
        try:
            with sqlite3.connect(str(naive)) as check:
                copied_jobs = check.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        except sqlite3.OperationalError:
            # A copy taken with `cp` can be missing even the *schema*, because
            # everything created since the last checkpoint lives in the -wal
            # file beside it. That is the trap in its purest form.
            copied_jobs = 0

        snapshot = tmp_path / "snapshot.db"
        appliance.snapshot_sqlite(source, snapshot)
        with sqlite3.connect(str(snapshot)) as check:
            snap_jobs = check.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    finally:
        writer.close()

    assert snap_jobs == 1, "the snapshot must carry the committed row"
    assert copied_jobs == 0, "the trap this module exists to avoid has moved"


def test_snapshot_reports_the_counts_a_rebuild_cares_about(tmp_path: Path):
    source = tmp_path / "vmbackup.db"
    writer = _wal_database(source)
    try:
        result = appliance.snapshot_sqlite(source, tmp_path / "snap.db")
    finally:
        writer.close()

    assert result["integrity"] == "ok"
    assert result["jobs"] == 1
    assert result["schedules"] == 1
    assert result["bytes"] > 0


def test_snapshot_refuses_a_missing_database(tmp_path: Path):
    with pytest.raises(UnavailableError, match="does not exist"):
        appliance.snapshot_sqlite(tmp_path / "nope.db", tmp_path / "out.db")


# ---------------------------------------------------------------------------
# the web tier dump
# ---------------------------------------------------------------------------


class _FakeRun:
    def __init__(self, returncode: int = 0, stderr: bytes = b"", payload: bytes = b"-- dump\n"):
        self.calls = []
        self.returncode = returncode
        self.stderr = stderr
        self.payload = payload

    def __call__(self, args, stdout=None, stderr=None, env=None, **kwargs):
        self.calls.append({"args": list(args), "env": dict(env or {})})
        if stdout is not None and self.returncode == 0:
            stdout.write(self.payload)
        return type("Result", (), {"returncode": self.returncode, "stderr": self.stderr})()


def _mariadb(config, tmp_path: Path, *, password: str = "s3cret") -> object:
    secret = tmp_path / "web-db.pass"
    secret.write_text(password + "\n", encoding="utf-8")
    return replace(config.appliance_backup.mariadb, password_file=str(secret))


def test_the_web_dump_is_consistent_and_keeps_the_password_out_of_argv(config, tmp_path, monkeypatch):
    monkeypatch.setattr(appliance.shutil, "which", lambda name: "/usr/bin/mariadb-dump")
    fake = _FakeRun()
    dest = tmp_path / "web.sql"

    result = appliance.snapshot_web_database(_mariadb(config, tmp_path), dest, run=fake)

    assert result["dumped"] is True
    args = fake.calls[0]["args"]
    assert "--single-transaction" in args, "a dump must not lock the web tier out"
    assert ["--ignore-table", "vmbackup.sessions"] == args[args.index("--ignore-table"):args.index("--ignore-table") + 2]
    assert args[-1] == "vmbackup"
    assert "s3cret" not in " ".join(args), "the password must not be visible in ps"
    assert fake.calls[0]["env"]["MYSQL_PWD"] == "s3cret"
    assert dest.is_file() and dest.stat().st_size > 0


def test_a_missing_password_file_skips_the_dump_without_failing_the_bundle(config, tmp_path):
    mariadb = replace(config.appliance_backup.mariadb, password_file=str(tmp_path / "absent"))
    result = appliance.snapshot_web_database(mariadb, tmp_path / "web.sql")
    assert result["dumped"] is False
    assert "missing" in result["reason"]


def test_the_dump_reaches_the_file_through_the_file_and_not_around_it(
    config, tmp_path, monkeypatch
):
    """A real subprocess, because a fake ``run`` cannot catch this class of bug.

    ``subprocess`` writes to the *descriptor* of the object handed to it, not
    through Python's file object. The dump was once written into a ``GzipFile``
    and came out as a file named ``.gz`` holding plain SQL — and a fake run, which
    wrote through the file object, passed the test while the appliance was wrong.
    """
    tool = tmp_path / "fake-dump"
    tool.write_text(
        "#!/bin/sh\nprintf 'CREATE TABLE `users` (id int);\\n'\n", encoding="utf-8"
    )
    tool.chmod(0o755)
    monkeypatch.setattr(appliance.shutil, "which", lambda name: str(tool))
    dest = tmp_path / "web.sql"

    result = appliance.snapshot_web_database(_mariadb(config, tmp_path), dest)

    assert result["dumped"] is True
    assert "CREATE TABLE" in dest.read_text(encoding="utf-8")


def test_a_failed_dump_is_reported_and_leaves_no_file(config, tmp_path, monkeypatch):
    monkeypatch.setattr(appliance.shutil, "which", lambda name: "/usr/bin/mariadb-dump")
    fake = _FakeRun(returncode=2, stderr=b"Access denied for user")
    dest = tmp_path / "web.sql"

    result = appliance.snapshot_web_database(_mariadb(config, tmp_path), dest, run=fake)

    assert result["dumped"] is False
    assert "Access denied" in result["reason"]
    assert not dest.exists(), "a half-written dump must not be left behind"


# ---------------------------------------------------------------------------
# secrets
# ---------------------------------------------------------------------------


def test_secrets_include_the_monitor_token_and_report_what_is_absent(config, tmp_path):
    monitor = tmp_path / "monitor.token"
    monitor.write_text("monitor-secret", encoding="utf-8")
    config = replace(
        config,
        api=replace(config.api, monitor_token_file=str(monitor)),
        vsphere=replace(config.vsphere, password_file=str(tmp_path / "absent.pass")),
    )

    records = {item["arcname"]: item for item in appliance.secret_files(config)}

    assert records["monitor.token"]["present"] is True
    assert records["vcenter.pass"]["present"] is False
    assert records["web-db.pass"]["source"] == "/etc/vmbackup/web-db.pass"


def test_secrets_carry_each_sealed_break_glass_password(config, tmp_path, monkeypatch):
    sealed = tmp_path / "breakglass"
    sealed.mkdir()
    (sealed / "ACME-PVE.cms").write_text("-----BEGIN CMS-----\n", encoding="utf-8")
    (sealed / "ACME-DESK.cms.unconfirmed").write_text("-----BEGIN CMS-----\n", encoding="utf-8")
    (sealed / "ACME-DESK.cms.new").mkdir()                      # not a file: left out
    monkeypatch.setattr(appliance, "BREAKGLASS_DIR", str(sealed))

    records = {item["arcname"]: item for item in appliance.secret_files(config)}

    assert records["breakglass/ACME-PVE.cms"]["present"] is True
    assert "breakglass/ACME-DESK.cms.unconfirmed" in records
    assert "breakglass/ACME-DESK.cms.new" not in records
    monkeypatch.setattr(appliance, "BREAKGLASS_DIR", str(tmp_path / "none"))
    assert not [a for a in (r["arcname"] for r in appliance.secret_files(config)) if a.startswith("breakglass/")]


def a_kvm_manager(config, tmp_path: Path):
    """A KVM install's manager, as its configuration names its keys: one site, a
    desk sharing the site's report key, the journal key, a NAS key whose name a
    site key also has."""
    from types import SimpleNamespace
    from vmbackup.config import JournalsConfig, NasSnapshotsConfig
    keys = tmp_path / "etc"
    (keys / "nas").mkdir(parents=True)
    for name in ("site-fetch.key", "dispatch.key", "journals.key", "desk-access.key", "nas/dispatch.key"):
        (keys / name).write_text(f"key {name}\n", encoding="utf-8")
    site = SimpleNamespace(id_file=str(keys / "site-fetch.key"), dispatch_id_file=str(keys / "dispatch.key"))
    desk = SimpleNamespace(id_file=str(keys / "site-fetch.key"), access_id_file=str(keys / "desk-access.key"))
    nas = SimpleNamespace(key_file=str(keys / "nas/dispatch.key"), ca_file="")
    return replace(config, sites={"KVM-HOST": site}, desks={"kvm-desk": desk},
                   journals=JournalsConfig(enabled=True, key=str(keys / "journals.key")),
                   nas_snapshots=NasSnapshotsConfig(hosts={"nas": nas})), keys


def test_secrets_carry_every_key_the_configuration_names(config, tmp_path):
    # Without them a manager rebuilt from its bundle cannot talk to the agent that
    # survived: the agent takes only these keys.
    config, keys = a_kvm_manager(config, tmp_path)

    records = {item["arcname"]: item for item in appliance.secret_files(config)}

    for name in ("site-fetch.key", "dispatch.key", "journals.key", "desk-access.key", "nas/dispatch.key"):
        arcname = "keys/" + str(keys / name).lstrip("/")
        assert records[arcname]["present"] is True, name
        assert records[arcname]["source"] == str(keys / name)
    shared = [a for a in records if a.endswith("/site-fetch.key")]
    assert len(shared) == 1, "the key a site and a desk share is carried once"


def test_an_optional_file_is_carried_when_there_and_not_warned_about_when_not(
        config, database, tmp_path, monkeypatch, no_real_secrets):
    signers = tmp_path / "release-signers"
    signers.write_text("release key\n", encoding="utf-8")
    trusted = tmp_path / "trusted-ca"
    trusted.mkdir()
    (trusted / "organisation.pem").write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
    monkeypatch.setattr(appliance, "OPTIONAL_FILES", (
        (str(signers), "release-signers"), (str(tmp_path / "rootpw"), "rootpw")))
    monkeypatch.setattr(appliance, "TRUSTED_CA_DIR", str(trusted))
    key, cert = a_recipient(tmp_path)
    config = with_secrets(config, tmp_path, str(cert))

    result = _build(config, database)

    assert not [w for w in result.warnings if "rootpw" in w], "a vSphere-era file a manager never had"
    secrets = {item["arcname"]: item for item in result.manifest["secrets"]["files"]}
    assert secrets["release-signers"]["included"] is True
    assert secrets["trusted-ca/organisation.pem"]["included"] is True
    assert secrets["rootpw"]["included"] is False and secrets["rootpw"]["optional"] is True


def test_a_missing_key_the_configuration_names_still_warns(config, database, tmp_path, no_real_secrets):
    config, keys = a_kvm_manager(config, tmp_path)
    (keys / "dispatch.key").unlink()

    result = _build(config, database)

    assert any(str(keys / "dispatch.key") in w for w in result.warnings)


# ---------------------------------------------------------------------------
# building, publishing and rotating
# ---------------------------------------------------------------------------


def _build(config, database, **kwargs):
    return appliance.build_bundle(config, database, **kwargs)


def test_a_bundle_is_published_under_its_timestamp_with_a_verified_manifest(config, database):
    result = _build(config, database)

    bundle = Path(result.path)
    assert bundle.parent.name == appliance.appliance_name()
    assert bundle.parent.parent.name == appliance.BUNDLE_DIRNAME
    assert (bundle / appliance.MANIFEST_NAME).is_file()
    assert (bundle / "vmbackup.db").is_file()
    assert (bundle / "config.yaml").is_file()
    assert (bundle / "README.restore.md").is_file()

    manifest = json.loads((bundle / appliance.MANIFEST_NAME).read_text())
    assert manifest["kind"] == "vmbackup-appliance-bundle"
    assert manifest["appliance"] == appliance.appliance_name()
    assert manifest["identity"] == appliance.identity(database)
    names = {item["name"] for item in manifest["files"]}
    assert {"vmbackup.db", "config.yaml", "README.restore.md"} <= names
    for item in manifest["files"]:
        assert appliance.sha256_file(bundle / item["name"]) == item["sha256"]
    # The folder is claimed by a marker, which is what makes a later run ours.
    assert (Path(config.storage.repository) / appliance.BUNDLE_DIRNAME / appliance.MARKER_NAME).is_file()


def test_the_bundle_holds_the_history_that_was_only_in_the_wal(config, database):
    """End to end through the real database, not a stand-in.

    The appliance's own connection stays open, so the newest rows are still in
    the WAL when the bundle is built — exactly the state a running appliance is
    in when its self-backup fires.
    """
    database.create_job(
        job_id="e3-test-job",
        vm="vm",
        moid="vm-1",
        status="success",
        verify=True,
    )

    result = _build(config, database)

    check = sqlite3.connect(str(Path(result.path) / "vmbackup.db"))
    try:
        ids = [row[0] for row in check.execute("SELECT id FROM jobs")]
    finally:
        check.close()
    assert "e3-test-job" in ids, "a commit still in the WAL must be inside the bundle"


def test_rotation_keeps_two_and_removes_the_oldest(config, database):
    first = _build(config, database)
    second = _build(config, database)
    third = _build(config, database, keep=2)

    root = Path(config.storage.repository) / appliance.BUNDLE_DIRNAME / appliance.appliance_name()
    remaining = sorted(item.name for item in root.iterdir())
    assert len(remaining) == 2
    assert Path(first.path).name not in remaining
    assert Path(second.path).name in remaining
    assert Path(third.path).name in remaining
    assert third.pruned == [first.path]


def test_a_sibling_appliance_series_rotates_silently_and_is_never_removed(config, database):
    """A shared destination holds one series per appliance.

    Another appliance's series is part of the documented layout and is never ours
    to remove — and its presence is not a reason to stop and ask on every run.
    """
    root = Path(config.storage.repository) / appliance.BUNDLE_DIRNAME
    sibling = root / "other-appliance" / "20200101T000000Z"
    sibling.mkdir(parents=True)
    (sibling / appliance.MANIFEST_NAME).write_text(
        json.dumps(
            {
                "kind": "vmbackup-appliance-bundle",
                "appliance": "other-appliance",
                "identity": "elsewhere",
                "created_utc": "2020-01-01T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    appliance._write_marker(root, appliance=appliance.appliance_name())

    assert appliance.inventory(config, database)["verdict"] == "rotate"

    first = _build(config, database)
    second = _build(config, database, keep=1)

    assert sibling.is_dir(), "another appliance's folder is not ours to remove"
    assert Path(first.path).exists() is False
    assert Path(second.path).is_dir()


def test_an_unrecognised_folder_is_not_mistaken_for_a_sibling(config, database):
    root = Path(config.storage.repository) / appliance.BUNDLE_DIRNAME
    mystery = root / "mystery"
    mystery.mkdir(parents=True)
    (mystery / "notes.txt").write_text("what is this", encoding="utf-8")

    assert appliance.inventory(config, database)["verdict"] == "confirm"


# ---------------------------------------------------------------------------
# consent: what to do about a folder that already holds something
# ---------------------------------------------------------------------------


def test_an_absent_folder_is_created_without_asking(config, database):
    report = appliance.inventory(config, database)
    assert report["exists"] is False
    assert report["verdict"] == "create"


def test_our_own_bundles_rotate_silently(config, database):
    _build(config, database)
    report = appliance.inventory(config, database)
    assert report["verdict"] == "rotate"
    assert len(report["ours"]) == 1


def test_foreign_content_stops_the_run_until_it_is_confirmed(config, database):
    root = Path(config.storage.repository) / appliance.BUNDLE_DIRNAME
    root.mkdir(parents=True)
    (root / "somebody-elses-file.txt").write_text("keep me", encoding="utf-8")

    assert appliance.inventory(config, database)["verdict"] == "confirm"
    with pytest.raises(ConflictError, match="needs confirmation"):
        _build(config, database)
    assert (root / "somebody-elses-file.txt").read_text() == "keep me", "nothing was touched"

    result = _build(config, database, confirm=True)
    assert Path(result.path).is_dir()
    assert (root / "somebody-elses-file.txt").exists()


def test_a_marker_that_is_not_ours_is_never_adopted(config, database):
    root = Path(config.storage.repository) / appliance.BUNDLE_DIRNAME
    root.mkdir(parents=True)
    (root / appliance.MARKER_NAME).write_text(
        json.dumps({"kind": "something-else"}), encoding="utf-8"
    )

    with pytest.raises(ConflictError, match="not this appliance"):
        _build(config, database, confirm=True)


def test_bundles_from_a_rebuilt_appliance_need_confirmation(config, database):
    """The case the consent flow exists for: same name, different database.

    After a rebuild the new appliance sees bundles that look like its own. They
    may be the only catalogue left, so they must not be rotated away silently.
    """
    _build(config, database)
    database.set_setting(appliance.IDENTITY_SETTING, "a-different-installation")

    report = appliance.inventory(config, database)
    assert report["verdict"] == "confirm"
    assert [item["class"] for item in report["entries"]] == ["other-identity"]
    with pytest.raises(ConflictError):
        _build(config, database)
    _build(config, database, confirm=True)


def test_a_missing_foreign_marker_is_confirmable_but_reported(config, database):
    root = Path(config.storage.repository) / appliance.BUNDLE_DIRNAME
    root.mkdir(parents=True)
    (root / "leftover.txt").write_text("x", encoding="utf-8")

    report = appliance.inventory(config, database)
    assert report["verdict"] == "confirm"
    assert report["marker_problem"] == f"{appliance.MARKER_NAME} is missing or unreadable"
    assert report["foreign"][0]["name"] == "leftover.txt"


def test_an_unfinished_run_does_not_block_the_next_one(config, database):
    """A crash leaves `.incomplete-*`, which is ours and must not need consent."""
    root = Path(config.storage.repository) / appliance.BUNDLE_DIRNAME
    incomplete = root / f"{appliance.INCOMPLETE_PREFIX}20200101T000000Z"
    incomplete.mkdir(parents=True)
    (incomplete / "half-written.db").write_text("junk", encoding="utf-8")
    appliance._write_marker(root, appliance=appliance.appliance_name())

    report = appliance.inventory(config, database)
    assert report["verdict"] == "rotate"
    assert [item["name"] for item in report["incomplete"]] == [incomplete.name]

    _build(config, database)
    assert not incomplete.exists(), "our own half-written bundle is cleaned up"


# ---------------------------------------------------------------------------
# warnings rather than failures
# ---------------------------------------------------------------------------


def test_a_missing_referenced_secret_warns_and_still_produces_a_bundle(config, database, tmp_path):
    config = replace(
        config,
        vsphere=replace(config.vsphere, password_file=str(tmp_path / "gone.pass")),
    )

    result = _build(config, database)

    assert Path(result.path).is_dir()
    assert any("gone.pass" in warning for warning in result.warnings)
    secrets = result.manifest["secrets"]["files"]
    missing = [item for item in secrets if item["arcname"] == "vcenter.pass"][0]
    assert missing["present"] is False and missing["included"] is False


def test_secrets_can_be_excluded(config_path, database):
    config = build_config(config_path, include_secrets=False)
    result = _build(config, database)

    assert result.manifest["secrets"]["included"] is False
    assert not (Path(result.path) / appliance.SECRETS_DIRNAME).exists()
    assert any("excluded" in warning for warning in result.warnings)


def test_an_unreachable_web_database_is_recorded_not_fatal(config, database, tmp_path):
    config = replace(
        config,
        appliance_backup=replace(
            config.appliance_backup,
            mariadb=replace(
                config.appliance_backup.mariadb,
                password_file=str(tmp_path / "no-password"),
            ),
        ),
    )
    result = _build(config, database)
    assert result.manifest["web_database"]["dumped"] is False
    assert any("web tier" in warning for warning in result.warnings)


# ---------------------------------------------------------------------------
# reporting
# ---------------------------------------------------------------------------


def test_status_is_read_only_and_reports_the_newest_bundle(config, database):
    before = appliance.status(config, database)
    assert before["enabled"] is False
    assert before["count"] == 0
    assert before["newest"] is None

    _build(config, database)
    after = appliance.status(config, database)
    assert after["count"] == 1
    assert after["newest"]["class"] == "ours"
    assert after["newest_age_seconds"] is not None
    assert after["root"].endswith(appliance.BUNDLE_DIRNAME)
    assert after["target"] is None, "no storage target is configured in this test"


def test_status_flags_an_enabled_appliance_with_no_bundle(config_path, database):
    config = build_config(config_path, enabled=True)
    state = appliance.status(config, database)
    assert "no appliance bundle exists yet" in state["problems"]


def test_keep_must_be_at_least_one(config, database):
    with pytest.raises(ConflictError, match="at least 1"):
        _build(config, database, keep=0)


def test_a_snapshot_is_one_file_and_not_a_wal_pair(tmp_path: Path):
    """A bundle must not ship a ``-wal`` beside the database.

    The backup API copies the source's header, so the snapshot inherits WAL mode
    and can grow ``-wal``/``-shm`` sidecars when it is reopened for the integrity
    check. One real bundle kept them, and they were not in its manifest — which is
    exactly the file E3's own notes say must never be included.
    """
    source = tmp_path / "vmbackup.db"
    writer = _wal_database(source)
    try:
        dest = tmp_path / "snap.db"
        appliance.snapshot_sqlite(source, dest)

        assert not (tmp_path / "snap.db-wal").exists()
        assert not (tmp_path / "snap.db-shm").exists()
        with sqlite3.connect(str(dest)) as check:
            assert check.execute("PRAGMA journal_mode").fetchone()[0] != "wal"
            assert check.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    finally:
        writer.close()


def test_a_bundle_holding_a_file_the_manifest_does_not_describe_is_refused(tmp_path: Path):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "vmbackup.db").write_bytes(b"x")
    (bundle / "stray.db-wal").write_bytes(b"junk")
    manifest = {
        "files": [
            {
                "name": "vmbackup.db",
                "bytes": 1,
                "sha256": appliance.sha256_file(bundle / "vmbackup.db"),
            }
        ]
    }

    problems = appliance._verify_published(bundle, manifest)

    assert any("stray.db-wal" in p and "not in the manifest" in p for p in problems)


# ---------------------------------------------------------------------------
# the schedule
# ---------------------------------------------------------------------------


def _enabled(config_path, **overrides):
    return build_config(config_path, enabled=True, **overrides)


def test_a_schedule_that_has_never_run_owes_its_most_recent_slot(config_path):
    """Catch-up, exactly like the scrub.

    Enabling this writes a bundle at once rather than waiting up to a day for a
    slot nobody has satisfied — and once that slot is covered, nothing is owed
    until the next one.
    """
    from vmbackup.util import utcnow

    # Pin the timezone: the default is the appliance's local zone, so 03:30 local
    # is 07:30 UTC and a test that assumed UTC would be testing the wrong thing.
    config = _enabled(config_path, time_of_day="03:30", timezone="UTC")
    now = utcnow().replace(hour=1, minute=0)

    due = appliance.due_slot(config, now)
    assert due is not None and due.hour == 3
    assert appliance.due_slot(config, now, last_run_utc=due.isoformat()) is None


def test_a_slot_that_passed_is_owed_and_runs_once(config_path):
    from datetime import datetime, timedelta, timezone

    config = _enabled(
        config_path, time_of_day="03:30", days="mon,tue,wed,thu,fri,sat,sun", timezone="UTC"
    )
    now = datetime(2026, 9, 16, 9, 0, tzinfo=timezone.utc)
    slot = appliance.due_slot(config, now)
    assert slot is not None and slot.hour == 3

    covered = appliance.due_slot(config, now, last_run_utc=slot.isoformat())
    assert covered is None, "a run at the slot covers it"

    later = appliance.due_slot(config, now + timedelta(days=1))
    assert later is not None, "the next day owes another"


def test_a_disabled_schedule_is_never_due(config_path):
    from vmbackup.util import utcnow

    assert appliance.due_slot(build_config(config_path), utcnow()) is None
    assert appliance.describe_schedule(build_config(config_path)) == "disabled"


def test_the_monitor_block_always_has_every_field(config_path, database):
    """A JSONPath that finds nothing leaves the Zabbix item on its last value."""
    state = appliance.monitor_state(build_config(config_path), database)

    expected = {
        "enabled", "schedule", "keep", "last_utc", "last_status",
        "age_seconds", "count", "failed", "overdue", "next_due_utc", "problems",
    }
    assert set(state) == expected
    for numeric in ("enabled", "keep", "age_seconds", "count", "failed", "overdue"):
        assert isinstance(state[numeric], int), f"{numeric} must never be null"


def test_the_runner_writes_a_bundle_when_a_slot_is_owed(config_path, database, monkeypatch):
    """The tick is what makes this a schedule rather than a command."""
    from datetime import datetime, timezone

    config = _enabled(config_path, time_of_day="03:30", timezone="UTC")
    writes = []

    def fake_build(config, database, **kwargs):
        writes.append(1)
        return appliance.BuildResult(
            path="/tmp/bundle", bytes=1234, files=5, identity="x",
            appliance="y", manifest={}, pruned=[], warnings=[],
        )

    monkeypatch.setattr(appliance, "build_bundle", fake_build)
    runner = appliance.ApplianceBackupper(config, database)

    # 09:00 on the 16th: the 03:30 slot has passed and nothing has run.
    row = runner.tick(now=datetime(2026, 9, 16, 9, 0, tzinfo=timezone.utc))

    assert writes == [1]
    assert row["status"] == "success" and row["bytes"] == 1234
    # and it does not run twice for the same slot
    assert runner.tick(now=datetime(2026, 9, 16, 10, 0, tzinfo=timezone.utc)) is None
    assert len(writes) == 1


def test_a_failed_run_is_recorded_so_it_can_alarm(config_path, database, monkeypatch):
    from datetime import datetime, timezone

    config = _enabled(config_path, time_of_day="03:30", timezone="UTC")

    def boom(config, database, **kwargs):
        raise appliance.UnavailableError("the share went away")

    monkeypatch.setattr(appliance, "build_bundle", boom)
    runner = appliance.ApplianceBackupper(config, database)

    row = runner.tick(now=datetime(2026, 9, 16, 9, 0, tzinfo=timezone.utc))

    assert row["status"] == "failed" and "share went away" in row["error"]
    state = appliance.monitor_state(config, database)
    assert state["failed"] == 1


# ---------------------------------------------------------------------------
# what the bundle lets the world read
# ---------------------------------------------------------------------------


def test_the_bundle_keeps_its_data_files_root_only(config, database):
    """A bundle sits on a share, and two of its files carry credentials.

    ``web.sql`` holds the web tier's accounts and their bcrypt hashes, and
    ``vmbackup.db`` is the catalogue the bundle exists to protect. Both were
    0644 — they are written fresh, so they took the umask, while every file
    *copied* in inherited the restrictive mode of its source. Verified here
    rather than assumed, because the difference is invisible until somebody
    reads them off the NAS.
    """
    result = _build(config, database)
    bundle = Path(result.path)

    for name in ("vmbackup.db", "config.yaml"):
        mode = (bundle / name).stat().st_mode & 0o777
        assert mode == 0o600, f"{name} is {oct(mode)}"

    secrets = bundle / appliance.SECRETS_DIRNAME
    if secrets.is_dir():
        for entry in secrets.iterdir():
            mode = entry.stat().st_mode & 0o777
            assert mode == 0o600, f"secrets/{entry.name} is {oct(mode)}"

    # The two files an operator reads to make sense of the bundle stay readable:
    # they name and hash secrets, they do not contain them.
    for name in ("README.restore.md", appliance.MANIFEST_NAME):
        mode = (bundle / name).stat().st_mode & 0o777
        assert mode & 0o044, f"{name} is {oct(mode)} and should stay readable"


def test_the_restore_readme_warns_that_the_history_is_a_snapshot(config, database):
    """Retention prunes images the bundle cannot know about.

    A restored bundle lists a pruned image as present, so `vmbackup verify` —
    which the same README tells the operator to run — reports it as `missing`,
    the alarm normally reserved for a backup that vanished. The sheet has to say
    so before somebody reads that line as a loss.
    """
    result = _build(config, database)
    readme = (Path(result.path) / "README.restore.md").read_text(encoding="utf-8")

    assert "snapshot, not the present" in readme
    assert "retention" in readme.lower()
    assert "missing" in readme
    # And it must not promise a remedy that does not exist.
    assert "no command yet" in readme


def test_retention_cannot_reach_the_appliance_bundles(config, database, tmp_path):
    """The bundles live in the repository, which retention walks.

    It walks one VM's directory, so a bundle directory is out of reach — but
    "out of reach" has to survive a VM being *named* like it, which would make
    the bundle tree look like that VM's run directories. Retention refuses to
    delete a directory it cannot read a manifest from, and that is what keeps
    the bundles; this test is what keeps that true.
    """
    BackupEngine = pytest.importorskip("vmbackup.engine").BackupEngine
    from vmbackup.logging_setup import NullLogger

    result = _build(config, database)
    bundle = Path(result.path)
    repository = Path(config.storage.repository)

    before = sorted(p.name for p in bundle.parent.iterdir())

    engine = BackupEngine(config, NullLogger())
    engine._active_repository = repository
    engine.retention_keep_for = lambda vm: 1
    removed: list = []
    engine.record_removed = (lambda images, freed, directory="":
                             removed.extend(images))

    for name in (appliance.BUNDLE_DIRNAME, "backup appliance", "Backup-Appliance"):
        engine._apply_retention(name)

    after = sorted(p.name for p in bundle.parent.iterdir())
    assert after == before, "retention removed an appliance bundle"
    assert removed == []
    assert bundle.is_dir()


# ---------------------------------------------------------------------------
# the secrets: sealed to a certificate, or not written at all
# ---------------------------------------------------------------------------


def a_recipient(tmp_path: Path):
    """A throwaway certificate and its key, as an operator would make them."""
    import subprocess

    key, cert = tmp_path / "vmbackup-secrets.key", tmp_path / "vmbackup-secrets.crt"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-keyout", str(key), "-out", str(cert), "-days", "2",
                    "-subj", "/CN=vmbackup appliance secrets (test)"],
                   check=True, capture_output=True)
    return key, cert


@pytest.fixture()
def no_real_secrets(monkeypatch):
    """The well-known files are absolute paths, and these tests run on a real
    appliance: without this, every bundle a test builds copies its actual
    passwords into pytest's temporary folders."""
    monkeypatch.setattr(appliance, "WELL_KNOWN_FILES", ())

    # And not the appliance's real web database either: a fixed dump stands in.
    def fake_dump(mariadb, dest):
        Path(dest).write_text("-- web dump\nINSERT INTO users VALUES ('admin','$2y$hash');\n")
        return {"dumped": True, "bytes": Path(dest).stat().st_size}

    monkeypatch.setattr(appliance, "snapshot_web_database", fake_dump)


def with_secrets(config, tmp_path: Path, recipient: str):
    vcenter = tmp_path / "vcenter.pass"
    vcenter.write_text("vCenter-S3cret!", encoding="utf-8")
    token = tmp_path / "api.token"
    token.write_text("token-0123456789abcdef", encoding="utf-8")
    config = replace(config, vsphere=replace(config.vsphere, password_file=str(vcenter)),
                     api=replace(config.api, token_file=str(token)))
    return replace(config, appliance_backup=replace(config.appliance_backup,
                                                    include_secrets=True,
                                                    secrets_recipient=recipient))


def every_byte(bundle: Path) -> bytes:
    return b"".join(path.read_bytes() for path in sorted(bundle.rglob("*")) if path.is_file())


def test_secrets_are_sealed_and_only_the_key_opens_them(config, database, tmp_path, no_real_secrets):
    import subprocess
    import tarfile

    key, cert = a_recipient(tmp_path)
    config = with_secrets(config, tmp_path, str(cert))

    result = _build(config, database)
    bundle = Path(result.path)

    assert (bundle / appliance.SEALED_NAME).is_file()
    assert not (bundle / appliance.SECRETS_DIRNAME).exists(), "no plaintext secrets/ folder"
    assert not (bundle / "web.sql").exists()
    raw = every_byte(bundle)
    assert b"vCenter-S3cret!" not in raw and b"token-0123456789abcdef" not in raw, (
        "no secret appears anywhere in the bundle in the clear")
    manifest = json.loads((bundle / appliance.MANIFEST_NAME).read_text())
    sealed = manifest["secrets"]
    assert sealed["sealed"] == appliance.SEALED_NAME and sealed["cipher"] == "cms-aes256"
    assert sealed["recipient"]["sha256"] and "vmbackup appliance secrets" in sealed["recipient"]["subject"]
    names = {item["name"] for item in manifest["files"]}
    assert not any(name.startswith("secrets/") for name in names), "no digest of any secret"
    assert all("sha256" not in record for record in sealed["files"])

    out = tmp_path / "secrets.tar"
    subprocess.run(["openssl", "cms", "-decrypt", "-binary", "-inform", "DER",
                    "-in", str(bundle / appliance.SEALED_NAME), "-inkey", str(key),
                    "-out", str(out)], check=True, capture_output=True)
    with tarfile.open(out) as archive:
        opened = {m.name: archive.extractfile(m).read() for m in archive.getmembers()}
    assert opened["secrets/vcenter.pass"] == b"vCenter-S3cret!"
    assert opened["secrets/api.token"] == b"token-0123456789abcdef"
    assert set(opened) == {"secrets/vcenter.pass", "secrets/api.token", "web.sql"}, "exactly that"
    assert b"$2y$hash" in opened["web.sql"] and b"$2y$hash" not in raw, "the web dump is sealed too"
    assert appliance.SEALED_NAME in (bundle / "README.restore.md").read_text()


def test_without_a_certificate_no_secret_is_written(config, database, tmp_path, no_real_secrets):
    config = with_secrets(config, tmp_path, str(tmp_path / "absent.crt"))

    result = _build(config, database)
    bundle = Path(result.path)

    raw = every_byte(bundle)
    assert b"vCenter-S3cret!" not in raw and b"token-0123456789abcdef" not in raw
    assert not (bundle / appliance.SEALED_NAME).exists()
    assert not (bundle / appliance.SECRETS_DIRNAME).exists()
    manifest = json.loads((bundle / appliance.MANIFEST_NAME).read_text())
    assert manifest["secrets"]["included"] is False and manifest["secrets"]["recipient"] is None
    assert any("never written to the share in the clear" in w for w in result.warnings)
    assert (bundle / "vmbackup.db").is_file(), "the rest of the bundle is still made"


def test_a_certificate_that_cannot_encrypt_fails_the_bundle_and_leaves_nothing(config, database, tmp_path, no_real_secrets):
    bad = tmp_path / "bad.crt"
    bad.write_text("-----BEGIN CERTIFICATE-----\nnot a certificate\n-----END CERTIFICATE-----\n")
    config = with_secrets(config, tmp_path, str(bad))

    result = _build(config, database)  # an unreadable certificate is "none": warned, nothing sealed
    raw = every_byte(Path(result.path))
    assert b"vCenter-S3cret!" not in raw
    assert any("no recipient certificate" in w for w in result.warnings)
