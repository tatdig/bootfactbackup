"""A plain KVM host's unattended boot check: the newest run rebuilt and booted as a
throwaway with no network device (vmbackup.libvirtrestore).

Moved out of the agent's boot-check timer (``site-bootcheck.py``) 2026-10-29,
carve-out step 2, no behaviour change. The timer loads this module for its hypervisor and
binds itself as :data:`core`: the log, the site's configuration, the repository
and the defaults are the runner's, read at call time.
"""

from __future__ import annotations

import sys
from pathlib import Path

#: The job runner that loaded this module (bound before every call).
core = None


def bind(runner) -> None:
    global core
    core = runner


def run_libvirt(args, site: dict) -> int:
    """The boot check of a plain KVM host's runs, on the same timer and gate.

    The run is rebuilt on this agent and sent to the host's pool through libvirt,
    and the throwaway boots with no network device (vmbackup.libvirtrestore).
    """
    core.use_package(args.package_path)
    from vmbackup import libvirtcapture as lc  # noqa: PLC0415
    from vmbackup import libvirtrestore as lr  # noqa: PLC0415
    from vmbackup.sitejobs import bootcheck_readiness  # noqa: PLC0415

    storage = site.get("storage") if isinstance(site.get("storage"), dict) else {}
    block = site.get("libvirt") if isinstance(site.get("libvirt"), dict) else {}
    root = Path(args.root or storage.get("root") or core.DEFAULT_ROOT)
    ready, reason = bootcheck_readiness(site)
    if not ready:
        core.log(f"this site cannot run a boot check yet: {reason}; standing down")
        return core.EXIT["passed"]
    try:
        targets = core.plan(root, only=args.vm or "", every_vm=args.every_vm, if_needed=args.if_needed)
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
        virsh = lc.Virsh(str(block.get("uri") or lc.DEFAULT_URI))
        for index, (vm, reason) in enumerate(targets):
            # The site's report first, when it is due: a check holds the lock the
            # intake needs to write it (site-bootcheck.report_if_due).
            if index:
                lock = core.report_if_due(lock, root, args.wait_lock)
                if lock is None:
                    break
            core.log(f"checking {vm} ({reason})")
            result = lr.boot_check(vm, root=str(root), virsh=virsh,
                                   pool=str(block.get("restore_pool") or ""),
                                   nvram_pool=str(block.get("nvram_pool") or lc.DEFAULT_NVRAM_POOL),
                                   timeout=float(args.timeout or lr.DEFAULT_TIMEOUT), log=core.log)
            codes.append(core.EXIT.get(str((result.get("metrics") or {}).get("status")), core.EXIT["failed"]))
    finally:
        if lock is not None:
            lock.close()
    if any(code == core.EXIT["failed"] for code in codes):
        return core.EXIT["failed"]
    if any(code == core.EXIT["inconclusive"] for code in codes):
        return core.EXIT["inconclusive"]
    return core.EXIT["passed"]


#: The timer's check for this kind of site.
RUN = run_libvirt
