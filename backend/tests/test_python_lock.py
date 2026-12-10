"""The manager's Python libraries are pinned by hash (2026-10-31).

The release signature vouches for Bootfact's own files; the libraries came from
PyPI at install time, at whatever version was newest (a fresh install picked
versions the tests had never run, with a library more), and PyPI signs nothing.
deploy/requirements.lock pins each at the version this venv has - the one the
suite passes with - with the hash of every file PyPI holds for it, and every
install takes only that. The OS packages are left to the distribution, which signs
them and ships their security fixes.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
LOCK = REPO / "deploy/requirements.lock"


def locker():
    spec = importlib.util.spec_from_file_location("lock_python", REPO / "deploy/lock-python.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["lock_python"] = module
    spec.loader.exec_module(module)
    return module


def test_the_lock_pins_exactly_the_libraries_the_suite_runs_with():
    """Fails when a library in the venv moved and the lock did not: run deploy/lock-python.py."""
    module = locker()
    wanted = {key: version for key, (_, version) in module.runtime_closure().items()}
    wanted.update({module.canonicalize_name(n): v for n, v in module.BUILD_TOOLS.items()})
    assert module.pinned(LOCK.read_text()) == wanted


def test_every_library_has_hashes_and_nothing_else_is_named():
    body = "\n".join(line for line in LOCK.read_text().splitlines() if not line.startswith("#"))
    entry = re.compile(r"^[A-Za-z0-9_.-]+==[A-Za-z0-9_.+-]+ \\\n(?:    --hash=sha256:[0-9a-f]{64}(?: \\)?\n)+", re.M)
    found = entry.findall(body + "\n")
    assert len(found) == len(locker().pinned(LOCK.read_text())) > 10
    assert entry.sub("", body + "\n").strip() == "", "something in the lock that is not a pinned, hashed library"


def test_every_install_takes_only_the_lock_and_builds_without_reaching_out():
    for path in ("deploy/install.sh", "deploy/upgrade-manager.sh", "deploy/container/Containerfile"):
        text = (REPO / path).read_text()
        assert "--require-hashes --no-deps" in text and "requirements.lock" in text, path
        assert "--no-build-isolation --no-index" in text, path
        assert re.search(r'pip"? check', text), path
        assert "install --upgrade pip" not in text, path
        assert "PIP_DISABLE_PIP_VERSION_CHECK=1" in text, path  # pip's own check for a newer pip


def test_the_notices_name_every_library_in_the_lock_at_its_version():
    """THIRD-PARTY-NOTICES.md lists what an install downloads: refreshed with the lock."""
    notices = (REPO / "THIRD-PARTY-NOTICES.md").read_text()
    listed = {
        locker().canonicalize_name(name): version
        for name, version in re.findall(r"^\| ([A-Za-z0-9_.-]+) \| ([0-9][A-Za-z0-9_.+-]*) \|", notices, re.M)
    }
    assert listed == locker().pinned(LOCK.read_text())
