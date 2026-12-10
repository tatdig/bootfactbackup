"""Static checks that the suite must fail on a name that does not exist.

Regression guard for a real production outage: during the nbdkit refactor the
`pump_output` import was dropped from engine.py while `_run_with_progress` kept
calling `_pump_output`. Nothing imported that module attribute at collection
time, the call sat behind a running hypervisor job, and no test drove the
userspace conversion path -- so 449 unit tests passed while *every* backup died
with `NameError: name '_pump_output' is not defined` the moment it reached
conversion. The first symptom was a 06:00 scheduled job failing on a customer VM.

These tests would have caught it in the normal edit/commit loop, without a
hypervisor and without running a real backup.
"""

from __future__ import annotations

import importlib
import pkgutil
from pathlib import Path
from typing import List

import pytest

pyflakes_api = pytest.importorskip(
    "pyflakes.api", reason="pyflakes is a dev extra (pip install -e '.[dev]')"
)
from pyflakes import messages as pyflakes_messages  # noqa: E402

PACKAGE_ROOT = Path(__file__).resolve().parent.parent / "vmbackup"
DEPLOY_ROOT = Path(__file__).resolve().parent.parent.parent / "deploy"

# The classes that turn into a NameError at runtime. Kept narrow on purpose:
# unused imports and local variables are reported by pyflakes too, but they are
# untidy rather than fatal, and failing the suite on them would train people to
# ignore this test.
FATAL_MESSAGE_TYPES = (
    pyflakes_messages.UndefinedName,
    pyflakes_messages.UndefinedLocal,
    pyflakes_messages.UndefinedExport,
)


class _Collector:
    """A pyflakes reporter that keeps messages instead of printing them."""

    def __init__(self) -> None:
        self.messages: List[object] = []
        self.syntax_errors: List[str] = []

    def flake(self, message) -> None:  # noqa: ANN001 - pyflakes' own type
        self.messages.append(message)

    def unexpectedError(self, filename, msg) -> None:  # noqa: ANN001
        self.syntax_errors.append(f"{filename}: {msg}")

    def syntaxError(self, filename, msg, lineno, offset, text) -> None:  # noqa: ANN001
        self.syntax_errors.append(f"{filename}:{lineno}: {msg}")


def source_files() -> List[Path]:
    """Every module in the package under test, discovered on disk.

    Resolved from this file rather than from an installed copy so the check
    always inspects the working tree that is being edited.
    """
    return sorted(PACKAGE_ROOT.rglob("*.py"))


def test_the_package_has_modules_to_check():
    """Guard against the checker silently passing because it found no files."""
    assert len(source_files()) >= 15


def site_scripts() -> List[Path]:
    """The Python that runs at a remote site, which is not importable from here.

    These live outside the package and are installed by hand on a machine 300
    miles away, so nothing else in the suite imports or exercises them. That is
    exactly the shape of the `_pump_output` outage: code no test reaches, whose
    first symptom is a NameError during a real run. It happened again -- a
    refactor left `site-bootcheck.py` calling a name it no longer defined, and
    the failure only appeared after a 3 GiB image had been staged and the host
    had been asked to boot it.
    """
    return sorted((DEPLOY_ROOT / "hyperv").glob("*.py"))


def undefined_name_problems(paths: List[Path]) -> List[str]:
    problems: List[str] = []

    for path in paths:
        collector = _Collector()
        pyflakes_api.check(path.read_text(encoding="utf-8"), str(path), collector)

        for message in collector.messages:
            if isinstance(message, FATAL_MESSAGE_TYPES):
                # pyflakes stores a format string plus its args; without the
                # substitution the report reads "undefined name %r".
                detail = message.message % message.message_args
                problems.append(f"{path.name}:{message.lineno}: {detail}")

        for error in collector.syntax_errors:
            problems.append(error)

    return problems


def test_no_undefined_names_in_the_package():
    """No module may reference a name that does not exist.

    This is the exact check that was missing when `_pump_output` disappeared.
    """
    problems = undefined_name_problems(source_files())

    assert not problems, "Undefined names or syntax errors found:\n" + "\n".join(problems)


def test_no_undefined_names_in_the_site_scripts():
    """The same check for the code that only runs at the far end of the link."""
    scripts = site_scripts()
    assert scripts, "no site scripts found; the check would pass vacuously"

    problems = undefined_name_problems(scripts)

    assert not problems, "Undefined names or syntax errors found:\n" + "\n".join(problems)


def test_every_module_imports_cleanly():
    """Import every module: catches bad imports and module-level errors.

    A missing or misspelled import raises here, where the traceback names the
    module immediately, instead of inside a long-running job.
    """
    failures: List[str] = []

    for module in pkgutil.walk_packages([str(PACKAGE_ROOT)], prefix="vmbackup."):
        try:
            importlib.import_module(module.name)
        except Exception as exc:  # noqa: BLE001 - the point is to report anything
            failures.append(f"{module.name}: {type(exc).__name__}: {exc}")

    assert not failures, "Modules failed to import:\n" + "\n".join(failures)


def test_every_site_script_can_be_run_as_a_program():
    """A script that is only ever executed has nothing to complain to.

    Found live: a rewrite of `site-bootcheck.py` kept every function and dropped
    the `__main__` guard, so running it did nothing and exited 0 — which looked
    exactly like "nothing to check". Every one of these is a systemd ExecStart.
    """
    missing = [
        path.name
        for path in site_scripts()
        if 'if __name__ == "__main__":' not in path.read_text(encoding="utf-8")
    ]
    assert not missing, f"no __main__ guard, so running them does nothing: {missing}"
