"""Three months of the agents' and desks' journals, kept on the manager."""

from __future__ import annotations

import io
import os
import subprocess
import time
from pathlib import Path

import pytest

from vmbackup import journals
from vmbackup.config import ConfigError, load_config

MID = "76e2cce70cbf465e881c07f6e7549d5f"
OLD = f"{MID}/system@0005a1-0000000000001234-0006410e3a2b1c00.journal"
NEW = f"{MID}/user-1000@0005a2-0000000000005678-0006411f00000000.journal"


class FakeSsh:
    """The remote side, vmbackup-journal-share: `list`, and each file's bytes on `cat FILE`."""

    def __init__(self, files, fail=()):
        self.files, self.fail, self.cats = files, set(fail), []

    def run(self, argv, **kwargs):
        listing = "".join(f"{path} {len(data)} {mtime}\n" for path, (data, mtime) in self.files.items())
        listing += f"{MID}/system.journal 999 1790000000\n"              # the active file: never pulled
        listing += "../../etc/shadow@x.journal 1 1\n"                     # not a name: ignored
        return subprocess.CompletedProcess(argv, 0, listing, "")

    def popen(self, argv, stdin=None, stdout=None, stderr=None):
        if argv[0] == "ssh":
            verb, path = argv[-1].split(" ", 1)
            assert verb == "cat"
            self.cats.append(path)
            return _Proc(io.BytesIO(self.files[path][0]), 1 if path in self.fail else 0)
        return subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=stdout)


class _Proc:
    def __init__(self, stream, code):
        self.stdout, self._code = stream, code

    def wait(self):
        return self._code


@pytest.fixture
def real_pipe():
    """zstd reads the fake ssh's bytes: feed them through a real pipe."""
    real = subprocess.Popen

    def popen(argv, stdin=None, stdout=None, **kwargs):
        if argv[0] == "zstd":
            proc = real(argv, stdin=subprocess.PIPE, stdout=stdout)
            proc.stdin.write(stdin.read())
            proc.stdin.close()
            return proc
        raise AssertionError(argv)

    return popen


def pull(fake, out, real_pipe):
    def popen(argv, **kwargs):
        return fake.popen(argv) if argv[0] == "ssh" else real_pipe(argv, **kwargs)
    return journals.pull_host("ACME-PVE", "admin@192.0.2.7", "/k", out, run=fake.run, popen=popen)


def test_only_archived_files_are_pulled_compressed_and_once(tmp_path, real_pipe):
    fake = FakeSsh({OLD: (b"old journal bytes" * 100, 1789000000.0), NEW: (b"newer" * 50, 1790000000.0)})
    first = pull(fake, tmp_path, real_pipe)
    assert first == {"host": "ACME-PVE", "pulled": 2, "kept_already": 0, "problems": []}
    kept = tmp_path / "ACME-PVE" / (OLD + ".zst")
    assert subprocess.run(["zstd", "-dc", str(kept)], capture_output=True).stdout == b"old journal bytes" * 100
    assert kept.stat().st_mtime == 1789000000.0, "its age is the journal's"
    assert sorted(fake.cats) == sorted([OLD, NEW]), "neither the active file nor a path-shaped name"
    second = pull(fake, tmp_path, real_pipe)
    assert second["pulled"] == 0 and second["kept_already"] == 2


def test_a_failed_copy_leaves_nothing_behind(tmp_path, real_pipe):
    fake = FakeSsh({OLD: (b"x" * 10, 1789000000.0)}, fail={OLD})
    outcome = pull(fake, tmp_path, real_pipe)
    assert outcome["pulled"] == 0 and "copy failed" in outcome["problems"][0]
    assert not list(tmp_path.rglob("*.zst*")), "no partial file to be mistaken for a kept one"


def test_files_past_the_retention_are_removed(tmp_path):
    old = tmp_path / "ACME-DESK" / MID / "a@1.journal.zst"
    new = tmp_path / "ACME-DESK" / MID / "b@2.journal.zst"
    old.parent.mkdir(parents=True)
    for path, age_days in ((old, 91), (new, 89)):
        path.write_bytes(b"x")
        stamp = time.time() - age_days * 86400
        os.utime(path, (stamp, stamp))
    assert journals.prune(tmp_path, 90) == 1
    assert not old.exists() and new.exists()


def test_one_machine_that_cannot_be_reached_stops_no_other(tmp_path):
    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 255, "", "Connection timed out")
    said = []
    outcomes = journals.pull_all({"ACME-PVE": "admin@192.0.2.7", "ACME-DESK": "admin@192.0.2.8"}, "/k", tmp_path, 90,
                                 run=run, log=said.append)
    assert [o["host"] for o in outcomes] == ["ACME-DESK", "ACME-PVE"]
    assert all("Connection timed out" in o["problems"][0] for o in outcomes) and len(said) == 2


def test_the_hosts_are_an_explicit_list(config_path: Path):
    text = config_path.read_text()
    config_path.write_text(text + "\njournals:\n  enabled: true\n  hosts:\n    ACME-PVE: admin@203.0.113.207\n")
    settings = load_config(str(config_path)).journals
    assert settings.enabled and settings.hosts == {"ACME-PVE": "admin@203.0.113.207"} and settings.keep_days == 90
    config_path.write_text(text + "\njournals:\n  hosts:\n    ACME-PVE: 'admin@host; rm -rf /'\n")
    with pytest.raises(ConfigError):
        load_config(str(config_path))


SHARE = Path(__file__).resolve().parents[2] / "deploy/journals/vmbackup-journal-share"


@pytest.mark.parametrize("command, ok", [
    ("list", True),
    (f"cat {OLD}", True),
    ("list /etc", False),
    ("cat /etc/shadow", False),
    (f"cat {MID}/../../etc/shadow@x.journal", False),
    (f"cat {MID}/system.journal", False),
    (f"cat {OLD} {NEW}", False),
    ("sh -c id", False),
    ("", False),
])
def test_the_journal_key_lists_and_copies_archived_files_and_nothing_else(command, ok, tmp_path):
    root = tmp_path / "journal" / MID
    root.mkdir(parents=True)
    (root / OLD.split("/")[1]).write_bytes(b"archived")
    script = SHARE.read_text().replace("JOURNAL=/var/log/journal", f"JOURNAL={tmp_path / 'journal'}")
    done = subprocess.run(["bash", "-c", script], env={"SSH_ORIGINAL_COMMAND": command, "PATH": "/usr/bin:/bin"},
                          capture_output=True)
    assert (done.returncode == 0) is ok, done.stderr
    if command.startswith("cat") and ok:
        assert done.stdout == b"archived"
    if command == "list":
        assert done.stdout.decode().split()[0] == OLD


def test_a_file_already_past_the_retention_is_not_fetched(tmp_path, real_pipe):
    """The prune would delete it again and the next pull fetch it again, hourly."""
    fake = FakeSsh({OLD: (b"x" * 10, 1789000000.0), NEW: (b"y" * 10, 1790000000.0)})

    def popen(argv, **kwargs):
        return fake.popen(argv) if argv[0] == "ssh" else real_pipe(argv, **kwargs)
    outcome = journals.pull_host("ACME-PVE", "admin@192.0.2.7", "/k", tmp_path, run=fake.run, popen=popen,
                                 keep_days=90, now=1790000000.0 + 89 * 86400)
    assert outcome["pulled"] == 1 and fake.cats == [NEW]
