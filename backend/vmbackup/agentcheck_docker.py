"""A Docker site's restore checks on the agent's own timer (``site-bootcheck.py``).

The other kinds' agents prove every new image on this timer; a Docker project was
proved only when the manager sent a check by hand, or renewed a proof that already
existed - so a project whose proved runs had aged out of retention was never
checked again (found 2026-11-29: three of ACME-DOCKER's projects, last checked by hand
in October). Here each tick takes every project whose newest run has no verdict yet
and checks it as the manager's job does (:func:`vmbackup.dockerrestore.check_docker`:
restored under a throwaway name on an isolated network, its health checks asked,
everything removed). A project with nothing to judge - no container with a health
check, nothing running when it was backed up - is left alone, as the check itself
would skip it; the report already says why.
"""

from __future__ import annotations

import sys
from pathlib import Path

#: The job runner that loaded this module (bound before every call).
core = None


def bind(runner) -> None:
    global core
    core = runner


def plan(root: Path, site: dict, *, only: str = "", if_needed: bool = True) -> list:
    """The projects to check, as ``(project, reason)`` pairs."""
    from vmbackup import dockerrestore, siteboot  # noqa: PLC0415
    from vmbackup.dockercapture import project_settings  # noqa: PLC0415
    from vmbackup.util import held_vms, vm_dir  # noqa: PLC0415

    targets = []
    for project in [only] if only else sorted(held_vms(root)):
        try:
            run_dir, manifest = dockerrestore.choose_run(root, project)
        except LookupError as exc:
            if only:
                raise
            core.log(f"skipping {project}: {exc}")
            continue
        checks = project_settings(site, project).get("check")
        why = dockerrestore.skip_reason(project, manifest, checks if isinstance(checks, dict) else {}, run_dir)
        if why:
            continue
        verdict = siteboot.proof(vm_dir(root, project), newest_run=run_dir.name,
                                 digest=str(manifest.get("sha256") or ""))
        if if_needed and verdict["status"] != "never":
            continue
        targets.append((project, "unproved" if if_needed else "forced"))
    return targets


def run_docker(args, site: dict) -> int:
    """The restore check of a Docker host's projects, on the same timer and gate."""
    core.use_package(args.package_path)
    from vmbackup import dockerrestore  # noqa: PLC0415
    from vmbackup.dockercapture import project_settings  # noqa: PLC0415

    storage = site.get("storage") if isinstance(site.get("storage"), dict) else {}
    block = site.get("docker") if isinstance(site.get("docker"), dict) else {}
    root = Path(args.root or storage.get("root") or core.DEFAULT_ROOT)
    try:
        targets = plan(root, site, only=args.vm or "", if_needed=args.if_needed)
    except LookupError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return core.EXIT["failed"]
    if not targets:
        core.log("nothing to check")
        return core.EXIT["passed"]
    lock = core.acquire_lock(root, args.wait_lock)
    if lock is None:
        core.log(f"the intake still holds the lock after {args.wait_lock}s; standing down, the next tick will try")
        return core.EXIT["passed"]
    codes = []
    try:
        for index, (project, reason) in enumerate(targets):
            # The site's report first, when it is due: a check holds the lock the
            # intake needs to write it (site-bootcheck.report_if_due).
            if index:
                lock = core.report_if_due(lock, root, args.wait_lock)
                if lock is None:
                    break
            core.log(f"checking {project} ({reason})")
            checks = project_settings(site, project).get("check")
            params = {"timeout_seconds": int(args.timeout)} if args.timeout else {}
            result = dockerrestore.check_docker(
                project, dict(params, vm=project), root=root, log=core.log,
                checks=checks if isinstance(checks, dict) else {},
                probe=str(block.get("check_image") or dockerrestore.PROBE_IMAGE))
            status = str((result.get("metrics") or {}).get("status"))
            if status == "skipped":
                continue
            if status not in core.EXIT:
                # Refused, or the restore could not be made: no verdict was written.
                core.log(f"{project}: {result.get('detail')}")
                status = "not_run"
            codes.append((project, core.EXIT[status]))
    finally:
        if lock is not None:
            lock.close()
    # One rule for every kind: FAILED (1) for a project that did not come up, NOT RUN
    # (3) for a check that could not run, inconclusive (2), else passed.
    return core.report_settled(codes)


#: The timer's check for this kind of site.
RUN = run_docker
