"""A manager put back from its own backup (vmbackup.appliancerestore).

Each test builds a real bundle, sealed to a throwaway certificate as an
administrator would make one, then restores it. The manager's own folders are
this test's temporary ones (ALLOWED, patched): the restore refuses anything else.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest

from tests.test_appliance import (_build, _no_real_break_glass, a_recipient, build_config,  # noqa: F401
                                  config, database, no_real_secrets, with_secrets)
from vmbackup import appliance, appliancerestore
from vmbackup.errors import BadRequestError, ConflictError
import vmbackup


@pytest.fixture()
def ours(monkeypatch, tmp_path, config):
    """The manager's own folders, for this test: where its config and files are."""
    workspace = str(Path(config.path).parent)
    monkeypatch.setattr(appliancerestore, "ALLOWED",
                        (workspace + "/", str(tmp_path) + "/", "/root/.ssh/known_hosts"))


@pytest.fixture()
def sealed(config, database, tmp_path, no_real_secrets, ours):  # noqa: F811
    """A bundle with two secrets and the web dump, and the key and certificate."""
    key, cert = a_recipient(tmp_path)
    config = with_secrets(config, tmp_path, str(cert))
    database.set_setting("marker", "before the loss")
    result = _build(config, database)
    return config, Path(result.path), key, cert


def loaded():
    calls = []

    def web(dump, mariadb):
        calls.append((dump, mariadb.name))
    return calls, web


def test_the_manager_comes_back_as_the_bundle_has_it(sealed, database):  # noqa: F811
    config, bundle, key, cert = sealed
    vcenter, token = Path(config.vsphere.password_file), Path(config.api.token_file)
    # The loss: the secrets gone or different, the history empty, the config changed.
    vcenter.unlink()
    token.write_text("a new install's token")
    os.chmod(token, 0o640)
    database.set_setting("marker", "a fresh manager")
    database.close()
    Path(config.path).write_text("# a fresh manager's config\n")
    calls, web = loaded()

    result = appliancerestore.restore(bundle, key.read_bytes(), str(cert), config_path=config.path,
                                      running=vmbackup.__version__, web=web, log=lambda line: None)

    assert vcenter.read_text() == "vCenter-S3cret!" and oct(vcenter.stat().st_mode & 0o777) == "0o600"
    assert token.read_text() == "token-0123456789abcdef"
    assert oct(token.stat().st_mode & 0o777) == "0o640", "a file that was there keeps its mode"
    assert "fresh manager" not in Path(config.path).read_text()
    history = sqlite3.connect(config.api.database)
    assert history.execute("SELECT value FROM settings WHERE key = 'marker'").fetchone()[0] == "before the loss"
    assert calls and b"$2y$hash" in calls[0][0], "the accounts are loaded"
    assert result["accounts"] is True and str(vcenter) in result["files"]


def test_the_wrong_key_changes_nothing(sealed, tmp_path):
    config, bundle, key, cert = sealed
    other = tmp_path / "other"
    other.mkdir()
    other_key, _ = a_recipient(other)
    before = Path(config.path).read_bytes()
    with pytest.raises(ConflictError, match="not the certificate's"):
        appliancerestore.restore(bundle, other_key.read_bytes(), str(cert), config_path=config.path,
                                 running=vmbackup.__version__, web=loaded()[1], log=lambda line: None)
    assert Path(config.path).read_bytes() == before


def test_the_wrong_certificate_is_refused(sealed, tmp_path):
    config, bundle, key, cert = sealed
    other = tmp_path / "other"
    other.mkdir()
    other_key, other_cert = a_recipient(other)
    with pytest.raises(ConflictError, match="sealed to the certificate"):
        appliancerestore.restore(bundle, other_key.read_bytes(), str(other_cert), config_path=config.path,
                                 running=vmbackup.__version__, web=loaded()[1], log=lambda line: None)


def test_something_that_is_not_a_key_is_refused(sealed):
    config, bundle, key, cert = sealed
    with pytest.raises(BadRequestError, match="not a private key"):
        appliancerestore.restore(bundle, cert.read_bytes(), str(cert), config_path=config.path,
                                 running=vmbackup.__version__, web=loaded()[1], log=lambda line: None)


def test_a_changed_file_in_the_bundle_is_refused(sealed):
    config, bundle, key, cert = sealed
    with (bundle / "vmbackup.db").open("ab") as handle:
        handle.write(b"x")
    with pytest.raises(ConflictError, match="does not check"):
        appliancerestore.restore(bundle, key.read_bytes(), str(cert), config_path=config.path,
                                 running=vmbackup.__version__, web=loaded()[1], log=lambda line: None)


def test_a_manifest_naming_a_place_outside_the_managers_folders_writes_nothing(sealed):
    """The share is writable by more than the manager; the manifest is not signed."""
    config, bundle, key, cert = sealed
    manifest = json.loads((bundle / appliance.MANIFEST_NAME).read_text())
    manifest["secrets"]["files"][0]["source"] = "/etc/sudoers.d/given"
    (bundle / appliance.MANIFEST_NAME).write_text(json.dumps(manifest))
    before = Path(config.path).read_bytes()
    with pytest.raises(ConflictError, match="outside the manager's own folders: /etc/sudoers.d/given"):
        appliancerestore.restore(bundle, key.read_bytes(), str(cert), config_path=config.path,
                                 running=vmbackup.__version__, web=loaded()[1], log=lambda line: None)
    assert Path(config.path).read_bytes() == before
    assert not Path("/etc/sudoers.d/given").exists()


def test_older_code_than_the_bundle_is_refused(sealed):
    config, bundle, key, cert = sealed
    with pytest.raises(ConflictError, match="newer than this manager's 0.1.0"):
        appliancerestore.restore(bundle, key.read_bytes(), str(cert), config_path=config.path,
                                 running="0.1.0", web=loaded()[1], log=lambda line: None)


def test_the_newest_bundle_is_found_and_a_named_one_too(tmp_path):
    root = tmp_path / "backup-appliance"
    for stamp in ("20261101T000000Z-000001", "20261102T000000Z-000001"):
        (root / "bootfact-manager" / stamp).mkdir(parents=True)
        (root / "bootfact-manager" / stamp / appliance.MANIFEST_NAME).write_text("{}")
    (root / "bootfact-manager" / ".incomplete-x").mkdir()
    assert appliancerestore.find_bundle(root).name == "20261102T000000Z-000001"
    assert appliancerestore.find_bundle(root, "20261101T000000Z-000001").name == "20261101T000000Z-000001"
    (root / "other-manager" / "20261103T000000Z-000001").mkdir(parents=True)
    (root / "other-manager" / "20261103T000000Z-000001" / appliance.MANIFEST_NAME).write_text("{}")
    with pytest.raises(ConflictError, match="name the bundle"):
        appliancerestore.find_bundle(root)
    assert appliancerestore.find_bundle(root, "other-manager/20261103T000000Z-000001").parent.name == "other-manager"
    with pytest.raises(ConflictError, match="no backup of a manager"):
        appliancerestore.find_bundle(tmp_path / "empty")


def test_the_cli_needs_the_key(config_path, capsys):
    from vmbackup.cli import EXIT_USAGE, main

    assert main(["--config", str(config_path), "appliance", "--restore"]) == EXIT_USAGE
    assert "--key-file" in capsys.readouterr().err


def test_the_manager_s_own_folders_are_the_ones_its_backup_carries():
    """Found on the 0.2.0 test install (2026-11-24): the backup carried the monitoring
    token from /etc/vmbackup-monitor/, and the restore refused it as outside."""
    from vmbackup import appliance

    assert appliancerestore.allowed("/etc/vmbackup-monitor/token")
    assert appliancerestore.allowed("/etc/vmbackup/site-fetch.key")
    assert not appliancerestore.allowed("/etc/sudoers.d/given")
    assert not appliancerestore.allowed("/etc/vmbackup-monitor/../sudoers.d/given")
    assert not appliancerestore.allowed("/etc/vmbackup-monitorx/token")
    for source, _ in appliance.WELL_KNOWN_FILES:
        assert appliancerestore.allowed(source), source


def test_a_public_half_left_beside_a_restored_key_is_made_to_match_it(tmp_path):
    """Found on the 0.2.0 test install (2026-11-24): the fresh install had made a site
    fetch key, its .pub stayed beside the restored private key, ssh offered that
    public half, and the agent refused the manager."""
    import subprocess

    old, new = tmp_path / "old", tmp_path / "site-fetch.key"
    for path in (old, new):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)], check=True)
    new.write_bytes(old.read_bytes())          # the restore put the backup's key back
    assert (new.parent / "site-fetch.key.pub").read_text() != (tmp_path / "old.pub").read_text()
    assert appliancerestore.match_public_half(new)
    restored = subprocess.run(["ssh-keygen", "-y", "-f", str(new)], capture_output=True, text=True).stdout.split()[:2]
    assert (new.parent / "site-fetch.key.pub").read_text().split()[:2] == restored
    assert (tmp_path / "old.pub").read_text().split()[:2] == restored
    # Not a key, or no .pub beside it: left alone.
    token = tmp_path / "api.token"
    token.write_text("not a key")
    (tmp_path / "api.token.pub").write_text("kept")
    assert not appliancerestore.match_public_half(token)
    assert (tmp_path / "api.token.pub").read_text() == "kept"
    assert not appliancerestore.match_public_half(old.with_name("absent.key"))


def test_the_web_dump_is_loaded_by_an_account_that_owns_its_database_only(monkeypatch):
    """2c-restore review: the sealed part is encrypted, not signed, so its web.sql
    is not trusted - never root, no client commands, no local files."""
    import subprocess
    from types import SimpleNamespace

    monkeypatch.setattr(appliancerestore.shutil, "which", lambda tool: f"/usr/bin/{tool}")
    calls = []

    def run(argv, **kw):
        calls.append((argv, kw.get("input"), (kw.get("env") or {}).get("MYSQL_PWD")))
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    appliancerestore.load_web(b"\\! touch /tmp/x\nINSERT INTO users VALUES (1);\n",
                              SimpleNamespace(name="vmbackup"), run=run)
    make, load, drop = calls
    assert "-uroot" in make[0] and b"GRANT ALL PRIVILEGES ON `vmbackup`.* TO 'vmbackup_restore'@'localhost'" in make[1]
    assert b"*.*" not in make[1] and b"WITH GRANT" not in make[1]
    assert "-uroot" not in load[0] and "--user=vmbackup_restore" in load[0]
    assert {"--binary-mode", "--local-infile=0", "--one-database"} <= set(load[0]) and load[0][-1] == "vmbackup"
    assert load[2] and load[2].encode() in make[1], "the throwaway account's own password, in the environment"
    assert b"DROP USER IF EXISTS 'vmbackup_restore'@'localhost'" in drop[1]
    with pytest.raises(ConflictError):
        appliancerestore.load_web(b"", SimpleNamespace(name="x`; GRANT ALL ON *.* TO evil; --"), run=run)
