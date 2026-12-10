"""Handing work to an agent, and hearing what happened.

**The transport decision, taken 2026-09-22: the manager writes.** A job document
goes into a directory on the agent over the SSH access the manager already has —
the same key and the same direction it uses every fifteen minutes to fetch that
agent's report. The reasons are reliability ones, in order of weight:

* **The direction is already proven.** Manager → agent SSH has run every fifteen
  minutes for days across a 300-mile link measured at 0% loss and ~31 ms RTT. The
  other direction — a site reaching this appliance's API — has never worked here,
  because that API listens on loopback by design, and it is not a thing to
  discover at 03:00 from a site nobody can drive to.
* **Delivery is confirmed, not inferred.** The agent's receive command answers
  with an acceptance document, so the manager knows the job landed. A pull-based
  design only knows that it *offered* something and must then reason about leases
  to tell "never arrived" from "arrived and the answer was lost" — inference, and
  this project has paid for inference before.
* **Fewer moving parts to be reliable with.** No new listener, no certificates,
  no firewall change at either end, no per-agent transport token. What is new is
  one forced command on the agent that reads a document from stdin.

The honest cost: the key widens from *reading one report file* to *writing one
job document into one directory*. That is bounded by the two commands it can
invoke, by the protocol's refusal of anything command-shaped, and by the agent's
own policy check on every job.

A newer agent can be polled by HTTPS later; nothing here assumes the direction.
The manager builds the document, the transport moves it, and `protocol.py` is
what both sides validate against.
"""

from __future__ import annotations

import json
import os
import subprocess
import uuid
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .config import SiteConfig
from .outcome import stored_metrics
from .errors import VmbackupError
from .protocol import (
    CAPTURE,
    FORBIDDEN_KEYS,
    JOB_KINDS,
    JOB_QUEUED,
    JOB_EXPIRED,
    JOB_RUNNING,
    JOB_SUCCEEDED,
    PROGRESS,
    PROTOCOL_VERSION,
    RENAME,
    STORAGE,
    VM_JOB_KINDS,
    build_job,
    describe_job,
    job_deadline_passed,
    job_problem,
    message_problem,
    progress_problem,
    utcnow_iso,
)
from .util import utcnow_iso as _utcnow_iso  # noqa: F401 - re-exported convenience

#: The two commands the agent's account is allowed to run. Both take no
#: arguments: one reads a job from stdin, the other prints results. There is no
#: way for the manager to influence *what* is read or written beyond the document
#: itself, which is the point.
RECEIVE_COMMAND = "vmbackup-agent-receive-job"
RESULTS_COMMAND = "vmbackup-agent-report-results"


class DispatchError(VmbackupError):
    """A job could not be handed to an agent, or its result could not be read."""

    code = "dispatch_failed"
    http_status = 502


def ssh_argv(site: SiteConfig, command: str, *, ssh: str = "ssh") -> List[str]:
    """The argv for one short, non-interactive call to an agent.

    The remote command is passed explicitly even though a forced command will
    ignore it. That is deliberate: if somebody installs the key *without* the
    forced command, `ssh` would open a login shell and read the job document from
    stdin as shell input — and a document that happened to be valid shell would
    run. Naming the command means the worst case is the right program running
    with the wrong input, which it then refuses.
    """
    key = site.dispatch_id_file or site.id_file
    return [
        ssh,
        "-i", key,
        "-p", str(site.port),
        "-o", "BatchMode=yes",
        "-o", "IdentitiesOnly=yes",
        "-o", "StrictHostKeyChecking=yes",
        "-o", f"ConnectTimeout={site.timeout_seconds}",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=2",
        "--",
        f"{site.user}@{site.host}",
        command,
    ]


def manager_name() -> str:
    """What this manager calls itself, so a job says who asked for it."""
    return os.uname().nodename


def deliver(site: SiteConfig, message: Dict[str, Any], *, run=None,
            ssh: str = "ssh") -> Dict[str, Any]:
    """Hand one job document to an agent, and return the agent's acceptance.

    The document goes on stdin, so nothing about it is ever a command line. The
    answer is the reliability property this transport was chosen for: an
    acceptance document means the job is on the agent's disk, not merely that a
    connection succeeded.
    """
    runner = run or subprocess.run
    argv = ssh_argv(site, RECEIVE_COMMAND, ssh=ssh)
    payload = json.dumps(message).encode("utf-8")
    try:
        completed = runner(
            argv, input=payload, capture_output=True,
            timeout=site.timeout_seconds + 15,
        )
    except subprocess.TimeoutExpired:
        raise DispatchError(
            f"'{site.name}' did not answer within {site.timeout_seconds + 15}s"
        ) from None
    except OSError as exc:
        raise DispatchError(f"could not run ssh for '{site.name}': {exc}") from None

    output = completed.stdout.decode("utf-8", "replace").strip()
    error = completed.stderr.decode("utf-8", "replace").strip()
    ack = _last_json_object(output)
    if ack is None:
        detail = (error or output or "no output").splitlines()[-1][:300]
        raise DispatchError(
            f"'{site.name}' returned no acceptance (exit {completed.returncode}): {detail}"
        )
    if not ack.get("accepted"):
        reason = str(ack.get("reason") or "no reason given")
        raise DispatchError(f"'{site.name}' refused the job: {reason}")
    ack.setdefault("queued_utc", utcnow_iso())
    return ack


def parse_results(text: str) -> List[Dict[str, Any]]:
    """Read a result stream: one JSON document per line.

    Line-per-result rather than one array, because a truncated stream then costs
    one result instead of all of them, and because a result is a record — the
    agent writes each one as soon as it settles, and the manager reads whatever
    is there.
    """
    results = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            document = json.loads(line)
        except ValueError:
            # One damaged line must not lose the others; the caller reports the
            # count it could not read rather than pretending everything was fine.
            results.append({"unreadable": line[:200]})
            continue
        if isinstance(document, dict):
            results.append(document)
    return results


def collect_results(site: SiteConfig, *, run=None, ssh: str = "ssh") -> List[Dict[str, Any]]:
    """Fetch every result the agent has written since the last collection."""
    runner = run or subprocess.run
    argv = ssh_argv(site, RESULTS_COMMAND, ssh=ssh)
    try:
        completed = runner(argv, capture_output=True, timeout=site.timeout_seconds + 15)
    except subprocess.TimeoutExpired:
        raise DispatchError(
            f"'{site.name}' did not answer within {site.timeout_seconds + 15}s"
        ) from None
    except OSError as exc:
        raise DispatchError(f"could not run ssh for '{site.name}': {exc}") from None

    if completed.returncode != 0:
        error = completed.stderr.decode("utf-8", "replace").strip()
        detail = error.splitlines()[-1][:300] if error else "no output"
        raise DispatchError(
            f"'{site.name}' exited {completed.returncode} listing results: {detail}"
        )
    return parse_results(completed.stdout.decode("utf-8", "replace"))


def site_retention_level(database, name: str) -> int:
    """What this site's agent declares of P26: 0 nothing, 1 ``retention``,
    2 ``retention`` and ``trigger``."""
    row = database.get_site(name) or {}
    capabilities = row.get("capabilities")
    if not isinstance(capabilities, dict):
        try:
            capabilities = json.loads(capabilities or "{}")
        except (TypeError, ValueError):
            return False
    if not isinstance(capabilities, dict):
        return 0
    try:
        return max(0, int(capabilities.get("retention") or 0))
    except (TypeError, ValueError):
        return 0


def site_declares_retention(database, name: str) -> bool:
    """Whether this site's agent applies a capture's ``retention``."""
    return site_retention_level(database, name) >= 1


def dispatch(
    database,
    site: SiteConfig,
    *,
    kind: str,
    vm: str,
    params: Optional[Dict[str, Any]] = None,
    run=None,
    ssh: str = "ssh",
    job_id: str = "",
    deadline_utc: str = "",
    plan: Optional[Dict[str, Any]] = None,
    scheduled: bool = False,
) -> Dict[str, Any]:
    """Build a job, deliver it, and record both facts.

    ``deadline_utc`` and ``plan`` are the schedule's: after the deadline the agent
    does not start the job (it settles it ``expired``), and the plan says where it
    goes in the agent's queue (the project's design notes).

    Recorded *before* delivery: a crash between the two leaves a row saying a job
    may exist, which is the safe direction to be wrong in — the agent's ledger
    makes a re-delivery a no-op, and an unrecorded job is one nobody can chase.

    There is deliberately no gate here on how long ago the agent last *reported*.
    Admission needs no check because a job can only be built for a
    :class:`~vmbackup.config.SiteConfig`, which exists only for a name in this
    manager's own configuration — the registry's allow-list is the argument this
    function is called with. And freshness needs no check because delivery itself
    proves the agent is there: an agent that answers the dispatch is reachable
    whether or not its report was fetched this morning, and refusing to send work
    to a machine that has just accepted a connection would be this manager
    believing its own bookkeeping over the evidence in front of it. Report age is
    a monitoring fact, not a delivery precondition.
    """
    job_id = job_id or uuid.uuid4().hex
    if kind not in JOB_KINDS:
        # Checked here as well as in build_job so that a typo is a clean refusal
        # with a sentence, rather than a ValueError traceback out of a library
        # call the operator did not make.
        raise DispatchError(
            f"'{kind}' is not a job this manager can send "
            f"(it sends: {', '.join(JOB_KINDS)})"
        )
    # The command-shaped keys first, and by name, because that refusal has its own
    # sentence: an operator who typed `command` needs to be told that a job is an
    # intent rather than a shell, not that a parameter was unexpected. Checked
    # before build_job because that raises a bare ValueError about an unknown
    # parameter, which reached the API as a 500 — measured — while the same key
    # sent straight to an agent is refused with the protocol's own wording.
    #
    # `vm` is folded in only for the kinds that are about a machine. Storage acts
    # on the repository, and adding a placeholder VM to it would be this manager
    # inventing a parameter the agent then refuses — the protocol is the one
    # place that decides what a kind carries.
    wanted = {"vm": vm, **(params or {})} if kind in VM_JOB_KINDS else dict(params or {})
    if kind == "capture" and "retention" not in wanted:
        # Every capture carries the VM's retention from the Retention page -
        # or None, "back to the agent's default", so clearing it reaches the agent
        # too - but only to an agent that declares it: an older one refuses a
        # parameter it does not know, and a refused capture is a lost night.
        level = site_retention_level(database, site.name)
        if level >= 1:
            policy = database.effective_retention(site.name, vm)
            wanted["retention"] = None if policy is None else {
                k: policy[k] for k in ("keep", "weekly", "monthly")}
        # And whether a schedule asked for it: a by-hand full (a test, a re-run)
        # starts a chain that does not count towards keep, so it never pushes
        # the scheduled history out.
        if level >= 2 and "trigger" not in wanted:
            wanted["trigger"] = "schedule" if scheduled else "hand"
    for key in FORBIDDEN_KEYS:
        if key in wanted:
            raise DispatchError(
                f"'{key}' has no meaning in a job: a manager sends intents, "
                "never commands, and an agent is not a remote shell"
            )
    try:
        message = build_job(
            job_id=job_id,
            agent=site.name,
            kind=kind,
            params=wanted,
            manager=manager_name(),
            deadline_utc=deadline_utc,
            plan=plan,
        )
    except ValueError as exc:
        # Anything else the builder refuses — a parameter this kind does not take
        # — is still the operator's to fix, so it is a refusal rather than a
        # traceback.
        raise DispatchError(f"refusing to send this job: {exc}") from None
    problem = job_problem(message, agent=site.name)
    if problem:
        # A manager-side mistake fails where it is written, not on the far side.
        raise DispatchError(f"refusing to send this job: {problem}")

    database.record_dispatch(
        job_id=job_id, agent=site.name, kind=kind, vm=vm,
        created_utc=message["sent_utc"], payload=json.dumps(message, sort_keys=True),
    )

    try:
        ack = deliver(site, message, run=run, ssh=ssh)
    except DispatchError as exc:
        database.record_dispatch_error(job_id, exc.message)
        raise

    database.mark_delivered(job_id, ack.get("queued_utc") or utcnow_iso())
    return {"job": job_id, "agent": site.name, "kind": kind, "vm": vm,
            "state": JOB_QUEUED, "queued_utc": ack.get("queued_utc")}


def record_results(database, site: SiteConfig, results: Sequence[Dict[str, Any]]) -> Dict[str, int]:
    """Store what agents said happened. Returns counts for the operator.

    Lenient by design — this is the reporting direction, and a newer agent must
    not be called wrong for saying more than we understand. What is *not*
    lenient: a result that cannot be matched to a job this manager asked for is
    counted and left alone rather than attached to something plausible.

    Progress and results arrive on the same stream, because they are the same
    story told at different times, and they are counted apart so that "the agent
    is working on it" can never be read as "the agent finished".
    """
    counts = {"stored": 0, "repeat": 0, "progress": 0, "stale_progress": 0,
              "unmatched": 0, "unreadable": 0, "foreign": 0}
    for document in results:
        if "unreadable" in document:
            counts["unreadable"] += 1
            continue
        kind = str(document.get("kind") or "")
        if kind == PROGRESS:
            problem = progress_problem(document)
            if problem:
                counts["unreadable"] += 1
                continue
            sender = str(document.get("from") or "")
            if sender and sender != site.name:
                counts["foreign"] += 1
                continue
            body = document["progress"]
            job_id = str(body.get("job") or "")
            if not job_id or database.get_dispatch(job_id) is None:
                counts["unmatched"] += 1
                continue
            recorded = database.record_progress(
                job_id,
                state=str(body.get("state") or JOB_RUNNING),
                detail=str(body.get("detail") or ""),
                percent=int(body.get("percent", -1)),
                at_utc=str(body.get("at_utc") or utcnow_iso()),
            )
            # Not an error and not silently the same as recorded: a progress note
            # for a job that has already settled is a race the manager won, which
            # is worth counting without calling it a failure.
            counts["progress" if recorded else "stale_progress"] += 1
            continue

        problem = message_problem(document)
        if problem:
            counts["unreadable"] += 1
            continue
        body = document.get("result")
        if not isinstance(body, dict):
            counts["unreadable"] += 1
            continue
        sender = str(document.get("from") or "")
        if sender and sender != site.name:
            counts["foreign"] += 1
            continue
        job_id = str(body.get("job") or "")
        existing = database.get_dispatch(job_id) if job_id else None
        if existing is None and _own_capture(body, job_id):
            # A capture the agent started from its own schedule copy, because this
            # manager sent none for its slot (TODO P29): recorded as the agent's
            # job, and its schedule settled, then stored below like any result.
            reported = body.get("metrics") if isinstance(body.get("metrics"), dict) else {}
            status = str(body.get("state") or "failed")
            ran_full = str(reported.get("backup_type") or "").lower() == "full"
            finished = str(body.get("finished_utc") or utcnow_iso())
            database.record_own_capture(
                site.name, str(body.get("vm") or ""), job_id=job_id,
                slot_utc=str(body.get("slot_utc") or finished), status=status,
                full_utc=finished if status == JOB_SUCCEEDED and ran_full else "",
                payload=json.dumps({"job": {"id": job_id, "kind": CAPTURE, "origin": "own-schedule",
                                            "params": {"vm": str(body.get("vm") or "")}}},
                                   sort_keys=True))
            existing = database.get_dispatch(job_id)
        if existing is None:
            counts["unmatched"] += 1
            continue
        status = str(body.get("state") or "failed")
        evidence = str(body.get("evidence") or "")
        # The agent keeps its results on purpose — deleting them on a read whose
        # answer was lost would lose the record of what happened — so the manager
        # reads the same result again on every fetch. Saying "recorded" each time
        # would be a line in the operator's log claiming something happened when
        # nothing did, which is how a log teaches people to stop reading it.
        if (
            str(existing.get("state") or "") == status
            and str(existing.get("evidence") or "") == evidence
            and existing.get("finished_utc")
        ):
            # A result recorded before the manager kept metrics gets them
            # from the agent's repeat, once; the result itself stays as written.
            metrics = stored_metrics(body.get("metrics"))
            if metrics and not existing.get("metrics"):
                database.set_dispatch_metrics(job_id, metrics)
            counts["repeat"] += 1
            continue
        database.record_result(
            job_id,
            status=status,
            evidence=evidence,
            detail=str(body.get("detail") or ""),
            finished_utc=str(body.get("finished_utc") or utcnow_iso()),
            metrics=stored_metrics(body.get("metrics")),
        )
        if str(existing.get("kind") or "") == CAPTURE and not _own_capture(body, job_id):
            # A schedule that fired this capture learns how it ended, as it does
            # from a local job; a capture sent by hand matches no schedule.
            # What the run itself was: a site that picks its own fulls (wbadmin)
            # is told no type, so this is the only place its last full is learnt.
            reported = body.get("metrics") if isinstance(body.get("metrics"), dict) else {}
            ran = str(reported.get("backup_type") or "").lower()
            if not ran:
                # An agent that does not say (Docker's results never do, Hyper-V's
                # not always) ran what it was asked: the full the scheduler sent is
                # counted once it succeeded - never merely for having been sent.
                try:
                    sent = json.loads(existing.get("payload") or "{}")["job"]["params"]
                    ran = str(sent.get("backup_type") or "").lower()
                except (ValueError, KeyError, TypeError):
                    ran = ""
            ran_full = ran == "full"
            database.settle_scheduled_capture(
                job_id, status,
                full_utc=(str(body.get("finished_utc") or utcnow_iso())
                          if status == "success" and ran_full else ""))
        if str(existing.get("kind") or "") == RENAME and status == JOB_SUCCEEDED:
            # The agent moved the runs, so the schedule and the retention
            # setting follow - not before, or a failed move would leave a schedule
            # capturing a fresh full under the new name beside the old history.
            try:
                sent = json.loads(existing.get("payload") or "{}")["job"]["params"]
                old, new = str(sent.get("vm") or ""), str(sent.get("new_name") or "")
            except (ValueError, KeyError, TypeError):
                old = new = ""
            if old and new:
                database.follow_rename(site.name, old, new)
        if str(existing.get("kind") or "") == STORAGE:
            # The declaration the operator made is settled by the job that carried
            # it. The declaration is what the UI shows; the dispatch row is the
            # evidence. Both are kept because "what was asked" outlives the job.
            database.settle_storage_declaration(
                job_id,
                state="confirmed" if status == JOB_SUCCEEDED else "failed",
                detail=str(body.get("detail") or evidence),
                finished_utc=str(body.get("finished_utc") or utcnow_iso()),
            )
        counts["stored"] += 1
    return counts


def _own_capture(body: Dict[str, Any], job_id: str) -> bool:
    """A result for a capture the agent started itself (vmbackup.ownsched)."""
    return (str(body.get("origin") or "") == "own-schedule" and job_id.startswith("own-")
            and str(body.get("kind") or "") == CAPTURE and bool(str(body.get("vm") or "")))


#: How long the agent waits for the manager after a slot before it captures the
#: slot itself from its copy (vmbackup.ownsched).
OWN_SCHEDULE_MARGIN_SECONDS = 2 * 3600


def schedule_copy(database, config, site_name: str, *, now_utc: str) -> Dict[str, Any]:
    """The ``schedules`` job's parameters for one agent: its schedules as the
    manager keeps them, its production hours, the grace and the margin."""
    from .schedulemath import agent_chooses_full, local_zone_name, parse_keys  # noqa: PLC0415

    own_fulls = agent_chooses_full((database.get_site(site_name) or {}).get("hypervisor"))
    level = site_retention_level(database, site_name)
    # A schedule without a zone runs in this manager's local time; the agent's
    # own clock may be in another zone (UTC), so the copy names this one.
    here = local_zone_name()
    schedules = {}
    for row in database.list_schedules():
        if str(row.get("agent") or "").strip() != site_name:
            continue
        vm = str(row["vm"])
        entry = {key: row.get(key) for key in ("time_of_day", "days", "full_on", "timezone")}
        entry["timezone"] = str(entry.get("timezone") or "").strip() or here
        entry.update(enabled=int(row.get("enabled", 1) or 0), verify=int(row.get("verify", 1) or 0),
                     full_every_days=int(row.get("full_every_days") or 0),
                     disks=parse_keys(row.get("disks")) or [], own_fulls=own_fulls,
                     created_utc=str(row.get("created_utc") or ""))
        if level >= 1:
            policy = database.effective_retention(site_name, vm)
            entry["retention"] = None if policy is None else {
                k: policy[k] for k in ("keep", "weekly", "monthly")}
        schedules[vm] = entry
    window = database.get_site_window(site_name)
    return {"schedules": schedules, "window": window,
            "grace_seconds": int(getattr(config.scheduler, "grace_seconds", 0) or 0),
            "margin_seconds": OWN_SCHEDULE_MARGIN_SECONDS, "sent_utc": now_utc}


def _copy_print(params: Dict[str, Any]) -> str:
    import hashlib  # noqa: PLC0415

    same = {k: v for k, v in params.items() if k != "sent_utc"}
    return hashlib.sha256(json.dumps(same, sort_keys=True, default=str).encode()).hexdigest()


#: A copy is resent at least daily; one older than this without a newer success says so.
SCHEDULE_COPY_LATE_HOURS = 26
#: How far back the Agents page counts the captures an agent started itself.
OWN_CAPTURE_DAYS = 7


def schedule_copy_status(database, config, site_name: str, capabilities, *, now=None,
                         frozen: bool = False) -> Dict[str, Any]:
    """Where an agent's copy of its schedules stands, from this manager's ledger
    (TODO P29): the agent's report does not describe its copy, but every copy is a
    ``schedules`` job, so the newest one and the newest that succeeded say it.

    ``state`` is one of: ``unsupported`` (the agent keeps no copy: older code),
    ``frozen``, ``never`` (none sent yet: the next site round sends one),
    ``current``, ``sending`` (offered, not yet answered), ``changed`` (the agent
    holds an older copy; the next round sends the new one), ``late`` (the daily
    resend has not succeeded for over a day) or ``failed`` (the newest copy was
    not delivered or was refused). ``problem`` is set when the agent's copy is
    missing or older than :data:`vmbackup.ownsched.STALE_DAYS` - the age at which
    the agent itself starts calling it stale - or the newest attempt failed.
    """
    from datetime import datetime, timedelta, timezone  # noqa: PLC0415

    from .ownsched import STALE_DAYS  # noqa: PLC0415
    from .protocol import SCHEDULES, supports  # noqa: PLC0415

    now = now or datetime.now(timezone.utc)

    def parse(text):
        try:
            return datetime.strptime(str(text or ""), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            return None

    def params_of(row):
        try:
            return json.loads((row or {}).get("payload") or "{}")["job"]["params"] or {}
        except (ValueError, KeyError, TypeError):
            return {}

    since = (now - timedelta(days=OWN_CAPTURE_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    status: Dict[str, Any] = {"state": "unsupported", "problem": "", "schedules": -1,
                              "received_utc": "", "sent_utc": "", "error": "",
                              "own_captures": database.count_own_captures(site_name, since),
                              "own_capture_days": OWN_CAPTURE_DAYS}
    if supports(capabilities or None, SCHEDULES) is not True:
        return status
    if frozen:
        status["state"] = "frozen"
        return status
    last = database.latest_dispatch(site_name, SCHEDULES)
    good = database.latest_dispatch_in(site_name, SCHEDULES, JOB_SUCCEEDED)
    if good is not None:
        status["schedules"] = len(params_of(good).get("schedules") or {})
        status["received_utc"] = str(good.get("finished_utc") or good.get("created_utc") or "")
    if last is None:
        status["state"] = "never"
        status["problem"] = "the agent holds no schedule copy yet"
        return status
    status["sent_utc"] = str(last.get("created_utc") or "")
    state = str(last.get("state") or "")
    received = parse(status["received_utc"])
    if state == JOB_SUCCEEDED:
        status["state"] = "current"
        if config is not None:
            wanted = schedule_copy(database, config, site_name, now_utc=status["sent_utc"])
            if _copy_print(wanted) != _copy_print(params_of(last)):
                status["state"] = "changed"
        if status["state"] == "current" and received is not None \
                and now - received > timedelta(hours=SCHEDULE_COPY_LATE_HOURS):
            status["state"] = "late"
    elif state in ("failed", "cancelled", "expired", "lost") or last.get("error"):
        status["state"] = "failed"
        status["error"] = str(last.get("error") or last.get("detail") or state)
        status["problem"] = f"the newest schedule copy was not taken: {status['error']}"
    else:
        status["state"] = "sending"
    if received is None:
        status["problem"] = status["problem"] or "the agent holds no schedule copy yet"
    elif now - received > timedelta(days=STALE_DAYS):
        status["problem"] = (f"the agent's schedule copy is {(now - received).days} days old; "
                             f"it calls a copy over {STALE_DAYS} days stale")
    return status


def send_schedule_copies(database, config, sites: Mapping[str, SiteConfig], *,
                         run=None, ssh: str = "ssh") -> List[Dict[str, Any]]:
    """Give each agent that keeps one its schedule copy (TODO P29): when it has
    changed, and at least once a day. A copy not delivered is offered again on a
    later round, at most once an hour while unchanged."""
    from datetime import datetime, timedelta, timezone  # noqa: PLC0415

    from . import lifecycle  # noqa: PLC0415
    from .protocol import SCHEDULES, supports  # noqa: PLC0415

    now = datetime.now(timezone.utc)
    now_utc = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    frozen = lifecycle.declared(database)
    outcomes = []
    for name, site in sorted(sites.items()):
        if name in frozen:
            continue
        try:
            capabilities = json.loads((database.get_site(name) or {}).get("capabilities") or "null")
        except ValueError:
            capabilities = None
        if supports(capabilities, SCHEDULES) is not True:
            continue
        params = schedule_copy(database, config, name, now_utc=now_utc)
        last = database.latest_dispatch(name, SCHEDULES)
        if last is not None:
            try:
                sent = json.loads(last.get("payload") or "{}")["job"]["params"]
            except (ValueError, KeyError, TypeError):
                sent = {}
            age = now - (datetime.strptime(str(last.get("created_utc") or "1970-01-01T00:00:00Z"),
                                           "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc))
            if _copy_print(sent) == _copy_print(params):
                state = str(last.get("state") or "")
                if state == JOB_SUCCEEDED and age < timedelta(days=1):
                    continue
                if state not in (JOB_SUCCEEDED, "failed", "cancelled", "expired", "lost") \
                        and age < timedelta(hours=1):
                    continue
        try:
            sent_job = dispatch(database, site, kind=SCHEDULES, vm="", params=params, run=run, ssh=ssh)
            outcomes.append({"agent": name, "job": sent_job["job"], "schedules": len(params["schedules"]),
                             "delivered": True, "error": ""})
        except DispatchError as exc:
            outcomes.append({"agent": name, "job": "", "schedules": len(params["schedules"]),
                             "delivered": False, "error": exc.message})
    return outcomes


def retry_pending(
    database,
    sites: Mapping[str, SiteConfig],
    *,
    max_attempts: int = 3,
    run=None,
    ssh: str = "ssh",
) -> List[Dict[str, Any]]:
    """Re-deliver jobs whose delivery failed, up to a bound.

    Re-delivery is safe and that is the whole reason this can exist: the agent
    writes its ledger before it acts, so a job that did arrive the first time is
    recognised and refused rather than run twice. A retry is therefore a repair,
    not a risk.

    The bound is what stops a manager with a broken link from offering the same
    job forever. A job with a deadline - every scheduled capture has one, its
    slot plus the grace window - is offered again on every round until that
    deadline, so a manager or a link that is down for a while at backup time
    costs the night only if it stays down past it; then the job is closed as
    ``expired`` and its schedule says so (the agent would refuse it anyway). Until
    2026-10-21 three tries, about 45 minutes, were all a capture got. A job with
    no deadline (one sent by hand) gets ``max_attempts``, and then stays `queued`
    with the last error, which is the honest state - "this manager has not
    managed to hand it over" - visible in `vmbackup dispatch`. Only jobs that
    never arrived are retried: one in `offered` has been accepted by the agent
    and is the agent's business now, however long it takes.

    Once one delivery to an agent fails in a round, that agent's other jobs wait
    for the next round: they would fail the same way, and each try can take the
    ssh timeout, which across a night's queue would hold every other site's round.

    One kind is treated differently. A ``storage`` job is an intent about the
    site's *configuration*, so an old one that arrives late would not merely be
    redundant — it would undo whatever the operator decided in the meantime. Only
    the newest declaration for a site is retried; an older one is closed as
    cancelled instead, and says why.
    """
    outcomes: List[Dict[str, Any]] = []
    unreachable: set = set()
    now = utcnow_iso()
    for row in database.list_dispatches(limit=200):
        if str(row.get("state") or "") != JOB_QUEUED:
            continue
        attempts = int(row.get("attempts") or 0)
        job_id = str(row.get("id") or "")
        agent = str(row.get("agent") or "")
        try:
            stored_job = json.loads(str(row.get("payload") or "{}")).get("job") or {}
        except (ValueError, AttributeError):
            stored_job = {}
        deadline = str(stored_job.get("deadline_utc") or "") if isinstance(stored_job, dict) else ""
        if deadline and job_deadline_passed(stored_job, now):
            reason = (f"not delivered before its deadline {deadline}: {agent} could not be "
                      f"reached ({attempts} attempt(s); last: {row.get('error') or 'no answer'})")
            database.expire_dispatch(job_id, detail=reason, finished_utc=now)
            if str(row.get("kind") or "") == CAPTURE:
                database.settle_scheduled_capture(job_id, JOB_EXPIRED)
            outcomes.append({"job": job_id, "agent": agent, "delivered": False,
                             "attempts": attempts, "error": reason, "expired": True})
            continue
        if not deadline and attempts >= max_attempts:
            continue
        if agent in unreachable:
            continue
        if str(row.get("kind") or "") == STORAGE:
            # A storage job is an *intent about configuration*, not work whose
            # only risk is being done twice, so the retry rule is different.
            # Re-delivering an intent the operator has since replaced silently
            # undoes the newer decision — measured: a declaration whose delivery
            # failed at 23:46 was retried at 23:57, after two later declarations
            # had been confirmed, and moved the repository back to the location
            # the operator had already abandoned. So only the *newest*
            # declaration for a site is ever retried; an older one is closed.
            latest = database.latest_storage_declaration(agent)
            if str((latest or {}).get("job_id") or "") != job_id:
                reason = (
                    "a newer storage declaration replaced this one, so it was "
                    "not sent again"
                )
                database.cancel_dispatch(job_id, detail=reason,
                                         finished_utc=utcnow_iso())
                outcomes.append(
                    {"job": job_id, "agent": agent, "delivered": False,
                     "attempts": attempts, "error": reason}
                )
                continue
        site = sites.get(agent)
        if site is None:
            # Can only happen if the configuration changed after the job was
            # recorded. Reported, and deliberately never sent: the allow-list is
            # the configuration, and it does not say yes any more.
            outcomes.append(
                {
                    "job": job_id, "agent": agent, "delivered": False,
                    "attempts": attempts,
                    "error": "it is no longer a configured site, so nothing was sent",
                }
            )
            continue
        try:
            message = json.loads(str(row.get("payload") or "{}"))
        except ValueError as exc:
            database.record_dispatch_error(job_id, f"the stored job is unreadable: {exc}")
            outcomes.append(
                {
                    "job": job_id, "agent": agent, "delivered": False,
                    "attempts": attempts + 1,
                    "error": f"the stored job is unreadable: {exc}",
                }
            )
            continue
        try:
            ack = deliver(site, message, run=run, ssh=ssh)
        except DispatchError as exc:
            database.record_dispatch_error(job_id, exc.message)
            unreachable.add(agent)
            outcomes.append(
                {
                    "job": job_id, "agent": agent, "delivered": False,
                    "attempts": attempts + 1, "error": exc.message,
                }
            )
            continue
        database.mark_delivered(job_id, ack.get("queued_utc") or utcnow_iso())
        outcomes.append(
            {
                "job": job_id, "agent": agent, "delivered": True,
                "attempts": attempts + 1, "error": "",
            }
        )
    return outcomes


def _last_json_object(output: str) -> Optional[dict]:
    """The last JSON object in a console stream, or None.

    The agent may print a banner before its acceptance, so the document is not
    necessarily the whole stream.
    """
    start = output.find("{")
    while start != -1:
        try:
            parsed = json.loads(output[start:])
        except ValueError:
            start = output.find("{", start + 1)
            continue
        return parsed if isinstance(parsed, dict) else None
    return None


__all__ = [
    "DispatchError",
    "PROTOCOL_VERSION",
    "RECEIVE_COMMAND",
    "RESULTS_COMMAND",
    "collect_results",
    "deliver",
    "describe_job",
    "dispatch",
    "manager_name",
    "parse_results",
    "record_results",
    "ssh_argv",
]
