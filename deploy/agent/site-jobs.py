#!/usr/bin/env python3
"""The agent half of the manager/agent split: claim jobs, run them, report back.

Three commands, two of which are the *only* things the manager's key may run on
this machine:

  receive   read one job document from stdin, validate it, queue it  (forced command)
  results   print the results this agent has produced, one JSON per line (forced command)
  run       claim queued jobs, execute them, write results  (the timer)

The rules this file exists to hold:

* **A job is an intent, never a command.** Every document is validated with
  `vmbackup.protocol` before it is even queued, and again before it is run: the
  job must name *this* agent, use a kind this agent implements, and carry only
  the parameters that kind takes. There is no path here that executes text.
* **The ledger is written before the work starts.** Measured twice in this
  project already — the push attempt ledger that stopped a duplicate capture
  while the intake lagged, and the boot-check ledger that let a check outlive the
  tick that started it. Because of it, delivery is at-least-once: a job that has
  already been settled is moved aside without being run again.
* **A refused job is refused out loud.** The manager gets an acceptance document
  either way, so "nothing happened" is never the answer to "did it arrive".

Nothing here decides *when* anything should be captured. The manager decides; the
agent does, and says what it did.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_ROOT = "/mnt/msshare/vmbackup"
DEFAULT_PACKAGE_PATH = "/opt/vmbackup"
DEFAULT_SITE_CONFIG = "/etc/vmbackup/site.yaml"
DEFAULT_STATE = "/var/lib/vmbackup"
#: The site's own boot check, which does the work; this runner only decides *when*.
DEFAULT_BOOTCHECK_SCRIPT = "/usr/local/bin/vmbackup-site-bootcheck.py"
#: A dispatched capture runs exactly what the site's timers run — the schedule
#: script starts the host push, the intake files what arrives — so a capture asked
#: for now and one that came due cannot drift into different behaviour for the
#: same guest. These are the paths the units use.
DEFAULT_SCHEDULE_SCRIPT = "/usr/local/bin/vmbackup-site-schedule.py"
DEFAULT_INTAKE_SCRIPT = "/usr/local/bin/vmbackup-site-intake.py"
#: The schedule script's ledger: one entry per VM, `running` while a push is in
#: flight and `ok`/`failed` with the host worker's own words once it settles.
DEFAULT_SCHEDULE_STATE = "/var/lib/vmbackup/site-schedule.json"
DEFAULT_INCOMING = "/home/push/incoming"
DEFAULT_REPORT_FILE = "/var/lib/vmbackup/report.json"
#: A push is ~3 GiB over the site link and the intake converts it; the whole thing
#: is minutes, not seconds.
DEFAULT_CAPTURE_TIMEOUT = 900
DEFAULT_CAPTURE_POLL = 10
#: How long to wait for the guest when a job does not say. The site's own default.
DEFAULT_BOOTCHECK_TIMEOUT = 300
#: The check hands the boot to the hypervisor and reads the outcome later, so a job
#: waits beyond the guest's own timeout for the host to report back through WinRM.
BOOTCHECK_GRACE_SECONDS = 300
#: How often a job re-runs the check while it is in flight. Each run settles it if
#: the host has answered; nothing is started twice.
BOOTCHECK_POLL_SECONDS = 15

#: How much room the new share must have beyond what is being copied. A share
#: filled to its last byte cannot finish a copy, and discovering that at 90% on a
#: machine 300 miles away is not a plan.
STORAGE_MARGIN = 1.10
#: The options the agent owns for a share it mounts itself. ``vers=4``, not a
#: minor version: the client negotiates the highest 4.x the server offers — 4.2 on
#: the TrueNAS, where SEEK_DATA makes digests read the data instead of the holes,
#: and 4.1 on the QNAP, which has no 4.2 — and never falls back to v3. Pinning 4.2
#: is the assumption that once cost a deployment its repository; pinning 4.1 gave
#: up hole reporting on every server that has it (tests/test_nfs.py has the
#: history, including the identity collision that was first blamed on 4.1).
#: ``nosuid,nodev``: the share is served by another machine, and nothing on it
#: may become a set-uid program or a device node on this one.
STORAGE_MOUNT_OPTIONS = "vers=4,hard,timeo=600,retrans=2,nosuid,nodev,_netdev,nofail"
#: The preflight's probe file. Named so an operator who finds one knows its origin.
STORAGE_PROBE_NAME = ".vmbackup-storage-probe"
#: A copy that outlives this is killed, and the next tick runs the job again:
#: rsync skips what is already there, so a resumed copy is cheap and a job that
#: is not settled is retried rather than lost.
STORAGE_COPY_TIMEOUT = 3 * 3600

JOBS = "jobs"
RESULTS = "results"
DONE = "done"
BAD = "bad"

STATE_RUNNING = "running"
STATE_SETTLED = "settled"


def log(message: str) -> None:
    """Diagnostics go to stderr.

    On this agent stdout is a protocol channel: `receive` answers the manager
    with a document and `results` prints documents. A log line mixed into either
    would be read as part of the answer, which is exactly the class of mistake
    this project has already made once with a status file that had a banner in
    front of it.
    """
    print(f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} {message}",
          file=sys.stderr, flush=True)


def use_package(package_path: str) -> None:
    """Put the appliance's own modules on the path.

    The same ones the rest of the agent uses: `protocol` for the contract,
    `digest` and `holes` to re-read an image the way it was written.
    """
    if package_path not in sys.path:
        sys.path.insert(0, package_path)


def read_site_config(site_config: Path) -> Dict[str, Any]:
    """The site configuration, or an empty mapping when it cannot be read.

    One reader for the two things the runner needs from it — the agent's name and
    where its repository is — so those can never be read from different files, or
    the same file read two ways. An absent file, an unreadable one and a
    malformed one all mean "nothing declared", which each caller answers with its
    own documented fallback rather than a crash in a timer tick.
    """
    try:
        import yaml
    except ImportError:
        return {}
    try:
        data = yaml.safe_load(Path(site_config).read_text(encoding="utf-8")) or {}
    except OSError:
        return {}
    except (ValueError, yaml.YAMLError) as exc:
        # Said once per run: main() reads the file before any command, so a hand
        # edit gone wrong must not take down receive, results and the mount guard
        # with it - but the operator has to be able to find out why nothing is
        # declared.
        if str(site_config) not in _MALFORMED_SEEN:
            _MALFORMED_SEEN.add(str(site_config))
            log(f"{site_config} is not valid YAML, so it declares nothing: {exc}".replace("\n", " "))
        return {}
    return data if isinstance(data, dict) else {}


#: The site configurations already reported as malformed in this process.
_MALFORMED_SEEN: set = set()


def hypervisor_declaration(site_config: Path, override: str = "") -> str:
    """Which hypervisor this agent drives, from its own declaration.

    Read here as well as by the report, because it decides what the runner may
    accept: ``bootcheck`` drives the hypervisor over WinRM, so it exists for
    Hyper-V and not for kvm or vmware, and a job of that kind arriving at the
    wrong site must be refused with a sentence rather than failing somewhere
    inside an import. An empty answer means "not declared", which is treated as
    unknown rather than as a hypervisor.
    """
    if override:
        return override.strip().lower()
    value = read_site_config(site_config).get("hypervisor")
    return str(value or "").strip().lower()


def agent_name(site_config: Path, override: str = "") -> str:
    """What this agent calls itself — the name the manager must address it by.

    Read from the site configuration `vmbackup-agent-init` writes, because the
    name has to be the same one the report carries: two names for one agent is
    how a job gets addressed to somebody who does not exist.
    """
    if override:
        return override
    name = str(read_site_config(site_config).get("site") or "").strip()
    return name or os.uname().nodename


def repository_root(site_config: Path, override: str = "") -> str:
    """Where this agent's repository is, from the declaration in the site config.

    ``--root`` used to default to a constant, so an agent whose repository is
    somewhere else read the wrong tree and answered honestly about the wrong
    thing: ACME-VMWARE's first dispatched verify reported "no run of
    'TEST-IMAGE-VMWARE' is stored here" while the image sat in its own
    repository the whole time. The location is already declared once, in the
    site configuration that the report and the intake both read, and this is
    that same declaration — with :data:`DEFAULT_ROOT` kept only as the last
    resort for a config that does not carry one.
    """
    if override:
        return override
    storage = read_site_config(site_config).get("storage")
    root = storage.get("root") if isinstance(storage, dict) else None
    return str(root or "").strip() or DEFAULT_ROOT


# ---------------------------------------------------------------------------
# the ledger: what this agent has been asked to do, and what it did
# ---------------------------------------------------------------------------


def read_ledger(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_ledger(path: Path, ledger: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(ledger, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temp, path)


def settled(entry: Optional[Dict[str, Any]]) -> bool:
    return str((entry or {}).get("state") or "") == STATE_SETTLED


# ---------------------------------------------------------------------------
# receive: the forced command the manager writes through
# ---------------------------------------------------------------------------


def receive(stdin, jobs_dir: Path, *, agent: str, queued_utc: str = "") -> int:
    """Take one job document from stdin and queue it. Says yes or no, always."""
    from vmbackup.protocol import describe_job, job_problem, message_problem

    raw = stdin.read()
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    try:
        message = json.loads(raw)
    except ValueError as exc:
        _answer(False, reason=f"the document is not JSON: {exc}")
        return 1

    problem = message_problem(message)
    if not problem:
        problem = job_problem(message, agent=agent)
    if problem:
        _answer(False, reason=problem)
        return 1

    job_id, kind, vm = describe_job(message)
    target = Path(jobs_dir) / f"{job_id}.json"
    jobs_dir.mkdir(parents=True, exist_ok=True)

    if target.exists():
        # The same job id twice is the *same* job — that is what makes
        # at-least-once delivery safe. A different document under one id is not
        # a retry, and guessing which one was meant is how a machine does
        # something nobody asked for.
        try:
            existing = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = None
        if existing != message:
            _answer(False, reason=(
                f"job id {job_id} is already queued for a different job"
            ))
            return 1
        _answer(True, job=job_id, agent=agent, queued_utc=queued_utc, duplicate=True)
        return 0

    # Written beside and renamed: a reader must never see half a job.
    temp = target.with_suffix(".json.part")
    temp.write_text(json.dumps(message, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temp, target)
    log(f"queued {kind} of {vm} as {job_id}")
    _answer(True, job=job_id, agent=agent, queued_utc=queued_utc)
    return 0


def _answer(accepted: bool, **fields) -> None:
    document = {"protocol": 1, "accepted": bool(accepted)}
    document.update({key: value for key, value in fields.items() if value != ""})
    print(json.dumps(document))


# ---------------------------------------------------------------------------
# run: claim what is queued, do it, say what happened
# ---------------------------------------------------------------------------


PROGRESS_SUFFIX = ".progress"


def write_progress(results_dir: Path, job_id: str, *, agent: str, state: str,
                   detail: str, percent: int = -1) -> None:
    """Append one progress note for a job that is still running.

    Appended rather than overwritten so that the stream is the history of the
    job, and never allowed to break the job it describes: if the file cannot be
    written, that is worth a line in the log and nothing more.

    ``ImportError`` is caught for the same reason and is not hypothetical. A
    package older than the scripts that use it — an agent half-updated, which is
    exactly what happens when a module is added and the code beside it is
    re-copied on its own — leaves a job that *can* run with a progress reporter
    that cannot. Measured on the live agent: the run died before the work, on its
    own commentary, which is the one thing this function promises never to do.
    """
    try:
        from vmbackup.protocol import build_progress

        results_dir.mkdir(parents=True, exist_ok=True)
        path = results_dir / f"{job_id}{PROGRESS_SUFFIX}"
        with path.open("a", encoding="utf-8") as stream:
            stream.write(
                json.dumps(
                    build_progress(job_id=job_id, agent=agent, state=state,
                                   detail=detail, percent=percent)
                )
                + "\n"
            )
    except (OSError, ValueError, ImportError) as exc:
        log(f"{job_id}: could not record progress ({exc})")


def sweep_progress(results_dir: Path, *, keep: int) -> int:
    """Drop the oldest progress files beyond a bound. Returns how many went.

    Progress is a stream and the agent collects nothing, so without this the
    directory grows by one file per job forever — a slow leak that a nightly
    capture would turn into a permanent one. The newest `keep` are left alone,
    which is far more than a manager polling every fifteen minutes will ever need
    to read; a progress note older than that has been read or was never going to
    be. Results themselves are *not* swept: they are the record of what happened,
    and the manager's own table is the thing that is allowed to forget.
    """
    try:
        # Ties broken by name on purpose: two files written inside the same
        # filesystem timestamp tick would otherwise sort by whatever order the
        # directory happens to hand back, so "the newest two" would not be a
        # property of the files at all.
        files = sorted(results_dir.glob(f"*{PROGRESS_SUFFIX}"),
                       key=lambda path: (path.stat().st_mtime, path.name))
    except OSError:
        return 0
    removed = 0
    for path in files[:-keep] if keep > 0 else files:
        try:
            path.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def _gib(count: int) -> str:
    """Bytes for a human, in the unit an operator reads images in."""
    return f"{count / (1024 ** 3):.1f} GiB"


#: Held while a job runs and while the sweep checks one run: a sweep must never
#: read a computer's LUN while a capture writes it, nor a run a job is moving.
WORK_LOCK = "work.lock"
#: Held for a whole run of the queue, so a job the ledger says is running is one
#: whose runner is gone, never one another runner is still doing.
RUN_LOCK = "run.lock"
#: The kinds a runner that died mid-job may start once more, and how many runs
#: one job gets in all. A capture is the night's backup and repeating it is
#: harmless (a new run, or the ledger's answer); a restore, a purge or a storage
#: move repeated is a second VM, a second deletion, a second switch, so those
#: settle failed and wait for the operator.
RETRY_INTERRUPTED_KINDS = ("capture",)
INTERRUPTED_ATTEMPTS = 2


@contextlib.contextmanager
def work_lock(state_dir: Path):
    path = Path(state_dir) / WORK_LOCK
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def queue_key(job: Dict[str, Any]) -> tuple:
    """The order the queue is worked in (the project's design notes, phase 1).

    A job with no plan - a backup somebody asked for by hand, a storage move, a
    verdict list - goes first, oldest first: somebody is waiting for it. Then the
    planned jobs, by the manager's ``order`` and, within it, the smallest expected
    size first, so ten short captures no longer wait behind one long one. Ties by
    when the job was made, then by id, so the order is the same on every run.
    """
    from vmbackup.protocol import job_plan

    plan = job_plan(job)
    infinity = float("inf")
    return (1 if plan else 0, plan.get("order", infinity), plan.get("expected_bytes", infinity),
            str(job.get("created_utc") or ""), str(job.get("id") or ""))


def _read_job(path: Path) -> str:
    """A job file's text, never through a symlink: jobs/ is the agent account's, and
    root following a link there would read whatever file it was pointed at."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OSError(f"{path.name} is not a regular file")
        return stream.read().decode("utf-8", errors="replace")


def _queued(jobs_dir: Path, ledger: Dict[str, Any], args, handled: set) -> List[tuple]:
    """The jobs waiting to run, as (path, job); unreadable, refused and already
    settled ones are moved aside here, as before."""
    from vmbackup.protocol import job_problem, message_problem

    ready: List[tuple] = []
    for path in sorted(jobs_dir.glob("*.json")):
        try:
            message = json.loads(_read_job(path))
        except (OSError, ValueError) as exc:
            log(f"cannot read {path.name}: {exc}; moving it aside")
            _move(path, jobs_dir / BAD)
            continue

        problem = message_problem(message) or job_problem(message, agent=args.agent)
        if problem:
            log(f"refusing {path.name}: {problem}")
            _move(path, jobs_dir / BAD)
            continue

        job = message["job"]
        job_id = str(job["id"])
        if settled(ledger.get(job_id)):
            # A re-delivery. The ledger is the reason this is a no-op rather than
            # a second capture.
            log(f"{job_id}: already settled ({ledger[job_id].get('result')}); not run again")
            _move(path, jobs_dir / DONE)
            continue
        if job_id in handled:
            continue
        ready.append((path, job))
    return ready


def queue_own_schedule(state_dir: Path, jobs_dir: Path, ledger: Dict[str, Any], args,
                       *, now: str = "") -> List[str]:
    """Queue the captures the manager did not send for a slot it should have
    (TODO P29, vmbackup.ownsched). Never raises: a broken copy must not stop the
    queue the manager does send."""
    from vmbackup import ownsched

    try:
        moment = datetime.strptime(now, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) \
            if now else datetime.now(timezone.utc)
        running = {str(e.get("vm") or "") for e in ledger.values()
                   if isinstance(e, dict) and e.get("state") == STATE_RUNNING and e.get("kind") == "capture"}
        queued = []
        for message in ownsched.due_jobs(state_dir, Path(args.root), agent=args.agent,
                                         now=moment, running_vms=running):
            job_id = str(message["job"]["id"])
            target = jobs_dir / f"{job_id}.json"
            if job_id in ledger or target.exists():
                continue
            jobs_dir.mkdir(parents=True, exist_ok=True)
            # jobs/ is the agent account's, and the job id is predictable: a fixed
            # temporary name there could be a symlink waiting for root to write
            # through it (into /etc/fstab, say). mkstemp creates a new file under
            # a random name with O_EXCL, so no link is ever followed.
            handle, tmp = tempfile.mkstemp(prefix=f".{job_id}.", suffix=".tmp", dir=jobs_dir)
            try:
                with os.fdopen(handle, "w", encoding="utf-8") as stream:
                    os.fchmod(stream.fileno(), 0o644)
                    stream.write(json.dumps(message, indent=2, sort_keys=True) + "\n")
                os.replace(tmp, target)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
            log(f"{job_id}: queued from this agent's own schedule: {message['job'].get('note')}")
            queued.append(job_id)
        return queued
    except Exception as exc:  # noqa: BLE001
        log(f"own schedule not checked: {type(exc).__name__}: {exc}")
        return []


def run_once(args, *, now: str = "") -> List[Dict[str, Any]]:
    """Claim and execute every queued job, one at a time. Returns the results written.

    A job is executed **once**. The ledger entry is written before the work
    starts, so a job that was already settled is moved aside rather than run
    again, and a job whose result was lost is not silently repeated: one the
    ledger still has as running was interrupted (the runner crashed, was killed
    or timed out). A capture gets one more run (:data:`RETRY_INTERRUPTED_KINDS`);
    anything else, or a capture interrupted twice, is settled failed, saying so,
    for the manager to send again if it still wants it. Started again on every
    tick, a job that kills its runner would never stop.

    The queue is read again after every job, and the next one taken by
    :func:`queue_key`: a job that arrives while another runs takes its place in
    the order instead of waiting for the whole batch. A job whose ``deadline_utc``
    has passed is not started - it is settled ``expired`` (a backup is not begun
    in production hours because the night ran long), which the manager counts as
    not a failure.
    """
    state_dir = Path(args.state)
    state_dir.mkdir(parents=True, exist_ok=True)
    with open(state_dir / RUN_LOCK, "a") as run_lock:
        try:
            fcntl.flock(run_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("another run of the queue is working; nothing to do")
            return []
        return _run_queue(args, state_dir, now=now)


def _run_queue(args, state_dir: Path, *, now: str = "") -> List[Dict[str, Any]]:
    """:func:`run_once`'s work, with the run lock held."""
    from vmbackup.protocol import JOB_EXPIRED, JOB_FAILED, job_deadline_passed

    jobs_dir = state_dir / JOBS
    results_dir = state_dir / RESULTS
    ledger_path = state_dir / "agent-jobs.json"
    ledger = read_ledger(ledger_path)
    written: List[Dict[str, Any]] = []
    handled: set = set()

    from vmbackup import agentpause, ownsched

    if agentpause.read(getattr(args, "state", DEFAULT_STATE)) is None:
        queue_own_schedule(state_dir, jobs_dir, ledger, args, now=now)

    if not jobs_dir.is_dir():
        return written

    def settle(path: Path, job: Dict[str, Any], result: Dict[str, Any], started: str) -> None:
        job_id = str(job["id"])
        result["job"] = job_id
        if job.get("origin") == ownsched.ORIGIN:
            # A job this agent made from its own schedule copy (TODO P29): the
            # manager never asked, so the result says what it is and for which slot.
            result.update(origin=ownsched.ORIGIN, kind="capture", slot_utc=job.get("slot_utc"),
                          vm=str((job.get("params") or {}).get("vm") or ""))
            result["detail"] = "; ".join(x for x in (str(job.get("note") or ""),
                                                     str(result.get("detail") or "")) if x)
        result["started_utc"] = started
        result.setdefault("finished_utc", _utcnow())
        results_dir.mkdir(parents=True, exist_ok=True)
        (results_dir / f"{job_id}.json").write_text(
            json.dumps(_envelope(result, agent=args.agent), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        ledger[job_id] = {
            "state": STATE_SETTLED,
            "kind": str(job.get("kind")),
            "vm": str((job.get("params") or {}).get("vm") or ""),
            "started_utc": started,
            "finished_utc": result["finished_utc"],
            "result": result["state"],
            "evidence": result.get("evidence", ""),
        }
        write_ledger(ledger_path, ledger)
        _move(path, jobs_dir / DONE)
        written.append(result)
        log(f"{job_id}: {result['state']}: {result.get('evidence') or result.get('detail')}")

    while True:
        ready = _queued(jobs_dir, ledger, args, handled)
        if not ready:
            break
        path, job = min(ready, key=lambda item: queue_key(item[1]))
        job_id = str(job["id"])
        handled.add(job_id)

        moment = now or _utcnow()
        before = ledger.get(job_id)
        attempt = 1
        interrupted = isinstance(before, dict) and before.get("state") == STATE_RUNNING
        if interrupted and str(job.get("kind")) in RETRY_INTERRUPTED_KINDS \
                and int(before.get("attempt") or 1) < INTERRUPTED_ATTEMPTS:
            # A capture cut off by a restart is that night's backup, and the manager
            # re-sends a failed capture only when the machine was unreachable: it
            # gets one more go here, inside its deadline as always.
            attempt = int(before.get("attempt") or 1) + 1
            log(f"{job_id}: interrupted at attempt {attempt - 1} "
                f"(started {before.get('started_utc') or 'at an unknown time'}); running it once more")
        elif interrupted:
            # The run lock is held, so no runner is doing this job now: the one
            # that started it is gone, mid-way through work that may be half done.
            settle(path, job, {
                "state": JOB_FAILED, "evidence": "",
                "detail": (f"interrupted: started {before.get('started_utc') or 'at an unknown time'} "
                           "and its runner stopped before it finished (crashed, killed or timed "
                           f"out){' on its last attempt' if int(before.get('attempt') or 1) > 1 else ''}; "
                           "not started again - check what it left, then send it again"),
                "metrics": {"stage": "interrupted"},
                "finished_utc": moment,
            }, str(before.get("started_utc") or ""))
            continue
        if job_deadline_passed(job, moment):
            settle(path, job, {
                "state": JOB_EXPIRED, "evidence": "",
                "detail": (f"not started: its deadline {job.get('deadline_utc')} had passed "
                           f"({moment}); it was made {job.get('created_utc') or 'at an unknown time'}"),
                "finished_utc": moment,
            }, "")
            continue

        copy = ownsched.load(state_dir) or {}
        covered = ownsched.covering_run(job, ledger, results_dir,
                                        int(copy.get("grace_seconds") or 6 * 3600))
        if covered is not None:
            # The manager's job for a slot this agent already captured on its own
            # (TODO P29): answered with that run, not run a second time.
            settle(path, job, covered, moment)
            continue

        started = moment
        ledger[job_id] = {
            "state": STATE_RUNNING,
            "kind": str(job.get("kind")),
            "vm": str((job.get("params") or {}).get("vm") or ""),
            "started_utc": started,
            "attempt": attempt,
        }
        # Before the work, always: a crash here costs a retry the manager can see,
        # never a second copy of a disk.
        write_ledger(ledger_path, ledger)

        # And the manager is told, so that a job in flight is distinguishable from
        # a job still sitting in a queue.
        claimed_for = ledger[job_id]["vm"] or str(
            (job.get("params") or {}).get("mount") or ""
        )
        write_progress(
            results_dir, job_id, agent=args.agent, state="claimed",
            detail=f"claimed '{job.get('kind')}' for '{claimed_for}'",
        )

        def note(state: str, detail: str, percent: int = -1, job_id: str = job_id) -> None:
            write_progress(results_dir, job_id, agent=args.agent, state=state,
                           detail=detail, percent=percent)

        with work_lock(state_dir):
            result = execute(job, args, progress=note)
        settle(path, job, result, started)

    swept = sweep_progress(results_dir, keep=max(1, int(getattr(args, "limit", 200))))
    if swept:
        log(f"removed {swept} old progress file(s)")

    return written


def execute(job: Dict[str, Any], args, progress=None) -> Dict[str, Any]:
    """Do one job (:func:`_execute`); a capture asked for by hand is noted around it.

    A chain whose full a by-hand capture starts does not count towards
    retention's keep - in that capture's own prune (the window is open) and in
    every later one - so a test or a re-run never pushes scheduled history out.
    """
    params = job.get("params") if isinstance(job.get("params"), dict) else {}
    vm = str(params.get("vm") or "")
    if str(job.get("kind") or "") != "capture" or not vm or params.get("trigger") != "hand":
        return _execute(job, args, progress)
    from vmbackup import chains as chainlib
    from vmbackup.util import vm_folder

    folder = vm_folder(vm)
    try:
        started = chainlib.on_demand_begin(folder)
    except OSError as exc:
        log(f"could not note {vm}'s capture as by hand: {exc}")
        started = ""
    try:
        return _execute(job, args, progress)
    finally:
        if started:
            try:
                chainlib.on_demand_end(folder, started)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# each hypervisor's jobs
# ---------------------------------------------------------------------------

def handler_modules() -> Dict[str, str]:
    """The module that drives each kind of agent's hypervisor (carve-out step 2,
    the project's design notes), from the one list of kinds (vmbackup.sitekinds, TODO P38):
    this file is the core every agent runs, and a build may hold only some of them."""
    from vmbackup.sitekinds import modules  # noqa: PLC0415 - the package path is set at run time

    return modules("jobs")


class _Core:
    """What a handler module sees as ``core``: this runner's names, read at call
    time (so a test's monkeypatch of one reaches the handler too)."""

    def __getattr__(self, name: str) -> Any:
        found = globals()
        if name in found:
            return found[name]
        return __getattr__(name)


CORE = _Core()


def handlers(hypervisor: str):
    """The handler module for a hypervisor, or None when this build has none."""
    from vmbackup.sitekinds import load  # noqa: PLC0415 - the package path is set at run time

    name = handler_modules().get(str(hypervisor or "").strip().lower())
    module = load(name) if name is not None else None
    if module is not None:
        module.bind(CORE)
    return module


def handler(hypervisor: str, kind: str):
    """The function that runs ``kind`` for a hypervisor, or None."""
    module = handlers(hypervisor)
    return getattr(module, "KINDS", {}).get(kind) if module is not None else None


def __getattr__(name: str) -> Any:
    """A handler's own name, as before the split (``capture_hyperv``, ``bootcheck_image``)."""
    for hypervisor in handler_modules():
        module = handlers(hypervisor)
        if module is not None and name != "bind" and hasattr(module, name):
            return getattr(module, name)
    raise AttributeError(name)


def _no_support(hypervisor: str, kind: str) -> Dict[str, Any]:
    return {"state": "failed", "evidence": "", "metrics": {"status": "refused"},
            "detail": f"this build has no {hypervisor} support, so '{kind}' cannot run here"}


def _run_handler(hypervisor: str, kind: str, vm: str, params: Dict[str, Any], args, progress=None,
                 *, with_vm: bool = True) -> Dict[str, Any]:
    run = handler(hypervisor, kind)
    if run is None:
        return _no_support(hypervisor, kind)
    # One set on this runner by name wins (a test's stand-in, as before the split).
    run = globals().get(run.__name__, run)
    return run(vm, params, args, progress=progress) if with_vm else run(params, args, progress=progress)


def _execute(job: Dict[str, Any], args, progress=None) -> Dict[str, Any]:
    """Do one job. Every kind this agent does not implement says so.

    Silence would be worse than failure: the manager asked, and an answer of
    "this agent cannot do that yet" is a fact it can act on.
    """
    kind = str(job.get("kind") or "")
    params = job.get("params") if isinstance(job.get("params"), dict) else {}
    vm = str(params.get("vm") or "")
    # The implemented set comes from the package, not from this file, because the
    # same tuple is what the site's report declares to the manager. One number,
    # two readers: a runner that does more than it advertises is work the manager
    # never asks for, and one that advertises more than it does is a failure the
    # manager only discovers after sending.
    from vmbackup.sitejobs import IMPLEMENTED_JOB_KINDS

    # The check before any job that touches the repository. For the job
    # runner it is the only one: its unit only *wants* the guard, because a storage
    # move - the remedy for a dead share - must still run when the guard cannot
    # mount it. Kinds that never touch the repository are not held back either:
    # snapshot cleanup above all is wanted most when things are failing.
    if kind in IMPLEMENTED_JOB_KINDS and kind not in REPOSITORY_FREE_KINDS:
        problem = repository_problem(Path(getattr(args, "site_config", "") or DEFAULT_SITE_CONFIG))
        if problem:
            return {"state": "failed", "evidence": "",
                    "detail": f"not run: {problem} (systemctl start {REPOSITORY_MOUNT_UNIT} mounts it, or says why not)",
                    "metrics": {"stage": "repository"}}

    if kind not in IMPLEMENTED_JOB_KINDS:
        return {
            "state": "failed",
            "evidence": "",
            "detail": (
                f"this agent does not implement '{kind}' yet "
                f"(it implements: {', '.join(IMPLEMENTED_JOB_KINDS)})"
            ),
            "metrics": {},
        }
    # A frozen site (vmbackup.agentpause): paused, this agent runs nothing but
    # the resume. The manager sends nothing else to it; this holds if it did.
    from vmbackup import agentpause

    if kind in ("pause", "resume"):
        return pause_or_resume(kind, job, params, args)
    held = agentpause.read(getattr(args, "state", DEFAULT_STATE))
    if held is not None:
        return {"state": "failed", "evidence": "", "metrics": {},
                "detail": f"not run: this agent is {agentpause.describe(held)}"}
    if kind == "verify":
        return verify_image(vm, params, args, progress=progress)
    if kind == "capture" and vm and "retention" in params:
        # The VM's retention as the manager's Retention page says, kept here
        # so every prune of this VM - this capture's and any timer's - applies it.
        # A value that is not one is noted and the capture still runs: a typo in
        # retention must never cost a backup.
        from vmbackup import chains as chainlib
        from vmbackup.util import vm_folder

        policy = chainlib.parse_policy(params.get("retention"))
        if params.get("retention") is None:
            if chainlib.forget_policy(vm_folder(vm)):
                log(f"retention for {vm} is back to this agent's default")
        elif policy is None:
            log(f"retention for {vm} not applied (not a valid policy): {params.get('retention')!r}")
        elif chainlib.record_policy(vm_folder(vm), policy):
            log(f"retention for {vm} is now {policy.describe()}")
    if kind == "capture":
        # The same per-hypervisor gate bootcheck uses, in the same direction: a
        # kind is declared per hypervisor, and an agent must not run one it does
        # not declare. kvm's capture is the node's own vzdump aimed at a share
        # this runner already mounts; vmware's is the appliance's VDDK engine,
        # run here with this site's own vSphere account.
        from vmbackup.sitejobs import CAPTURE_HYPERVISORS

        hypervisor = str(getattr(args, "hypervisor", "") or "").strip().lower()
        if hypervisor and hypervisor not in CAPTURE_HYPERVISORS:
            return {
                "state": "failed",
                "evidence": "",
                "detail": (
                    f"this agent drives {hypervisor}, and a dispatched capture is "
                    f"implemented for {', '.join(CAPTURE_HYPERVISORS)} only, so "
                    f"'{kind}' cannot run here. This agent does not declare the "
                    "kind, so the manager should not have offered it."
                ),
                "metrics": {},
            }
        # Hyper-V's capture starts the host's push and waits for the intake to file
        # it; an agent that does not say its hypervisor is a Proxmox node, as it
        # always was here.
        return _run_handler(hypervisor or "kvm", kind, vm, params, args, progress)
    if kind == "bootcheck":
        # The hypervisor gate, in the direction that grants authority: an agent
        # must not run a kind it does not declare, and this one is declared per
        # hypervisor. Refused by name so the operator reads why, rather than
        # getting a WinRM import error from a machine 300 miles away.
        from vmbackup.sitejobs import BOOTCHECK_HYPERVISORS

        hypervisor = str(getattr(args, "hypervisor", "") or "").strip().lower()
        if hypervisor and hypervisor not in BOOTCHECK_HYPERVISORS:
            return {
                "state": "failed",
                "evidence": "",
                "detail": (
                    f"this agent drives {hypervisor}, and a boot check is "
                    f"implemented for {', '.join(BOOTCHECK_HYPERVISORS)} only "
                    f"(each drives its own hypervisor), so '{kind}' cannot run "
                    "here. This agent does not declare the kind, so the manager "
                    "should not have offered it."
                ),
                "metrics": {},
            }
        # kvm: the node restores the archive into a throwaway (vmbackup.pveboot);
        # docker: the project restored in isolation and judged by its health
        # checks; libvirt: rebuilt here and booted with no network device; vmware:
        # a datastore disk and a throwaway over the vSphere API, refused by name
        # when the site is not ready. Hyper-V (and an agent that does not say)
        # runs the site's boot check script.
        return _run_handler(hypervisor or "hyperv", kind, vm, params, args, progress)
    if kind == "storage":
        # The first kind with no VM: it acts on the repository itself.
        return move_storage(params, args, progress=progress)
    if kind == "verdicts":
        return store_verdicts(params, args)
    if kind == "offsite":
        return copy_offsite(vm, params, args, progress=progress)
    if kind == "rename":
        return follow_rename(vm, params, args)
    if kind == "schedules":
        from vmbackup import ownsched

        kept = ownsched.store(Path(getattr(args, "state", DEFAULT_STATE)), params, received_utc=_utcnow())
        evidence = ("no schedules yet" if kept == 0
                    else f"kept a copy of its {kept} schedule{'' if kept == 1 else 's'}")
        return {"state": "success", "evidence": evidence, "detail": "",
                "metrics": {"schedules": kept}}
    if kind == "cleanup":
        return _run_handler("vmware", kind, vm, params, args, progress, with_vm=False)
    if kind == "survey":
        hypervisor = str(getattr(args, "hypervisor", "") or "vmware").strip().lower()
        if hypervisor != "vmware":
            return {"state": "failed", "evidence": "", "metrics": {"status": "refused"},
                    "detail": f"a survey reads vSphere datastores; this agent drives {hypervisor}"}
        return _run_handler("vmware", kind, vm, params, args, progress, with_vm=False)
    if kind == "probe":
        hypervisor = str(getattr(args, "hypervisor", "") or "vmware").strip().lower()
        if hypervisor != "vmware":
            return {"state": "failed", "evidence": "", "metrics": {"status": "refused"},
                    "detail": f"a probe reads a vSphere disk; this agent drives {hypervisor}"}
        return _run_handler("vmware", kind, vm, params, args, progress)
    if kind == "restore":
        hypervisor = str(getattr(args, "hypervisor", "") or "").strip().lower()
        # Any other agent's restore is vSphere's, as it always was here.
        return _run_handler(hypervisor if hypervisor in ("kvm", "libvirt", "docker") else "vmware",
                            kind, vm, params, args, progress)
    return {
        "state": "failed",
        "evidence": "",
        "detail": f"'{kind}' is declared but has no implementation in this build",
        "metrics": {},
    }


#: Where the agent remembers what it has copied offsite, for its report.
OFFSITE_STATE = "offsite.json"
#: And what the bucket holds for the site, every version counted (the check that
#: its lifecycle rule deletes; a file of its own, because offsite.json is per VM).
OFFSITE_BUCKET_STATE = "offsite-bucket.json"
#: The monthly archive (TODO 4a): per VM, the newest month archived and its run.
OFFSITE_ARCHIVE_STATE = "offsite-archive.json"


def _offsite_key(path: str) -> Tuple[str, str]:
    values = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, _, value = line.partition("=")
            values[key.strip().upper()] = value.strip().strip('"').strip("'")
    key_id = values.get("KEY_ID") or values.get("B2_KEY_ID") or ""
    secret = values.get("SECRET") or values.get("B2_APP_KEY") or ""
    if not key_id or not secret:
        raise ValueError(f"{path} needs KEY_ID= and SECRET= lines")
    return key_id, secret


def copy_offsite(vm: str, params: Dict[str, Any], args, progress=None) -> Dict[str, Any]:
    """Copy the newest chain of each VM (or of ``vm``) offsite (G1, vmbackup.offsite).

    The bucket and the certificate come in the job; the key is this agent's own
    file. What was copied is remembered for the report, so the manager knows each
    VM's newest offsite copy without asking the bucket.
    """
    from vmbackup import offsite, s3lite, sitejobs

    def note(message: str) -> None:
        log(message)
        if progress is not None:
            progress("running", message.strip())

    recipient = str(params.get("recipient") or "")
    endpoint, bucket = str(params.get("endpoint") or ""), str(params.get("bucket") or "")
    if "BEGIN CERTIFICATE" not in recipient or not endpoint.startswith("https://") or not bucket:
        return {"state": "failed", "evidence": "", "metrics": {},
                "detail": "an offsite job needs endpoint (https), bucket and recipient (a PEM certificate)"}
    try:
        key_id, secret = _offsite_key(sitejobs.OFFSITE_KEY_FILE)
    except (OSError, ValueError) as exc:
        return {"state": "failed", "evidence": "", "metrics": {}, "detail": f"no offsite key: {exc}"}
    config = Path(getattr(args, "site_config", "") or DEFAULT_SITE_CONFIG)
    root = Path(repository_root(config, getattr(args, "root", "")))
    site = str(params.get("prefix") or agent_name(config, getattr(args, "site_name", "")))
    # Region and storage class only where the store needs them (vmbackup.offsitestores).
    store = s3lite.S3(endpoint, bucket, key_id, secret, region=str(params.get("region") or ""),
                      storage_class=str(params.get("storage_class") or ""))
    from vmbackup.util import held_vms  # noqa: PLC0415

    # The manager's offsite.only / offsite.exclude for this site (OFFSITE.md). A VM
    # named in the job itself is copied regardless: sent by hand, it is deliberate.
    only = params.get("only") if isinstance(params.get("only"), list) else None
    exclude = [str(n) for n in params.get("exclude") or []] if isinstance(params.get("exclude"), list) else []
    held = sorted(held_vms(root))
    names = [vm] if vm else [n for n in held if offsite.selected(n, only, exclude)]
    left_out = [] if vm else [n for n in held if n not in names]
    if left_out:
        note(f"not copied (offsite.only/exclude): {', '.join(left_out)}")
    state_path = Path(getattr(args, "state", "") or DEFAULT_STATE) / OFFSITE_STATE
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    # A VM no longer copied leaves the report: its copies in the bucket expire on
    # their own (lock, then the bucket's lifecycle rule), and an entry that only
    # ages would read as a copy still kept.
    for name in left_out:
        state.pop(name, None)
    done, failed = [], []
    for name in names:
        try:
            result = offsite.copy_vm(store, root, name, site=site, recipient_pem=recipient,
                                     lock_days=int(params.get("lock_days") or offsite.DEFAULT_LOCK_DAYS),
                                     parallel=int(params.get("parallel") or offsite.DEFAULT_PARALLEL),
                                     log=note)
        except Exception as exc:  # noqa: BLE001 - one VM must not stop the rest
            failed.append(f"{name}: {type(exc).__name__}: {exc}"[:300])
            note(f"offsite copy of {name} failed: {exc}")
            continue
        done.append(result)
        if result["newest"]:
            state[name] = {"run": result["newest"], "copied_utc": _utcnow_iso(),
                           "bucket": bucket, "prefix": site}
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
        tmp.replace(state_path)
    except OSError as exc:
        note(f"could not record the offsite state: {exc}")
    # After the copies, never instead of them: a census that fails is noted and
    # the job's outcome stays the copies'.
    try:
        census = offsite.bucket_census(store, site)
        bucket_path = state_path.parent / OFFSITE_BUCKET_STATE
        tmp = bucket_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(census, bucket=bucket, prefix=site), indent=1, sort_keys=True),
                       encoding="utf-8")
        tmp.replace(bucket_path)
        note(f"bucket {bucket}/{site}: {census['versions']} version(s), {census['bytes'] / 2**30:.1f} GiB, "
             f"oldest upload {census['oldest_utc'] or 'none'}")
    except Exception as exc:  # noqa: BLE001
        note(f"could not count what the bucket holds: {exc}")
    archived = _archive_offsite(params, names, left_out, root=root, site=site, recipient=recipient,
                                endpoint=endpoint, key=(key_id, secret), state_dir=state_path.parent,
                                note=note, failed=failed)
    runs = sum(len(r["copied"]) for r in done)
    sealed = sum(r["sealed_bytes"] for r in done)
    evidence = (f"{runs} run(s) of {len(done)} VM(s) copied to {bucket}/{site}, "
                f"{sealed / 2**20:.0f} MiB sealed; every VM's newest chain is there"
                if not failed else "")
    return {"state": "success" if not failed else "failed", "evidence": evidence,
            "detail": "; ".join(failed),
            "metrics": {"vms": len(names), "left_out": left_out, "runs_copied": runs, "sealed_bytes": sealed,
                        "archived": archived,
                        "plain_bytes": sum(r["plain_bytes"] for r in done),
                        "newest": {r["vm"]: r["newest"] for r in done}}}


def _archive_offsite(params: Dict[str, Any], names: List[str], left_out: List[str], *, root: Path, site: str,
                     recipient: str, endpoint: str, key: Tuple[str, str], state_dir: Path, note,
                     failed: List[str]) -> List[str]:
    """The monthly archive (TODO 4a): each copied VM's newest full, once per month,
    into the archive bucket. A failure is the job's failure, so it is announced; the
    nightly copies above are already made either way. Returns the VMs archived now."""
    from vmbackup import offsite, s3lite, sitejobs

    archive = params.get("archive")
    if not isinstance(archive, dict) or not archive.get("bucket"):
        return []
    try:
        key_id, secret = (_offsite_key(sitejobs.OFFSITE_ARCHIVE_KEY_FILE)
                          if Path(sitejobs.OFFSITE_ARCHIVE_KEY_FILE).is_file() else key)
    except (OSError, ValueError) as exc:
        failed.append(f"archive: no key: {exc}"[:300])
        return []
    store = s3lite.S3(endpoint, str(archive["bucket"]), key_id, secret, region=str(params.get("region") or ""))
    path = state_dir / OFFSITE_ARCHIVE_STATE
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    for name in left_out:
        state.pop(name, None)
    archived = []
    for name in names:
        try:
            result = offsite.archive_vm(store, root, name, site=site, recipient_pem=recipient,
                                        lock_days=int(archive.get("lock_days") or offsite.DEFAULT_ARCHIVE_LOCK_DAYS),
                                        parallel=int(params.get("parallel") or offsite.DEFAULT_PARALLEL),
                                        log=note)
        except Exception as exc:  # noqa: BLE001 - one VM must not stop the rest
            failed.append(f"archive {name}: {type(exc).__name__}: {exc}"[:300])
            note(f"archive copy of {name} failed: {exc}")
            continue
        if result["month"]:
            entry = state.get(name) if isinstance(state.get(name), dict) else {}
            if result["month"] >= str(entry.get("month") or ""):
                state[name] = {"month": result["month"], "run": result["run"], "bucket": str(archive["bucket"]),
                               "checked_utc": _utcnow_iso(),
                               "archived_utc": _utcnow_iso() if result["archived"] else entry.get("archived_utc", "")}
        if result["archived"]:
            archived.append(name)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        note(f"could not record the archive state: {exc}")
    note(f"archive {archive['bucket']}/{site}: {len(archived)} VM(s) archived now, "
         f"{len(names) - len(archived)} already had this month's copy or nothing new")
    return archived


def pause_or_resume(kind: str, job: Dict[str, Any], params: Dict[str, Any], args) -> Dict[str, Any]:
    """Pause this agent's own timers for a frozen site, or resume them."""
    from vmbackup import agentpause

    if kind == "pause":
        held = agentpause.pause(getattr(args, "state", DEFAULT_STATE), job=str(job.get("id") or ""), reason=str(params.get("reason") or ""),
                                manager=str(job.get("manager") or ""), now=_utcnow())
        return {"state": "success", "metrics": {"paused_since_utc": held.get("since_utc", "")},
                "evidence": f"{agentpause.describe(held)}; the local schedule, sweep and boot check "
                            "do nothing, and no job but resume runs",
                "detail": ""}
    held = agentpause.resume(getattr(args, "state", DEFAULT_STATE))
    return {"state": "success", "metrics": {},
            "evidence": ("resumed: the local schedule, sweep and boot check run again"
                         + (f" (paused since {held.get('since_utc') or '?'})" if held else " (it was not paused)")),
            "detail": ""}


def store_verdicts(params: Dict[str, Any], args) -> Dict[str, Any]:
    """Keep the operator desktops' scan verdicts for this agent's runs, where
    retention reads them (vmbackup.chains.SCAN_VERDICTS, G3 phase 2). Checked
    again here: a manager bug must not become this agent's retention rule."""
    from vmbackup import chains
    from vmbackup.protocol import verdicts_problem

    problem = verdicts_problem(params)
    if problem:
        return {"state": "failed", "evidence": "", "detail": f"refused the verdicts: {problem}",
                "metrics": {}}
    runs = params["runs"]
    target = Path(getattr(args, "state", "") or DEFAULT_STATE) / chains.SCAN_VERDICTS.name
    write_ledger(target, {"received_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                          "boot_checked": bool(params["boot_checked"]), "runs": runs})
    count = sum(len(v) for v in runs.values())
    clean = sum(1 for v in runs.values() for verdict in v.values() if verdict == "clean")
    return {"state": "success",
            "evidence": f"stored {count} verdict(s) for {len(runs)} machine(s), {clean} clean",
            "detail": "known-good is now " + ("booted and clean" if params["boot_checked"] else "clean"),
            "metrics": {"runs": count, "machines": len(runs), "clean": clean}}


def follow_rename(vm: str, params: Dict[str, Any], args) -> Dict[str, Any]:
    """Move a renamed VM's runs to its new name (TODO P28, vmbackup.renames).

    The hypervisor is listed again here, with this site's own account, and the
    move happens only if it calls the recorded ID by the new name now.
    """
    from vmbackup import renames
    from vmbackup.inventory import site_inventory

    new, vm_id = str(params.get("new_name") or ""), str(params.get("vm_id") or "")
    hypervisor = str(getattr(args, "hypervisor", "") or "").strip().lower()
    config = Path(getattr(args, "site_config", "") or DEFAULT_SITE_CONFIG)
    site = dict(read_site_config(config) or {})
    try:
        done = renames.follow(Path(args.root), old=vm, new=new, vm_id=vm_id,
                              listing=lambda: site_inventory(hypervisor, site))
    except renames.RenameError as exc:
        return {"state": "failed", "evidence": "", "detail": str(exc),
                "metrics": {"status": "refused"}}
    except OSError as exc:
        return {"state": "failed", "evidence": "", "metrics": {"status": "failed"},
                "detail": f"the move did not complete ({type(exc).__name__}: {exc}); "
                          "running the same job again finishes it"}
    log(renames.describe(done))
    return {"state": "success", "evidence": renames.describe(done), "detail": "",
            "metrics": {"status": "renamed", "old": done["old"], "new": done["new"],
                        "runs": done["runs"], "rewritten": done["rewritten"]}}


def verify_image(vm: str, params: Dict[str, Any], args, progress=None) -> Dict[str, Any]:
    """Re-read the newest image of a VM and compare it with its recorded digest.

    This is the job that makes the split worth having: the manager cannot see
    these bytes, so it asks the machine that holds them to prove they are still
    the bytes that were written. Same code as the write path, or the comparison
    would be between two different ideas of a digest.
    """
    from vmbackup import digest, holes, verify

    root = Path(args.root)
    from vmbackup.util import vm_dir  # noqa: PLC0415

    runs = sorted(vm_dir(root, vm).glob("*/manifest.json"))
    if params.get("run"):
        runs = [path for path in runs if path.parent.name == str(params["run"])]
    if not runs:
        return {"state": "failed", "evidence": "",
                "detail": f"no run of '{vm}' is stored here", "metrics": {}}

    manifest = runs[-1]
    data = json.loads(manifest.read_text(encoding="utf-8-sig"))
    if str(data.get("source") or "") in MULTI_FILE_SOURCES:
        # A run of several files, each with its own digest (a docker run's
        # archives): every one is re-read, and one mismatch fails the run. Keyed
        # on the source, not on per-disk digests: a transferred vSphere run has
        # those too, and its images are verified with their maps below. (A
        # Windows computer's run names its LUN, one image, verified below.)
        return verify_files(manifest, data, args, progress=progress)
    image = manifest.parent / str(data["disks"][0]["image"])
    if not image.is_file():
        return {"state": "failed", "evidence": "",
                "detail": f"{manifest} names an image that is not there", "metrics": {}}

    expected = str(data.get("sha256") or "")
    started = time.time()
    collector = holes.RunCollector()
    size = 0
    try:
        size = image.stat().st_size
    except OSError:
        pass
    # A long read is the one job here that takes minutes, so it is the one worth
    # narrating. Every five seconds, and in bytes read rather than a percentage:
    # only the data in a sparse image is hashed, so a fraction of the file would
    # sit still near the end and tell the operator the opposite of the truth.
    last = [0.0]
    hashed = [0]

    def on_block(start: int, end: int) -> None:
        collector(start, end)
        hashed[0] += max(0, end - start)
        now = time.time()
        if progress is None or now - last[0] < 5:
            return
        last[0] = now
        progress(
            "running",
            f"read {_gib(hashed[0])} in {len(collector.runs)} run(s) "
            f"of {_gib(size)} in {round(now - started)}s",
        )

    # The recorded map is what keeps this cheap, and using it is not a shortcut:
    # `digest_status_with_map` reads the whole image again when a mapped read
    # disagrees, so a corrupt map can cost a slow read but can never turn a
    # healthy image into a corruption report or let a damaged one pass. Without
    # it this reads the *apparent* size — measured on ACME-VMWARE, whose share is
    # NFS 4.1 and cannot report holes: a 64 GiB image with 35 MiB of data was
    # being read end to end, which is the ~11x exposure this estate documents.
    # Which algorithm to use: the manifest's, wherever it is recorded — the
    # appliance's is per disk, a site's at the top level — and otherwise the one
    # every site manifest has always been written with. Defaulting to "legacy
    # whole-file" (which is what a *missing* field means to the appliance) would
    # compare a sparse digest against a whole-file one and report good images as
    # corrupt.
    disks = data.get("disks") or [{}]
    kind = (str(data.get("hash_kind") or "")
            or str((disks[0] or {}).get("hash_kind") or "")
            or digest.DIGEST_KIND_SPARSE)
    # `mapping` is passed explicitly, and this is not a detail: omitting it means
    # `None`, which `digest_status_with_map` documents as *read the whole image*
    # (that is what `verify --no-map` asks for). Leaving it out looked like "use
    # whatever map there is" and actually read every apparent byte — measured on
    # ACME-VMWARE, 64 GiB for 34 MiB of data, 585 s instead of 0.5 s.
    status, observed, detail = verify.digest_status_with_map(
        image, expected, kind,
        mapping=holes.load_map(image),
        cancel_event=getattr(args, "cancel_event", None),
        on_block=on_block,
    )
    seconds = round(time.time() - started, 1)
    same = status == verify.STATUS_OK
    observed = str(observed or "")
    return {
        "state": "success" if same else "failed",
        "evidence": (
            f"{image.name}: digest {observed[:16]}… matches the manifest"
            if same else
            f"{image.name}: {detail or status}"
            + (f" (digest {observed[:16]}… vs the manifest's {expected[:16]}…)" if observed else "")
        ),
        "detail": f"re-read {len(collector.runs)} run(s) in {seconds}s"
                  + (f"; {detail}" if detail and not same else ""),
        "metrics": {"seconds": seconds, "runs": len(collector.runs),
                    "matches": same, "status": status, "run": manifest.parent.name},
    }


#: Runs made of several files, each with its own digest, whose ``sha256`` is the
#: digest of those digests: a docker run's archives, a kvm run's raw disks.
MULTI_FILE_SOURCES = ("docker", "vzdump-raw", "pve-provider", "libvirt")


def check_file(path: Path, disk: Dict[str, Any], data: Dict[str, Any], cancel_event=None) -> str:
    """Re-read one file of a run; ``""`` when it matches, otherwise why not.

    A sparse image is read through its recorded map, under the same rule as
    :func:`verify_image`: a disagreement is settled by reading it whole.
    """
    from vmbackup import digest, holes, verify

    if not path.is_file():
        return f"{path.name}: missing"
    expected = str(disk.get("sha256") or "")
    kind = str(disk.get("hash_kind") or data.get("hash_kind") or digest.DIGEST_KIND_FILE)
    try:
        if kind in (digest.DIGEST_KIND_SPARSE, digest.DIGEST_KIND_BLAKE2B):
            status, observed, _detail = verify.digest_status_with_map(
                path, expected, kind, mapping=holes.load_map(path), cancel_event=cancel_event)
            if status == verify.STATUS_OK and observed == expected:
                return ""
        else:
            observed = digest.digest_for_kind(path, kind, cancel_event=cancel_event)
            if observed == expected:
                return ""
    except Exception as exc:  # noqa: BLE001 - an unreadable file is a failed verify
        return f"{path.name}: {exc}"
    return f"{path.name}: digest {str(observed)[:16]}… vs the manifest's {expected[:16]}…"


def check_run(manifest: Path, data: Dict[str, Any], cancel_event=None) -> List[str]:
    """Every file of a multi-file run, and the run's digest over them."""
    from vmbackup.dockercapture import combined_digest

    disks = list(data.get("disks") or [])
    bad = [why for why in (check_file(manifest.parent / str(d.get("image") or ""), d, data,
                                      cancel_event) for d in disks) if why]
    if not bad and data.get("sha256") and combined_digest(disks) != str(data["sha256"]):
        bad.append("the run's digest does not match its file list")
    return bad


#: Where the agent keeps its last sweep, which the report carries to the manager.
SCRUB_STATE = "scrub.json"


def check_stored_run(manifest: Path, data: Dict[str, Any], cancel_event=None) -> List[str]:
    """Why one stored run no longer matches what was written, or ``[]``.

    A run with a digest per file (vSphere, Docker, raw Proxmox) is checked file
    by file; a run with one image and the digest at the top (Hyper-V, a
    computer's LUN, a run stored before per-file digests) is checked as one
    image. Every read goes through the image's extent map, and a disagreement
    is settled by reading the image whole (verify.digest_status_with_map).
    """
    from vmbackup import digest, holes, verify

    disks = [d for d in data.get("disks") or [] if isinstance(d, dict)]
    if not disks:
        return ["the manifest names no file"]
    if all(d.get("sha256") for d in disks):
        if str(data.get("source") or "") in MULTI_FILE_SOURCES:
            # Their run digest is the digest of the files' digests: checked too.
            return check_run(manifest, data, cancel_event)
        # A vSphere run: each disk carries its own digest, and the run's is the
        # disk's (measured on ACME-VMWARE: applying the multi-file rule here
        # reported every run as not matching while every file matched).
        return [why for why in (check_file(manifest.parent / str(d.get("image") or ""), d,
                                           data, cancel_event) for d in disks) if why]
    image = (manifest.parent / str(disks[0].get("image") or "")).resolve()
    expected = str(data.get("sha256") or "")
    if not image.is_file():
        return [f"{image.name}: missing"]
    if not expected:
        return [f"{image.name}: no recorded digest to compare with"]
    kind = (str(data.get("hash_kind") or "") or str(disks[0].get("hash_kind") or "")
            or digest.DIGEST_KIND_SPARSE)
    status, observed, _detail = verify.digest_status_with_map(
        image, expected, kind, mapping=holes.load_map(image), cancel_event=cancel_event)
    if status == verify.STATUS_OK and observed == expected:
        return []
    return [f"{image.name}: {status}, digest {str(observed)[:16]}… vs the manifest's {expected[:16]}…"]


def runs_to_sweep(root: Path) -> List[Tuple[Path, Dict[str, Any]]]:
    """Every stored run, oldest first — but only the newest of a computer's.

    A computer's runs all name the same LUN, which each capture rewrites, so an
    older run's digest describes bytes the LUN no longer holds; checking it would
    report every older run as damaged. Its older versions live *inside* the LUN,
    as Windows' shadow copies, and are covered by checking the LUN itself.
    """
    found: List[Tuple[Path, Dict[str, Any]]] = []
    for manifest in sorted(Path(root).glob("repository/*/*/manifest.json")):
        try:
            data = json.loads(manifest.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            found.append((manifest, {}))
            continue
        found.append((manifest, data))
    newest_lun: Dict[str, str] = {}
    for manifest, data in found:
        if data.get("source") == "wbadmin-iscsi":
            vm = manifest.parent.parent.name
            created = str(data.get("created_utc") or "")
            if created >= newest_lun.get(vm, ""):
                newest_lun[vm] = created
    return [(m, d) for m, d in found
            if d.get("source") != "wbadmin-iscsi"
            or str(d.get("created_utc") or "") == newest_lun.get(m.parent.parent.name)]


def scrub_repository(args, *, now=None) -> Dict[str, Any]:
    """Re-read every stored run against the digests recorded when it was written.

    The site's own sweep: the manager cannot see this repository, so it cannot
    re-read it, and a verify job checks only the newest run. Each run is checked
    under the work lock, released between runs so a queued job waits for one run
    at most. The outcome is written to ``scrub.json`` — a "running" record first,
    so a sweep killed half-way is visible — and the report carries it.
    """
    state_dir = Path(args.state)
    state_path = state_dir / SCRUB_STATE
    started = time.time()
    record: Dict[str, Any] = {"state": "running", "started_utc": _utcnow(),
                              "finished_utc": "", "runs": 0, "ok": 0, "bad": 0,
                              "unreadable": 0, "problems": [], "seconds": 0}

    def save() -> None:
        state_dir.mkdir(parents=True, exist_ok=True)
        tmp = state_path.with_suffix(".part")
        tmp.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, state_path)

    save()
    root = Path(args.root)
    if not (root / "repository").is_dir():
        record.update(state="failed", finished_utc=_utcnow(),
                      problems=[{"vm": "", "run": "", "detail": f"{root}/repository is not reachable"}])
        save()
        return record
    for manifest, data in runs_to_sweep(root):
        vm, run = manifest.parent.parent.name, manifest.parent.name
        with work_lock(state_dir):
            if not manifest.is_file():
                continue  # pruned while the sweep waited for the lock
            if not data:
                problems = ["the manifest cannot be read"]
            else:
                try:
                    problems = check_stored_run(manifest, data)
                except Exception as exc:  # noqa: BLE001 - one run's failure is its record
                    problems = [f"{type(exc).__name__}: {exc}"]
        record["runs"] += 1
        if problems:
            record["bad"] += 1
            record["problems"].append({"vm": vm, "run": run, "detail": "; ".join(problems)[:500]})
            log(f"scrub: {vm}/{run}: {'; '.join(problems)}")
        else:
            record["ok"] += 1
        record["seconds"] = round(time.time() - started, 1)
        save()
    record.update(state="done", finished_utc=_utcnow(), seconds=round(time.time() - started, 1))
    save()
    log(f"scrub: {record['runs']} run(s), {record['ok']} ok, {record['bad']} not matching, "
        f"{record['seconds']}s")
    return record


def verify_files(manifest: Path, data: Dict[str, Any], args, progress=None) -> Dict[str, Any]:
    """Re-read every file a run names and compare each with its own recorded digest.

    The run's identity is the digest of those digests
    (:func:`vmbackup.dockercapture.combined_digest`), so it is recomputed too: a
    manifest whose file list was edited cannot pass on files that each still match.
    """
    from vmbackup.dockercapture import combined_digest

    started = time.time()
    disks = list(data.get("disks") or [])
    bad: List[str] = []
    read = 0
    for index, disk in enumerate(disks, 1):
        path = manifest.parent / str(disk.get("image") or "")
        why = check_file(path, disk, data, getattr(args, "cancel_event", None))
        if why:
            bad.append(why)
        elif path.is_file():
            read += path.stat().st_size
        if progress is not None:
            progress("running", f"read {index} of {len(disks)} file(s), {_gib(read)}")
    if not bad and data.get("sha256") and combined_digest(disks) != str(data["sha256"]):
        bad.append("the run's digest does not match its file list")
    seconds = round(time.time() - started, 1)
    same = not bad
    return {
        "state": "success" if same else "failed",
        "evidence": (f"{len(disks)} file(s) of {manifest.parent.name} match the manifest"
                     if same else "; ".join(bad[:5]) + (f" (+{len(bad) - 5} more)" if len(bad) > 5 else "")),
        "detail": f"re-read {_gib(read)} in {seconds}s",
        "metrics": {"seconds": seconds, "files": len(disks), "bad": len(bad),
                    "matches": same, "status": "ok" if same else "corrupt",
                    "run": manifest.parent.name},
    }


# ---------------------------------------------------------------------------
# storage: re-homing the repository onto the share the operator chose
# ---------------------------------------------------------------------------


def storage_declaration(site_config: Path) -> Dict[str, str]:
    """The storage block of the site config: where this agent writes today."""
    storage = read_site_config(site_config).get("storage")
    if not isinstance(storage, dict):
        return {}
    return {key: str(storage.get(key) or "").strip() for key in ("nas", "mount", "root")}


#: The unit that mounts the declared repository for the whole machine: every
#: service that touches the repository requires it, and a storage move starts it.
REPOSITORY_MOUNT_UNIT = "vmbackup-repository-mount.service"
#: Job kinds that never read or write the repository, so a missing share does not
#: stop them: the storage move (the remedy), vSphere snapshot cleanup, a read
#: probe, a datastore survey, and the lifecycle and schedule-copy messages.
REPOSITORY_FREE_KINDS = ("storage", "cleanup", "probe", "survey", "pause", "resume", "schedules")
SYSTEMD_UNITS = Path("/etc/systemd/system")
MACHINE_MOUNTS = Path("/proc/1/mountinfo")


def _inside(path: str, mount: str) -> bool:
    path, mount = os.path.normpath(path), os.path.normpath(mount)
    return path == mount or path.startswith(mount.rstrip("/") + "/")


def repository_problem(site_config: Path, *, ismount=os.path.ismount) -> str:
    """Why the declared repository may not be written now, or "".

    The scripts' own check, beside the guard unit's: the repository must be
    under its declared mount, and that mount mounted - else a write lands on the
    agent's own disk. Nothing declared is nothing to check (an older config).
    """
    declared = storage_declaration(Path(site_config))
    mount, root = declared.get("mount", ""), declared.get("root", "")
    if not mount:
        return ""
    if root and not _inside(root, mount):
        return f"the repository {root} is not under its declared mount {mount}"
    if not ismount(mount):
        return f"{mount} is not mounted: nothing may write the repository onto this machine's own disk"
    return ""


def ensure_repository_mounted(site_config: Path, *, run=subprocess.run,
                              ismount=os.path.ismount) -> Tuple[bool, str]:
    """Mount the repository ``site.yaml`` declares, if it is not; say whether it is there.

    What ``RequiresMountsFor=<path>`` did, but from the declaration instead of a path
    written into each unit - so a storage move, which switches the declaration,
    moves this guard with it. Fails closed: an absent share leaves an empty
    directory in its place, and a repository written there lands on the agent's
    own disk while appearing to succeed.
    """
    declared = storage_declaration(Path(site_config))
    mount, nas, root = declared.get("mount", ""), declared.get("nas", ""), declared.get("root", "")
    if not mount:
        return True, "no repository mount declared in the site config: nothing to guard"
    if root and not _inside(root, mount):
        # A folder outside the share would pass every other test here while living
        # on this machine's own disk.
        return False, f"the repository {root} is not under its declared mount {mount}: refused"
    if not ismount(mount):
        # The fstab entry first (a move and the init both write one); the declared
        # share the way this project mounts shares if fstab does not know it.
        tried = run(["mount", mount], capture_output=True, text=True, timeout=120)
        if tried.returncode != 0 and nas:
            Path(mount).mkdir(parents=True, exist_ok=True)
            tried = run(["mount", "-t", "nfs", "-o", STORAGE_MOUNT_OPTIONS, "--", nas, mount],
                        capture_output=True, text=True, timeout=120)
        if not ismount(mount):
            said = (tried.stderr or tried.stdout or "").strip().splitlines()
            return False, (f"{mount} is not mounted ({said[-1][:200] if said else 'mount failed'}): "
                           "nothing may write the repository onto this machine's own disk")
    if root and not Path(root).is_dir():
        return False, f"{mount} is mounted but the repository {root} is not there"
    return True, f"{mount} is mounted" + (f" and holds {root}" if root else "")


# ---------------------------------------------------------------------------
# the push area: where a Hyper-V host's pushes land, on the share
# ---------------------------------------------------------------------------

#: The push account's folders, at the paths the host and the scripts use.
PUSH_HOME = Path("/home/push")
#: The push account's SFTP jail (deploy/hyperv/push-jail.sh), where it is set up.
PUSH_JAIL = Path("/srv/push-jail")
PUSH_FOLDERS = ("incoming", "bootcheck")
#: Written once the push folders are on the share: from then on, a guard that cannot
#: put them there fails, instead of letting a push land on this machine's own disk.
PUSH_AREA_STATE = Path("/var/lib/vmbackup/push-area.json")
#: A file in the local folders changed this recently is a push or a check under way:
#: the switch waits for the next pass rather than pull the folder from under it.
PUSH_BUSY_SECONDS = 600
#: A .part this old is a push that died, and a staged image this old a check that
#: did; neither holds the switch up.
PUSH_STALE_SECONDS = 24 * 3600


def _same_dir(a: Path, b: Path) -> bool:
    try:
        sa, sb = os.stat(a), os.stat(b)
    except OSError:
        return False
    return (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino)


def _plain_dir(path: Path) -> int:
    """A descriptor for ``path`` itself, refusing a symlink in its place.

    The push folders sit in the push account's home, so that account can swap one
    for a symlink at any moment; root acting on the *name* would chown, empty or
    mount over wherever it pointed. Everything root does to a push folder goes
    through this descriptor instead. Raises OSError (ELOOP for a symlink).
    """
    return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)


def _local_busy(folder: Path, *, now: float, shown: Optional[Path] = None) -> str:
    """Why the local ``folder`` cannot be switched now, or "" (stale leftovers removed).

    ``folder`` may be a descriptor's /proc path; ``shown`` is then the folder's real
    path, whose name decides what counts as a leftover and which the messages use.
    """
    shown = shown or folder
    for entry in sorted(folder.iterdir()) if folder.is_dir() else []:
        try:
            age = now - entry.stat().st_mtime
        except OSError:
            continue
        stale = age >= PUSH_STALE_SECONDS and (entry.name.endswith(".part") or shown.name == "bootcheck")
        if stale and entry.is_file():
            entry.unlink(missing_ok=True)
            log(f"push area: removed {shown / entry.name}, {age / 3600:.0f} h old")
            continue
        if age < PUSH_BUSY_SECONDS:
            return f"{shown / entry.name} changed {age:.0f} s ago"
        if shown.name == "incoming" and not entry.name.endswith(".part"):
            return f"{shown / entry.name} is waiting for the intake"
    return ""


def ensure_push_area(site_config: Path, *, home: Path = PUSH_HOME, jail: Path = PUSH_JAIL,
                     state: Path = PUSH_AREA_STATE, run=subprocess.run, ismount=os.path.ismount,
                     same_dir=_same_dir, now: Optional[float] = None) -> Tuple[bool, str]:
    """Put the push account's folders on the repository's share; say whether they are.

    A Hyper-V host pushes whole disks and deltas into ``/home/push/incoming``, and a
    boot check stages a whole disk in ``/home/push/bootcheck``: on the agent's own
    disk, either can be bigger than the machine (ACME-DESK, 2026-10-28: a 23.8 GB delta
    filled its 30 GiB). Both live in ``<root>/push/`` on the share instead, bound over
    the same paths - and over the jail's, where push-jail.sh made one - so the host
    and the scripts are unchanged. The local folders under them are closed to the
    push account, so with the share gone a push fails instead of filling this disk.

    The share squashes root, so the folders belong to the squashed owner, mode 2770,
    and the push account joins its group: the agent and the host, nobody else. Proven
    with a file each way before anything is switched; a switch waits while a local
    folder is in use. Not a Hyper-V site, or no declared mount: nothing to do.
    """
    if hypervisor_declaration(Path(site_config)) != "hyperv":
        return True, "push area: only a Hyper-V site's host pushes; nothing to do"
    declared = storage_declaration(Path(site_config))
    mount, root = declared.get("mount", ""), declared.get("root", "")
    if not mount or not root or not (home / "incoming").is_dir():
        return True, "push area: no push folders or no declared repository mount here"
    import grp  # noqa: PLC0415
    import pwd  # noqa: PLC0415

    try:
        pwd.getpwnam("push")
    except KeyError:
        return True, "push area: no push account here"
    moment = time.time() if now is None else now
    required = state.is_file()
    area = Path(root) / "push"

    def refused(why: str) -> Tuple[bool, str]:
        if required:
            return False, f"push area: {why}; refused - a push must not land on this machine's own disk"
        return True, f"push area: {why}; the push folders stay on this machine's own disk for now"

    bound = [sub for sub in PUSH_FOLDERS if same_dir(home / sub, area / sub)
             and (not (jail / home.relative_to("/") / sub).is_dir()
                  or same_dir(jail / home.relative_to("/") / sub, area / sub))]
    if len(bound) == len(PUSH_FOLDERS):
        return True, f"push area: {home}/{{{','.join(PUSH_FOLDERS)}}} are on the share ({area})"

    # The folders on the share, owned as the squashed root makes them.
    try:
        area.mkdir(mode=0o750, exist_ok=True)
        group = os.stat(area).st_gid
        for sub in PUSH_FOLDERS:
            (area / sub).mkdir(exist_ok=True)
            os.chmod(area / sub, 0o2770)  # noqa: S103 - the push account's group writes here
        os.chmod(area, 0o750)  # noqa: S103 - no world access; the group reads
    except OSError as exc:
        return refused(f"{area} cannot be made ({exc})")
    try:
        group_name = grp.getgrgid(group).gr_name
        push = pwd.getpwnam("push")
    except KeyError:
        return refused(f"{area} belongs to group {group}, which this machine does not know")
    if group not in os.getgrouplist("push", push.pw_gid):
        joined = run(["usermod", "-aG", group_name, "push"], capture_output=True, text=True, timeout=60)
        if joined.returncode != 0:
            return refused(f"the push account could not join {group_name} ({(joined.stderr or '').strip()[:200]})")
        log(f"push area: the push account joined {group_name}, the share's group for {area}")

    # A file each way: the host's account writes one the agent removes (an intake),
    # the agent writes one the host's account reads (a staged image).
    for sub in PUSH_FOLDERS:
        theirs, ours = area / sub / f".probe-push-{os.getpid()}", area / sub / f".probe-agent-{os.getpid()}"
        why = ""
        made = run(["runuser", "-u", "push", "--", "touch", str(theirs)], capture_output=True, text=True, timeout=60)
        try:
            theirs.unlink()
        except OSError as exc:
            why = (made.stderr or "").strip()[:200] or f"the agent cannot remove the push account's file: {exc}"
        try:
            ours.write_text("probe\n", encoding="utf-8")
            os.chmod(ours, 0o640)
            seen = run(["runuser", "-u", "push", "--", "test", "-r", str(ours)],
                       capture_output=True, text=True, timeout=60)
            if seen.returncode != 0 and not why:
                why = "the push account cannot read the agent's file"
        except OSError as exc:
            why = why or f"the agent cannot write there: {exc}"
        ours.unlink(missing_ok=True)
        if why:
            return refused(f"the push account and this agent cannot share {area / sub} ({why})")

    for sub in PUSH_FOLDERS:
        if sub in bound:
            continue
        target = area / sub
        for place in (home / sub, jail / home.relative_to("/") / sub):
            if place != home / sub and not place.is_dir() and not place.is_symlink():
                continue  # no jail on this agent
            # The push account owns the folder these sit in and can put a symlink
            # where one was: root would then chown, empty or mount over wherever it
            # pointed (/etc, the repository). A symlink is refused, and from here on
            # root acts through a descriptor of the folder it checked, never the name.
            if place.is_symlink() or not place.is_dir():
                return refused(f"{place} is not a plain folder (a symlink?)")
            if same_dir(place, target):
                continue
            if place == home / sub:
                # A push or a check under way finishes where it started; the switch
                # waits for the next pass.
                try:
                    fd = _plain_dir(place)
                except OSError as exc:
                    return refused(f"{place} is not a plain folder ({exc})")
                try:
                    busy = _local_busy(Path(f"/proc/self/fd/{fd}"), now=moment, shown=place)
                finally:
                    os.close(fd)
                if busy:
                    return True, f"push area: switch postponed ({busy})"
            for _ in range(3):
                if not ismount(str(place)):
                    break
                run(["umount", str(place)], capture_output=True, text=True, timeout=60)
            if ismount(str(place)):
                return refused(f"{place} is mounted from somewhere else and would not come off")
            try:
                fd = _plain_dir(place)
            except OSError as exc:
                return refused(f"{place} is not a plain folder ({exc})")
            try:
                if place == home / sub:
                    # The folder under the mount is closed to the push account: with the
                    # share gone, a push fails instead of filling this disk.
                    os.fchown(fd, 0, 0)
                    os.fchmod(fd, 0o755)  # noqa: S103 - root's, empty: a mount point
                # Mounted on the descriptor, so the share lands on the folder checked
                # above even if the name points somewhere else by now.
                done = run(["mount", "--no-canonicalize", "--bind", "--", str(target), f"/proc/self/fd/{fd}"],
                           capture_output=True, text=True, timeout=60, pass_fds=(fd,))
            finally:
                os.close(fd)
            if done.returncode != 0 or not same_dir(place, target):
                return refused(f"{target} could not be bound over {place} "
                               f"({(done.stderr or '').strip()[:200] or 'not there after the mount'})")
            log(f"push area: {place} is now {target}")
    if not required:
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(json.dumps({"area": str(area), "since": _utcnow()}) + "\n", encoding="utf-8")
    return True, f"push area: {home}/{{{','.join(PUSH_FOLDERS)}}} are on the share ({area})"


def mounted_for_the_machine(mount: str, mountinfo: Optional[Path] = None) -> bool:
    """Whether ``mount`` is mounted where every service sees it (PID 1's namespace),
    not only inside this job's own: what a storage move has to leave behind."""
    try:
        lines = (mountinfo or MACHINE_MOUNTS).read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    target = os.path.normpath(mount)
    return any(len(parts) > 4 and os.path.normpath(parts[4].replace("\\040", " ")) == target
               for parts in (line.split() for line in lines))


#: How long the old repository gets to answer before a move calls it dead.
SOURCE_PROBE_SECONDS = 20


def _probe_path(path: Path, *, timeout: float = SOURCE_PROBE_SECONDS) -> str:
    """Why ``path`` cannot be read now, or "" - asked of a separate process with a
    time limit, because a hard NFS mount whose server is gone does not fail: it
    waits for ever, and this job with it."""
    process = subprocess.Popen(["stat", "--format=%F", "--", str(path)],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        _out, err = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            pass        # stuck in the kernel on the dead share: left behind, not waited for
        return f"{path} did not answer within {int(timeout)} s (its share is not responding)"
    if process.returncode != 0:
        lines = (err or "").strip().splitlines()
        return lines[-1][:200] if lines else f"{path} cannot be read"
    return ""


def old_repository_problem(mount: str, root: str) -> str:
    """Why the repository a move would copy from cannot be read, or "".

    A move used to measure the old repository directly: a share that was not
    mounted measured as empty (so the move switched to an empty share and left
    every backup behind, reporting success), and a hard-mounted share whose server
    had died hung the job (review 2026-10-27). A mounted, answering share with no
    repository folder yet is not a problem: there is simply nothing to move.
    """
    if mount and not mounted_for_the_machine(mount, Path("/proc/self/mountinfo")):
        return f"{mount} is not mounted"
    return _probe_path(Path(mount or root))


def write_site_storage(site_config: Path, *, nas: str, mount: str, root: str) -> None:
    """Point the site config at a new location, changing nothing else.

    Edited line by line rather than loaded and dumped: the file
    `vmbackup-agent-init` writes carries a comment header and a schedules block,
    and a round trip through a YAML dumper would reflow both. The one thing a
    re-home must not do is surprise the rest of the agent on its way past.
    """
    path = Path(site_config)
    text = path.read_text(encoding="utf-8")
    trailing_newline = text.endswith("\n") or not text
    lines = text.splitlines()
    wanted = {"nas": nas, "mount": mount, "root": root}

    start = None
    for index, line in enumerate(lines):
        if not line[:1].isspace() and line.strip() == "storage:":
            start = index
            break
    if start is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append("storage:")
        start = len(lines) - 1

    # The block runs to the first line at column zero: the next top-level key.
    end = start + 1
    while end < len(lines) and (lines[end][:1].isspace() or not lines[end].strip()):
        end += 1

    seen = set()
    body: List[str] = []
    for line in lines[start + 1:end]:
        key = line.strip().split(":", 1)[0] if ":" in line else ""
        if key in wanted:
            body.append(f'  {key}: "{wanted[key]}"')
            seen.add(key)
        else:
            body.append(line)
    for key in ("nas", "mount", "root"):
        if key not in seen:
            body.append(f'  {key}: "{wanted[key]}"')

    lines[start + 1:end] = body
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text("\n".join(lines) + ("\n" if trailing_newline else ""),
                    encoding="utf-8")
    os.replace(temp, path)


def _tree_bytes(root: Path) -> Tuple[int, int]:
    """Apparent bytes and run count under a repository root.

    Apparent size rather than allocated: for a sparse image that is the larger
    of the two, so it asks the destination for more room than the copy will
    strictly take. That is the direction to be wrong in when the alternative is
    a copy that dies at 90% on a machine nobody can drive to.
    """
    total = 0
    runs = 0
    if not root.exists():
        return 0, 0
    for path in root.rglob("*"):
        try:
            if path.is_symlink() or not path.is_file():
                continue
            total += path.stat().st_size
        except OSError:
            continue
        if path.name == "manifest.json":
            runs += 1
    return total, runs


def _ensure_fstab(nas: str, mount: str) -> str:
    """Make the new share mount at boot. Returns a note for the evidence.

    The same job `vmbackup-agent-init` does for a share it is told about, and for
    the same reason: a repository that only exists until the next reboot is not
    a repository. One entry per mount point, repaired rather than duplicated.

    Written in place rather than beside-and-renamed, unlike the site config.
    `ProtectSystem=full` in the job runner makes /etc read-only while still
    allowing the individual files `ReadWritePaths` names, so `/etc/fstab.tmp`
    can never be created even though `/etc/fstab` itself can be written —
    measured on the agent. The whole content is built first and written in one
    call, and only when the entry actually needs changing.
    """
    path = Path("/etc/fstab")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    note = "fstab entry added so the share mounts at boot"
    found = False
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        fields = stripped.split()
        if len(fields) >= 4 and fields[1] == mount:
            if fields[0] == nas and fields[3] == STORAGE_MOUNT_OPTIONS:
                return "the fstab entry for this share was already correct"
            fields[3] = STORAGE_MOUNT_OPTIONS
            lines[index] = "  ".join(fields)
            found = True
            note = "the existing fstab entry for this share was updated"
            break
    if not found:
        lines.append(f"{nas}  {mount}  nfs  {STORAGE_MOUNT_OPTIONS}  0 0")
    with open(path, "w", encoding="utf-8") as stream:
        stream.write("\n".join(lines) + "\n")
    return note


def _unmount(point: Path) -> None:
    try:
        subprocess.run(["umount", str(point)], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        log(f"could not unmount {point}: {exc}")


def _rsync_copy(source: Path, dest: Path, *, timeout: int,
                on_progress=None) -> Tuple[int, str]:
    """Copy a tree sparse in and sparse out. Returns ``(exit code, last line)``.

    ``--out-format=%l`` prints the length of each file it transfers, which is
    the progress signal rsync gives that arrives as a line rather than a
    carriage return — and a byte count is what this job's operator wants anyway.
    """
    # --hard-links: an intake links an unchanged image instead of storing it twice,
    # and a copy without it would store every link as a full second copy.
    # --no-owner/--no-group: the repository is written by root on the agent, and a
    # share that squashes root refuses every chown back to root (rsync exit 23) —
    # the TrueNAS does. Files come out owned by whoever the share makes the agent.
    argv = ["rsync", "-a", "--sparse", "--hard-links", "--no-owner", "--no-group",
            "--out-format=%l", f"{str(source).rstrip('/')}/", f"{str(dest).rstrip('/')}/"]
    try:
        # Its own process group: rsync forks a receiver that holds the output pipe
        # too, and the deadline has to stop all of it.
        process = subprocess.Popen(argv, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True, start_new_session=True)
    except OSError as exc:
        return 127, f"could not run rsync: {exc}"
    moved = 0
    last = 0.0
    tail = ""
    # The deadline is kept by a timer, not checked between lines: rsync prints a
    # line only when a whole file is done, so one large image or a share that
    # stopped answering (hard-mounted: it waits for ever) printed nothing, and
    # the job ran on until systemd killed the unit, with no result written.
    expired = threading.Event()

    def expire() -> None:
        expired.set()
        with contextlib.suppress(OSError):
            os.killpg(process.pid, signal.SIGKILL)

    watchdog = threading.Timer(timeout, expire)
    watchdog.daemon = True
    watchdog.start()
    try:
        assert process.stdout is not None
        for line in process.stdout:
            tail = line.strip() or tail
            try:
                moved += int(tail)
            except ValueError:
                pass
            now = time.time()
            if on_progress is not None and now - last >= 5:
                last = now
                on_progress(f"copied {_gib(moved)}")
        code = process.wait()
    finally:
        watchdog.cancel()
    if expired.is_set():
        return 124, f"rsync did not finish within {timeout}s"
    return code, tail


#: Suffix of a map-guided copy in progress, renamed to the image's own name only
#: when complete, so a copy killed half-way never looks like a finished image.
MAP_COPY_SUFFIX = ".vmbackup-copy"

#: Chunk for the read/write fallback, and the most one copy_file_range call asks for.
MAP_COPY_CHUNK = 8 * 1024 * 1024


def _copy_range(src: int, dst: int, start: int, end: int) -> None:
    """Copy bytes [start, end) at the same offsets. Server-side when it can be.

    ``copy_file_range`` lets an NFS 4.2 server copy between its own files without
    the bytes crossing the network; anything that refuses it (another kernel,
    another filesystem, an older server) gets the plain read/write loop.
    """
    offset = start
    use_range = hasattr(os, "copy_file_range")
    while offset < end:
        count = min(MAP_COPY_CHUNK, end - offset)
        if use_range:
            try:
                done = os.copy_file_range(src, dst, count, offset, offset)
            except OSError:
                use_range = False
                continue
            if done <= 0:
                use_range = False
                continue
            offset += done
            continue
        data = os.pread(src, count, offset)
        if not data:
            raise OSError(f"the source ended at {offset}, inside a mapped run ending at {end}")
        written = 0
        while written < len(data):
            written += os.pwrite(dst, data[written:], offset + written)
        offset += len(data)


def _map_copy(source: Path, dest: Path, *, deadline: float,
              on_progress=None) -> Tuple[List[Tuple[Path, list]], int, int, int]:
    """Copy every image that has a valid hole map, reading only its data.

    For each image under ``source/repository`` whose recorded map is valid *on
    the source* (holes.read_map checks it against the file's size and allocation),
    the target is created at full size — all hole — and only the mapped ranges are
    copied, then given the source's mode and times and renamed into place. An
    image hard-linked to one already copied is linked, not copied again.

    This is an accelerator, not the copy: rsync runs afterwards over the whole
    tree as before, finds these images up to date by size and time, and copies
    everything else (manifests, configs, maps, images without a map). And the
    move still re-reads every run against its recorded digests before it
    switches, so a wrong map is a mismatch that stops the move — not a bad copy.

    Returns ``(copied images with their runs, images done, data bytes, linked)``.
    """
    from vmbackup import holes

    copied: List[Tuple[Path, list]] = []
    done = linked = data_bytes = 0
    by_inode: Dict[Tuple[int, int], Path] = {}
    last = 0.0
    repository = source / "repository"
    if not repository.is_dir():
        return copied, 0, 0, 0
    # Leftovers of a copy killed before its rename: never an image, always redone.
    for stale in (dest / "repository").rglob("*" + MAP_COPY_SUFFIX) if (dest / "repository").is_dir() else []:
        try:
            stale.unlink()
        except OSError:
            pass
    for path in sorted(repository.rglob("*")):
        if time.time() > deadline:
            raise TimeoutError("the map-guided copy ran out of time")
        if path.is_symlink() or not path.is_file() or path.name.endswith(holes.SIDECAR_SUFFIX):
            continue
        info = path.stat()
        target = dest / path.relative_to(source)
        key = (info.st_dev, info.st_ino)
        if key in by_inode:
            # The same image under another run (the intake links an unchanged one):
            # one copy, linked — whether or not this run has its own map beside it.
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                os.link(by_inode[key], target)
            linked += 1
            continue
        extent_map = holes.read_map(path)
        if extent_map is None:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        by_inode[key] = target
        try:
            there = target.stat()
            if (there.st_size == info.st_size and there.st_mtime_ns == info.st_mtime_ns
                    and target.is_file()):
                done += 1          # finished by an earlier attempt of this move
                copied.append((target, extent_map.runs))
                continue
        except OSError:
            pass
        partial = target.with_name("." + target.name + MAP_COPY_SUFFIX)
        src = os.open(path, os.O_RDONLY)
        try:
            dst = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.ftruncate(dst, info.st_size)
                for start, end in extent_map.runs:
                    _copy_range(src, dst, start, end)
                    data_bytes += end - start
                    now = time.time()
                    if on_progress is not None and now - last >= 5:
                        last = now
                        on_progress(f"copied {_gib(data_bytes)} of data by the hole maps")
                    if now > deadline:
                        raise TimeoutError("the map-guided copy ran out of time")
            finally:
                os.close(dst)
            os.chmod(partial, info.st_mode & 0o7777)
            os.utime(partial, ns=(info.st_atime_ns, info.st_mtime_ns))
            os.replace(partial, target)
        except BaseException:
            try:
                partial.unlink()
            except OSError:
                pass
            raise
        finally:
            os.close(src)
        done += 1
        copied.append((target, extent_map.runs))
    return copied, done, data_bytes, linked


def move_storage(params: Dict[str, Any], args, progress=None) -> Dict[str, Any]:
    """Re-home the repository: preflight, mount, copy, verify, then switch.

    Cut semantics, and the order is the whole point: the site config — the one
    irreversible step — is written only after every byte is on the new share and
    every recorded digest has been re-read there. A failure before that leaves
    the agent writing exactly where it already was, and says so in the result.
    """
    from vmbackup import digest, holes, verify
    from vmbackup.protocol import storage_problem

    started = time.time()
    config = Path(getattr(args, "site_config", "") or DEFAULT_SITE_CONFIG)
    current = storage_declaration(config)
    mounting: List[Path] = []

    def fail(detail: str, stage: str, **metrics: Any) -> Dict[str, Any]:
        # A share this job mounted itself comes back down on failure: the config
        # still names the old location, and leaving a half-used mount behind
        # would be the agent's own version of a second location.
        for point in mounting:
            _unmount(point)
        return {"state": "failed", "evidence": "", "detail": detail,
                "metrics": {"stage": stage, **metrics}}

    problem = storage_problem(params)
    if problem:
        return fail(f"this storage intent is not usable: {problem}", "validate")

    nas = str(params["nas"]).strip()
    mount = Path(str(params["mount"]).strip())
    new_root = Path(str(params["root"]).strip())
    old_root = Path(current.get("root") or getattr(args, "root", "") or DEFAULT_ROOT)

    if str(new_root) == str(old_root):
        return {"state": "success",
                "evidence": f"the repository is already at {new_root} on {nas}",
                "detail": "nothing to move: the declared location is already in effect",
                "metrics": {"stage": "already", "bytes": 0, "runs": 0, "seconds": 0.0}}

    # 1. What has to travel. Asked first whether it can be read at all: an unmounted
    #    or dead share must not measure as "nothing to move". Starting empty on the
    #    new share is then a decision the operator makes, never a default.
    start_empty = bool(params.get("start_empty"))
    unreadable = old_repository_problem(str(current.get("mount") or ""), str(old_root))
    if unreadable and not start_empty:
        return fail(
            f"the current repository {old_root} cannot be read: {unreadable}. Moving now would "
            "switch this site to an empty share and leave its backups behind. Bring the share "
            "back and move again; or, if it is gone for good, declare the move again with "
            "'start empty on the new share'", "source")
    # Measured before anything is mounted, so a repository that does not exist is
    # not a reason to mount anything.
    source_bytes, source_runs = (0, 0) if unreadable else _tree_bytes(old_root)

    # 2. The new share, mounted the way this project mounts shares.
    if not os.path.ismount(mount):
        try:
            mount.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return fail(f"could not create the mount point {mount}: {exc}", "mount")
        result = subprocess.run(
            ["mount", "-t", "nfs", "-o", STORAGE_MOUNT_OPTIONS, "--", nas, str(mount)],
            capture_output=True, text=True, timeout=120,
        )
        if result.returncode != 0:
            lines = (result.stderr or result.stdout or "").strip().splitlines()
            return fail(
                f"could not mount {nas} at {mount}: "
                f"{(lines[-1] if lines else 'mount failed')[:200]}",
                "mount",
            )
        mounting.append(mount)
    if not os.path.ismount(mount):
        # The failure this check exists for: an NFS server that went away leaves
        # an empty directory in the same place, and a repository written there
        # lands on the agent's own disk while appearing to succeed.
        return fail(
            f"{mount} is still not a mount point after mounting {nas}: refusing to "
            "write a repository onto the agent's own disk",
            "mount",
        )

    # 3. Preflight: writable, and room for the copy plus a margin. Both are
    #    checked before a single byte is copied, which is what makes "it failed
    #    and kept the old storage" a cheap outcome rather than an expensive one.
    try:
        new_root.mkdir(parents=True, exist_ok=True)
        probe = new_root / STORAGE_PROBE_NAME
        probe.write_text("vmbackup storage preflight\n", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        return fail(f"{new_root} is not writable: {exc}", "preflight")
    if progress:
        progress("running",
                 f"preflight: {_gib(source_bytes)} in {source_runs} run(s) to copy")
    needed = int(source_bytes * STORAGE_MARGIN)
    free = shutil.disk_usage(str(new_root)).free
    if free < needed:
        return fail(
            f"{new_root} has {_gib(free)} free; this repository needs {_gib(needed)} "
            f"including a {round((STORAGE_MARGIN - 1) * 100)}% margin",
            "preflight", free_bytes=free, needed_bytes=needed,
        )

    # 4. Copy: the images by their hole maps first (only their data is read), then
    #    rsync over the whole tree as the safety net for everything else.
    map_note = ""
    map_copied: List[Tuple[Path, list]] = []
    if source_bytes:
        deadline = time.time() + STORAGE_COPY_TIMEOUT
        try:
            map_copied, map_images, map_data, map_linked = _map_copy(
                old_root, new_root, deadline=deadline,
                on_progress=(lambda line: progress("running", line)) if progress else None,
            )
            map_note = (f"; {map_images} image(s) copied by their hole maps "
                        f"({_gib(map_data)} of data read), {map_linked} hard link(s)")
        except (OSError, TimeoutError) as exc:
            # Not fatal: rsync below copies whatever this did not, as it always did.
            log(f"map-guided copy stopped ({exc}); rsync copies the rest")
            map_note = f"; the map-guided copy stopped ({str(exc)[:120]}), rsync copied the rest"
        if progress:
            progress("running", f"copying the rest of {_gib(source_bytes)} to {nas}")
        code, last = _rsync_copy(
            old_root, new_root, timeout=max(60, int(deadline - time.time())),
            on_progress=(lambda line: progress("running", line)) if progress else None,
        )
        if code != 0:
            return fail(f"rsync exited {code}: {last[:200]}", "copy")
        # rsync brought each map across as it was, recording the *source* file's
        # allocation; the copy's differs (another filesystem, compression), so
        # the map would be ignored there. The runs are the same — the data sits
        # at the same offsets — so record them against the copy; the verify
        # below then reads through them and a wrong one shows as a mismatch.
        from vmbackup import holes as _holes
        for target, runs in map_copied:
            _holes.write_map(target, runs)

    # 5. Verify against the recorded digests, on the *new* share. The same
    #    comparison the verify job makes, for the same reason: the manager cannot
    #    see these bytes, so the machine that will hold them has to say they are
    #    the bytes that were written before the old location stops being it.
    verified, problems = 0, []
    manifests = sorted((new_root / "repository").glob("*/*/manifest.json"))
    for index, manifest in enumerate(manifests, start=1):
        try:
            data = json.loads(manifest.read_text(encoding="utf-8-sig"))
            image = manifest.parent / str(data["disks"][0]["image"])
            expected = str(data.get("sha256") or "")
        except (OSError, ValueError, KeyError, IndexError) as exc:
            problems.append(f"{manifest.parent.name}: unreadable manifest ({exc})")
            continue
        if str(data.get("source") or "") in MULTI_FILE_SOURCES:
            # Several files, each with its own digest: the first file's digest is
            # not the run's, so comparing it with the run's would fail a good copy.
            bad = check_run(manifest, data)
            if bad:
                problems.append(f"{manifest.parent.name}: {bad[0]}")
            else:
                verified += 1
            continue
        if not image.is_file():
            problems.append(f"{manifest.parent.name}: {image.name} is missing")
            continue
        # Same rule as verify_image: the recorded map is the cheap read, and a
        # disagreement is settled by reading the whole image.
        disks = data.get("disks") or [{}]
        kind = (str(data.get("hash_kind") or "")
                or str((disks[0] or {}).get("hash_kind") or "")
                or digest.DIGEST_KIND_SPARSE)
        status, observed, _detail = verify.digest_status_with_map(
            image, expected or None, kind, mapping=holes.load_map(image)
        )
        if status == verify.STATUS_OK and (not expected or observed == expected):
            verified += 1
        else:
            problems.append(f"{manifest.parent.name}: digest does not match")
        if progress and (index == len(manifests) or index % 5 == 0):
            progress("running",
                     f"verified {index} of {len(manifests)} run(s) on the new share")
    if problems:
        shown = "; ".join(problems[:3])
        more = f" (+{len(problems) - 3} more)" if len(problems) > 3 else ""
        return fail(f"the copy did not verify on the new share: {shown}{more}",
                    "verify", runs=len(manifests), verified=verified)

    # 6. Make the mount survive a reboot, then switch the config *last*.
    try:
        fstab_note = _ensure_fstab(nas, str(mount))
    except OSError as exc:
        fstab_note = f"fstab not updated ({exc}), so the share will not mount at boot"

    try:
        write_site_storage(config, nas=nas, mount=str(mount), root=str(new_root))
    except OSError as exc:
        return fail(f"the copy verified but {config} could not be switched: {exc}",
                    "switch", runs=len(manifests), verified=verified)

    # 7. Mounted for the whole machine: this job's own namespace is private, so
    #    the mount above is invisible to every other service. The guard unit mounts
    #    the declaration that was just switched, outside it.
    host_note = ""
    if (SYSTEMD_UNITS / REPOSITORY_MOUNT_UNIT).is_file():
        started_unit = subprocess.run(["systemctl", "start", REPOSITORY_MOUNT_UNIT],
                                      capture_output=True, text=True, timeout=300)
        if started_unit.returncode != 0 or not mounted_for_the_machine(str(mount)):
            said = (started_unit.stderr or started_unit.stdout or "").strip().splitlines()
            return {"state": "failed", "evidence": "",
                    "detail": (f"the copy verified and the site config now names {new_root}, but the machine "
                               f"has not mounted {mount} ({said[-1][:200] if said else 'not in its mount table'}): "
                               f"every service waits for it - systemctl start {REPOSITORY_MOUNT_UNIT} on the "
                               "agent, or reboot it"),
                    "metrics": {"stage": "host-mount", "nas": nas, "mount": str(mount), "root": str(new_root),
                                "runs": verified}}
        host_note = "; mounted for the whole machine"
    else:
        host_note = (f"; this agent has no {REPOSITORY_MOUNT_UNIT} (an older build): reboot it so every "
                     "service sees the new share")

    seconds = round(time.time() - started, 1)
    left_behind = (
        f"; {old_root} still holds {_gib(source_bytes)} and is no longer the repository"
        if source_bytes else ""
    )
    if unreadable:
        left_behind = (f"; STARTED EMPTY on the new share, as asked: {old_root} could not be read "
                       f"({unreadable}), so its backups were not moved and this site no longer sees them")
    return {
        "state": "success",
        "evidence": (
            f"repository re-homed to {nas} at {new_root}: "
            f"{verified} run(s) verified, {_gib(source_bytes)} copied"
        ),
        "detail": (
            "mounted, copied, verified against the recorded digests, then switched "
            f"the site config last ({fstab_note}){map_note}{host_note}{left_behind}"
        ),
        "metrics": {"stage": "switched", "started_empty": bool(unreadable), "nas": nas, "mount": str(mount),
                    "root": str(new_root), "bytes": source_bytes,
                    "runs": verified, "seconds": seconds},
    }


def _envelope(result: Dict[str, Any], *, agent: str) -> Dict[str, Any]:
    from vmbackup.protocol import envelope

    return envelope("result", result, sender=agent)


def _move(path: Path, directory: Path) -> None:
    """File a job into ``done/`` or ``bad/``, both under the agent account's jobs/.

    That account can rename the folder away and leave a symlink in its place, and a
    move by name would then let it pick where root renames a file it wrote - over
    retention.json, report.json, anything in the state folder. So the folder is
    opened without following a link, must be root's own, and the rename goes
    through that descriptor; anything else leaves the job where it is.
    """
    try:
        try:
            os.mkdir(directory, 0o755)
        except FileExistsError:
            pass
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:  # a job that cannot be filed is retried, not lost
        log(f"could not move {path.name}: {directory} is not a plain folder ({exc})")
        return
    try:
        owner = os.fstat(fd).st_uid
        if owner != os.geteuid():
            log(f"could not move {path.name}: {directory} belongs to uid {owner}, not this runner")
            return
        os.rename(path, path.name, dst_dir_fd=fd)
    except OSError as exc:  # a job that cannot be filed is retried, not lost
        log(f"could not move {path.name}: {exc}")
    finally:
        os.close(fd)


def _utcnow_iso() -> str:
    from vmbackup.protocol import utcnow_iso

    return utcnow_iso()


def _utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# results: the second forced command
# ---------------------------------------------------------------------------


#: How many of the newest results (and progress files) one collection prints.
#: Far more than the jobs a site gets between two collections, even across a
#: long outage; until 2026-10-21 it was 200.
RESULTS_LIMIT = 1000


def _newest(paths, limit: int):
    """The ``limit`` most recently written of ``paths``, oldest first.

    By the time each was written, not by name: a file is named by its job id,
    which is random, so "the last 200 names" was an arbitrary 200 - past 200
    files, a new job's result was printed only if its id happened to sort late,
    and the manager never heard how the rest ended.
    """
    def written(path):
        try:
            return (path.stat().st_mtime, path.name)
        except OSError:
            return (0.0, path.name)

    return sorted(paths, key=written)[-limit:] if limit > 0 else []


def report_results(results_dir: Path, *, limit: int = RESULTS_LIMIT) -> int:
    """Print settled results, one JSON document per line: the newest ``limit``
    of each kind, by when they were written.

    Results are not deleted on collection: the manager upserts by job id, so
    re-reading them is harmless, and deleting them on a read whose answer was
    lost would lose the record of what happened. A sweep keeps the directory
    bounded instead.
    """
    if not results_dir.is_dir():
        return 0
    # Progress first, then results, on one stream: they are the same job's story
    # in the order it happened, and the manager routes them by kind.
    for path in _newest(results_dir.glob(f"*{PROGRESS_SUFFIX}"), limit):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            print(json.dumps({"unreadable": f"{path.name}: {exc}"}))
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                # One document per line on the wire, whatever the file holds: a
                # torn line then costs one progress note rather than the result.
                print(json.dumps(json.loads(line)))
            except ValueError as exc:
                print(json.dumps({"unreadable": f"{path.name}: {exc}"}))

    files = _newest(results_dir.glob("*.json"), limit)
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            print(json.dumps({"unreadable": f"{path.name}: {exc}"}))
            continue
        try:
            # Re-emitted compactly and on one line: the wire format here is one
            # document per line, so that a truncated stream costs one result
            # rather than all of them. The file on disk is indented for people.
            print(json.dumps(json.loads(text)))
        except ValueError as exc:
            print(json.dumps({"unreadable": f"{path.name}: {exc}"}))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("receive", "run", "results", "list", "scrub", "mount-repository",
                                            "next-slot", "syscan-off"))
    parser.add_argument("--state", default=DEFAULT_STATE,
                        help="where the jobs, results and ledger live")
    parser.add_argument("--root", default="",
                        help="repository root: <root>/repository (default: "
                             "storage.root in the site config, else "
                             + DEFAULT_ROOT + ")")
    parser.add_argument("--package-path", default=DEFAULT_PACKAGE_PATH)
    parser.add_argument("--bootcheck-script", default=DEFAULT_BOOTCHECK_SCRIPT,
                        help="the site's boot check, which a bootcheck job runs")
    parser.add_argument("--site-config", default=DEFAULT_SITE_CONFIG)
    parser.add_argument("--site-name", default="",
                        help="this agent's name; default: the 'site' key in the site config")
    parser.add_argument("--hypervisor", default="",
                        help="hyperv | kvm | vmware | docker; default: the 'hypervisor' key "
                             "in the site config")
    parser.add_argument("--pve-api", default="",
                        help="Proxmox API base URL for a kvm capture; default: the "
                             "'pve: api' key in the site config, else the built-in one")
    parser.add_argument("--pve-node", default="",
                        help="the Proxmox node name (default: the 'pve: node' key)")
    parser.add_argument("--pve-storage", default="",
                        help="the Proxmox storage vzdump writes to; it must be an "
                             "NFS storage that is this site's repository share")
    parser.add_argument("--pve-creds", default="",
                        help="username=/password= file for the Proxmox API account")
    parser.add_argument("--pve-mode", default="",
                        help="vzdump mode: snapshot | suspend | stop")
    parser.add_argument("--pve-compress", default="",
                        help="vzdump compression: zstd | gzip | lzo | 0")
    parser.add_argument("--pve-task-timeout", type=float, default=0.0,
                        help="seconds to wait for the node's vzdump task")
    parser.add_argument("--keep", type=int, default=2,
                        help="runs to keep per VM after a capture")
    parser.add_argument("--limit", type=int, default=RESULTS_LIMIT)
    # syscan-off: why this agent has no weekly system scan (vmbackup.syscan.OFF_FILE).
    parser.add_argument("--off", default="", help="syscan-off: removed | refused | not_set_up")
    parser.add_argument("--reason", default="", help="syscan-off: why, for whoever reads it later")
    parser.add_argument("--by", default="", help="syscan-off: who decided")
    parser.add_argument("--memory-mib", type=int, default=None, help="syscan-off: the memory this VM has")
    parser.add_argument("--floor-mib", type=int, default=None, help="syscan-off: the memory a scan needs")
    parser.add_argument("--clear", action="store_true", help="syscan-off: delete the record")
    args = parser.parse_args(argv)

    use_package(args.package_path)
    args.agent = agent_name(Path(args.site_config), args.site_name)
    args.root = repository_root(Path(args.site_config), args.root)
    args.hypervisor = hypervisor_declaration(Path(args.site_config), args.hypervisor)
    state_dir = Path(args.state)

    if args.command == "mount-repository":
        ok, said = ensure_repository_mounted(Path(args.site_config))
        log(said)
        if not ok:
            return 1
        # The push account's folders follow the repository onto the share.
        ok, said = ensure_push_area(Path(args.site_config))
        log(said)
        return 0 if ok else 1
    if args.command == "next-slot":
        # When this agent's next scheduled backup starts (its schedule copy): the
        # weekly system scan (vmbackup-syscan) fits itself in before it.
        from vmbackup.ownsched import next_slot  # noqa: PLC0415

        print(json.dumps(next_slot(state_dir, datetime.now(timezone.utc))))
        return 0
    if args.command == "syscan-off":
        # Kept in this agent's state, so it outlives the scan's removal; the report
        # carries it (system_scan_off) and the manager shows it, never alarms on it.
        from vmbackup import syscan  # noqa: PLC0415

        if args.clear:
            syscan.OFF_FILE.unlink(missing_ok=True)
            return 0
        try:
            record = syscan.write_off(args.off, args.reason, by=args.by, memory_mib=args.memory_mib,
                                      floor_mib=args.floor_mib)
        except ValueError as exc:
            log(f"syscan-off: {exc}")
            return 2
        log(syscan.off_text(record))
        return 0
    if args.command == "receive":
        return receive(sys.stdin.buffer, state_dir / JOBS, agent=args.agent,
                       queued_utc=_utcnow())
    if args.command == "results":
        return report_results(state_dir / RESULTS, limit=args.limit)
    if args.command == "scrub":
        from vmbackup import agentpause

        held = agentpause.read(state_dir)
        if held is not None:
            log(f"sweep not run: this agent is {agentpause.describe(held)}")
            return 0
        record = scrub_repository(args)
        return 0 if record["state"] == "done" else 1
    if args.command == "run":
        written = run_once(args)
        if not written:
            log("nothing to do")
        return 0

    ledger = read_ledger(state_dir / "agent-jobs.json")
    if not ledger:
        print("This agent has not been given a job yet.")
        return 0
    for job_id in sorted(ledger, key=lambda k: str(ledger[k].get("started_utc") or "")):
        entry = ledger[job_id]
        print(f"{job_id[:12]}  {entry.get('kind','?'):<10} {entry.get('vm',''):<20} "
              f"{entry.get('state','?'):<9} {entry.get('started_utc','')}  "
              f"{entry.get('evidence','')[:50]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
