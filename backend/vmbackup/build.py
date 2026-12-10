"""Which commit this code was built from.

``__version__`` changes only with a release (0.1.1 until the first public one,
0.2.0), so it cannot say whether an update landed (seen 2026-10-14: an agent
update could only be confirmed by waiting for its next capture). The commit can. Whatever installs the code -
an agent's update bundle (deploy/agent/build-agent-update.sh,
deploy/docker/build-bundle.sh) or the manager's upgrade (deploy/upgrade-manager.sh)
- writes ``_build.py`` into the package beside this file; agents put it in their
report, the manager shows it on the Agents page beside its own.

A checkout that was never built has no ``_build.py``: the commit is then unknown
(""), never guessed. ``_build.py`` is not in the repository (.gitignore).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional, Tuple

#: Written at install by a manager installed from a signed release: the keys it
#: takes later releases from (deploy/verify-release.sh).
PINNED_SIGNERS = Path("/etc/vmbackup/release-signers")
#: A KVM install's manager: what its host asks of it, among others --update
#: (deploy/kvm/manager-host-command.sh).
KVM_HOST_COMMAND = Path("/usr/local/sbin/bootfact-host-command")
#: What Docker and Podman put in every container.
CONTAINER_MARKERS = (Path("/.dockerenv"), Path("/run/.containerenv"))


def code_version() -> Dict[str, str]:
    """``{"commit": <full sha or "">, "built_utc": <stamp or "">}``."""
    try:
        from . import _build  # type: ignore[attr-defined]  # noqa: PLC0415
    except ImportError:
        return {"commit": "", "built_utc": ""}
    return {"commit": str(getattr(_build, "COMMIT", "") or ""),
            "built_utc": str(getattr(_build, "BUILT_UTC", "") or "")}


def release(*, pinned: Path = PINNED_SIGNERS, host_command: Path = KVM_HOST_COMMAND,
            container_markers: Tuple[Path, ...] = CONTAINER_MARKERS) -> Dict[str, Any]:
    """This manager's release, for its web interface: the commit and build time,
    how it was installed (so the page can say how it is updated) and whether it
    takes only signed releases. Read from this machine alone: the manager never
    asks anyone whether a newer release exists.

    ``install``: "kvm" (bootfact-kvm-install.sh, updated from the host), "container"
    (deploy/container/install.sh, updated with upgrade.sh on the Docker host) or
    "manager" (installed on its own machine, updated with upgrade-manager.sh).
    ``signed``: True when it pins release keys, False when it was installed from a
    development build; None in a container, whose pin is on the Docker host.
    """
    install = "kvm" if host_command.is_file() else \
        "container" if any(marker.exists() for marker in container_markers) else "manager"
    signed: Optional[bool] = None if install == "container" else pinned.is_file()
    return {**code_version(), "install": install, "signed": signed}


def module_text(commit: str, built_utc: str) -> str:
    """The ``_build.py`` an installer writes."""
    return (f'"""Written when this code was built; see vmbackup.build."""\n'
            f"COMMIT = {commit!r}\nBUILT_UTC = {built_utc!r}\n")


def short(commit: str) -> str:
    return commit[:10] if commit else ""


__all__ = ["code_version", "module_text", "release", "short"]
