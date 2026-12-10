"""The repository's agent-only directories, closed at every report."""

import os
import stat

import pytest

from vmbackup import repoperms


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def test_the_agent_only_directories_are_closed_and_the_node_hand_overs_left_alone(tmp_path):
    for name in ("repository", "staging", "luns", "dump", "bootfact", "import"):
        (tmp_path / name).mkdir()
        os.chmod(tmp_path / name, 0o775)
    result = repoperms.secure(tmp_path)
    assert result["private"] and len(result["changed"]) == 3
    for name in ("repository", "staging", "luns"):
        assert mode(tmp_path / name) == 0o700
    for name in ("dump", "bootfact", "import"):
        assert mode(tmp_path / name) == 0o775, "a Proxmox node writes there as its own user"
    assert repoperms.secure(tmp_path)["changed"] == [], "nothing to do the second time"


def test_a_missing_directory_is_not_a_problem(tmp_path):
    (tmp_path / "repository").mkdir()
    assert repoperms.secure(tmp_path)["private"]


def test_the_report_carries_it():
    from pathlib import Path
    intake = (Path(__file__).resolve().parents[2] / "deploy" / "agent" / "site-intake.py").read_text()
    assert '"repository_access": site_repository_access(root)' in intake


def test_linux_archives_are_owner_only():
    from pathlib import Path
    module = Path(__file__).resolve().parents[1] / "vmbackup" / "linuxcapture.py"
    if not module.is_file():
        pytest.skip("this build has no Linux computers")
    source = module.read_text()
    assert "os.chmod(staging / archive, 0o600)" in source
    assert 'os.chmod(layout / "pve-config.db", 0o600)' in source
