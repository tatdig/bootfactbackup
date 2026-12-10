"""The manager/agent contract: what it refuses, and what it tolerates.

The protocol is the one place where two machines that do not share a filesystem
agree on what work exists, so its rules are tested as rules rather than as
formats. Two of them are load-bearing:

* **an agent is not a remote shell.** A job document that carries anything
  command-shaped is refused by name — not ignored, not skipped — because the
  manager's authority over an agent is bounded by a closed vocabulary, and that
  bound is the reason it is acceptable to give the manager any authority at all;
* **strict where it grants authority, lenient where it only reports.** A newer
  agent must be able to talk to an older manager without being called wrong, so
  unknown *fields* in an inbound message are tolerated; an unknown *parameter* in
  a job is refused, because half-understanding an instruction is worse than
  declining it.
"""

from __future__ import annotations

import copy
import json

import pytest

from vmbackup import protocol
from vmbackup.protocol import (
    AGENT_ACTIVE,
    AGENT_DRAINING,
    CAPTURE,
    JOB,
    JOB_CANCELLED,
    JOB_FAILED,
    JOB_LOST,
    PRUNE,
    PROTOCOL_VERSION,
)

MANAGER = "vmbackup.lab"
AGENT = "ACME-DESK"


def a_job(**overrides) -> dict:
    params = {"vm": "linux-hv01"}
    params.update(overrides.pop("params", {}))
    message = protocol.build_job(
        job_id=overrides.pop("job_id", "7f3c1a2b4d5e4f60"),
        agent=overrides.pop("agent", AGENT),
        kind=overrides.pop("kind", CAPTURE),
        params=params,
        manager=MANAGER,
        **overrides,
    )
    return message


# ---------------------------------------------------------------------------
# the envelope
# ---------------------------------------------------------------------------


def test_a_message_carries_its_version_kind_sender_and_body():
    message = a_job()

    assert message["protocol"] == PROTOCOL_VERSION
    assert message["kind"] == JOB
    assert message["from"] == MANAGER
    assert protocol.BODY_KEY[JOB] in message
    assert protocol.message_problem(message) is None


def test_an_unknown_kind_is_not_a_message():
    message = a_job()
    message["kind"] = "sudo-please"

    problem = protocol.message_problem(message)
    assert problem and "unknown message kind" in problem


def test_a_body_under_the_wrong_key_is_not_a_message():
    """The kind names its own body, so a mismatch is a mistake, not a variant."""
    message = protocol.envelope(protocol.HEARTBEAT, {"up": True}, sender=AGENT)
    message["job"] = message.pop("heartbeat")

    assert "must be an object" in (protocol.message_problem(message) or "")


def test_a_newer_protocol_is_stored_but_not_interpreted():
    """An agent upgraded ahead of its manager is not broken, and not understood.

    The record of what it said is worth keeping; guessing at semantics this code
    does not know is how the two halves drift apart silently. A *job* is the
    exception, and in the opposite direction: an instruction half-read is a wrong
    action, so a version this agent cannot read is not executed.
    """
    message = a_job()
    message["protocol"] = PROTOCOL_VERSION + 1

    assert protocol.message_problem(message) is None, "a valid envelope is still valid"
    assert not protocol.is_interpretable(message)
    assert "protocol" in protocol.version_note(message)
    assert protocol.job_problem(message) is not None, "and it is certainly not run"


def test_unknown_fields_in_an_inbound_message_are_tolerated():
    """An agent from the future may say more than this manager understands."""
    message = a_job()
    message["something_new"] = {"nested": True}
    message["job"]["another_new_field"] = 7

    assert protocol.message_problem(message) is None


# ---------------------------------------------------------------------------
# intents, never commands
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("key", ["command", "script", "shell", "exec", "powershell", "sudo", "args"])
def test_a_command_shaped_job_is_refused_by_name(key):
    """The refusal says why, because this is the property everything rests on."""
    message = a_job()
    message["job"][key] = "rm -rf /"

    problem = protocol.job_problem(message)
    assert problem is not None
    assert key in problem
    assert "not a remote shell" in problem


def test_a_command_hidden_in_the_parameters_is_refused_too():
    message = a_job(params={"vm": "linux-hv01"})
    message["job"]["params"]["cmd"] = "sh -c whoami"

    assert "not a remote shell" in (protocol.job_problem(message) or "")


def test_building_a_job_with_an_unknown_parameter_is_refused_locally():
    """A manager bug should fail where it is written, not on the far side."""
    with pytest.raises(ValueError) as exc:
        protocol.build_job(job_id="abc12345", agent=AGENT, kind=PRUNE,
                           params={"vm": "x", "delete_everything": True}, manager=MANAGER)

    assert "does not take delete_everything" in str(exc.value)


def test_an_unknown_parameter_in_a_received_job_is_refused_not_ignored():
    message = a_job()
    message["job"]["params"]["keep"] = 3          # a prune parameter on a capture

    problem = protocol.job_problem(message)
    assert problem and "capture does not take keep" in problem


def a_usable_params(kind: str) -> dict:
    """The smallest parameters this kind accepts, so a loop can build any kind.

    Every kind but storage is about one VM; storage re-homes the repository and
    names the share instead, which is why it is the one kind that does not carry
    a `vm`.
    """
    if kind == protocol.STORAGE:
        return {"nas": "nas.example:/export", "mount": "/mnt/backup",
                "root": "/mnt/backup/vmbackup"}
    if kind == protocol.CLEANUP:
        return {"action": "scan"}
    if kind == protocol.VERDICTS:
        return {"runs": {}, "boot_checked": True}
    if kind in protocol.LIFECYCLE_JOB_KINDS:
        return {"reason": "retiring the site"}
    if kind == protocol.OFFSITE:
        return {"endpoint": "https://s3.example", "bucket": "b"}
    if kind == protocol.RENAME:
        return {"vm": "x", "new_name": "y", "vm_id": "vm-1"}
    if kind == protocol.SCHEDULES:
        return {"schedules": {}, "window": None, "grace_seconds": 21600, "margin_seconds": 7200}
    if kind == protocol.SURVEY:
        return {}
    return {"vm": "x"}


#: Parameters whose type is checked, with a value of that type.
TYPED = {(protocol.STORAGE, "start_empty"): True, (protocol.OFFSITE, "only"): ["vm"], (protocol.OFFSITE, "exclude"): ["vm"],
         (protocol.OFFSITE, "archive"): {"bucket": "archive", "lock_days": 400},
         (protocol.OFFSITE, "region"): "eu-west-1", (protocol.OFFSITE, "storage_class"): "STANDARD_IA",
         (protocol.CAPTURE, "reader"): "hotadd", (protocol.BOOTCHECK, "writer"): "hotadd",
         (protocol.RESTORE, "writer"): "hotadd", (protocol.RESTORE, "instant"): True,
         (protocol.CAPTURE, "retention"): {"keep": 2, "weekly": 4, "monthly": 3},
         (protocol.CAPTURE, "trigger"): "hand", (protocol.CAPTURE, "cbt_reset"): False,
         (protocol.SURVEY, "snapshot"): True}


def test_each_kind_accepts_exactly_its_own_parameters():
    for kind, allowed in protocol.JOB_PARAMETERS.items():
        base = a_usable_params(kind)
        message = protocol.build_job(job_id="abc12345", agent=AGENT, kind=kind,
                                     params=base, manager=MANAGER)
        assert protocol.job_problem(message) is None, kind
        for name in allowed:
            if name in base:
                continue
            with_extra = protocol.build_job(job_id="abc12345", agent=AGENT, kind=kind,
                                            params={**base, name: TYPED.get((kind, name), 1)},
                                            manager=MANAGER)
            assert protocol.job_problem(with_extra) is None, (kind, name)


def test_storage_is_the_one_kind_with_no_vm_and_still_needs_its_own_fields():
    """Storage acts on the repository, not on a machine.

    So it must not be refused for naming no VM — and it must not be accepted
    without the three fields that make it an *intent* rather than a wish.
    """
    message = protocol.build_job(
        job_id="abc12345", agent=AGENT, kind=protocol.STORAGE,
        params=a_usable_params(protocol.STORAGE), manager=MANAGER,
    )
    assert protocol.job_problem(message) is None
    assert "vm" not in message["job"]["params"]

    for missing in ("nas", "mount", "root"):
        params = a_usable_params(protocol.STORAGE)
        params.pop(missing)
        # The manager refuses to build it, and the agent's own validator refuses
        # it too: neither side acts on an intent it cannot read.
        with pytest.raises(ValueError):
            protocol.build_job(job_id="abc12345", agent=AGENT,
                               kind=protocol.STORAGE, params=params, manager=MANAGER)
        assert protocol.storage_problem(params), missing


def test_a_storage_intent_that_could_escape_its_mount_point_is_refused():
    """The manager must not be able to compose a path, only name a share.

    A `..` or an absolute path outside the mount point is how a "typed intent"
    would stop being typed: the agent would be writing wherever the manager
    said, which is the property the whole protocol rests on.
    """
    cases = [
        ({"nas": "nas.example:/export", "mount": "/mnt/backup",
          "root": "/etc"}, "not inside"),
        ({"nas": "nas.example:/export", "mount": "/mnt/backup",
          "root": "/mnt/backup/../etc"}, "may not contain '..'"),
        ({"nas": "nas.example:/export", "mount": "/",
          "root": "/vmbackup"}, "root filesystem"),
        ({"nas": "nas.example:export", "mount": "/mnt/backup",
          "root": "/mnt/backup/vmbackup"}, "host:/export"),
        ({"nas": "nas.example:/export", "mount": "relative",
          "root": "relative/vmbackup"}, "absolute"),
    ]
    for params, expected in cases:
        problem = protocol.storage_problem(params)
        assert problem and expected in problem, (params, problem)

    assert protocol.storage_problem(
        {"nas": "nas.example:/export", "mount": "/mnt/backup",
         "root": "/mnt/backup/vmbackup"}
    ) is None



def test_a_storage_intent_cannot_mount_a_share_over_the_system():
    """Review 2026-12-03: any absolute path but "/" was accepted, so a storage job
    could mount an export, as root and kept in fstab, over /usr/local/sbin or
    /etc/sudoers.d, and whoever served it chose what root ran. A share goes below
    /mnt, in plain segments, and the NAS string can never read as an option."""
    nas = "nas.example:/export"
    for mount in ("/usr/local/sbin", "/etc/sudoers.d", "/root/.ssh", "/etc/systemd/system",
                  "/mnt", "/mnt/", "//", "/.", "/./", "/.//", "/mnt/./x", "/mnt//x",
                  "/mnt/-o", "/mnt/a b", "/mnt/a\tb", "/mnt/a#b"):
        problem = protocol.storage_problem({"nas": nas, "mount": mount, "root": mount + "/r"})
        assert problem, mount
    for location in ("-oremount:/x", "-o:/x", "nas.example:/ex port", "nas.example:/a#b",
                     "nas.example:/a,b", " -x:/y"):
        params = {"nas": location, "mount": "/mnt/backup", "root": "/mnt/backup/r"}
        assert protocol.storage_problem(params), location
    params = {"nas": nas, "mount": "/mnt/backup", "root": "/mnt/backup/.hidden"}
    assert "plain path" in protocol.storage_problem(params)
    for usable in ({"nas": "10.0.0.5:/backups", "mount": "/mnt/b", "root": "/mnt/b"},
                   {"nas": "nas01.lab:/mnt/pool2/msshare", "mount": "/mnt/msshare",
                    "root": "/mnt/msshare/agents/desk-1"}):
        assert protocol.storage_problem(usable) is None, usable

# ---------------------------------------------------------------------------
# addressing, identity and idempotency
# ---------------------------------------------------------------------------


def test_a_job_for_another_agent_is_refused():
    """The same rule the report endpoint already applies to a site's name.

    A job that names another agent is either a manager bug or an attempt to make
    this agent act for another one; either way it is not this agent's work.
    """
    message = a_job(agent="SOMEWHERE-ELSE")

    problem = protocol.job_problem(message, agent=AGENT)
    assert problem and "for 'SOMEWHERE-ELSE'" in problem


def test_a_job_that_names_no_agent_is_refused():
    message = a_job()
    message["job"]["agent"] = ""

    assert "does not name the agent" in (protocol.job_problem(message) or "")


def test_the_idempotency_key_is_the_job_id():
    """Which is what makes at-least-once delivery safe: a re-delivered job is the
    same job, and the agent's ledger is written before it acts."""
    message = a_job()
    assert message["job"]["idempotency_key"] == message["job"]["id"]

    message["job"]["idempotency_key"] = "something-else"
    assert "not the job id" in (protocol.job_problem(message) or "")


def test_a_job_needs_a_usable_id():
    message = a_job()
    message["job"]["id"] = "../../etc/passwd"

    assert "'id' is not usable" in (protocol.job_problem(message) or "")


def test_a_job_must_name_a_vm():
    message = a_job(params={"vm": "   "})

    assert "names no VM" in (protocol.job_problem(message) or "")


def test_an_unknown_job_kind_is_refused_with_what_this_agent_does():
    message = a_job()
    message["job"]["kind"] = "teleport"

    problem = protocol.job_problem(message)
    assert problem and "unknown job kind 'teleport'" in problem
    assert "capture" in problem, "the refusal tells the manager what is possible"


def test_restore_travels_only_with_its_policy_and_a_closed_parameter_set():
    """It changes the estate, so it waited for its policy (vmbackup.vmwarerestore):
    a new VM only, never in place. Nothing in its parameters can ask for more."""
    vmwarerestore = pytest.importorskip("vmbackup.vmwarerestore")  # not in a build without vSphere

    assert "restore" in protocol.JOB_KINDS and "restore" in protocol.VM_JOB_KINDS
    allowed = set(protocol.JOB_PARAMETERS["restore"])
    # instant is the libvirt agent's alone (TODO P30): a vSphere agent refuses it.
    assert allowed == set(vmwarerestore.PARAMETERS) | {"instant"}
    assert "instant" not in vmwarerestore.PARAMETERS
    for never in ("attach", "in_place", "overwrite", "datastore_dir", "upload"):
        assert never not in allowed
    message = a_job()
    message["job"]["kind"] = "restore"
    message["job"]["params"] = {"vm": "w11", "attach": True}
    assert "does not take attach" in protocol.job_problem(message)
    message["job"]["params"] = {"new_vm": "copy"}
    assert "names no VM" in protocol.job_problem(message)


# ---------------------------------------------------------------------------
# states: unknown is not failure
# ---------------------------------------------------------------------------


def test_a_lost_job_is_not_a_failed_job():
    """A lease that expires says what the manager knows, not what happened: the
    agent may still be copying."""
    assert protocol.job_is_unknown(JOB_LOST)
    assert not protocol.job_is_settled(JOB_LOST)
    assert not protocol.job_is_unknown(JOB_FAILED)


def test_a_cancelled_job_is_settled_without_being_a_failure():
    """It alarms nobody, and it needs nothing further from anybody."""
    assert protocol.job_is_settled(JOB_CANCELLED)
    assert not protocol.job_is_unknown(JOB_CANCELLED)


def test_the_states_are_partitioned_with_no_overlap():
    """Every state is active, settled or unknown, and none is two of them."""
    seen = set()
    for group in (protocol.JOB_ACTIVE, protocol.JOB_TERMINAL, protocol.JOB_UNKNOWN):
        assert not (seen & set(group)), group
        seen |= set(group)
    assert set(protocol.JOB_TERMINAL).isdisjoint(protocol.JOB_ACTIVE)


def test_a_draining_agent_still_counts_as_working():
    """It finishes what it started; it just takes nothing new."""
    assert AGENT_DRAINING in protocol.AGENT_STATES
    assert AGENT_ACTIVE in protocol.AGENT_BUSY
    assert AGENT_DRAINING not in protocol.AGENT_BUSY


# ---------------------------------------------------------------------------
# round trips
# ---------------------------------------------------------------------------


def test_a_job_survives_json_unchanged():
    """The wire format is JSON because both halves already speak it — the site
    report, the ledgers and the host's status files are all JSON documents."""
    message = a_job(evidence="digest and manifest", deadline_utc="2026-09-23T03:00:00Z")

    assert json.loads(json.dumps(message)) == message
    assert protocol.job_problem(json.loads(json.dumps(message)), agent=AGENT) is None


def test_every_message_kind_round_trips():
    for kind in protocol.MESSAGE_KINDS:
        sender = MANAGER if kind == JOB else AGENT
        message = protocol.envelope(kind, {"something": 1}, sender=sender)
        assert protocol.message_problem(message) is None, kind
        assert protocol.is_interpretable(message), kind


def test_the_latest_message_from_each_sender_wins():
    """The report path already works this way: a snapshot, not a history."""
    older = protocol.envelope(protocol.HEARTBEAT, {"n": 1}, sender=AGENT)
    older["sent_utc"] = "2026-09-22T10:00:00Z"
    newer = protocol.envelope(protocol.HEARTBEAT, {"n": 2}, sender=AGENT)
    newer["sent_utc"] = "2026-09-22T11:00:00Z"
    other = protocol.envelope(protocol.HEARTBEAT, {"n": 3}, sender="OTHER")
    other["sent_utc"] = "2026-09-22T09:00:00Z"

    latest = protocol.latest_by_agent([newer, older, other])

    assert latest[AGENT]["heartbeat"]["n"] == 2
    assert latest["OTHER"]["heartbeat"]["n"] == 3


def test_a_damaged_job_can_still_be_logged():
    """Diagnostics must not need a valid document; they usually run *because*
    the document is not valid."""
    message = a_job()
    del message["job"]["params"]

    job_id, kind, vm = protocol.describe_job(message)
    assert (job_id, kind, vm) == ("7f3c1a2b4d5e4f60", CAPTURE, "?")


def test_the_protocol_module_imports_without_the_manager_half():
    """The agent has to import this beside digest, holes and schedulemath.

    If it ever grows a database or a network client, the agent can no longer
    validate what it is asked to do — and a contract one side cannot check is a
    promise, not a contract.
    """
    import subprocess
    import sys

    code = (
        "import sys; import vmbackup.protocol as p; "
        "heavy = [n for n in ('yaml', 'vmbackup.config', 'vmbackup.db', 'vmbackup.jobs', "
        "'vmbackup.api', 'fastapi', 'pyVmomi', 'requests') if n in sys.modules]; "
        "assert not heavy, heavy; "
        "assert p.PROTOCOL_VERSION == 1"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)

    assert result.returncode == 0, result.stderr


def test_cleanup_names_no_vm_and_its_actions_are_closed():
    def problem(**params):
        return protocol.job_problem(protocol.build_job(
            job_id="abc12345", agent=AGENT, kind=protocol.CLEANUP, params=params, manager=MANAGER))

    assert problem(action="scan") is None
    assert "must be one of scan, quarantine, purge" in problem(action="delete")
    assert "names the datastore and the folder" in problem(action="quarantine", folder="old-vm")
    assert "confirmed by repeating the folder" in problem(action="quarantine", datastore="ds", folder="old-vm")
    assert problem(action="quarantine", datastore="ds", folder="old-vm", confirm="old-vm") is None
    assert "names the quarantine entry" in problem(action="purge", confirm="x")
    assert problem(action="purge", id="1", confirm="[ds] .vmbackup-quarantine/x/old-vm") is None
    with pytest.raises(ValueError, match="does not take vm"):
        problem(action="scan", vm="x")


def test_a_verdicts_list_names_no_vm_and_says_only_what_a_desk_can():
    """G3 phase 2: the desks' scan verdicts for an agent's runs. About all of its
    runs, so no VM; and nothing but machine and run names and the four verdicts."""
    good = {"runs": {"game01.lab_": {"20261014T060626Z": "clean", "20261013T061855Z": "incomplete"},
                     "linux-hv01": {"20261013T230130Z-abc752d0": "infected"}},
            "boot_checked": True}
    message = protocol.build_job(job_id="abc12345", agent=AGENT, kind=protocol.VERDICTS,
                                 params=good, manager=MANAGER)
    assert protocol.job_problem(message) is None
    assert "vm" not in message["job"]["params"]
    for bad, why in (
        ({"runs": {"../etc": {}}, "boot_checked": True}, "machine name"),
        ({"runs": {"vm": {"a/b": "clean"}}, "boot_checked": True}, "run name"),
        ({"runs": {"vm": {"r1": "fine"}}, "boot_checked": True}, "not a verdict"),
        ({"runs": {"vm": ["r1"]}, "boot_checked": True}, "map to verdicts"),
        ({"runs": {}, "boot_checked": "yes"}, "true or false"),
    ):
        assert why in protocol.verdicts_problem(bad), why
        with pytest.raises(ValueError):
            protocol.build_job(job_id="abc12345", agent=AGENT, kind=protocol.VERDICTS,
                               params=bad, manager=MANAGER)


def test_a_captures_retention_is_a_policy_or_null():
    def problem(value):
        message = protocol.build_job(job_id="abc12345", agent=AGENT, kind=protocol.CAPTURE,
                                     params={"vm": "x", "retention": value}, manager=MANAGER)
        return protocol.job_problem(message)

    assert problem(None) is None and problem({"keep": 1}) is None
    for bad in ({"keep": 0}, {"keep": 2, "weekly": -1}, {"keep": 2, "yearly": 1}, "2", [2]):
        assert "retention" in (problem(bad) or ""), bad


def test_a_captures_trigger_is_schedule_or_hand():
    def problem(value):
        return protocol.job_problem(protocol.build_job(
            job_id="abc12345", agent=AGENT, kind=protocol.CAPTURE,
            params={"vm": "x", "trigger": value}, manager=MANAGER))

    assert problem("schedule") is None and problem("hand") is None
    assert "trigger" in (problem("cron") or "")


def test_a_cbt_reset_is_a_yes_or_no_on_a_full():
    def problem(**params):
        return protocol.job_problem(protocol.build_job(
            job_id="abc12345", agent=AGENT, kind=protocol.CAPTURE,
            params={"vm": "x", **params}, manager=MANAGER))

    assert problem(cbt_reset=True) is None and problem(cbt_reset=True, backup_type="full") is None
    assert problem(cbt_reset=False, backup_type="incremental") is None
    assert "true or false" in (problem(cbt_reset="yes") or "")
    assert "must be a full" in (problem(cbt_reset=True, backup_type="incremental") or "")


def test_a_rename_needs_a_different_new_name_and_the_recorded_id():
    """The agent moves a VM's backups to its new name only with both."""
    def problem(**params):
        message = {"version": 1, "kind": "job", "from": MANAGER, "sent_utc": "2026-10-21T19:00:00Z",
                   "job": {"id": "abc12345", "agent": AGENT, "kind": protocol.RENAME,
                           "params": params, "created_utc": "2026-10-21T19:00:00Z",
                           "idempotency_key": "abc12345"}}
        return protocol.rename_problem(message["job"]["params"])

    assert problem(vm="w11", new_name="w11-office", vm_id="vm-6005") is None
    assert "new_name" in problem(vm="w11", vm_id="vm-6005")
    assert "already has" in problem(vm="w11", new_name="w11", vm_id="vm-6005")
    assert "surrounding" in problem(vm="w11", new_name=" w11b", vm_id="vm-6005")
    assert "printable" in problem(vm="w11", new_name="w11\nb", vm_id="vm-6005")
    assert "vm_id" in problem(vm="w11", new_name="w11b")
    built = protocol.build_job(job_id="abc12345", agent=AGENT, kind=protocol.RENAME,
                               params={"vm": "w11", "new_name": "w11b", "vm_id": "vm-6005"},
                               manager=MANAGER)
    assert protocol.job_problem(built) is None


def test_a_survey_names_no_vm_and_its_snapshot_flag_is_a_boolean():
    ok = protocol.build_job(job_id="abc12345", agent=AGENT, kind=protocol.SURVEY, params={}, manager=MANAGER)
    assert protocol.job_problem(ok) is None
    bad = protocol.build_job(job_id="abc12345", agent=AGENT, kind=protocol.SURVEY,
                             params={"snapshot": "yes"}, manager=MANAGER)
    assert "true or false" in (protocol.job_problem(bad) or "")


def test_a_storage_job_answers_to_the_same_identity_checks_as_every_kind():
    """Review 2026-12-03: storage returned straight from its own check, so a storage
    job whose idempotency key was not its id, or whose created_utc was no stamp,
    was queued - the one kind that re-homes the repository skipped the contract."""
    for kind in protocol.JOB_KINDS:
        good = protocol.build_job(job_id="7f3c1a2b4d5e4f60", agent=AGENT, kind=kind,
                                  params=a_usable_params(kind), manager=MANAGER)
        assert protocol.job_problem(good, agent=AGENT) is None, kind
        renamed = copy.deepcopy(good)
        renamed["job"]["idempotency_key"] = "something-else"
        assert "idempotency key" in (protocol.job_problem(renamed, agent=AGENT) or ""), kind
        stamped = copy.deepcopy(good)
        stamped["job"]["created_utc"] = "yesterday"
        assert "created_utc" in (protocol.job_problem(stamped, agent=AGENT) or ""), kind


def test_params_of_the_wrong_type_are_refused_not_raised():
    """Review 2026-12-03: the forbidden-key check ran `in` on params before params was
    known to be an object, so a number raised TypeError instead of a refusal."""
    for params in (5, True, 1.5, "command", ["command"]):
        message = a_job()
        message["job"]["params"] = params
        problem = protocol.job_problem(message, agent=AGENT)
        assert problem and "'params' must be an object" in problem, (params, problem)
