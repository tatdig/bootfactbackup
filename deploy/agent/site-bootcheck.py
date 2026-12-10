#!/usr/bin/env python3
"""Boot a captured site image in a throwaway VM and record the verdict.

The site's half of M1. The appliance proves that a *vSphere* backup boots
(the project's design notes, "A backup that is proved to boot"); a site's repository is
a different estate, so it needs its own proof — and the proof is only worth
anything if it is the same kind: boot the image with nothing attached to the
network, watch for the guest itself, and write down what was seen.

This drives the host over WinRM and the image over SSH, both of which this runner
already has, because the image lives here and the hypervisor lives there:

  1. newest run for the VM -> qemu-img convert -> VHDX in a staging directory the
     push account can read;
  2. the host pulls it over SSH (it has no inbound sharing) and runs
     host-bootcheck.ps1, which builds the throwaway, boots it, watches, cleans up
     and writes a JSON verdict;
  3. that verdict is stored beside the manifest it came from, as `bootcheck.json`,
     so a future report can carry it to the appliance.

Exit status is the verdict: 0 passed, 1 failed, 2 inconclusive — the same
distinction the appliance makes, because "nothing answered" is not "it did not
boot".

**As a timer**, which is how it normally runs (`vmbackup-bootcheck.timer`):

* ``--all --if-needed`` checks every VM whose held image is not yet proved. A
  verdict covers **bytes**: an unchanged VM captures a full that the intake
  hard-links to the previous one, so the verdict already taken on those bytes
  answers for it and nothing is converted (see `vmbackup.siteboot`). The cost of
  the timer therefore tracks *changes to the image*, not the clock — an idle VM
  costs one `--if-needed` scan per tick and nothing else;
* it takes **the same lock the intake takes** (``.intake.lock``). Both run
  `qemu-img convert`, which peaked at 3 GB on this 4 GB runner, so two at once
  would be an out-of-memory kill rather than a slow check. A tick that finds the
  lock held waits (``--wait-lock``) and then stands down quietly: a collision is
  not a failure, and the next tick tries again;
* the throwaway is named ``vmbackup-bootcheck-<vm>`` and **not** timestamped, so a
  VM stranded by a host crash is deleted by the next check of that VM (the host
  script removes any existing VM of the name it is asked to create) instead of
  accumulating for ever on a timer nobody is watching.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_HOST = "203.0.113.2"
DEFAULT_HOST_SCRIPT = r"C:\vmbackup\host-bootcheck.ps1"
DEFAULT_HOST_RESULT = r"C:\vmbackup\bootcheck-result.json"
DEFAULT_STATE = "/var/lib/vmbackup/site-bootcheck.json"

#: This ledger has one reader — this script — so it keeps its own two words
#: plus a failure case, rather than borrowing the schedule ledger's "ok", which
#: means "the push succeeded". "settled" means only that a verdict was
#: recorded, whatever it was; the verdict itself is a field of its own.
STATE_NONE = "none"
STATE_RUNNING = "running"
STATE_SETTLED = "settled"
STATE_FAILED = "failed"
#: The *host's* word for "the check could not run", written by
#: `host-bootcheck.ps1` when the image would not pull or the scaffolding threw.
#: It is terminal but is deliberately not a verdict: reconcile must discard the
#: stage and retry rather than file "does not boot" about an image never booted.
STATE_SCAFFOLDING = "scaffolding"
DEFAULT_PACKAGE_PATH = "/opt/vmbackup"
#: A Hyper-V site's repository, unchanged since the first timer. A kvm site keeps
#: its repository wherever it declared it (`storage.root`), so this default is
#: only ever a *Hyper-V* default — see `main`.
DEFAULT_ROOT = "/mnt/msshare/vmbackup"
#: Seconds the guest is given to answer when neither the command line nor the
#: site's own config says. The appliance's boot check uses 600; a site carries
#: that over in `vmware.timeout` rather than this script guessing on its behalf.
DEFAULT_TIMEOUT = 300
STAGING = Path("/home/push/bootcheck")

#: The lock the intake holds while it converts. Both scripts convert images with
#: qemu-img, which peaked at 3 GB in the service cgroup on a 4 GB runner, so this
#: is one lock for one resource. `site-intake.py` defines the same name; a test in
#: the appliance's suite pins the two together.
LOCK_NAME = ".intake.lock"
#: The site's report, which the intake writes on each pass while it can take the
#: lock (vmbackup-intake.service, --report-file), and how often it is due.
REPORT_FILE = Path("/var/lib/vmbackup/report.json")
REPORT_EVERY_SECONDS = 15 * 60
INTAKE_UNIT = "vmbackup-intake.service"

#: A staged image older than this was left by something that died. The stage is
#: named per VM, so this only catches files from a VM no longer in the repository
#: and leftovers from before the names became stable.
STALE_STAGE_SECONDS = 24 * 3600

#: 3: a check that could not run (the host had no room for the throwaway, the image
#: would not pull): no verdict about the image, which stays as proved as it was, and
#: the next tick tries again - but the unit still fails, so it is seen.
EXIT = {"passed": 0, "failed": 1, "inconclusive": 2, "not_run": 3}


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_state(path: Path):
    """The check ledger, shared with the schedule script's file handling."""
    from vmbackup.sitesched import load_ledger

    return load_ledger(path)


def write_state(path: Path, state) -> None:
    from vmbackup.sitesched import save_ledger

    save_ledger(path, state)


def check_state(entry) -> str:
    """running, settled, failed or none — this ledger's own vocabulary."""
    return str((entry or {}).get("state") or "none")


def log(message: str) -> None:
    print(f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} {message}", flush=True)


def use_package(package_path: str) -> None:
    """Put the appliance's own modules on the path.

    `vmbackup.siteboot` is the single definition of which image a verdict proves,
    shared with the intake so the report and this timer cannot disagree about
    whether there is anything left to check.
    """
    if package_path not in sys.path:
        sys.path.insert(0, package_path)


def throwaway_name(vm: str) -> str:
    """One stable name per VM, deliberately not timestamped.

    The host script stops and removes any VM already carrying the name it is
    asked to create, so a throwaway stranded by a host crash is cleaned up by the
    next check of that VM. Timestamped names leaked one VM per crash instead,
    which a timer running unattended would accumulate.
    """
    return f"vmbackup-bootcheck-{vm}"


def repository_vms(root: Path) -> list:
    """Every VM with runs in the repository, in a stable order."""
    from vmbackup.util import held_vms  # noqa: PLC0415

    # By the names the runs were made from: a folder is vm_folder(name).
    return sorted(held_vms(root))


def newest_run(root: Path, vm: str) -> tuple:
    """The newest run for a VM: its manifest, its data and its image."""
    from vmbackup.util import vm_dir  # noqa: PLC0415

    manifests = sorted(vm_dir(root, vm).glob("*/manifest.json"))
    if not manifests:
        raise LookupError(f"no run for '{vm}' under {root}/repository")
    newest = manifests[-1]
    data = json.loads(newest.read_text(encoding="utf-8-sig"))
    try:
        image = newest.parent / str(data["disks"][0]["image"])
    except (KeyError, IndexError, TypeError):
        raise LookupError(f"{newest} does not name a disk image") from None
    if not image.is_file():
        raise LookupError(f"{newest} names an image that is not there: {image}")
    return newest, data, image


def plan(root: Path, *, only: str = "", every_vm: bool = False, if_needed: bool = True) -> list:
    """The VMs to check, as ``(vm, reason)`` pairs, newest run first per VM.

    A VM with no runs is not a target and not an error: there is nothing to boot.
    With ``if_needed``, a VM whose held image is already proved is left alone —
    that is what keeps an unattended timer from re-booting the same bytes.

    An image whose capture recorded a **silent** guest agent is refused here,
    before any conversion, with the reason said out loud: nothing inside that
    guest answered when the image was taken, so a check can only ever report that
    nothing could be asked — at the cost of staging the image and booting a
    throwaway. A guest that was merely powered off is *not* refused; the restored
    guest may start a perfectly good agent (:mod:`vmbackup.guestagent`).
    """
    from vmbackup import guestagent
    from vmbackup.siteboot import proof

    if every_vm:
        names = repository_vms(root)
    elif only:
        names = [only]
    else:
        raise ValueError("name a VM or pass --all")

    targets = []
    for vm in names:
        try:
            manifest, data, _image = newest_run(root, vm)
        except LookupError as exc:
            if only:
                raise
            log(f"skipping {vm}: {exc}")
            continue
        refusal = guestagent.refusal(data)
        if refusal:
            log(f"refusing to check {vm}: {refusal}")
            continue
        digest = str(data.get("sha256") or "")
        verdict = proof(manifest.parent.parent, newest_run=manifest.parent.name, digest=digest)
        if if_needed and verdict["status"] != "never":
            where = "the held run" if verdict["is_newest_run"] else f"run {verdict['run']}"
            log(f"{vm}: already proved ({verdict['status']} on {where}); nothing to do")
            continue
        targets.append((vm, "unproved" if if_needed else "forced"))
    return targets


def acquire_lock(root: Path, wait_seconds: int, stream=sys.stdout):
    """Hold the intake's lock, or return ``None`` if it is busy for too long.

    The lock file lives on the repository share, beside the one the intake takes,
    so the two scripts serialise against each other without either having to know
    about the other's schedule.
    """
    root.mkdir(parents=True, exist_ok=True)
    handle = open(root / LOCK_NAME, "w")
    deadline = time.monotonic() + max(0, wait_seconds)
    waited = False
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if waited:
                log("the intake finished; continuing")
            return handle
        except BlockingIOError:
            if time.monotonic() >= deadline:
                handle.close()
                return None
            if not waited:
                log(f"the intake is running; waiting up to {wait_seconds}s for it")
                waited = True
            time.sleep(5)


def report_if_due(lock, root: Path, wait_seconds: int, *, report: Optional[Path] = None,
                  every: int = REPORT_EVERY_SECONDS, run=None, now=None):
    """Between two checks: when the site's report is due, have it written first.

    A check holds the intake's lock, and an intake that finds it held writes no
    report, so a run of checks left the site silent: about 50 minutes for three
    VMs on acme-kvm (2026-11-16), hours for fifty, past the manager's three-hour
    "stopped reporting". So between checks, when the report is older than its
    interval, the lock goes to one intake pass (the unit itself, so the report is
    the same one in the same place) and is taken back for the next check.

    Returns the lock held again, or ``None`` when it could not be taken back; the
    checks left over wait for the next tick.
    """
    # Resolved per call, not bound as defaults, so a test that sets them here is used.
    report = Path(report or REPORT_FILE)
    run = run or subprocess.run
    try:
        age = (now or time.time)() - report.stat().st_mtime
    except OSError:
        age = every
    if age < every:
        return lock
    log(f"the site's report is {int(age // 60)} minute(s) old: writing it before the next check")
    lock.close()
    try:
        done = run(["systemctl", "start", INTAKE_UNIT], capture_output=True, text=True, timeout=1800)
        if done.returncode != 0:
            log(f"the intake did not run ({(done.stderr or '').strip() or f'exit {done.returncode}'}); "
                "going on with the checks")
    except (OSError, subprocess.TimeoutExpired) as exc:
        log(f"the intake did not run ({exc}); going on with the checks")
    taken = acquire_lock(root, wait_seconds)
    if taken is None:
        log(f"the intake still holds the lock after {wait_seconds}s; the remaining checks wait for the next tick")
    return taken


def read_site_config(path: Path) -> dict:
    """The site's own declaration, or ``{}`` — a missing config is not fatal."""
    try:
        import yaml  # noqa: PLC0415 - installed on the runner only

        data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001 - a boot check must not die on a bad config
        return {}
    return data if isinstance(data, dict) else {}


# ---------------------------------------------------------------------------
# each hypervisor's check (carve-out step 2): a build may hold only some of them
# ---------------------------------------------------------------------------

def check_modules() -> Dict[str, str]:
    """Each kind's boot-check module, from the one list of kinds (vmbackup.sitekinds,
    TODO P38)."""
    from vmbackup.sitekinds import modules  # noqa: PLC0415 - the package path is set at run time

    return modules("check")


class _Core:
    """What a check module sees as ``core``: this script's names, read at call time
    (so a test's monkeypatch of one reaches the module too)."""

    def __getattr__(self, name: str) -> Any:
        found = globals()
        if name in found:
            return found[name]
        return __getattr__(name)


CORE = _Core()


def checks(hypervisor: str):
    """The check module for a hypervisor, or None when this build has none."""
    from vmbackup.sitekinds import load  # noqa: PLC0415 - the package path is set at run time

    name = check_modules().get(str(hypervisor or "").strip().lower())
    module = load(name) if name is not None else None
    if module is not None:
        module.bind(CORE)
    return module


def __getattr__(name: str) -> Any:
    """A check's own names, as before the split (``connect``, ``reconcile``)."""
    for hypervisor in check_modules():
        module = checks(hypervisor)
        if module is not None and name not in ("bind", "RUN") and hasattr(module, name):
            return getattr(module, name)
    raise AttributeError(name)


def _run(hypervisor: str, args, site: dict) -> int:
    module = checks(hypervisor)
    if module is None:
        log(f"this build has no {hypervisor} support, so it has no boot check for this site; nothing to do")
        return EXIT["passed"]
    run = globals().get(module.RUN.__name__, module.RUN)  # one set on this script by name wins (a test's)
    return run(args, site)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("vm", nargs="?", help="the VM to check (omit with --all)")
    parser.add_argument("--all", action="store_true", dest="every_vm",
                        help="every VM in the repository")
    parser.add_argument("--root", default=None,
                        help="the repository root (default: storage.root in the "
                             f"site config, else {DEFAULT_ROOT})")
    parser.add_argument("--package-path", default=DEFAULT_PACKAGE_PATH,
                        help="where the appliance's modules are installed on this runner")
    parser.add_argument("--site-config", default="/etc/vmbackup/site.yaml",
                        help="the site's declaration; a kvm site reads its endpoint, "
                             "storage and repository root from here")
    parser.add_argument("--state", default=DEFAULT_STATE,
                        help="the ledger of checks in flight, so a check that outlives "
                             "this tick is still recorded beside the right run")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--host-creds", default="/root/.hvcreds")
    parser.add_argument("--host-fingerprint", default="",
                        help="pin the Hyper-V host's WinRM certificate (SHA-256 or SHA-1 hex); "
                             "default: hyperv.host_fingerprint in the site config")
    parser.add_argument("--host-script", default=DEFAULT_HOST_SCRIPT)
    parser.add_argument("--host-result", default=DEFAULT_HOST_RESULT)
    # No default here on purpose: each hypervisor resolves its own, and a site that
    # has carried the appliance's settings over should get *them* rather than a
    # number compiled into this script. An explicit --timeout still wins.
    parser.add_argument("--timeout", type=int, default=None,
                        help="seconds the guest is given to answer; the default comes "
                             "from the site's config (vmware.timeout), or 300")
    parser.add_argument("--writer", choices=("vddk", "hotadd"), default=None,
                        help="vmware: how the throwaway's disks are written (TODO P25); "
                             "the default comes from the site's config (vmware.writer), or hotadd")
    # The most memory a throwaway starts with; it starts with the VM's own startup
    # memory when the backup recorded it, never more than this, and Hyper-V must
    # find it free at power-on: a fixed 4096 left a busy host unable to start it
    # at all (2026-11-25). Unset: the site's hyperv.bootcheck_memory_mb, or 2048.
    parser.add_argument("--memory-mb", type=int, default=None)
    parser.add_argument("--keep-on-failure", action="store_true")
    parser.add_argument("--stale-seconds", type=int, default=6 * 3600,
                        help="a check with no verdict after this long is called failed, so a "
                             "worker that died does not leave a VM looking busy for ever")
    parser.add_argument("--call-timeout-seconds", type=int, default=120,
                        help="bound on one WinRM call; every call here is short because the "
                             "host runs the check detached")
    parser.add_argument("--if-needed", action="store_true",
                        help="skip a VM whose held image is already proved to boot "
                             "(a verdict on the same digest counts, hard-linked or not)")
    parser.add_argument("--wait-lock", type=int, default=0, metavar="SECONDS",
                        help="wait this long for the intake's lock before standing down "
                             "(0 = do not wait; a busy tick is not a failure)")
    parser.add_argument("--dry-run", action="store_true",
                        help="convert and stage the image, then stop before touching the host")
    args = parser.parse_args(argv)

    if bool(args.vm) == bool(args.every_vm):
        parser.error("name a VM, or pass --all — not both, and not neither")

    # A frozen site's agent is paused (vmbackup.agentpause): its timer checks nothing.
    use_package(args.package_path)
    from vmbackup import agentpause  # noqa: PLC0415

    held = agentpause.read(Path(args.state).parent)
    if held is not None:
        log(f"boot check not run: this agent is {agentpause.describe(held)}")
        return EXIT["passed"]

    # Before the WinRM import: a kvm site has no WinRM and must not fail here for
    # want of it. Its check goes through the Proxmox API instead.
    site = read_site_config(Path(args.site_config))
    hypervisor = str(site.get("hypervisor") or "").strip().lower()
    if hypervisor and hypervisor != "hyperv":
        if hypervisor in check_modules():
            return _run(hypervisor, args, site)
        # The agent template installs this unit on every site, and a site that
        # declares a hypervisor without a boot check must stand down instead of
        # dying for a dependency it has no use for. Measured on ACME-VMWARE
        # (`hypervisor: vmware`): the timer ran every half hour and left the unit
        # red with "pywinrm is required on the site runner" — a check this site
        # never declares, reported as a fault. What that site needs to gain one is
        # a deployment decision, not a missing import (the project's design notes,
        # "What parity still cannot have, and why").
        use_package(args.package_path)
        from vmbackup.sitejobs import BOOTCHECK_HYPERVISORS  # noqa: PLC0415

        if hypervisor not in BOOTCHECK_HYPERVISORS:
            log(f"this site declares hypervisor '{hypervisor}', for which this "
                "runner has no boot check; nothing to do")
            return EXIT["passed"]

    return _run("hyperv", args, site)


def report_settled(settled: List[Tuple[str, int]]) -> int:
    """Exit with the worst verdict recorded this tick.

    Only verdicts *recorded* here decide the unit's state: the tick that starts a
    check has nothing to say about it yet, and a check still running is not a
    failure.
    """
    if any(code == EXIT["failed"] for _vm, code in settled):
        failed = ", ".join(vm for vm, code in settled if code == EXIT["failed"])
        print(f"FAILED: {failed}", file=sys.stderr)
        return EXIT["failed"]
    if any(code == EXIT["not_run"] for _vm, code in settled):
        not_run = ", ".join(vm for vm, code in settled if code == EXIT["not_run"])
        print(f"NOT RUN: {not_run} (the check could not run, the reason is above; no verdict "
              "recorded, the last proved image stands, the next tick tries again)", file=sys.stderr)
        return EXIT["not_run"]
    if any(code == EXIT["inconclusive"] for _vm, code in settled):
        return EXIT["inconclusive"]
    return EXIT["passed"]


if __name__ == "__main__":
    raise SystemExit(main())
