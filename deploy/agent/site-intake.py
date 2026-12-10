#!/usr/bin/env python3
"""Capture Hyper-V disks pushed to a site runner into a local repository.

This is the other half of `host-push.ps1`: the host streams a frozen VHDX into
``<incoming>/`` and this turns it into a repository image, using **this
appliance's own** digest and extent-map code rather than a reimplementation.

Why a site runner exists at all is in the project's design notes, "The Hyper-V site": the host
is 300 miles from the appliance, the link is fine for control and hopeless for
bulk, and the host refuses SMB and NTLM. So the bytes stay here.

Invariants it holds to:

* **A file is only captured when it is complete.** Anything with a ``.part``
  sibling, or modified within ``--quiet-seconds``, is left alone; the push
  renames into place only after the copy is finished.
* **Nothing is trusted.** The incoming user is unprivileged and its key lives on
  a desktop. Symlinks are refused, the file must be a regular file of non-zero
  size, and it must satisfy ``qemu-img info`` as a VHDX before anything else
  happens.
* **One capture at a time**, via a lock file, so a timer that fires while a
  previous run is still going cannot interleave two images into one directory.
* **The map is collected during the digest**, coalesced. Scanning afterwards
  reads the whole image again — measured 2026-09-21, 304 s on a 32 GiB image
  whose 2.70 GiB of data digests in 28 s — and appending per-block runs wrote a
  750 KB sidecar where 685 bytes carries the same information.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

# The appliance's modules, installed on the runner. Reusing them is the point:
# the image this writes has to be the image the appliance would have written.
DEFAULT_PACKAGE_PATH = "/opt/vmbackup"

LOCK_NAME = ".intake.lock"


def _code_version() -> dict:
    """The commit this code was built from; empty when the package predates vmbackup.build."""
    try:
        from vmbackup.build import code_version
    except ImportError:
        return {"commit": "", "built_utc": ""}
    return code_version()


def now_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def log(stream, message: str) -> None:
    line = f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} {message}"
    print(line, file=stream, flush=True)


def attributable_bytes(path: Path) -> int:
    """Blocks this directory actually *costs*, counting shared ones once.

    A hard-linked image (the identical-full case) has one set of blocks and two
    links to it. Deleting one link frees nothing, so the honest figure is
    ``st_blocks / st_nlink`` per file: attribute a share to each link, and report
    zero when a file is entirely shared. Reporting ``st_blocks`` per run would
    claim space back that the filesystem never releases.
    """
    total = 0
    for item in path.rglob("*"):
        try:
            if item.is_file() and not item.is_symlink():
                st = item.stat()
                total += st.st_blocks * 512 // max(1, st.st_nlink)
        except OSError:  # pragma: no cover - a file that vanished mid-walk
            continue
    return total


def _run_sort_key(run_dir: Path) -> tuple:
    """Order runs by when they were made, newest last.

    The directory name carries the timestamp, but two captures inside the same
    second tie on it and the random suffix then decides — measured, a keep of one
    pruned the run that had just been written and kept an older one. The
    manifest's ``created_utc`` breaks most ties; the directory's mtime breaks the
    rest, because the manifest is written last.
    """
    created = ""
    try:
        created = str(json.loads((run_dir / "manifest.json").read_text(
            encoding="utf-8-sig")).get("created_utc") or "")
    except (OSError, ValueError):
        pass
    try:
        mtime = run_dir.stat().st_mtime
    except OSError:
        mtime = 0.0
    return (created, mtime, run_dir.name)


def prune(root: Path, keep: int, stream, dry_run: bool = False) -> tuple:
    """Keep the newest ``keep`` *chains* per VM, whole, and remove the rest.

    A site's own captures are fulls, so each is its own chain and this is exactly
    "keep the newest N runs". Transferred appliance runs are chains — a full and
    the deltas built on it — and there the distinction matters: keeping two *runs*
    of a six-run chain would leave a delta whose full had been deleted, which is a
    restore point the repository cannot produce. ``vmbackup.chains`` decides, and
    a run whose manifest cannot be read is neither kept nor pruned by this rule.

    When an image is hard-linked into a newer run, the link that remains holds the
    blocks, so deleting the older run is safe — and costs nothing, which is what
    ``attributable_bytes`` reports.
    """
    removed, freed = [], 0
    repository = root / "repository"
    if not repository.is_dir():
        return removed, freed
    from vmbackup import chains
    from vmbackup.chains import unmanaged

    for vm_dir in sorted(p for p in repository.iterdir() if p.is_dir()):
        stored = chains.load(vm_dir)
        for entry in unmanaged(stored):
            log(stream, f"{entry.run} has no finished manifest (still being written, or unreadable); "
                        "retention leaves it alone")
        # Each VM's own policy as the manager last sent it, else ``keep`` -
        # this prunes every VM, so a setting must be the VM's, never the job's.
        policy, plan, kept = chains.plan_for(vm_dir, keep)
        if kept is not None:
            log(stream, f"kept {kept.run} beyond {policy.describe()}: the last run proved to boot")
        for entry in plan:
            size = attributable_bytes(entry.run)
            if not dry_run:
                shutil.rmtree(entry.run, ignore_errors=True)
            removed.append((entry.run, size))
            freed += size
    for path, size in removed:
        log(stream, f"pruned {path} ({size / 2**20:.1f} MiB released)"
                    + (" [dry run]" if dry_run else ""))
    return removed, freed


def load_schedule(config_path: str, state_path: str, state_dir: str = "/var/lib/vmbackup"):
    """The schedule, the attempt ledger, and any reason the file was unusable.

    A broken schedule file must never stop a capture — the capture is the point —
    but it must not be silently ignored either, or the report would claim nothing
    is scheduled when in fact somebody's schedule is misfiled. The reason travels
    in the report's ``last_error``, which the appliance already shows and alarms
    on. A file that schedules nothing (or none at all) means the manager does: the
    copy it sent is the schedule then (``sitesched.load_manager_copy``), and only
    with neither is the site pushed by hand.
    """
    from vmbackup.sitesched import (
        ScheduleConfigError,
        load_attempts,
        load_manager_copy,
        load_schedule_config,
    )

    try:
        config = load_schedule_config(Path(config_path))
    except ScheduleConfigError as exc:
        return {}, load_attempts(Path(state_path)), str(exc)
    if not config.get("schedules"):
        config = load_manager_copy(Path(state_dir)) or config
    return config, load_attempts(Path(state_path)), ""


def use_package(package_path: str) -> None:
    """Put the appliance's own modules on the path, once.

    Reusing them is the point: the image this writes has to be the image the
    appliance would have written, and ``vmbackup.siteboot`` is the same rule the
    boot-check timer uses to decide whether an image still needs checking.
    """
    if package_path not in sys.path:
        sys.path.insert(0, package_path)


# ---------------------------------------------------------------------------
# the Hyper-V push intake (carve-out step 2): a build may leave it out
# ---------------------------------------------------------------------------

PUSH_INTAKE_MODULE = "vmbackup.agentintake_hyperv"


class _Core:
    """What the intake module sees as ``core``: this script's names, read at call time."""

    def __getattr__(self, name: str) -> Any:
        found = globals()
        if name in found:
            return found[name]
        return __getattr__(name)


CORE = _Core()


def push_intake():
    """The module that files what a Hyper-V host pushed, or None in a build without it."""
    from vmbackup.sitekinds import load  # noqa: PLC0415 - the package path is set at run time

    module = load(PUSH_INTAKE_MODULE)
    if module is not None:
        module.bind(CORE)
    return module


def __getattr__(name: str) -> Any:
    """The intake's own names, as before the split (``capture_delta``, ``ready_files``)."""
    module = push_intake()
    if module is not None and name != "bind" and hasattr(module, name):
        return getattr(module, name)
    raise AttributeError(name)


def seconds_since(stamp: str) -> Optional[int]:
    """Age of an ISO-8601 UTC stamp, or ``None`` if it cannot be read."""
    try:
        when = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None
    return max(0, int((datetime.now(timezone.utc) - when).total_seconds()))


def agent_identity(site: str, version: str, hypervisor: str = "hyperv") -> dict:
    """Who this agent is, as the manager records it.

    Sent with every report rather than once at enrolment, because a report is
    already the thing that travels on a schedule both ends can hold each other
    to; a separate enrolment message would be a second thing to keep in step, and
    the manager would still have to decide what to do when the two disagreed.

    ``protocol`` is this side's version of the vocabulary in
    :mod:`vmbackup.protocol` — the same number whose job format this agent
    validates — so a manager can see an agent that is ahead of it and store what
    it says instead of guessing.
    """
    from vmbackup.protocol import PROTOCOL_VERSION

    return {
        "name": site,
        "kind": "agent",
        "version": version,
        "protocol": PROTOCOL_VERSION,
        "hypervisor": hypervisor,
    }


def agent_capabilities(hypervisor: str = "hyperv", site: Optional[dict] = None) -> dict:
    """What this agent will accept over the dispatch channel.

    Read from the package rather than written here, because the job runner
    refuses anything outside the same tuple: the declaration and the refusal are
    the same fact, so they cannot drift into a manager being told yes and an
    agent answering no.

    Gated on the hypervisor, because "what the build implements" and "what this
    machine can do" are different questions. ``bootcheck`` drives WinRM, so a kvm
    or vmware site that advertised it would be promising a kind it breaks on the
    first delivery — and the manager, reading the declaration, would have no way
    to know.
    """
    from vmbackup.sitejobs import bootcheck_readiness, capture_readiness, job_kinds_for

    # The hypervisor comes from the runner's own declaration even when the site
    # file is missing or unreadable, so readiness is judged for the machine that
    # is actually reporting rather than for "".
    declared = dict(site or {})
    declared.setdefault("hypervisor", hypervisor)
    ready, reason = bootcheck_readiness(declared)
    capture_ready, capture_reason = capture_readiness(declared)
    return {
        "job_kinds": list(job_kinds_for(hypervisor, site=declared)),
        "hypervisor": hypervisor,
        # Why a kind this build implements is not being declared here: a vmware
        # site without its own account, a scratch datastore or the VDDK stack must
        # not advertise a boot check whose every run would refuse, and an operator
        # reading the report should not have to guess which piece is missing.
        "bootcheck_blocked_by": "" if ready else reason,
        # The same for a capture, which a vmware site declares only once it can
        # read its vCenter with its own pinned account.
        "capture_blocked_by": "" if capture_ready else capture_reason,
        # This agent applies a per-VM retention sent with a capture job
        # (vmbackup.chains.RETENTION); the manager sends one only when it is here.
        # 2: and a capture's trigger (by hand or by schedule; a by-hand full's
        # chain does not count towards keep).
        "retention": 2,
        # And what a VM with no policy of its own keeps (chains; Windows images:
        # records), from this site's own file where it says, else the build's.
        "retention_default": _retention_default(hypervisor, declared),
    }


def pruning_keep(given: int, hypervisor: str, config_path: Path) -> int:
    """What a VM with no policy of its own keeps when this pass prunes: the site
    file's own number where it gives one, else ``--keep`` - the same number the
    report tells the manager (``retention_default``), so the Retention page never
    shows one count while this pass enforces another (review 2026-10-27)."""
    try:
        import yaml  # noqa: PLC0415

        site = yaml.safe_load(Path(config_path).read_text(encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001 - no readable site file: the unit's number
        return given
    site = site if isinstance(site, dict) else {}
    return _retention_default(hypervisor, site) if _kept_by_site(hypervisor, site) else given


def _kind(hypervisor: str):
    """The kind a site declares (vmbackup.sitekinds), or None."""
    from vmbackup.sitekinds import kind  # noqa: PLC0415 - the package path is set at run time

    return kind(hypervisor)


def _kept_by_site(hypervisor: str, site: dict):
    """The site file's own number of chains to keep, as written, or None: the key
    the site's kind declares (vmware.keep_chains, docker.keep)."""
    found = _kind(hypervisor)
    if found is None or not found.keeps:
        return None
    section = site.get(found.settings)
    return section.get(found.keeps) or None if isinstance(section, dict) else None


def _retention_default(hypervisor: str, site: dict) -> int:
    """Chains a VM keeps with no policy of its own: the site file's own number
    where it gives one (vmware.keep_chains, docker.keep), else 2. A Windows
    image keeps 60 records whatever this says (vmbackup.windowscapture)."""
    try:
        kept = int(_kept_by_site(hypervisor, site) or 0)
    except (TypeError, ValueError):
        kept = 0
    return kept if kept > 0 else 2


#: How long the share gets to return one mebibyte of the newest image. A healthy
#: NFS read is milliseconds; this is generous on purpose, so only a real stall
#: trips it rather than a busy moment.
SHARE_CANARY_SECONDS = 15


#: The kernel's own words when an NFSv4 client gives up locks it could not
#: reclaim (fs/nfs/nfs4state.c). Anchored, so an unrelated line that happens to
#: contain "lost" and "locks" does not count.
LOST_LOCKS = re.compile(r"\bNFS: .*: lost \d+ locks?\b")
_KMSG_STAMP = re.compile(r"^\[\s*(\d+\.\d+)\]")


def share_canary(root: Path) -> dict:
    """Read one mebibyte from the middle of the newest image, uncached.

    Runs in a child process (``--share-canary``), because every step touches the
    share — the glob, the manifest, the ``stat`` — and any of them can hang on
    the fault this exists to describe. ``attempted`` is false when there was
    nothing to read (no images yet), which is "not measured", not a failure.

    Deep, because the first mebibyte is usually still cached from the capture
    that wrote it; evicted first, because after one pass the middle is cached
    too; and buffered, because direct I/O answered during a past NAS fault
    while the buffered path hung.
    """
    newest = None
    for manifest_path in (root / "repository").glob("*/*/manifest.json"):
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
            image = manifest_path.parent / str(data["disks"][0]["image"])
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            continue
        # Newest across every VM, by when it was captured; the run directory's
        # timestamped name breaks ties and covers a manifest without one. Sorting
        # the paths would pick the last VM by name instead.
        key = (str(data.get("created_utc") or ""), manifest_path.parent.name)
        if newest is None or key > newest[0]:
            newest = (key, image)
    if newest is None:
        return {"attempted": False, "note": "no image to read yet"}
    image = newest[1]
    mib = 1024 * 1024
    result = {"attempted": True, "ok": False, "bytes": 0, "offset": -1,
              "image": str(image), "note": ""}
    try:
        size = image.stat().st_size
        offset = (size // 2) // mib * mib
        result["offset"] = offset
        want = min(mib, size - offset)
        fd = os.open(image, os.O_RDONLY)
        try:
            os.posix_fadvise(fd, offset, mib, os.POSIX_FADV_DONTNEED)
            got = len(os.pread(fd, mib, offset))
        finally:
            os.close(fd)
        result["bytes"] = got
        result["ok"] = want > 0 and got >= want
        if not result["ok"]:
            result["note"] = f"short read: {got} of {want} bytes"
    except OSError as exc:
        result["note"] = f"{type(exc).__name__}: {exc}"
    return result


def _canary_command(root: str) -> list:
    return [sys.executable, str(Path(__file__).resolve()), "--share-canary", root]


def _run_canary(root: str) -> dict:
    """``share_canary`` in a child, abandoned rather than waited on at the deadline.

    ``subprocess.run`` waits for the child after killing it, and a reader stuck
    in uninterruptible NFS I/O may not die promptly — so this kills and walks
    away. The interpreter reaps the child whenever it does exit.
    """
    try:
        child = subprocess.Popen(_canary_command(root), stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, text=True)
    except OSError as exc:
        return {"attempted": False, "note": f"could not start the probe: {exc}"}
    try:
        out, _ = child.communicate(timeout=SHARE_CANARY_SECONDS)
    except subprocess.TimeoutExpired:
        child.kill()
        try:
            child.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass
        return {"attempted": True, "ok": False, "bytes": 0, "timed_out": True,
                "note": f"no answer within {SHARE_CANARY_SECONDS}s"}
    try:
        answer = json.loads(out)
        if isinstance(answer, dict):
            return answer
    except ValueError:
        pass
    return {"attempted": True, "ok": False, "bytes": 0,
            "note": f"the probe exited {child.returncode} without an answer"}


def _boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def _mount_retransmissions(mount: str) -> Optional[int]:
    """RPC retransmissions on *this* mount since it was mounted, or ``None``.

    From ``/proc/self/mountstats``, where each per-op line is ``ops trans ...``:
    transmissions beyond one per op are retransmissions. ``nfsstat -rc`` sums
    every NFS mount on the host, which is not a statement about this share.
    """
    if not mount:
        return None
    try:
        text = Path("/proc/self/mountstats").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return parse_mount_retransmissions(text, mount)


def parse_mount_retransmissions(text: str, mount: str) -> Optional[int]:
    """Sum ``trans - ops`` over the per-op lines of ``mount``'s block only.

    Only lines after "per-op statistics" count: the block's ``events:`` and
    ``bytes:`` lines have the same ``name: n n ...`` shape but are other
    counters, and reading them as ops reported hundreds of retransmissions a
    minute on an idle, healthy mount (measured on ACME-DESK, 2026-10-02).
    """
    total, inside, per_op, seen = 0, False, False, False
    for line in text.splitlines():
        if line.startswith("device "):
            inside = f" mounted on {mount} with fstype nfs" in line
            per_op = False
            seen = seen or inside
            continue
        if not inside:
            continue
        if "per-op statistics" in line:
            per_op = True
            continue
        parts = line.split()
        if (per_op and len(parts) >= 3 and parts[0].endswith(":")
                and parts[1].isdigit() and parts[2].isdigit()):
            total += max(0, int(parts[2]) - int(parts[1]))
    return total if seen else None


def _lost_lock_events() -> Optional[list]:
    """Kernel timestamps of lost-lock messages still in the ring buffer, or ``None``."""
    try:
        logs = subprocess.run(["dmesg"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if logs.returncode != 0:
        return None  # restricted dmesg is "could not look", not "nothing logged"
    stamps = []
    for line in logs.stdout.splitlines():
        stamp = _KMSG_STAMP.match(line)
        if stamp and LOST_LOCKS.search(line):
            stamps.append(float(stamp.group(1)))
    return stamps


def share_health(root: Optional[Path] = None, state_path: Optional[Path] = None) -> dict:
    """Whether the share is actually serving bytes, not merely present.

    The report already carries free space, which is read off a `stat` and stays
    perfectly correct on a share that has stopped answering reads. Measured
    2026-09-24: the same share served `stat` and small cached reads, hung an
    uncached buffered read for over 40 s, timed out a 2.91 GiB qemu-img staging
    convert, and lost the client's NFS locks every ~61 s — and the appliance
    learned none of it until a boot check failed. So the site reads one mebibyte
    from the middle of its own newest image on a deadline and reports what
    happened either way (:func:`share_canary`).

    ``canary_ok`` is tri-state: ``None`` when nothing was read (no root, no image
    yet), which is not a fault. ``nfs_retrans`` and ``lost_locks`` count only what
    happened **since the previous report**, against ``state_path``; ``-1`` when
    that cannot be said (the first report, no state, a kernel that will not
    tell). Both kernel counters only grow until a reboot, so a total would keep
    one bad hour on the dashboard for ever.

    Bounded and best-effort throughout: a probe that broke the report would be
    worse than the fault it exists to describe.
    """
    where = site_storage()
    base = str(root or where.get("root") or "").strip()
    mount = str(where.get("mount") or "").strip()
    block = {"canary_ok": None, "canary_seconds": -1.0, "canary_bytes": 0,
             "canary_offset": -1, "canary_note": "", "nfs_retrans": -1,
             "lost_locks": -1, "nfs_version": ""}
    try:
        with open("/proc/mounts", encoding="utf-8") as mounts:
            for line in mounts:
                fields = line.split()
                if len(fields) > 3 and mount and fields[1] == mount:
                    for option in fields[3].split(","):
                        if option.startswith("vers="):
                            block["nfs_version"] = option[5:]
    except OSError:
        pass

    if base:
        started = time.monotonic()
        canary = _run_canary(base)
        if canary.get("attempted"):
            block["canary_ok"] = bool(canary.get("ok"))
            block["canary_seconds"] = round(time.monotonic() - started, 2)
            block["canary_bytes"] = int(canary.get("bytes") or 0)
            block["canary_offset"] = int(canary.get("offset", -1))
        block["canary_note"] = str(canary.get("note") or "")
    else:
        block["canary_note"] = "no repository root is configured"

    # Deltas against the previous report. A baseline is only comparable within
    # one boot and one mount; anything else starts a new one.
    boot = _boot_id()
    retrans = _mount_retransmissions(mount)
    stamps = _lost_lock_events()
    previous: dict = {}
    if state_path is not None:
        try:
            previous = json.loads(Path(state_path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            previous = {}
        if not isinstance(previous, dict):
            previous = {}
    same_boot = bool(boot) and previous.get("boot_id") == boot
    if retrans is not None and previous.get("mount") == mount:
        before = previous.get("retrans_total")
        if same_boot and isinstance(before, int):
            # Fewer than last time means a remount reset the counters.
            block["nfs_retrans"] = retrans - before if retrans >= before else retrans
        elif previous.get("boot_id") and not same_boot:
            block["nfs_retrans"] = retrans  # rebooted since: all of it is new
    if stamps is not None and previous.get("boot_id"):
        since = float(previous.get("kmsg_seen") or 0.0) if same_boot else 0.0
        block["lost_locks"] = sum(1 for stamp in stamps if stamp > since)
    if state_path is not None and boot:
        seen = float(previous.get("kmsg_seen") or 0.0) if same_boot else 0.0
        state = {"boot_id": boot, "mount": mount, "retrans_total": retrans,
                 "kmsg_seen": max(stamps + [seen]) if stamps else seen}
        try:
            target = Path(state_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            scratch = target.with_suffix(target.suffix + ".tmp")
            scratch.write_text(json.dumps(state) + "\n", encoding="utf-8")
            scratch.replace(target)
        except OSError:
            pass
    return block


def _private_section(module: str, function: str, *args, absent):
    """A report section a build may leave out (carve-out step 2): ``absent`` when the
    module that writes it is not in this build."""
    from vmbackup.sitekinds import load  # noqa: PLC0415 - the package path is set at run time

    found = load(module)
    return absent if found is None else getattr(found, function)(*args)


def site_vddk() -> dict:
    """The VDDK stack on this runner (vmbackup.agentjobs_vmware.report_vddk)."""
    try:
        return _private_section("vmbackup.agentjobs_vmware", "report_vddk",
                                absent={"ready": False, "detail": "this build has no VMware vSphere support"})
    except Exception as exc:  # noqa: BLE001 - a report must not die of an import
        return {"ready": False, "detail": f"could not check the VDDK stack: {exc}"}


def site_proxmox(root: Path, declaration: dict) -> dict:
    """The Proxmox section (vmbackup.agentjobs_proxmox.report_proxmox)."""
    try:
        return _private_section("vmbackup.agentjobs_proxmox", "report_proxmox", root, declaration,
                                absent={"problem": "this build has no Proxmox support"})
    except Exception as exc:  # noqa: BLE001 - a report must not die of an import
        return {"problem": f"could not check the Proxmox node: {exc}"}


def site_repository_access(root: Path) -> dict:
    """Close the repository's agent-only directories; never fail a report over it."""
    try:
        from vmbackup.repoperms import secure

        result = secure(root)
        for change in result["changed"]:
            log(sys.stderr, f"closed {change}")
        return result
    except Exception as exc:  # noqa: BLE001 - a report must not die of this
        return {"private": False, "changed": [], "problems": [f"could not check: {exc}"]}


def site_logging() -> dict:
    """The audit trail and where the logs go (vmbackup.agentlogging); never fails a report."""
    try:
        from vmbackup import agentlogging

        return agentlogging.status()
    except Exception as exc:  # noqa: BLE001 - a report must not die of an import
        return {"version": 1, "problem": f"could not read the logging state: {exc}"}


def site_host() -> dict:
    """This agent machine's own health (vmbackup.hosthealth); never fails a report."""
    try:
        from vmbackup import hosthealth

        return hosthealth.collect()
    except Exception as exc:  # noqa: BLE001 - a report must not die of an import
        return {"version": 1, "problem": f"could not read this machine's health: {exc}"}


def site_storage(config_path: Optional[Path] = None) -> dict:
    """Where this agent writes, as declared in its own config.

    Figures stay measured (the repository block below); this is the location, and
    it exists so the appliance can compare what an operator declared with what is
    in effect. Absent means unknown, never "nothing": an older agent that does not
    write this block reports no storage rather than an empty one.
    """
    path = Path(config_path or "/etc/vmbackup/site.yaml")
    try:
        import yaml

        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001 - a missing or unreadable config is not a report failure
        return {}
    block = data.get("storage") if isinstance(data, dict) else None
    return block if isinstance(block, dict) else {}


def repository_problem(config_path: Path, *, ismount=os.path.ismount) -> str:
    """Why the declared repository may not be written now, or "" (E24; the same rule
    as site-jobs.py's, kept beside the guard unit as the script's own check)."""
    storage = site_storage(config_path)
    mount = str(storage.get("mount") or "").strip()
    root = str(storage.get("root") or "").strip()
    if not mount:
        return ""
    inside = os.path.normpath(root) == os.path.normpath(mount) or \
        os.path.normpath(root).startswith(os.path.normpath(mount).rstrip("/") + "/")
    if root and not inside:
        return f"the repository {root} is not under its declared mount {mount}"
    if not ismount(mount):
        return f"{mount} is not mounted: nothing may write the repository onto this machine's own disk"
    return ""


#: A ``.part`` older than this is a push that died part-way, not one in progress.
STALE_PART_SECONDS = 24 * 3600


def incoming_state(incoming: Path, *, now: Optional[float] = None, stream=None) -> dict:
    """Remove pushes that died part-way, and say what ``incoming`` holds.

    The host writes each file as ``<name>.part`` and renames it once complete; the
    intake ignores a ``.part``. One left by a push that failed was never removed, so
    it sat on the agent's own small disk for ever - on 2026-10-28 a 23.8 GB one
    filled ACME-DESK's. A ``.part`` older than :data:`STALE_PART_SECONDS` is deleted;
    what remains is counted for the report, with whether the folder is on the share.
    """
    moment = time.time() if now is None else now
    removed, held, files = [], 0, 0
    if not incoming.is_dir():
        return {"bytes": 0, "files": 0, "removed_parts": [], "on_share": False}
    for path in sorted(incoming.iterdir()):
        try:
            info = path.stat()
        except OSError:
            continue
        if not path.is_file():
            continue
        if path.name.endswith(".part") and moment - info.st_mtime > STALE_PART_SECONDS:
            try:
                path.unlink()
                removed.append(path.name)
                if stream is not None:
                    log(stream, f"removed {path.name} ({info.st_size / 2**30:.1f} GiB): a push that died "
                                f"{(moment - info.st_mtime) / 3600:.0f} h ago")
                continue
            except OSError as exc:
                if stream is not None:
                    log(stream, f"could not remove the stale {path.name}: {exc}")
        held += info.st_size
        files += 1
    # The repository guard binds it from the share (site-jobs ensure_push_area); a
    # folder that is not a mount is this machine's own disk.
    return {"bytes": held, "files": files, "removed_parts": removed, "on_share": os.path.ismount(incoming)}


def effective_root(given: str, config_path: Path) -> Path:
    """The repository root: what the site config declares, else ``--root``.

    A storage move switches ``storage.root`` in site.yaml and edits no unit, so the
    ``--root`` the unit was written with goes stale at the first move (E24: on
    ACME-VMWARE in 2026-10 the intake went on reporting and pruning the old copy).
    The declaration is the one place the location lives; ``--root`` is only for a
    config that carries none.
    """
    declared = str(site_storage(config_path).get("root") or "").strip()
    if declared and given and os.path.normpath(given) != os.path.normpath(declared):
        log(sys.stderr, f"--root {given} is not the declared repository; using {declared} from {config_path}")
    return Path(declared or given)


def _has_section(hypervisor: str, section: str) -> bool:
    """Whether the site's kind has a report section of its own (vmbackup.sitekinds)."""
    found = _kind(hypervisor)
    return found is not None and section in found.sections


def _cleanup_section():
    """The vmware agent's datastore cleanup (vmbackup.agentjobs_vmware.report_cleanup)."""
    try:
        return _private_section("vmbackup.agentjobs_vmware", "report_cleanup", absent=None)
    except Exception:  # noqa: BLE001 - a missing section must not lose the report
        return None


def _paused_section(state_dir: str = "/var/lib/vmbackup"):
    """The pause in force (vmbackup.agentpause), or None."""
    try:
        from vmbackup import agentpause
    except ImportError:  # a package older than the pause: never paused
        return None
    held = agentpause.read(state_dir)
    if held is None:
        return None
    return {"since_utc": str(held.get("since_utc") or ""), "job": str(held.get("job") or ""),
            "reason": str(held.get("reason") or ""), "unreadable": bool(held.get("unreadable"))}


def _offsite_section(state_dir: str = "/var/lib/vmbackup"):
    """Per VM, the newest run copied offsite and when (site-jobs.py copy_offsite,
    G1), or None where nothing has been copied."""
    try:
        data = json.loads((Path(state_dir) / "offsite.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return {str(vm): {"run": str((entry or {}).get("run") or ""),
                      "copied_utc": str((entry or {}).get("copied_utc") or ""),
                      "bucket": str((entry or {}).get("bucket") or ""),
                      "prefix": str((entry or {}).get("prefix") or "")}
            for vm, entry in data.items() if isinstance(entry, dict)}


def _offsite_archive_section(state_dir: str = "/var/lib/vmbackup"):
    """Per VM, the newest month copied to the monthly archive bucket (TODO 4a), or
    None before the first archive copy (site-jobs.py _archive_offsite)."""
    try:
        data = json.loads((Path(state_dir) / "offsite-archive.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _offsite_bucket_section(state_dir: str = "/var/lib/vmbackup"):
    """What the bucket held for this site at the last offsite job, every version
    counted (site-jobs.py copy_offsite), or None before the first count."""
    try:
        data = json.loads((Path(state_dir) / "offsite-bucket.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    keep = ("versions", "hidden", "bytes", "oldest_utc", "newest_utc", "checked_utc", "bucket", "prefix")
    return {k: data.get(k) for k in keep}


def _retention_section():
    """Each VM's retention as this agent holds it, by repository folder."""
    from vmbackup import chains

    try:
        data = json.loads(chains.RETENTION.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(k): v for k, v in data.items() if chains.parse_policy(v) is not None} \
        if isinstance(data, dict) else {}


def _scrub_section(state_dir: str = "/var/lib/vmbackup"):
    """The agent's last sweep of its own repository (site-jobs.py scrub), or None."""
    try:
        data = json.loads((Path(state_dir) / "scrub.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    data["problems"] = list(data.get("problems") or [])[:20]
    return data


def _system_scan_section(tool: str = "/usr/local/sbin/vmbackup-syscan"):
    """The weekly scan of this machine's own system (deploy/clamav), or None where
    it is not installed: its last verdict, and the signatures it has."""
    if not Path(tool).exists():
        return None
    try:
        done = subprocess.run([tool, "state", "--json"], capture_output=True, text=True, timeout=60)
        data = json.loads(done.stdout) if done.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    return data if isinstance(data, dict) else None


def _system_scan_off_section(tool: str = "/usr/local/sbin/vmbackup-syscan"):
    """Why this agent has no system scan (removed, refused, not set up), kept by
    `vmbackup-site-jobs.py syscan-off`; None where it scans or nothing was recorded."""
    if Path(tool).exists():
        return None
    from vmbackup.syscan import read_off  # noqa: PLC0415

    return read_off()


def _is_full_run(stored) -> bool:
    """A run that stands alone: no parent image (vmbackup.chains), and, for a
    vSphere run, a chain of one and no disk captured as an incremental."""
    data = stored.manifest
    chain = data.get("chain")
    disks = [d for d in data.get("disks") or [] if isinstance(d, dict)]
    return (stored.is_full and str(data.get("backup_type") or "full") != "incremental"
            and not (isinstance(chain, list) and len(chain) > 1)
            and all(str(d.get("backup_type") or "full") != "incremental" for d in disks))


def site_inventory(hypervisor: str, declaration: dict) -> dict:
    """The VMs this agent's hypervisor holds, from the package (vmbackup.inventory)."""
    from vmbackup.inventory import site_inventory as listing

    return listing(hypervisor, declaration)


def site_declaration(config_path: str) -> dict:
    """The site's own file, read whole, for questions that are not the schedule.

    `load_schedule_config` normalises the schedule *section*; a capability
    question ("can this site run a boot check?") needs the whole declaration —
    the `vmware:` block, the storage root — so it is read from the same path
    rather than reconstructed from the normalised shape.
    """
    try:
        import yaml

        data = yaml.safe_load(Path(config_path).read_text(encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001 - an unreadable declaration is not a report failure
        return {}
    return data if isinstance(data, dict) else {}


def docker_unjudged(project: str, run_dir: Path, declaration: Optional[dict]) -> Optional[dict]:
    """The held run's verdict when its restore check would be skipped: `unprovable`,
    with the check's own reason; None when a check would judge it."""
    from vmbackup.dockercapture import project_settings
    from vmbackup.dockerrestore import skip_reason
    from vmbackup.siteboot import UNPROVABLE, UNPROVED

    try:
        manifest = json.loads((Path(run_dir) / "manifest.json").read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001 - an unreadable manifest claims nothing
        return None
    checks = project_settings(declaration or {}, project).get("check")
    why = skip_reason(project, manifest if isinstance(manifest, dict) else {},
                      checks if isinstance(checks, dict) else {}, Path(run_dir))
    return dict(UNPROVED, status=UNPROVABLE, run=Path(run_dir).name, evidence=why) if why else None


def build_report(root: Path, site: str, version: str, last_error: str = "",
                 schedule: Optional[dict] = None, attempts: Optional[dict] = None,
                 hypervisor: str = "hyperv",
                 declaration: Optional[dict] = None,
                 share_state: Optional[Path] = None,
                 with_inventory: bool = True) -> dict:
    """What this site holds, as facts the appliance can store.

    Figures only — the bytes never travel, and the appliance could not measure
    them anyway. Space is attributed per link, the same accounting pruning uses,
    so a deduplicated image does not inflate the total.

    Each VM carries the schedule that is supposed to protect it — the same shape
    the appliance keeps for its own VMs — and whether that schedule is being kept
    (``overdue``, ``never``). That half is what turns a growing directory of
    images into something the appliance can hold a site to: without it, "this
    site's VM has not been backed up since Tuesday" is a fact nobody can alarm on,
    because nobody central knows there was ever a promise.

    Each VM also carries the boot verdict for **the image it is holding now**. A
    verdict covers bytes, not a directory: a capture whose digest matches a
    checked one holds the same image, so the verdict on those bytes answers for
    it — the run held and the run that was checked are often different
    directories, because an unchanged VM captures a full that is hard-linked to
    the previous one rather than stored again. ``is_newest_run`` says which of
    the two the verdict was taken on, and ``vmbackup.siteboot`` is the single
    definition of that rule, shared with the boot-check timer so the report
    cannot call an image unproved while the timer considers it answered.
    """
    vms: dict = {}
    runs = 0
    for manifest_path in sorted((root / "repository").glob("*/*/manifest.json")):
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
        except Exception:  # noqa: BLE001 - one unreadable manifest must not lose the report
            continue
        runs += 1
        run_dir = manifest_path.parent
        name = str(data.get("vm") or run_dir.parent.name)
        entry = vms.setdefault(
            name,
            {"name": name, "vm_id": data.get("vm_id"), "runs": 0, "stored_bytes": 0,
             "newest_utc": "", "checkpoint_type": None, "history": [],
             # What the Retention page reads - the repository folder its
             # policy is kept under, the oldest run (how far back it reaches),
             # and each full with what it occupies (what a kept point costs).
             "folder": run_dir.parent.name, "oldest_utc": "", "fulls": [],
             "source": str(data.get("source") or "")},
        )
        entry["runs"] += 1
        run_bytes = attributable_bytes(run_dir)
        entry["stored_bytes"] += run_bytes
        created_at = str(data.get("created_utc") or "")
        if created_at and (not entry["oldest_utc"] or created_at < entry["oldest_utc"]):
            entry["oldest_utc"] = created_at
        from vmbackup.chains import Stored

        if created_at and _is_full_run(Stored(run=run_dir, manifest=data)):
            entry["fulls"].append([created_at, run_bytes])
        # A Windows computer's images live in its LUN, outside the run directory
        # (vmbackup.windowscapture): every run names the same file, so it is
        # counted once, by what it occupies on the share.
        if str(data.get("source") or "") == "wbadmin-iscsi":
            lun = (run_dir / str(((data.get("disks") or [{}])[0] or {}).get("image") or "")).resolve()
            counted = entry.setdefault("_luns", set())
            if lun.is_file() and lun not in counted:
                counted.add(lun)
                entry["stored_bytes"] += lun.stat().st_blocks * 512
        # The identity a verdict is about: the chain, when the run has one.
        from vmbackup.siteboot import identity

        entry["history"].append((run_dir, identity(data)))
        created = str(data.get("created_utc") or "")
        if created >= entry["newest_utc"]:
            entry["newest_utc"] = created
            entry["newest_digest"] = data.get("sha256")
            entry["checkpoint_type"] = data.get("checkpoint_type")
            # The held run's own record, so the report can say whether a check
            # of it could ever pass — and why not, when it could not.
            entry["guest_agent"] = data.get("guest_agent")

    from vmbackup import chains, guestagent
    from vmbackup.siteboot import BOOT_CHECKED_KINDS, verdict_for_held_image

    verdicts = chains.load_verdicts()

    for entry in vms.values():
        # The manifests arrive in ascending run-name order, so the last one seen
        # for a VM is the image it is holding; anything older is history.
        history = entry.pop("history")
        entry.pop("_luns", None)
        entry["fulls"] = sorted(entry["fulls"])[-60:]
        held_run, held_digest = history[-1]
        verdict = verdict_for_held_image(
            held_run.parent, newest_run=held_run.name, digest=held_digest
        )
        if hypervisor == "docker" and verdict["status"] == "never":
            # A project whose check could only be skipped is not waiting for one:
            # the reason, and how to add a check, instead of *never checked*.
            verdict = docker_unjudged(entry["name"], held_run, declaration) or verdict
        age = seconds_since(verdict["checked_utc"])
        verdict["age_seconds"] = -1 if age is None else age
        entry["bootcheck"] = verdict
        # The newest held run that is known-good: what retention keeps
        # whatever its count says - proved to boot, and once the manager has sent
        # scan verdicts also scanned clean (clean alone where nothing is
        # boot-checked). Empty when no held run is.
        stored = chains.load(held_run.parent)
        labels, proof = chains.known_good(stored, verdicts)
        good = chains.last_known_good(stored, labels)
        entry["last_known_good"] = {
            "run": good.label if good is not None else "",
            "created_utc": good.created_utc if good is not None else "",
            "proof": proof,
        }
        entry["guest_agent"] = entry.get("guest_agent") or None
        entry["guest_agent_detail"] = guestagent.describe(
            {"guest_agent": entry["guest_agent"] or {}}
        )

    from vmbackup.sitesched import describe_vm, summarise

    schedule = schedule or {}
    attempts = attempts or {}
    entries = schedule.get("schedules") or {}
    grace = int(schedule.get("grace_seconds", 0) or 0)
    for name, entry in vms.items():
        entry["schedule"] = describe_vm(
            entries.get(name),
            newest_utc=str(entry.get("newest_utc") or ""),
            attempt=attempts.get(name),
            grace_seconds=grace,
        )

    checks = [entry["bootcheck"] for entry in vms.values()]
    try:
        usage = shutil.disk_usage(str(root))
        free_bytes, total_bytes = usage.free, usage.total
    except OSError:
        free_bytes = total_bytes = -1

    return {
        "site": site,
        "agent_version": version,
        # The commit this agent's code was built from (vmbackup.build): unlike the
        # version string, it changes with every update.
        "code": _code_version(),
        "hypervisor": hypervisor,
        # The registry's half of this report: a name to be addressed by, and a
        # statement of what this agent will accept as a job. Both are claims, and
        # the appliance records them as claims — the only reason a name here
        # cannot be used to lie usefully is that jobs are only ever sent to a name
        # the manager chose from its own configuration.
        "identity": agent_identity(site, version, hypervisor),
        "capabilities": agent_capabilities(
            hypervisor, site=declaration if declaration is not None else schedule
        ),
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "vms": len(vms),
        "runs": runs,
        # What this agent's hypervisor holds — what the manager may ask it to
        # capture. Listed here, by the agent, because the manager does not look
        # into anybody's hypervisor (vmbackup/inventory.py). Never fails the
        # report: a listing that cannot be read says why, beside an empty list.
        "inventory": (site_inventory(hypervisor, declaration)
                      if declaration is not None and with_inventory else None),
        "storage": site_storage(),
        # Whether this agent is paused for a frozen site (vmbackup.agentpause):
        # the manager shows the freeze took effect here. None when it is not.
        "paused": _paused_section(),
        # The repository's directories closed to all but this agent and the restore
        # desk's tools (vmbackup.repoperms, P15): checked, and corrected, every pass.
        "repository_access": site_repository_access(root),
        # Whether root's commands are audited and how the record leaves this
        # machine: the manager's journal pull, and the site's syslog server where
        # it has one (vmbackup.agentlogging; the manager sets it, vmbackup.logforward).
        "logging": site_logging(),
        # The machine itself (vmbackup.hosthealth, P11): its filesystems, memory,
        # failed units and clock, judged by the manager like the rest.
        "host": site_host(),
        # The vmware agent's datastore orphans: its last cleanup scan and its
        # quarantine ledger (vmbackup.vmwarecleanup). The manager's Cleanup page
        # reads them from here; a list of folders does not fit in a job result.
        "cleanup": _cleanup_section() if _has_section(hypervisor, "cleanup") else None,
        # Whether this site can read a vSphere disk by itself. On a hyperv or kvm
        # agent the answer is "no", which is correct and is not a fault: the
        # question only matters for a vmware site, and the site that can answer it
        # says so here instead of the manager assuming it (vmbackup/vddk.py).
        "vddk": site_vddk(),
        # A kvm site's dependencies on the node that no failed backup shows yet:
        # the provider storage (and so its plugin), fleecing space, chain lengths
        # (vmbackup.pvehealth). None elsewhere.
        "proxmox": (site_proxmox(root, declaration)
                    if _has_section(hypervisor, "proxmox") and declaration is not None else None),
        # Whether the share is *serving*, not merely reported full or empty. The
        # figures above come from a `stat`; this is the only part of the report
        # that actually reads a byte of the repository. Its counters are deltas
        # against `share_state`, so build the report once per pass.
        "share_health": share_health(root, share_state),
        # The site's own re-read of every stored run (site-jobs.py scrub): the
        # manager cannot see this repository, so the site says whether its
        # backups still match what was written, and when it last looked.
        "scrub": _scrub_section(),
        # The agent's own system, scanned weekly for malware; the manager sends
        # the signatures it lacks (vmbackup.signatures, vmbackup.syscan).
        "system_scan": _system_scan_section(),
        # And where it has none, why: a decision, shown and never alarmed on.
        "system_scan_off": _system_scan_off_section(),
        # What this agent has copied offsite, per VM (None: nothing yet).
        "offsite": _offsite_section(),
        "offsite_bucket": _offsite_bucket_section(),
        "offsite_archive": _offsite_archive_section(),
        "retention": _retention_section(),
        "repository": {
            "stored_bytes": sum(v["stored_bytes"] for v in vms.values()),
            "free_bytes": free_bytes,
            "total_bytes": total_bytes,
        },
        "bootchecks": {
            # `never` is the machinery having never been exercised at this site;
            # the rest are by the latest verdict, wherever it was taken. Every
            # capture here is a full and nothing can prove a full boots except
            # copying and booting it, so `unproved_newest` is normally non-zero
            # and is a fact rather than a fault: a check that *ran and failed* is
            # the one that means an image on this site does not boot.
            "never": sum(1 for c in checks if c["status"] == "never"),
            "passed": sum(1 for c in checks if c["status"] == "passed"),
            "failed": sum(1 for c in checks if c["status"] == "failed"),
            "inconclusive": sum(1 for c in checks if c["status"] == "inconclusive"),
            # An image that cannot be proved: its capture recorded a guest whose
            # agent did not answer, so no check of it can ever pass and the check
            # refuses to run. Counted apart from `never`, which means nobody has
            # asked yet — the action an operator takes is different.
            "unprovable": sum(1 for c in checks if c["status"] == "unprovable"),
            "checked": sum(1 for c in checks if c["checked_utc"]),
            # The strict one: an image whose *own* bytes have been booted. A
            # verdict on identical content counts, because it is the same image.
            # An unprovable image is not counted here as well: it is accounted
            # for above, and counting it twice would make one dead agent look
            # like two problems.
            "unproved_newest": sum(
                1 for c in checks
                if not c["proves_held_image"] and c["status"] != "unprovable"
            ),
            # Machines holding no known-good run - retention then has nothing
            # to protect and prunes by count. Counted where proof can exist: with
            # scan verdicts every machine (a desk scans this site); without them
            # only where images are boot-checked, elsewhere 0.
            "no_known_good": (sum(1 for entry in vms.values()
                                  if not entry["last_known_good"]["run"])
                              if verdicts is not None or hypervisor in BOOT_CHECKED_KINDS else 0),
            # When the manager last sent the desks' verdicts; "" before any.
            "verdicts_utc": str((verdicts or {}).get("received_utc") or ""),
        },
        "schedules": summarise([entry["schedule"] for entry in vms.values()]),
        "vms_detail": sorted(vms.values(), key=lambda v: v["name"]),
        "last_error": last_error,
    }


def send_report(url: str, token: str, report: dict, stream) -> bool:
    """Push the report. A failure here must never fail the capture.

    The backup is the point and the report is visibility, so a link that is down
    costs a stale dashboard, not a lost image — and the next pass reports the
    whole picture again, so nothing needs spooling beyond that.
    """
    if not url.lower().startswith(("https://", "http://")):
        log(stream, f"not reporting: the report URL must be http(s), not {url.split(':', 1)[0]!r}")
        return False
    body = json.dumps(report).encode("utf-8")
    request = urllib.request.Request(  # noqa: S310 - http(s) only, checked above
        url, data=body, method="POST",
        headers={"Content-Type": "application/json", "X-Site-Token": token},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - http(s) only
            answer = response.read().decode("utf-8", "replace").strip()
        log(stream, f"reported to the appliance: HTTP {response.status} {answer[:120]}")
        return True
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace").strip()[:200]
        log(sys.stderr, f"the appliance refused the report: HTTP {exc.code} {detail}")
    except Exception as exc:  # noqa: BLE001 - a report must never break a backup
        log(sys.stderr, f"could not reach the appliance: {type(exc).__name__}: {exc}")
    return False


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--incoming", default="/home/push/incoming")
    parser.add_argument("--root", default="/mnt/msshare/vmbackup",
                        help="repository root: <root>/repository and <root>/staging")
    parser.add_argument("--package-path", default=DEFAULT_PACKAGE_PATH)
    parser.add_argument("--quiet-seconds", type=int, default=60)
    parser.add_argument("--keep-source", action="store_true",
                        help="leave the pushed file in place (default: remove it after capture)")
    parser.add_argument("--keep", type=int, default=2,
                        help="runs to keep per VM; older ones are pruned (0 keeps everything)")
    parser.add_argument("--dry-run", action="store_true",
                        help="report what would be pruned without removing anything")
    parser.add_argument("--hypervisor", default="hyperv",
                        help="hyperv | kvm | libvirt | vmware | docker | windows: what this agent backs up. It is "
                             "reported, so it must be true: an agent claiming the "
                             "wrong hypervisor is a record that misleads whoever "
                             "reads it next")
    parser.add_argument("--site-name", default=os.uname().nodename,
                        help="the name this site reports under (must match the URL)")
    parser.add_argument("--report-file", default="",
                        help="also write the report here, for an appliance that fetches it over SSH "
                             "(the appliance's API listens on loopback, so a pull needs no new exposure)")
    parser.add_argument("--report-url", default="",
                        help="appliance endpoint, e.g. https://central:8088/api/v1/sites/ACME-DESK/report")
    parser.add_argument("--report-token-file", default="/etc/vmbackup/sites.token",
                        help="token the appliance issued for this site")
    parser.add_argument("--schedule-config", default="/etc/vmbackup/site.yaml",
                        help="the capture schedule this agent holds, so the report can say "
                             "whether it is being kept (absent = nothing is scheduled)")
    parser.add_argument("--schedule-state", default="/var/lib/vmbackup/site-schedule.json",
                        help="the scheduler's attempt ledger, for the same reason")
    parser.add_argument("--no-inventory", action="store_true",
                        help="leave the hypervisor's VM list out of the report")
    parser.add_argument("--share-state", default="/var/lib/vmbackup/site-share.json",
                        help="where the share probe keeps its counters between reports, "
                             "so it reports what happened since the last one")
    # The share canary's child process: see `share_canary`. Not for operators.
    parser.add_argument("--share-canary", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--version", default="0.2.2")  # vmbackup.__version__ (a test holds them equal)
    parser.add_argument("--watch", action="store_true", help="loop instead of one pass")
    parser.add_argument("--interval", type=int, default=300)
    args = parser.parse_args(argv)

    if args.share_canary is not None:
        print(json.dumps(share_canary(Path(args.share_canary))))
        return 0

    # Before anything else: the report asks `vmbackup.siteboot` which images are
    # proved, and that has to work even on a pass that captures nothing.
    use_package(args.package_path)

    incoming = Path(args.incoming)
    root = effective_root(args.root, Path(args.schedule_config))
    problem = repository_problem(Path(args.schedule_config))
    if problem:
        # Before anything is created under the root: an absent share leaves an empty
        # directory, and a repository made there lives on this machine's own disk.
        log(sys.stderr, f"intake not run: {problem}")
        return 1
    incoming.mkdir(parents=True, exist_ok=True)
    root.mkdir(parents=True, exist_ok=True)

    lock_path = root / LOCK_NAME
    with open(lock_path, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log(sys.stderr, "another intake is running; nothing to do")
            return 0
        while True:
            failures = 0
            schedule, attempts, schedule_error = load_schedule(
                args.schedule_config, args.schedule_state
            )
            incoming_now = incoming_state(incoming, stream=sys.stdout)
            # What a Hyper-V host pushed; a build without the push intake has none.
            push = push_intake()
            ready_files = push.ready_files if push is not None else (lambda *_a: [])
            for vhdx in ready_files(incoming, args.quiet_seconds):
                try:
                    _, descriptor = push.capture(vhdx, root, args.package_path,
                                                 sys.stdout, args.hypervisor)
                    if not args.keep_source:
                        vhdx.unlink()
                        descriptor.unlink(missing_ok=True)
                except Exception as exc:  # noqa: BLE001 - one bad file must not stop the rest
                    failures += 1
                    log(sys.stderr, f"FAILED {vhdx.name}: {exc}")
            for delta in ready_files(incoming, args.quiet_seconds, "*.delta"):
                try:
                    _, descriptor = push.capture_delta(delta, root, args.package_path,
                                                       sys.stdout, args.hypervisor)
                    if not args.keep_source:
                        delta.unlink()
                        descriptor.unlink(missing_ok=True)
                except Exception as exc:  # noqa: BLE001 - one bad file must not stop the rest
                    if type(exc).__name__ == "RctError":
                        # Not filed, on purpose: retrying cannot make it right. The
                        # next push asks from the newest run's IDs again (an RCT refusal: a full).
                        log(sys.stderr, f"DROPPED {delta.name}: {exc}")
                        if not args.keep_source:
                            delta.unlink(missing_ok=True)
                            for stale in delta.parent.glob(f"*-{delta.stem.rsplit('-', 1)[-1]}.json"):
                                stale.unlink(missing_ok=True)
                    else:
                        failures += 1
                        log(sys.stderr, f"FAILED {delta.name}: {exc}")
            if args.keep > 0:
                prune(root, pruning_keep(args.keep, args.hypervisor, Path(args.schedule_config)),
                      sys.stdout, dry_run=args.dry_run)
            failures_text = schedule_error or (
                "" if not failures else f"{failures} file(s) failed to capture"
            )
            report = None
            if args.report_file or args.report_url:
                # Once per pass: the share probe reads the share and advances its
                # counters, so a second build would cost another read and report
                # zero for everything the first one just counted.
                report = build_report(
                    root, args.site_name, args.version, failures_text,
                    schedule=schedule, attempts=attempts,
                    hypervisor=args.hypervisor,
                    declaration=site_declaration(args.schedule_config),
                    share_state=Path(args.share_state),
                    with_inventory=not args.no_inventory,
                )
                # What waits in incoming on the agent's own disk (not the repository).
                report["incoming"] = incoming_now
            if args.report_file:
                # Written on every pass, whether or not a capture happened: the
                # appliance's staleness check is about the site being alive, not
                # about it having something new to say.
                try:
                    target = Path(args.report_file)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
                    log(sys.stdout, f"report written to {target} "
                                    f"({report['vms']} VM(s), {report['runs']} run(s))")
                except OSError as exc:
                    log(sys.stderr, f"could not write the report to {args.report_file}: {exc}")
            if args.report_url:
                try:
                    token = Path(args.report_token_file).read_text(encoding="utf-8").strip()
                    send_report(args.report_url, token, report, sys.stdout)
                except OSError as exc:
                    log(sys.stderr, f"no site token at {args.report_token_file}: {exc}")
            pruned = prune_descriptors(incoming)
            if pruned:
                log(sys.stdout, f"pruned {pruned} descriptor(s) with no disk")
            if not args.watch:
                return 1 if failures else 0
            time.sleep(max(30, args.interval))


def prune_descriptors(incoming: Path) -> int:
    """Remove the pushed descriptors whose disk is gone; return how many.

    A descriptor belongs to every file pushed with its stamp: a whole disk
    (``.vhdx``) or an RCT delta (``.delta``), finished or still a ``.part``. A
    delta not filed this pass - still arriving, not yet quiet, or set aside after
    a failure to retry - needs its descriptor on the next pass, so it keeps it.
    """
    pruned = 0
    for stray in incoming.glob("*.json"):
        stamp = stray.stem.rsplit("-", 1)[-1]
        if not any(next(incoming.glob(f"*-{stamp}.{kind}*"), None) for kind in ("vhdx", "delta")):
            stray.unlink(missing_ok=True)
            pruned += 1
    return pruned

if __name__ == "__main__":
    raise SystemExit(main())
