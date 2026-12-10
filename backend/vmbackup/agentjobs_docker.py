"""A Docker host's jobs: a project's capture, restore and restore check
(vmbackup.dockercapture, vmbackup.dockerrestore).

Moved out of the agent's job runner (``site-jobs.py``) 2026-10-29, carve-out
step 2, no behaviour change. The runner loads this module for its hypervisor and
binds itself as :data:`core`: the log, the site's configuration, the repository
and the defaults are the runner's, read at call time.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

#: The job runner that loaded this module (bound before every call).
core = None


def bind(runner) -> None:
    global core
    core = runner


def capture_project(vm: str, params: Dict[str, Any], args, progress=None) -> Dict[str, Any]:
    """Back one Docker project up now: its definition, its data, its unregistered images.

    ``vm`` is the project's name as the inventory lists it — a Compose project,
    or a standalone container's name. Crash-consistent in this phase, and the
    run says so (:mod:`vmbackup.dockercapture`).
    """
    from vmbackup.dockercapture import capture_docker
    from vmbackup.sitejobs import capture_readiness

    config = Path(getattr(args, "site_config", "") or core.DEFAULT_SITE_CONFIG)
    site = dict(core.read_site_config(config) or {})
    site.setdefault("hypervisor", "docker")
    ready, reason = capture_readiness(site)
    if not ready:
        return {"state": "failed", "evidence": "",
                "detail": f"this docker site cannot capture yet: {reason}",
                "metrics": {"status": "refused"}}

    def note(message: str) -> None:
        core.log(message)
        if progress is not None:
            progress("running", message.strip())

    note(f"capturing project {vm} (crash-consistent)")
    return capture_docker(
        vm,
        root=Path(core.repository_root(config, getattr(args, "root", ""))),
        site_name=core.agent_name(config, getattr(args, "agent", "")),
        site=site,
        log=note,
    )


def restore_docker(vm: str, params: Dict[str, Any], args, progress=None) -> Dict[str, Any]:
    """Bring a Docker project's data and images back beside the running one
    (vmbackup.dockerrestore): new volumes and a folder, never the project's own."""
    from vmbackup import dockerrestore

    config = Path(getattr(args, "site_config", "") or core.DEFAULT_SITE_CONFIG)

    def note(message: str) -> None:
        core.log(message)
        if progress is not None:
            progress("running", message.strip())

    return dockerrestore.restore_docker(vm, dict(params, vm=vm),
                                        root=Path(core.repository_root(config, getattr(args, "root", ""))), log=note)


def bootcheck_docker(vm: str, params: Dict[str, Any], args, progress=None) -> Dict[str, Any]:
    """The restore check: the project restored in isolation, started, judged by its
    health checks and removed (vmbackup.dockerrestore.check_docker)."""
    from vmbackup import dockerrestore
    from vmbackup.dockercapture import project_settings

    config = Path(getattr(args, "site_config", "") or core.DEFAULT_SITE_CONFIG)

    def say(message: str) -> None:
        core.log(message)
        if progress is not None:
            progress("running", message.strip())

    site = core.read_site_config(config)
    site = site if isinstance(site, dict) else {}
    block = site.get("docker") if isinstance(site.get("docker"), dict) else {}
    checks = project_settings(site, vm).get("check")
    return dockerrestore.check_docker(
        vm, dict(params, vm=vm), root=Path(core.repository_root(config, getattr(args, "root", ""))), log=say,
        checks=checks if isinstance(checks, dict) else {},
        probe=str(block.get("check_image") or dockerrestore.PROBE_IMAGE))


#: What this module does for the runner, by job kind.
KINDS = {"capture": capture_project, "bootcheck": bootcheck_docker, "restore": restore_docker}
