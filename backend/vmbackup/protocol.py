"""The contract between a Manager and an Agent.

The project splits into two roles. A **manager** holds the inventory, the
schedules, the policy, the job ledger and the agent registry; an **agent** claims
jobs, runs them, owns a repository and produces evidence. Both halves already
exist — this module is the part that has been missing: the words they agree on.

Four rules shape it, and each one is here because the alternative has already
cost this project something:

* **Intents, never commands.** A job says *what* to do, in a closed vocabulary,
  with a closed set of parameters per kind. There is no field anywhere that an
  agent will execute as text. The manager's authority over an agent is therefore
  bounded by that vocabulary, which is what makes it acceptable to give the
  manager any authority at all.
* **The agent writes its ledger before it acts.** Measured twice here — the
  attempt ledger that stopped a duplicate push, and the boot-check ledger that
  let a check outlive the tick that started it. Because of it, delivery may be
  at-least-once: re-delivering a job the agent already settled is a no-op.
* **Strict where it grants authority, lenient where it only reports.** A job
  document is validated hard — unknown parameters are refused, because a manager
  bug must not smuggle something the agent only half-understands. An inbound
  *report* is read leniently — unknown fields are tolerated, because a newer
  agent must be able to talk to an older manager without being called wrong.
* **Unknown is a state, not a guess.** A lease that expires makes a job *lost*,
  never *failed* — the agent may still be running it. Nothing is recorded as
  done on the strength of a message that did not arrive.

This module is deliberately pure: no database, no network, no YAML. The agent has
to import it beside ``digest``, ``holes``, ``schedulemath`` and ``siteboot``, and
a manager that cannot be imported by its own agent is not a contract.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

#: Bumped only when a change would be *misread* by the other side. New optional
#: fields do not bump it: an older reader ignores them (see the leniency rule).
PROTOCOL_VERSION = 1

# --- the envelope -----------------------------------------------------------

REGISTER = "register"
HEARTBEAT = "heartbeat"
JOB = "job"
PROGRESS = "progress"
RESULT = "result"
INVENTORY = "inventory"

MESSAGE_KINDS = (REGISTER, HEARTBEAT, JOB, PROGRESS, RESULT, INVENTORY)

#: Where each kind's body lives. Naming the body after the kind keeps a message
#: self-describing and makes validation a lookup rather than a convention.
BODY_KEY = {
    REGISTER: "agent",
    HEARTBEAT: "heartbeat",
    JOB: "job",
    PROGRESS: "progress",
    RESULT: "result",
    INVENTORY: "inventory",
}

# --- job kinds, and exactly what each one may be asked for ------------------

CAPTURE = "capture"
BOOTCHECK = "bootcheck"
PRUNE = "prune"
VERIFY = "verify"
STORAGE = "storage"
CLEANUP = "cleanup"

RESTORE = "restore"

#: ``verdicts`` carries the operator desktops' malware-scan verdicts for this
#: agent's runs (G3 phase 2), so its retention can keep the newest run that is
#: proved to boot *and* scanned clean. Like storage it names no VM. It can only
#: move retention's protection between runs: the worst a wrong list does is
#: plain keep-N, never a deletion beyond the count.
VERDICTS = "verdicts"

#: ``pause`` and ``resume`` carry a site's freeze to its agent (vmbackup.lifecycle,
#: vmbackup.agentpause): paused, the agent's own timers - its local schedule, sweep
#: and boot check - do nothing, and its runner refuses every job but ``resume``.
#: Like storage they name no VM. An agent older than them refuses both on
#: delivery, which is why the manager sends one only to an agent that declares it.
PAUSE = "pause"
RESUME = "resume"
LIFECYCLE_JOB_KINDS = (PAUSE, RESUME)

#: ``offsite`` copies the newest chain of each of the agent's VMs (or one, with
#: ``vm``) to an S3 bucket, sealed to the manager's secrets certificate and
#: locked against deletion (G1, vmbackup.offsite). The bucket, its endpoint and
#: the certificate come in the job; only the key is on the agent, and an agent
#: declares the kind only where that key is.
OFFSITE = "offsite"

#: A transport probe (TODO P25, vmbackup.hotadd): snapshot one VM, read one of its
#: disks by hot-add and by VDDK over the same snapshot, report whether the two
#: agree and how fast each was. It writes nothing to the repository.
PROBE = "probe"

#: A datastore survey (TODO P25, vmbackup.dssurvey): per datastore, its type, what
#: vSphere's changeId ``*`` calls allocated on one thin disk there, and for NFS
#: whether the agent can mount the export read-only and see holes. Which full-read
#: path each datastore can use; it changes nothing (a snapshot only if asked). Like
#: storage, it names no VM.
SURVEY = "survey"

#: Follow a VM renamed on its hypervisor (TODO P28, vmbackup.renames): the agent
#: moves the VM's repository folder from the old name to the new one and rewrites
#: each run's recorded name, so the chain, its change-tracking base and its boot
#: proof carry on. ``vm`` is the old name, ``new_name`` the new, ``vm_id`` the ID
#: the runs recorded; the agent re-lists its hypervisor and refuses unless that ID
#: is now called ``new_name`` and nothing is called the old name.
RENAME = "rename"

#: The agent's copy of its own schedules (TODO P29, vmbackup.ownsched): the
#: manager's schedules for this agent, its production hours and the grace, so the
#: agent can capture a slot the manager did not send. Like storage it names no VM.
SCHEDULES = "schedules"

#: Restore was left out until it had its own policy story (which host, which
#: name, what may be overwritten), because it is the one job that changes the
#: *estate* rather than the repository. That story is vmbackup.vmwarerestore:
#: a vmware agent restores only as a **new** VM, never in place, under a name no
#: VM has, registered with its network disconnected and powered off unless the
#: job asks — and never powered on *and* connected in one job.
#:
#: ``storage`` is the first kind that acts on the *repository* rather than on a
#: VM. It is how an operator moves a site's backups onto the share they chose,
#: and it is a job rather than a configuration edit because only the site can
#: see the share, mount it, measure it and copy onto it.
#:
#: ``cleanup`` is the datastore orphan scan and its careful delete (vmbackup.orphans)
#: run by the vmware agent with its own vSphere account — work that used to be
#: the manager's, which must do none (docs/MANAGER-AGENT.md). It names no VM.
JOB_KINDS = (CAPTURE, BOOTCHECK, PRUNE, VERIFY, STORAGE, CLEANUP, RESTORE, VERDICTS, PAUSE, RESUME,
             OFFSITE, PROBE, RENAME, SCHEDULES, SURVEY)

#: What a cleanup job may be asked to do: look, move a folder aside, or delete
#: what was moved aside. Nothing else — above all, never delete a folder that
#: has not first been quarantined.
CLEANUP_ACTIONS = ("scan", "quarantine", "purge")

#: The kinds that act on one VM, and so must name it. Storage is deliberately
#: not here: it has no VM, and requiring one would mean inventing a placeholder
#: that reads to an operator like a machine.
VM_JOB_KINDS = (CAPTURE, BOOTCHECK, PRUNE, VERIFY, RESTORE, PROBE, RENAME)

#: The closed parameter set per kind. A job carrying anything else is refused
#: rather than ignored: silently dropping a parameter would leave the agent
#: doing something the manager did not ask for, which is worse than refusing.
JOB_PARAMETERS: Dict[str, Tuple[str, ...]] = {
    # reader: how a vSphere disk is read (vddk, or hotadd: TODO P25); the site's
    # vmware.reader when absent.
    # retention: this VM's policy from the Retention page (TODO P26), {keep,
    # weekly, monthly}, or None for "back to the agent's default"; sent only to
    # an agent that declares capabilities.retention.
    # trigger: "schedule" or "hand" - a chain a by-hand full starts does not count
    # towards retention's keep; sent only to capabilities.retention >= 2.
    # cbt_reset: a vSphere VM's changed-block tracking is switched off, cleared by a
    # snapshot made and removed (no power cycle), and on again before a full: for a
    # disk whose tracking reports every block allocated (vmfs-test, 2026-10-22).
    CAPTURE: ("vm", "disks", "backup_type", "verify", "reader", "retention", "trigger", "cbt_reset"),
    # writer: how a vmware throwaway's disks are written (vddk, or hotadd: TODO P25).
    BOOTCHECK: ("vm", "run", "timeout_seconds", "keep_on_failure", "writer"),
    PRUNE: ("vm", "keep", "dry_run"),
    VERIFY: ("vm", "limit"),
    # The same three fields the agent's site config declares under `storage`:
    # that is what makes "declared" and "in effect" a comparison of like with
    # like rather than of two vocabularies.
    STORAGE: ("nas", "mount", "root", "start_empty"),
    # quarantine: datastore + folder, confirm repeating the folder; purge: the
    # agent's ledger id, confirm repeating the quarantined path; scan: nothing.
    CLEANUP: ("action", "datastore", "folder", "id", "confirm"),
    # vmbackup.vmwarerestore.PARAMETERS; `at` is a run name or a UTC stamp.
    # instant: start the new guest from the backup and move it to the host's
    # storage while it runs (TODO P30; libvirt agents only - others refuse it).
    RESTORE: ("vm", "at", "new_vm", "datastore", "folder", "power_on", "network", "plan", "writer", "instant"),
    # runs: {machine directory: {run directory: verdict}}; boot_checked: whether
    # this agent's known-good also needs a passed boot check (vmbackup.chains).
    VERDICTS: ("runs", "boot_checked"),
    RENAME: ("vm", "new_name", "vm_id"),
    # schedules: {vm: {enabled, time_of_day, days, full_on, full_every_days,
    # timezone, verify, disks, own_fulls, created_utc, retention?}} (created_utc:
    # no slot before it is owed; an older agent ignores it); window: the site's
    # production hours as the manager stores them, or null.
    SCHEDULES: ("schedules", "window", "grace_seconds", "margin_seconds", "sent_utc"),
    # Why, as the administrator said it; kept with the agent's pause.
    PAUSE: ("reason",),
    RESUME: ("reason",),
    # vmbackup.offsite: where (endpoint, bucket, prefix: the site by default; region
    # and storage_class where the store needs them, vmbackup.offsitestores), how
    # (lock_days, parallel) and to whom the copies are sealed (recipient, a PEM
    # certificate); vm narrows it to one machine.
    OFFSITE: ("vm", "endpoint", "bucket", "prefix", "lock_days", "parallel", "recipient",
              "only", "exclude", "archive", "region", "storage_class"),
    # vmbackup.hotadd.probe: which disk (its key; the first by default), how many
    # GiB of it to read each way (0 = the whole disk), and whether VDDK reads too.
    PROBE: ("vm", "disk", "limit_gib", "compare"),
    # vmbackup.dssurvey: whether a short-lived snapshot may be made where vSphere
    # will not answer changeId * without one (off by default).
    SURVEY: ("snapshot",),
}

#: The verdicts a desk records (vmbackup-scan), and so all a verdicts job may say.
SCAN_VERDICTS = ("clean", "infected", "incomplete", "unscannable")

#: A machine or run directory name as the repositories hold them: no path, no
#: traversal - the agent uses them only as keys, but a key that looks like a path
#: has no business arriving from anywhere.
_RUN_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,199}$")

#: Bound on one list: every run of every machine of a site is a few hundred.
VERDICTS_MAX_RUNS = 50000


def verdicts_problem(params: Any) -> Optional[str]:
    """Why this verdicts list is not usable, or ``None``. Both halves run it."""
    if not isinstance(params, dict):
        return "'params' must be an object"
    if not isinstance(params.get("boot_checked"), bool):
        return "'boot_checked' must be true or false"
    runs = params.get("runs")
    if not isinstance(runs, dict):
        return "'runs' must map machines to their runs' verdicts"
    count = 0
    for vm, verdicts in runs.items():
        if not isinstance(vm, str) or not _RUN_NAME.match(vm) or ".." in vm:
            return f"{vm!r} is not a machine name"
        if not isinstance(verdicts, dict):
            return f"{vm}: its runs must map to verdicts"
        for run, verdict in verdicts.items():
            if not isinstance(run, str) or not _RUN_NAME.match(run) or ".." in run:
                return f"{vm}: {run!r} is not a run name"
            if verdict not in SCAN_VERDICTS:
                return f"{vm}/{run}: {verdict!r} is not a verdict ({', '.join(SCAN_VERDICTS)})"
            count += 1
            if count > VERDICTS_MAX_RUNS:
                return f"more than {VERDICTS_MAX_RUNS} runs in one list"
    return None

#: Keys that would turn a typed intent back into a command. They are refused
#: explicitly, by name, so the refusal says *why* rather than "unknown field" —
#: this is the property the whole design rests on and it deserves its own error.
FORBIDDEN_KEYS = (
    "command", "cmd", "script", "shell", "exec", "execute", "run_as", "sudo",
    "powershell", "bash", "sh", "arguments", "args", "env",
)

#: A NAS location is ``host:/export``. Kept as a shape rather than split into
#: fields because the agent hands the string to `mount` as one argument: the
#: manager must not be able to compose an option, and this regex is the bound
#: that makes that true.
#: The host must start with a letter or digit, so the string can never be read
#: as an option, and the export is limited to characters that stay one field in
#: fstab and one argument to `mount`.
_NAS_LOCATION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*:/[A-Za-z0-9._/+@-]*$")

#: Where a storage intent may mount a share. Every agent mounts its repository
#: under /mnt (and audits deletions there), and a share mounted by root anywhere
#: else - /usr/local/sbin, /etc/sudoers.d, /root/.ssh - would let whoever serves
#: the export choose what root runs. Each segment starts with a letter or digit,
#: so `.`, `..` and an option-looking `-x` cannot appear, and nothing in it splits
#: an fstab line.
STORAGE_MOUNT_PARENT = "/mnt"
_STORAGE_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+@-]*$")


def _storage_path_ok(value: str) -> bool:
    """Whether ``value`` is strictly below STORAGE_MOUNT_PARENT, in plain segments."""
    parent = STORAGE_MOUNT_PARENT.rstrip("/")
    if not value.startswith(parent + "/"):
        return False
    segments = value[len(parent) + 1:].split("/")
    return all(_STORAGE_SEGMENT.match(segment) for segment in segments)


def storage_problem(params: Any) -> Optional[str]:
    """Why this storage intent is not usable, or ``None``.

    A storage job re-homes a repository, so a malformed one is refused *before*
    anything is mounted. Both halves run this: the manager refuses to send a bad
    intent, and the agent refuses to act on one, because a manager bug must not
    become a mount on a site.
    """
    if not isinstance(params, dict):
        return "'params' must be an object"
    nas = str(params.get("nas") or "").strip()
    mount = str(params.get("mount") or "").strip()
    root = str(params.get("root") or "").strip()
    if not nas:
        return "storage names no NAS (host:/export)"
    if not _NAS_LOCATION.match(nas):
        return f"'{nas}' is not a NAS location (host:/export)"
    if not mount.startswith("/"):
        return f"'{mount}' is not an absolute mount point"
    if not root.startswith("/"):
        return f"'{root}' is not an absolute repository root"
    if mount.strip("/.") == "":
        return "the repository cannot be the root filesystem"
    for label, value in (("mount point", mount), ("root", root)):
        if ".." in value.split("/"):
            return f"the {label} may not contain '..'"
    if not _storage_path_ok(mount):
        return (f"the mount point '{mount}' must be a plain path below "
                f"{STORAGE_MOUNT_PARENT}/ (letters, digits, '.', '_', '+', '@', '-')")
    if root != mount and not root.startswith(mount + "/"):
        return f"'{root}' is not inside the mount point '{mount}'"
    if not _storage_path_ok(root):
        return (f"the root '{root}' must be a plain path below {mount} "
                "(letters, digits, '.', '_', '+', '@', '-')")
    if "start_empty" in params and not isinstance(params["start_empty"], bool):
        return "start_empty must be true or false"
    return None

# --- job states (the manager's ledger) --------------------------------------

JOB_QUEUED = "queued"
JOB_OFFERED = "offered"
JOB_CLAIMED = "claimed"
JOB_RUNNING = "running"
JOB_SUCCEEDED = "success"
JOB_FAILED = "failed"
JOB_CANCELLED = "cancelled"
JOB_LOST = "lost"
JOB_EXPIRED = "expired"

#: Settled and immutable. ``cancelled`` is here because a cancelled job needs no
#: further action from anybody — unlike ``lost``, which is a statement about the
#: manager's knowledge, not about the work.
JOB_TERMINAL = (JOB_SUCCEEDED, JOB_FAILED, JOB_CANCELLED)

#: Still occupying an agent: it has been sent, or is being done.
JOB_ACTIVE = (JOB_QUEUED, JOB_OFFERED, JOB_CLAIMED, JOB_RUNNING)

#: Keeping the two apart is the point. A ``lost`` job may well be running; a
#: ``cancelled`` one may be mid-copy on the far side until the agent says
#: otherwise. Neither is a failure of the work.
JOB_UNKNOWN = (JOB_LOST, JOB_EXPIRED)

# --- agent states -----------------------------------------------------------

AGENT_PENDING = "pending"
AGENT_ENROLLED = "enrolled"
AGENT_ACTIVE = "active"
AGENT_DEGRADED = "degraded"
AGENT_STALE = "stale"
AGENT_DRAINING = "draining"
AGENT_RETIRED = "retired"
#: Kept, not watched (vmbackup.lifecycle): an administrator froze the site. Its
#: setup stays, but nothing is fetched from it, sent to it or alarmed about,
#: except the pause and resume that tell its agent so.
AGENT_FROZEN = "frozen"

#: ``pending`` is not in the lifecycle the design sketched, and it earns its
#: place: it is the state of an agent this manager has *heard from* but whose name
#: is not one of its configured sites. It gets no work. The alternative — storing
#: a stranger's report without a word, or dropping it — is respectively how a
#: rogue agent becomes invisible and how an operator never learns one is trying.
AGENT_STATES = (
    AGENT_PENDING, AGENT_ENROLLED, AGENT_ACTIVE, AGENT_DEGRADED, AGENT_STALE,
    AGENT_DRAINING, AGENT_RETIRED, AGENT_FROZEN,
)

#: A draining agent finishes what it started and takes nothing new — the state an
#: operator wants before maintenance, and the one that makes a rolling upgrade
#: possible without cancelling work.
AGENT_BUSY = (AGENT_ACTIVE, AGENT_DEGRADED)

#: The states that may be handed new work: admitted, heard from, and neither
#: draining nor retired. ``degraded`` is included on purpose — it means the agent
#: reported *something* wrong, which is often one VM's problem, and letting one
#: bad VM stop every other VM's backup at that site is the worse failure. Stale
#: is excluded, because an agent nobody has heard from for long enough is one
#: whose queue depth is unknown and whose jobs would be delivered into silence.
AGENT_ACCEPTING = (AGENT_ACTIVE, AGENT_DEGRADED)


def agent_accepts_work(state: str) -> Tuple[bool, str]:
    """Whether an agent in this state may be given a job, and why not if not.

    The sentence matters more than the boolean: every refusal is a thing the
    operator will read in ``doctor`` output or a dispatch error, and "it did not
    accept the job" with no reason is the kind of message this project has
    already decided is not worth writing.
    """
    if state in AGENT_ACCEPTING:
        return True, ""
    reason = {
        AGENT_PENDING: "it is not one of this manager's configured sites",
        AGENT_ENROLLED: "it has never reported, so nothing is known about it",
        AGENT_STALE: "it has not reported recently enough to send work into",
        AGENT_DRAINING: "it is draining: it finishes what it started and takes nothing new",
        AGENT_RETIRED: "it is retired",
        AGENT_FROZEN: "it is frozen: an administrator stopped its checks and schedules",
    }.get(state, f"its state is {state!r}")
    return False, reason


# --- identity and capabilities (the registry) -------------------------------
#
# A site's report *is* its heartbeat and its inventory. Adding a second channel
# to carry "I am alive" and "here is what I can do" would mean two things to keep
# in step, and the report already travels on a schedule the manager can hold the
# site to. What the registry adds to it is a name it can be addressed by and a
# statement of what it will accept.

IDENTITY_KEY = "identity"
CAPABILITIES_KEY = "capabilities"

#: The identity fields this code interprets. An identity is how a job's
#: addressing is checked, so it is validated rather than trusted — but it is
#: still a claim: an agent can lie about its name, and the only reason it cannot
#: lie usefully is that the manager only ever sends work to a name *it* chose
#: from its own configuration.
IDENTITY_FIELDS = ("name", "kind", "version", "protocol")

AGENT_KINDS = ("agent", "manager")

#: What an agent may declare about itself. ``job_kinds`` is the one that changes
#: what the manager does — it gates dispatch — so it is checked for shape and
#: read defensively. The rest is reported for the operator.


def identity_problem(identity: Any, *, expected: str = "") -> Optional[str]:
    """Why an identity block cannot be used to address this agent, or ``None``.

    Strict about the name, because the name is what every job's addressing is
    checked against: an identity block that does not say who it is, or says
    someone else, is worse than no block at all.
    """
    if not isinstance(identity, dict):
        return f"'{IDENTITY_KEY}' must be an object"
    name = str(identity.get("name") or "").strip()
    if not name:
        return "the identity block does not say which agent it is"
    if expected and name != expected:
        return (
            f"the identity block says it is '{name}' but the report is from "
            f"'{expected}'"
        )
    if not _ID.match(name):
        return f"'name' is not usable as an agent name: {name!r}"
    kind = str(identity.get("kind") or "")
    if kind and kind not in AGENT_KINDS:
        return f"'{kind}' is not a kind of agent (this side knows: {', '.join(AGENT_KINDS)})"
    protocol = identity.get("protocol")
    if protocol is not None and (not isinstance(protocol, int) or protocol < 1):
        return f"'protocol' is not a version: {protocol!r}"
    return None


def capabilities_problem(capabilities: Any) -> Optional[str]:
    """Why a capabilities block cannot be read, or ``None``.

    Lenient about *unknown* keys, because this is the reporting direction and an
    agent newer than the manager must not be called wrong for saying more than we
    understand — its block is stored as sent and only the fields below are read.
    Strict about the shape of the one field that decides what gets sent where.
    """
    if not isinstance(capabilities, dict):
        return f"'{CAPABILITIES_KEY}' must be an object"
    kinds = capabilities.get("job_kinds")
    if kinds is not None:
        if not isinstance(kinds, list) or not all(isinstance(k, str) for k in kinds):
            return "'job_kinds' must be a list of job kinds"
    return None


def declared_kinds(capabilities: Any) -> Tuple[str, ...]:
    """The job kinds an agent says it will accept, in a stable order.

    An empty tuple means it declared nothing, which is *not* the same as
    declaring it can do nothing: ``supports`` returns ``None`` for that case, so
    an agent older than this field is unknown rather than unable.
    """
    if not isinstance(capabilities, dict):
        return ()
    kinds = capabilities.get("job_kinds")
    if not isinstance(kinds, list):
        return ()
    known = [k for k in kinds if isinstance(k, str) and k in JOB_KINDS]
    return tuple(sorted(set(known)))


def uninterpretable_kinds(capabilities: Any) -> Tuple[str, ...]:
    """Kinds an agent declares that this manager has no vocabulary for.

    Kept rather than discarded: they are the evidence for "this agent is newer
    than me", which is the version-skew question the registry exists to answer.
    """
    if not isinstance(capabilities, dict):
        return ()
    kinds = capabilities.get("job_kinds")
    if not isinstance(kinds, list):
        return ()
    return tuple(sorted({k for k in kinds if isinstance(k, str) and k not in JOB_KINDS}))


def supports(capabilities: Any, kind: str) -> Optional[bool]:
    """Whether an agent declared it accepts ``kind``: ``True``, ``False`` or
    ``None`` when it declared nothing and the answer is therefore unknown.

    The tri-state is the whole point. A manager that reads "declared nothing" as
    "cannot" would refuse to send work to every agent older than this field; one
    that reads it as "can" would send a job an agent has no idea how to run.
    """
    kinds = declared_kinds(capabilities)
    if not kinds:
        return None
    return kind in kinds


def agent_state(
    *,
    admitted: bool,
    reported: bool = False,
    stale: bool = False,
    degraded: bool = False,
    declared: str = "",
) -> str:
    """The lifecycle state of an agent, from what is known about it.

    Precedence is deliberate and worth reading in order:

    1. An operator's explicit word (``draining``, ``frozen``, ``retired``) outranks any
       evidence — it is the only input here that is a decision rather than an
       observation, and it must not be overridden by an agent that happens to be
       reporting happily.
    2. A stranger is ``pending`` however healthy it looks. It is not this
       manager's agent; it is a host talking to it.
    3. Never having reported is ``enrolled``: known, expected, silent.
    4. ``stale`` outranks ``degraded``, because "we have not heard from it" is a
       larger unknown than "it told us something is wrong". An agent that went
       quiet while complaining is reported by its last words, which are still in
       the record.
    """
    if declared in (AGENT_DRAINING, AGENT_FROZEN, AGENT_RETIRED):
        return declared
    if not admitted:
        return AGENT_PENDING
    if not reported:
        return AGENT_ENROLLED
    if stale:
        return AGENT_STALE
    if degraded:
        return AGENT_DEGRADED
    return AGENT_ACTIVE

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
_STAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- building ---------------------------------------------------------------


def envelope(kind: str, body: Dict[str, Any], *, sender: str,
             version: int = PROTOCOL_VERSION) -> Dict[str, Any]:
    """A message, ready to send.

    ``sender`` is the manager's name for an outbound job and the agent's name for
    an outbound report, and the receiver checks it against what it expects: a job
    addressed to another agent is refused exactly as a report claiming another
    site's name is refused today.
    """
    if kind not in MESSAGE_KINDS:
        raise ValueError(f"unknown message kind: {kind!r}")
    key = BODY_KEY[kind]
    return {
        "protocol": version,
        "kind": kind,
        "from": sender,
        "sent_utc": utcnow_iso(),
        key: body,
    }


def build_job(
    *,
    job_id: str,
    agent: str,
    kind: str,
    params: Dict[str, Any],
    manager: str,
    created_utc: Optional[str] = None,
    deadline_utc: str = "",
    evidence: str = "",
    plan: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """One typed intent from the manager to an agent.

    ``plan`` is scheduling advice, not a parameter (the project's design notes): the
    ``order`` the night's jobs should run in and the job's ``expected_bytes``. It
    sits beside ``deadline_utc`` rather than in ``params`` on purpose: an agent
    refuses an unknown parameter, but ignores a job-level key it does not read, so
    a manager can send advice to an agent older than it.

    ``evidence`` says what the agent must come back with — a digest and a
    manifest being the usual answer — so "it worked" is never accepted on its
    own. The idempotency key is the job id: re-delivering the same job is safe
    because the agent's ledger is written before it acts.
    """
    if kind not in JOB_KINDS:
        raise ValueError(f"unknown job kind: {kind!r}")
    stray = sorted(set(params) - set(JOB_PARAMETERS[kind]))
    if stray:
        raise ValueError(f"{kind} does not take {', '.join(stray)}")
    if kind == STORAGE:
        problem = storage_problem(params)
        if problem:
            raise ValueError(problem)
    if kind == VERDICTS:
        problem = verdicts_problem(params)
        if problem:
            raise ValueError(problem)
    body = {
        "id": job_id,
        "agent": agent,
        "kind": kind,
        "created_utc": created_utc or utcnow_iso(),
        "idempotency_key": job_id,
        "deadline_utc": deadline_utc,
        "evidence": evidence,
        "params": dict(params),
    }
    advice = {key: plan[key] for key in PLAN_KEYS if plan and isinstance(plan.get(key), (int, float))
              and not isinstance(plan.get(key), bool) and plan[key] >= 0}
    if advice:
        body["plan"] = advice
    return envelope(JOB, body, sender=manager)


#: What a job's ``plan`` may say. Anything else in it is ignored.
PLAN_KEYS = ("order", "expected_bytes")


def job_plan(job: Dict[str, Any]) -> Dict[str, float]:
    """A job's scheduling advice, read defensively: advice that cannot be read is
    no advice, never a reason to refuse the job."""
    plan = job.get("plan") if isinstance(job, dict) else None
    if not isinstance(plan, dict):
        return {}
    return {key: float(plan[key]) for key in PLAN_KEYS
            if isinstance(plan.get(key), (int, float)) and not isinstance(plan.get(key), bool)
            and plan[key] >= 0}


def job_deadline_passed(job: Dict[str, Any], now_utc: str) -> bool:
    """Whether a job may no longer be started: its ``deadline_utc`` is before ``now_utc``.

    Both are ISO UTC stamps, which compare as strings. No deadline, or one that
    cannot be read, never expires a job.
    """
    deadline = str((job or {}).get("deadline_utc") or "")
    return bool(deadline and _STAMP.match(deadline) and deadline < now_utc)


# --- reading ----------------------------------------------------------------


def _problem(condition: bool, message: str) -> Optional[str]:
    return None if condition else message


def message_problem(message: Any) -> Optional[str]:
    """Why this message cannot be trusted, or ``None``.

    Lenient on purpose: unknown *fields* are fine, because an agent newer than
    the manager must still be understood as far as it goes. What is required is
    the envelope — a version, a kind, a sender, a body under the right key — and
    a version this code knows how to read.
    """
    if not isinstance(message, dict):
        return f"a message must be an object, not {type(message).__name__}"
    version = message.get("protocol")
    if not isinstance(version, int) or version < 1:
        return "no usable 'protocol' version"
    kind = str(message.get("kind") or "")
    if kind not in MESSAGE_KINDS:
        return f"unknown message kind {kind!r}"
    if not str(message.get("from") or "").strip():
        return "no 'from'"
    if not isinstance(message.get(BODY_KEY[kind]), dict):
        return f"'{BODY_KEY[kind]}' must be an object"
    return None


def is_interpretable(message: Any) -> bool:
    """Whether this side knows how to read the message, not merely receive it.

    A sender newer than us is **stored, not interpreted**: the record of what an
    agent said is worth keeping even when we cannot make sense of all of it, and
    a manager that guesses at semantics it does not know is how two halves drift
    apart without anybody noticing. The report path already works this way — the
    site's payload is stored as sent, and only the fields this code knows are
    read out of it.
    """
    version = (message or {}).get("protocol")
    return isinstance(version, int) and 1 <= version <= PROTOCOL_VERSION


def version_note(message: Any) -> str:
    """A sentence for the operator when a sender is ahead of us, or ``""``."""
    version = (message or {}).get("protocol")
    if isinstance(version, int) and version > PROTOCOL_VERSION:
        return (
            f"speaks protocol {version}; this side speaks {PROTOCOL_VERSION}, so "
            "what it said is recorded but not interpreted"
        )
    return ""


def job_problem(message: Any, *, agent: str = "") -> Optional[str]:
    """Why this job must not be executed, or ``None``.

    Strict, and deliberately so — this is the direction that grants authority.
    An unknown kind, an unknown parameter or anything resembling a command is
    refused with a reason rather than skipped, because the alternative is an
    agent doing something nobody specified.
    """
    problem = message_problem(message)
    if problem:
        return problem
    if not is_interpretable(message):
        # The one direction where "not understood" must mean "not executed": a
        # job is an instruction, and an instruction half-read is a wrong action.
        return version_note(message) or "the sender's protocol version is not understood"
    if message.get("kind") != JOB:
        return f"not a job ({message.get('kind')!r})"

    job = message["job"]
    # Read as an object only once it is one: `in` on a number raises, and on a
    # string it asks about letters. Its shape is refused with a reason below.
    given = job.get("params") if isinstance(job.get("params"), dict) else {}
    for key in FORBIDDEN_KEYS:
        if key in job or key in given:
            return (
                f"'{key}' has no meaning in a job: a manager sends intents, "
                "never commands, and an agent is not a remote shell"
            )

    job_id = str(job.get("id") or "")
    if not _ID.match(job_id):
        return f"'id' is not usable as an id: {job_id!r}"
    addressed = str(job.get("agent") or "")
    if not addressed:
        return "the job does not name the agent it is for"
    if agent and addressed != agent:
        return f"the job is for {addressed!r}, and this is {agent!r}"

    kind = str(job.get("kind") or "")
    if kind not in JOB_KINDS:
        return f"unknown job kind {kind!r} (this agent does {', '.join(JOB_KINDS)})"

    params = job.get("params")
    if not isinstance(params, dict):
        return "'params' must be an object"
    stray = sorted(set(params) - set(JOB_PARAMETERS[kind]))
    if stray:
        return f"{kind} does not take {', '.join(stray)}"
    if kind == STORAGE:
        # Storage is the one kind with no VM to name; every other kind is about
        # a machine, and a job that forgets which one is not a job. Not returned
        # from here: the stamp and idempotency checks below hold for storage too,
        # the one kind that re-homes the repository.
        problem = storage_problem(params)
        if problem:
            return problem
    elif kind == VERDICTS:
        # Like storage, about no one machine: about all of this agent's runs.
        problem = verdicts_problem(params)
        if problem:
            return problem
    elif kind == CLEANUP:
        problem = cleanup_problem(params)
        if problem:
            return problem
    elif kind == SCHEDULES:
        problem = schedules_problem(params)
        if problem:
            return problem
    elif kind == SURVEY:
        pass        # site-wide: no VM; its one flag is checked below
    elif kind in LIFECYCLE_JOB_KINDS:
        if len(str(params.get("reason") or "")) > 500:
            return f"a {kind}'s reason is at most 500 characters"
    elif kind == OFFSITE:
        # vm is optional: without it, every machine of the agent's (vmbackup.offsite).
        if not str(params.get("endpoint") or "").startswith("https://") or not params.get("bucket"):
            return "an offsite job needs endpoint (https) and bucket"
        if "region" in params:
            from .offsitestores import REGION  # noqa: PLC0415

            if not isinstance(params["region"], str) or not REGION.match(params["region"]):
                return "region must be a region name (like eu-west-1)"
        if "storage_class" in params and (not isinstance(params["storage_class"], str)
                                          or not re.fullmatch(r"[A-Z_]{1,32}", params["storage_class"])):
            return "storage_class must be an S3 storage class name (like STANDARD_IA)"
        if "archive" in params:
            archive = params["archive"]
            if (not isinstance(archive, dict) or set(archive) - {"bucket", "lock_days"}
                    or not str(archive.get("bucket") or "")
                    or not isinstance(archive.get("lock_days"), int) or isinstance(archive.get("lock_days"), bool)
                    or archive["lock_days"] < 1
                    or archive.get("bucket") == params.get("bucket")):
                return ("archive must be {bucket, lock_days}: a bucket of its own and a whole "
                        "number of days of at least 1")
        # offsite.only / offsite.exclude: VM names, as lists.
        for key in ("only", "exclude"):
            if key in params and not (isinstance(params[key], list)
                                      and all(isinstance(n, str) for n in params[key])):
                return f"an offsite job's {key} must be a list of VM names"
    elif not str(params.get("vm") or "").strip():
        return f"{kind} names no VM"
    if kind == RESTORE and "instant" in params and not isinstance(params["instant"], bool):
        return "a restore's instant must be true or false"
    if kind == CAPTURE and "reader" in params and params["reader"] not in ("vddk", "hotadd"):
        return "a capture's reader must be vddk or hotadd"
    if kind == CAPTURE and "trigger" in params and params["trigger"] not in ("schedule", "hand"):
        return "a capture's trigger must be schedule or hand"
    if kind == CAPTURE and "cbt_reset" in params:
        if not isinstance(params["cbt_reset"], bool):
            return "a capture's cbt_reset must be true or false"
        if params["cbt_reset"] and str(params.get("backup_type") or "full") != "full":
            return "a capture that resets changed-block tracking must be a full"
    if kind == CAPTURE and params.get("retention") is not None:
        from .chains import MAX_POINTS, parse_policy  # noqa: PLC0415

        value = params["retention"]
        if parse_policy(value) is None or set(value) - {"keep", "weekly", "monthly"}:
            return (f"a capture's retention is keep (1 or more), weekly and monthly "
                    f"(0 to {MAX_POINTS}), or null")
    if kind in (BOOTCHECK, RESTORE) and "writer" in params and params["writer"] not in ("vddk", "hotadd"):
        return f"a {kind}'s writer must be vddk or hotadd"
    if kind == RENAME:
        problem = rename_problem(params)
        if problem:
            return problem
    if kind == SURVEY and params.get("snapshot") is not None and not isinstance(params.get("snapshot"), bool):
        return "a survey's snapshot must be true or false"
    if kind == PROBE:
        for key in ("disk", "limit_gib"):
            value = params.get(key)
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
                return f"a probe's {key} must be a whole number, 0 or more"

    created = str(job.get("created_utc") or "")
    if created and not _STAMP.match(created):
        return f"'created_utc' is not an ISO UTC stamp: {created!r}"
    if str(job.get("idempotency_key") or "") != job_id:
        return "the idempotency key is not the job id"
    return None


def schedules_problem(params: Dict[str, Any]) -> Optional[str]:
    """What is wrong with a schedule copy's parameters, or None."""
    schedules = params.get("schedules")
    if not isinstance(schedules, dict) or not all(
            isinstance(k, str) and k and isinstance(v, dict) for k, v in schedules.items()):
        return "a schedule copy's schedules must be an object of VM name -> schedule"
    if params.get("window") is not None and not isinstance(params.get("window"), dict):
        return "a schedule copy's window must be an object or null"
    for key in ("grace_seconds", "margin_seconds"):
        value = params.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return f"a schedule copy's {key} must be a whole number, 0 or more"
    return None


def rename_problem(params: Dict[str, Any]) -> Optional[str]:
    """What is wrong with a rename job's parameters, or None."""
    old = str(params.get("vm") or "")
    new = params.get("new_name")
    if not isinstance(new, str) or not new.strip() or new != new.strip():
        return "a rename needs new_name, the VM's new name, without surrounding spaces"
    if new == old:
        return "a rename's new_name is the name it already has"
    if len(new) > 255 or any(ord(c) < 32 or ord(c) == 127 for c in new):
        return "a rename's new_name must be at most 255 printable characters"
    ident = params.get("vm_id")
    if not isinstance(ident, str) or not ident.strip():
        return "a rename needs vm_id, the ID the VM's runs recorded"
    return None


def cleanup_problem(params: Dict[str, Any]) -> Optional[str]:
    """What is wrong with a cleanup job's parameters, or None."""
    action = str(params.get("action") or "")
    if action not in CLEANUP_ACTIONS:
        return f"cleanup action must be one of {', '.join(CLEANUP_ACTIONS)}, not {action!r}"
    if action == "quarantine":
        if not str(params.get("datastore") or "").strip() or not str(params.get("folder") or "").strip():
            return "a quarantine names the datastore and the folder"
        if not str(params.get("confirm") or "").strip():
            return "a quarantine is confirmed by repeating the folder"
    if action == "purge":
        if not str(params.get("id") or "").strip():
            return "a purge names the quarantine entry's id"
        if not str(params.get("confirm") or "").strip():
            return "a purge is confirmed by repeating the quarantined path"
    return None


def job_is_settled(state: str) -> bool:
    """Whether a job needs no further action from anybody."""
    return state in JOB_TERMINAL


def build_progress(
    *,
    job_id: str,
    agent: str,
    state: str = "",
    detail: str = "",
    percent: int = -1,
    at_utc: str = "",
) -> Dict[str, Any]:
    """An agent saying what it is doing, before it is done.

    Progress is not a result and must never be usable as one: it exists so that a
    long job is visible while it runs, and a job is settled only by a result. The
    state is therefore restricted to the *active* ones here, at the point where it
    is written, as well as checked when it is read.

    ``percent`` is -1 when the agent cannot honestly estimate. Reading a sparse
    image hashes only the data in it, so "40% of the file" would be a number that
    sits still while the work is nearly finished — a progress bar that lies about
    the only thing it exists to say.
    """
    if state and state not in JOB_ACTIVE:
        raise ValueError(f"'{state}' is not a state progress can report")
    body = {
        "job": job_id,
        "state": state or JOB_RUNNING,
        "percent": int(percent),
        "detail": detail,
        "at_utc": at_utc or utcnow_iso(),
    }
    return envelope(PROGRESS, body, sender=agent)


def progress_problem(message: Any, *, agent: str = "") -> Optional[str]:
    """Why this progress note cannot be used, or ``None``.

    Strict about the one thing that matters: progress may not settle a job. A
    terminal state arriving as progress would let the reporting direction decide
    that work is finished — the exact confusion the two kinds exist to prevent,
    and one that would be invisible, because the job would simply look done.
    """
    problem = message_problem(message)
    if problem:
        return problem
    if message.get("kind") != PROGRESS:
        return f"not progress ({message.get('kind')!r})"
    body = message["progress"]
    if not str(body.get("job") or ""):
        return "the progress note names no job"
    state = str(body.get("state") or "")
    if state and state not in JOB_ACTIVE:
        return f"'{state}' is not a state progress can report"
    return None


def job_is_unknown(state: str) -> bool:
    """Whether the manager has lost track of a job rather than seen it fail."""
    return state in JOB_UNKNOWN


def describe_job(message: Dict[str, Any]) -> Tuple[str, str, str]:
    """``(job id, kind, target)`` for a log line, tolerating a damaged document.

    The third element is the VM for every kind but ``storage``, which has no VM
    and names a mount point instead. Both are "what this job is about", which is
    all a log line needs.
    """
    job = message.get("job") if isinstance(message, dict) else None
    job = job if isinstance(job, dict) else {}
    params = job.get("params") if isinstance(job.get("params"), dict) else {}
    return (
        str(job.get("id") or "?"),
        str(job.get("kind") or "?"),
        str(params.get("vm") or params.get("mount") or "?"),
    )


def latest_by_agent(messages: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """The newest message from each sender.

    The report path already works this way — one row per site, latest wins,
    because a report is a snapshot of a repository this appliance cannot see and
    a history of them would be a history of claims.
    """
    newest: Dict[str, Dict[str, Any]] = {}
    for message in messages:
        sender = str(message.get("from") or "")
        if not sender:
            continue
        previous = newest.get(sender)
        if previous is None or str(message.get("sent_utc") or "") >= str(
            previous.get("sent_utc") or ""
        ):
            newest[sender] = message
    return newest


__all__ = [
    "PLAN_KEYS",
    "job_deadline_passed",
    "job_plan",
    "AGENT_ACTIVE",
    "AGENT_DEGRADED",
    "AGENT_DRAINING",
    "AGENT_ENROLLED",
    "AGENT_RETIRED",
    "AGENT_FROZEN",
    "AGENT_STALE",
    "AGENT_STATES",
    "BODY_KEY",
    "BOOTCHECK",
    "CAPTURE",
    "FORBIDDEN_KEYS",
    "HEARTBEAT",
    "INVENTORY",
    "JOB",
    "JOB_ACTIVE",
    "JOB_CANCELLED",
    "JOB_CLAIMED",
    "JOB_EXPIRED",
    "JOB_FAILED",
    "CLEANUP",
    "RESTORE",
    "CLEANUP_ACTIONS",
    "JOB_KINDS",
    "JOB_LOST",
    "JOB_OFFERED",
    "JOB_PARAMETERS",
    "JOB_QUEUED",
    "JOB_RUNNING",
    "JOB_SUCCEEDED",
    "JOB_TERMINAL",
    "JOB_UNKNOWN",
    "MESSAGE_KINDS",
    "PROGRESS",
    "PROTOCOL_VERSION",
    "PRUNE",
    "REGISTER",
    "RESULT",
    "STORAGE",
    "VERIFY",
    "VM_JOB_KINDS",
    "PAUSE",
    "RESUME",
    "LIFECYCLE_JOB_KINDS",
    "VERDICTS",
    "SCAN_VERDICTS",
    "verdicts_problem",
    "cleanup_problem",
    "RENAME",
    "rename_problem",
    "SCHEDULES",
    "schedules_problem",
    "build_job",
    "describe_job",
    "envelope",
    "job_is_settled",
    "job_is_unknown",
    "is_interpretable",
    "job_problem",
    "latest_by_agent",
    "message_problem",
    "storage_problem",
    "utcnow_iso",
    "version_note",
]
