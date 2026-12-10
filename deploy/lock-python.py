#!/usr/bin/env python3
"""Write deploy/requirements.lock: the manager's Python libraries, as tested.

Run with the development venv's Python, after the test suite has passed in it:

    .venv/bin/python deploy/lock-python.py          # writes the lock
    .venv/bin/python deploy/lock-python.py --check  # says whether it is current

The libraries are the ones the backend needs (its requirements, and theirs, as
this venv resolved them - not the development tools), at the versions this venv
has; each with the SHA-256 of every file PyPI holds for that version, so every
platform installs (x86_64, ARM, any manylinux). The installs take nothing else:
``pip install --require-hashes --no-deps -r requirements.lock`` (deploy/install.sh,
the manager container). PyPI's files are not signed; these hashes, inside the
signed release, are what vouches for them. Refreshed every release, so a library's
security fix arrives tested; THIRD-PARTY-NOTICES.md is updated with it (a test
compares the two).
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from importlib import metadata
from pathlib import Path

from packaging.markers import default_environment
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

LOCK = Path(__file__).resolve().parent / "requirements.lock"
ROOT = "vmbackup"
#: What builds the backend itself (pip install --no-build-isolation): pinned here,
#: by choice, so building takes nothing unpinned either. A venv's own setuptools
#: (65 with Python 3.11) cannot build a wheel without `wheel`; from 70.1 it can.
#: A release some weeks old, moved on deliberately.
BUILD_TOOLS = {"setuptools": "84.0.0"}
HEADER = """\
# The manager's Python libraries, at the versions its tests passed with, and the
# hash of every file PyPI holds for each (deploy/lock-python.py writes this; do not
# edit by hand). Installed with: pip install --require-hashes --no-deps -r requirements.lock
"""


def runtime_closure(root: str = ROOT) -> dict:
    """{canonical name: (name, version)} of what ``root`` needs, recursively."""
    env = default_environment()
    found: dict = {}
    todo = [root]
    while todo:
        dist = metadata.distribution(todo.pop())
        for line in dist.requires or []:
            req = Requirement(line)
            if req.marker and not req.marker.evaluate({**env, "extra": ""}):
                continue                     # an extra (dev, ...) or another platform's
            key = canonicalize_name(req.name)
            if key in found:
                continue
            installed = metadata.distribution(req.name)
            found[key] = (installed.metadata["Name"], installed.version)
            todo.append(req.name)
    return found


def file_hashes(name: str, version: str) -> list:
    url = f"https://pypi.org/pypi/{name}/{version}/json"
    with urllib.request.urlopen(url, timeout=60) as answer:
        files = json.load(answer)["urls"]
    hashes = sorted({f["digests"]["sha256"] for f in files if not f.get("yanked")})
    if not hashes:
        raise SystemExit(f"PyPI has no files for {name} {version}")
    return hashes


def render(closure: dict) -> str:
    lines = [HEADER]
    wanted = {**closure, **{canonicalize_name(n): (n, v) for n, v in BUILD_TOOLS.items()}}
    for key in sorted(wanted):
        name, version = wanted[key]
        hashes = file_hashes(name, version)
        lines.append(f"{name}=={version} \\\n" + " \\\n".join(f"    --hash=sha256:{h}" for h in hashes) + "\n")
    return "".join(lines)


def pinned(text: str) -> dict:
    """{canonical name: version} of a lock's text."""
    out = {}
    for line in text.splitlines():
        if "==" in line and not line.startswith((" ", "#")):
            name, version = line.split(" ", 1)[0].split("==")
            out[canonicalize_name(name)] = version
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="compare the lock with this venv; change nothing")
    args = parser.parse_args()
    closure = runtime_closure()
    wanted = {key: version for key, (_, version) in closure.items()}
    wanted.update({canonicalize_name(n): v for n, v in BUILD_TOOLS.items()})
    if args.check:
        have = pinned(LOCK.read_text()) if LOCK.exists() else {}
        if have == wanted:
            print(f"{LOCK.name} is current: {len(have)} libraries")
            return 0
        for key in sorted(set(have) | set(wanted)):
            if have.get(key) != wanted.get(key):
                print(f"  {key}: lock {have.get(key, '-')}, venv {wanted.get(key, '-')}")
        print(f"{LOCK.name} is not current: run {Path(__file__).name} (after the suite passes)")
        return 1
    LOCK.write_text(render(closure))
    print(f"wrote {LOCK} ({len(closure)} libraries, and {', '.join(BUILD_TOOLS)} to build the backend)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
