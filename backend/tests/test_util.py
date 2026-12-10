"""Path and time helpers."""

from __future__ import annotations

import shutil
import tempfile

from pathlib import Path

import pytest
from vmbackup.util import readable_by, safe_slug, timestamp_slug, to_iso, utcnow_iso


def test_safe_slug_keeps_ordinary_names():
    assert safe_slug("w11") == "w11"
    assert safe_slug("Win Server 2019") == "Win-Server-2019"
    assert safe_slug("db_prod-01.example") == "db_prod-01.example"


def test_safe_slug_cannot_escape_a_directory():
    # A VM name is attacker-influenced input as far as the filesystem is
    # concerned; none of these may produce a path component that traverses.
    for hostile in ("../../etc/passwd", "..", ".", "/absolute/path", "a/../../b"):
        slug = safe_slug(hostile)
        assert slug not in ("", ".", "..")
        assert "/" not in slug
        assert ".." not in slug


def test_safe_slug_falls_back_when_nothing_survives():
    assert safe_slug("///") == "vm"
    assert safe_slug("", fallback="disk") == "disk"


def test_utcnow_iso_format():
    value = utcnow_iso()
    assert value.endswith("Z")
    assert len(value) == 20
    assert value[4] == "-" and value[10] == "T"


def test_timestamp_slug_is_filename_safe():
    value = timestamp_slug()
    assert value.endswith("Z")
    assert all(character.isalnum() for character in value)


def test_to_iso_handles_none():
    assert to_iso(None) is None


# ---------------------------------------------------------------------------
# readable_by: "can THAT user read it?", not "can I?"
# ---------------------------------------------------------------------------
#
# This exists because asking the wrong question hid a real outage. The monitoring
# token was group-readable for the Zabbix agent, but the directory holding it was
# mode 0710 owned by the web tier — so the agent could not traverse into it. A
# check run as root reported the file as perfectly readable the whole time.
#
# The tree is built under /tmp rather than in pytest's tmp_path on purpose:
# pytest's own directory is 0700 owned by the test runner, so a simulated
# unrelated user is denied at that boundary and every assertion would be testing
# pytest instead of the helper.


@pytest.fixture
def open_tree():
    """A world-traversable root, so only the modes under test matter."""
    path = Path(tempfile.mkdtemp(prefix="vmbackup-perm-", dir="/tmp"))
    path.chmod(0o755)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def test_readable_by_allows_the_owner(open_tree):
    target = open_tree / "secret"
    target.write_text("x")
    target.chmod(0o600)
    info = target.stat()

    ok, reason = readable_by(target, uid=info.st_uid, gid=info.st_gid)
    assert ok, reason


def test_readable_by_allows_a_member_of_the_group(open_tree):
    target = open_tree / "secret"
    target.write_text("x")
    target.chmod(0o640)
    info = target.stat()

    ok, reason = readable_by(
        target, uid=info.st_uid + 5000, gid=info.st_gid, groups=[info.st_gid]
    )
    assert ok, reason


def test_readable_by_refuses_an_unrelated_user(open_tree):
    target = open_tree / "secret"
    target.write_text("x")
    target.chmod(0o640)
    info = target.stat()

    ok, reason = readable_by(target, uid=info.st_uid + 5000, gid=info.st_gid + 5000)

    assert not ok
    assert "does not allow read" in reason


def test_readable_by_refuses_when_the_directory_denies_traverse(open_tree):
    """The exact production failure.

    The file is group-readable and the *directory* denies traverse to everyone
    else, which is what actually blocked the Zabbix agent. Checking the file
    alone, as `os.access` does for the current user, says it is perfectly fine.
    """
    guarded = open_tree / "guarded"
    guarded.mkdir()
    guarded.chmod(0o710)
    target = guarded / "token"
    target.write_text("x")
    target.chmod(0o640)
    info = target.stat()

    ok, reason = readable_by(target, uid=info.st_uid + 5000, gid=info.st_gid + 5000)

    assert not ok
    assert "does not allow traverse" in reason
    assert "guarded" in reason


def test_readable_by_walks_every_parent(open_tree):
    """A denial several levels up is still a denial."""
    deep = open_tree / "a" / "b" / "c"
    deep.mkdir(parents=True)
    target = deep / "token"
    target.write_text("x")
    target.chmod(0o644)
    (open_tree / "a" / "b").chmod(0o700)
    info = target.stat()

    ok, reason = readable_by(target, uid=info.st_uid + 5000, gid=info.st_gid + 5000)

    assert not ok
    assert "/b" in reason


def test_readable_by_treats_root_as_always_able(open_tree):
    target = open_tree / "secret"
    target.write_text("x")
    target.chmod(0o000)

    ok, reason = readable_by(target, uid=0, gid=0)
    assert ok, reason
