"""The walking skeleton of the manager/agent split.

The manager half is `vmbackup.dispatch`; the agent half is `deploy/agent/site-jobs.py`.
Between them they have to hold four properties, and every test here is one of
them:

* **a job is an intent, never a command** — it travels on stdin, never in an
  argv, and the remote command is named explicitly so a misconfigured key runs
  the right program with the wrong input rather than a login shell reading JSON;
* **delivery is confirmed** — the agent answers with an acceptance document, so
  "did it arrive" is a fact and not a lease-shaped inference;
* **the ledger is written before the work**, which is what makes at-least-once
  delivery safe: a re-delivery is a no-op, not a second capture;
* **a refusal is a refusal** — a job for another agent, an unknown kind, or
  anything command-shaped is declined with a reason, and the manager records
  that it was asked rather than forgetting.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from vmbackup.config import SiteConfig
from vmbackup.db import Database
from vmbackup.dispatch import (
    DispatchError,
    RECEIVE_COMMAND,
    RESULTS_COMMAND,
    collect_results,
    deliver,
    dispatch,
    parse_results,
    record_results,
    retry_pending,
    ssh_argv,
)
from vmbackup.protocol import (
    JOB,
    JOB_QUEUED,
    PROTOCOL_VERSION,
    envelope,
    message_problem,
)

AGENT_DIR = Path(__file__).resolve().parent.parent.parent / "deploy" / "agent"
AGENT = "ACME-DESK"
MANAGER = "vmbackup.lab"


@pytest.fixture(scope="module")
def jobs_script():
    spec = importlib.util.spec_from_file_location("vmbackup_site_jobs", AGENT_DIR / "site-jobs.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def a_site(**overrides) -> SiteConfig:
    values = {
        "name": AGENT, "host": "203.0.113.198", "user": "admin",
        "id_file": "/etc/vmbackup/site-fetch.key", "port": 22, "timeout_seconds": 30,
    }
    values.update(overrides)
    return SiteConfig(**values)


class Completed:
    def __init__(self, stdout: bytes = b"", stderr: bytes = b"", returncode: int = 0):
        self.stdout, self.stderr, self.returncode = stdout, stderr, returncode


def fake_run(stdout: bytes = b"", stderr: bytes = b"", returncode: int = 0):
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return Completed(stdout, stderr, returncode)

    run.calls = calls
    return run


def an_ack(job: str = "7f3c1a2b4d5e4f60") -> Completed:
    return Completed(stdout=json.dumps(
        {"protocol": 1, "accepted": True, "job": job, "agent": AGENT,
         "queued_utc": "2026-09-22T20:06:56Z"}).encode())


# ---------------------------------------------------------------------------
# the transport: stdin, a named command, and an answer
# ---------------------------------------------------------------------------


def test_dispatch_uses_its_own_key_not_the_report_key():
    """Two credentials, two forced commands, either revocable alone.

    The report key is pinned to `cat`ing one file. Widening it to include writing
    jobs would mean one credential that both reads and writes.
    """
    site = a_site(dispatch_id_file="/etc/vmbackup/dispatch.key",
                  id_file="/etc/vmbackup/site-fetch.key")

    assert "/etc/vmbackup/dispatch.key" in ssh_argv(site, RECEIVE_COMMAND)
    assert "/etc/vmbackup/site-fetch.key" not in ssh_argv(site, RECEIVE_COMMAND)


def test_the_forced_command_wrapper_allows_two_verbs_and_compares_them():
    """`SSH_ORIGINAL_COMMAND` is compared, never evaluated: that is the
    difference between a credential that can ask for two things and one that can
    ask for anything."""
    wrapper = (AGENT_DIR / "vmbackup-agent-jobs-forced").read_text(encoding="utf-8")

    assert "vmbackup-agent-receive-job" in wrapper
    assert "vmbackup-agent-report-results" in wrapper
    assert "case " in wrapper and "exec " in wrapper
    for dangerous in ("eval ", "sh -c", "bash -c", 'echo "$SSH_ORIGINAL_COMMAND"'):
        assert dangerous not in wrapper, dangerous


def test_the_job_never_appears_on_a_command_line():
    """A job on argv would make the remote command *about* the job. On stdin it
    can only ever be input to a program that validates it."""
    site = a_site()
    argv = ssh_argv(site, RECEIVE_COMMAND)

    assert argv[-1] == RECEIVE_COMMAND
    assert "{" not in " ".join(argv), "no part of a document belongs in argv"
    assert argv[0] == "ssh"
    options = [argv[i + 1] for i, part in enumerate(argv) if part == "-o"]
    assert "BatchMode=yes" in options
    assert "IdentitiesOnly=yes" in options
    assert "StrictHostKeyChecking=yes" in options


def test_the_remote_command_is_named_even_though_a_forced_command_will_ignore_it():
    """If the key is ever installed without its forced command, ssh would open a
    login shell and read the document from stdin as shell input."""
    argv = ssh_argv(a_site(), RECEIVE_COMMAND)

    assert argv[-2] == f"{a_site().user}@{a_site().host}"
    assert argv[-1].startswith("vmbackup-agent-")


def test_the_document_goes_on_stdin_and_the_answer_comes_back():
    run = fake_run(stdout=an_ack().stdout)
    message = envelope(JOB, {"id": "7f3c1a2b4d5e4f60"}, sender=MANAGER)

    ack = deliver(a_site(), message, run=run)

    argv, kwargs = run.calls[0]
    assert kwargs["input"] == json.dumps(message).encode("utf-8")
    assert ack["accepted"] is True


def test_a_refused_job_carries_the_agent_s_reason():
    """The manager must be able to say *why* nothing happened."""
    run = fake_run(stdout=json.dumps(
        {"accepted": False, "reason": "the job is for 'OTHER', and this is 'ACME-DESK'"}).encode(),
        returncode=1)

    with pytest.raises(DispatchError) as exc:
        deliver(a_site(), envelope(JOB, {"id": "x"}, sender=MANAGER), run=run)

    assert "refused the job" in exc.value.message
    assert "for 'OTHER'" in exc.value.message


def test_an_answer_that_is_not_an_acceptance_is_an_error():
    """"The call returned" is still not "the job landed"."""
    run = fake_run(stdout=b"nothing to see here\n")

    with pytest.raises(DispatchError) as exc:
        deliver(a_site(), envelope(JOB, {"id": "x"}, sender=MANAGER), run=run)

    assert "no acceptance" in exc.value.message


def test_results_are_read_one_document_per_line_and_a_bad_line_costs_one_result():
    good = json.dumps(envelope("result", {"job": "a", "state": "success"}, sender=AGENT))
    text = "\n".join([good, "{ truncated", "", good.replace('"a"', '"b"')])

    results = parse_results(text)

    assert len(results) == 3
    assert sum(1 for r in results if "unreadable" in r) == 1
    assert [r["result"]["job"] for r in results if "result" in r] == ["a", "b"]


def test_collecting_results_uses_the_second_forced_command():
    run = fake_run(stdout=(json.dumps(
        envelope("result", {"job": "a", "state": "success"}, sender=AGENT)) + "\n").encode())

    results = collect_results(a_site(), run=run)

    assert run.calls[0][0][-1] == RESULTS_COMMAND
    assert results[0]["result"]["job"] == "a"


def test_a_failed_collection_is_not_an_empty_one():
    """Reporting nothing and failing to report are different facts."""
    run = fake_run(stderr=b"Permission denied (publickey).\n", returncode=255)

    with pytest.raises(DispatchError) as exc:
        collect_results(a_site(), run=run)

    assert "Permission denied" in exc.value.message


# ---------------------------------------------------------------------------
# the manager's record
# ---------------------------------------------------------------------------


def a_database(config_path: Path) -> Database:
    return Database(str(config_path.parent / "dispatch.db"))


def test_the_job_is_recorded_before_it_is_sent(config_path: Path):
    """A crash between the two must leave a row saying a job may exist.

    That is the safe direction to be wrong in: the agent's ledger makes a
    re-delivery a no-op, while an unrecorded job is one nobody can chase.
    """
    database = a_database(config_path)
    try:
        with pytest.raises(DispatchError):
            dispatch(database, a_site(), kind="verify", vm="linux-hv01",
                     run=fake_run(stderr=b"no route to host\n", returncode=255))

        rows = database.list_dispatches()
        assert len(rows) == 1, "the job that could not be delivered was forgotten"
        assert rows[0]["state"] == JOB_QUEUED, "and it is not called a failure"
        assert "no route" in rows[0]["error"]
        assert json.loads(rows[0]["payload"])["kind"] == JOB
    finally:
        database.close()


def test_a_delivered_job_is_offered_not_running(config_path: Path):
    """`offered` is what the manager knows: the agent accepted it. What the agent
    is doing with it is the agent's news to send."""
    database = a_database(config_path)
    try:
        sent = dispatch(database, a_site(), kind="verify", vm="linux-hv01",
                        run=fake_run(stdout=an_ack(job="ignored").stdout))
        row = database.get_dispatch(sent["job"])

        assert row["state"] == "offered"
        assert row["delivered_utc"]
        assert row["attempts"] == 1
    finally:
        database.close()


def test_a_manager_side_mistake_never_reaches_the_network(config_path: Path):
    database = a_database(config_path)
    try:
        run = fake_run()
        with pytest.raises(DispatchError) as exc:
            dispatch(database, a_site(), kind="sudo-everything", vm="x", run=run)

        assert "not a job this manager can send" in exc.value.message
        assert run.calls == [], "an invalid job was sent anyway"
        assert database.list_dispatches() == []
    finally:
        database.close()


def test_results_are_stored_only_against_jobs_this_manager_asked_for(config_path: Path):
    """An unmatched result is counted and left alone, never attached to something
    that looks plausible."""
    database = a_database(config_path)
    try:
        sent = dispatch(database, a_site(), kind="verify", vm="linux-hv01",
                        run=fake_run(stdout=an_ack(job="ignored").stdout))
        job_id = sent["job"]

        results = [
            envelope("result", {"job": job_id, "state": "success",
                                "evidence": "digest matches", "finished_utc": "2026-09-22T21:00:00Z"},
                     sender=AGENT),
            envelope("result", {"job": "never-asked-for", "state": "success"}, sender=AGENT),
            envelope("result", {"job": job_id, "state": "success"}, sender="SOMEBODY-ELSE"),
            {"kind": "result", "from": AGENT, "result": "not an object"},
        ]

        counts = record_results(database, a_site(), results)
        row = database.get_dispatch(job_id)

        assert counts == {"stored": 1, "repeat": 0, "progress": 0,
                          "stale_progress": 0, "unmatched": 1, "unreadable": 1,
                          "foreign": 1}
        assert row["state"] == "success"
        assert row["evidence"] == "digest matches"
    finally:
        database.close()


def test_a_result_for_another_agent_is_never_credited_here(config_path: Path):
    """`from` is checked, the same way a report claiming another site's name is
    refused. A result that arrives under the wrong name is somebody's bug, and
    crediting it would hide which one."""
    database = a_database(config_path)
    try:
        sent = dispatch(database, a_site(), kind="verify", vm="linux-hv01",
                        run=fake_run(stdout=an_ack(job="ignored").stdout))
        counts = record_results(database, a_site(), [
            envelope("result", {"job": sent["job"], "state": "success"}, sender="OTHER"),
        ])

        assert counts["foreign"] == 1
        assert database.get_dispatch(sent["job"])["state"] == "offered", (
            "the job is still only offered; another agent's word does not settle it"
        )
    finally:
        database.close()


# ---------------------------------------------------------------------------
# the agent: receive
# ---------------------------------------------------------------------------


def a_job_message(**overrides) -> dict:
    from vmbackup.protocol import build_job

    return build_job(
        job_id=overrides.pop("job_id", "7f3c1a2b4d5e4f60"),
        agent=overrides.pop("agent", AGENT),
        kind=overrides.pop("kind", "verify"),
        params=overrides.pop("params", {"vm": "linux-hv01"}),
        manager=MANAGER,
        **overrides,
    )


def received(jobs_script, tmp_path, message, *, agent: str = AGENT):
    """Run the receive command the way ssh will: a document on stdin."""
    import io

    out = io.StringIO()
    import contextlib

    with contextlib.redirect_stdout(out):
        code = jobs_script.receive(io.BytesIO(json.dumps(message).encode()),
                                   tmp_path / "jobs", agent=agent)
    return code, json.loads(out.getvalue().strip())


def test_a_valid_job_is_queued_and_acknowledged(jobs_script, tmp_path):
    code, ack = received(jobs_script, tmp_path, a_job_message())

    assert code == 0 and ack["accepted"] is True
    assert ack["job"] == "7f3c1a2b4d5e4f60"
    queued = tmp_path / "jobs" / "7f3c1a2b4d5e4f60.json"
    assert queued.is_file(), "the job was accepted but not written"
    assert not list((tmp_path / "jobs").glob("*.part")), "a half-written job was left behind"


@pytest.mark.parametrize("mutate,expected", [
    (lambda m: m["job"].update(agent="SOMEWHERE-ELSE"), "for 'SOMEWHERE-ELSE'"),
    (lambda m: m["job"].update(kind="teleport"), "unknown job kind"),
    (lambda m: m["job"]["params"].update(keep=3), "does not take keep"),
    (lambda m: m["job"].update(command="rm -rf /"), "not a remote shell"),
    (lambda m: m.update(protocol=PROTOCOL_VERSION + 1), "protocol"),
])
def test_a_job_this_agent_will_not_do_is_refused_out_loud(jobs_script, tmp_path, mutate, expected):
    message = a_job_message()
    mutate(message)

    code, ack = received(jobs_script, tmp_path, message)

    assert code == 1 and ack["accepted"] is False
    assert expected in ack["reason"], ack
    assert not list((tmp_path / "jobs").glob("*.json")), "a refused job was queued anyway"


def test_a_document_that_is_not_json_is_refused_without_a_traceback(jobs_script, tmp_path):
    import contextlib
    import io

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = jobs_script.receive(io.BytesIO(b"{ not json"), tmp_path / "jobs", agent=AGENT)

    assert code == 1
    assert "not JSON" in json.loads(out.getvalue())["reason"]


def test_the_same_job_twice_is_the_same_job(jobs_script, tmp_path):
    """What makes at-least-once delivery safe."""
    message = a_job_message()
    received(jobs_script, tmp_path, message)

    code, ack = received(jobs_script, tmp_path, message)

    assert code == 0 and ack["accepted"] is True and ack["duplicate"] is True


def test_a_different_job_under_the_same_id_is_refused(jobs_script, tmp_path):
    """Not a retry, and guessing which one was meant is how a machine does
    something nobody asked for."""
    received(jobs_script, tmp_path, a_job_message())
    other = a_job_message(params={"vm": "SOMETHING-ELSE"})

    code, ack = received(jobs_script, tmp_path, other)

    assert code == 1
    assert "different job" in ack["reason"]


# ---------------------------------------------------------------------------
# the agent: run
# ---------------------------------------------------------------------------


def run_args(tmp_path, **overrides):
    values = {"state": str(tmp_path), "root": str(tmp_path / "repo"),
              "agent": AGENT, "limit": 200}
    values.update(overrides)
    return type("args", (), values)


def test_the_ledger_is_written_before_the_work_starts(jobs_script, tmp_path, monkeypatch):
    """The property the whole delivery model rests on.

    If the process dies after this write, the manager sees a job that may have
    started; if the write came after the work, it would see nothing and the work
    would be done twice.
    """
    received(jobs_script, tmp_path, a_job_message())
    seen = {}

    def spy(job, args, progress=None):
        ledger = jobs_script.read_ledger(tmp_path / "agent-jobs.json")
        seen.update(ledger.get(str(job["id"])) or {})
        return {"state": "success", "evidence": "spied", "detail": "", "metrics": {}}

    monkeypatch.setattr(jobs_script, "execute", spy)

    jobs_script.run_once(run_args(tmp_path))

    assert seen.get("state") == "running", "the ledger was not written before executing"
    assert seen.get("kind") == "verify"


def test_a_job_whose_runner_died_is_settled_not_run_again(jobs_script, tmp_path, monkeypatch):
    """Review 2026-12-03: the ledger said "running" but nothing read it back, so a job
    whose runner crashed, was killed or timed out started again on every tick - a
    second restore, a repeated purge - for ever."""
    received(jobs_script, tmp_path, a_job_message())
    calls = []

    def dies(job, args, progress=None):
        calls.append(job["id"])
        raise RuntimeError("the runner was killed")

    monkeypatch.setattr(jobs_script, "execute", dies)
    with pytest.raises(RuntimeError):
        jobs_script.run_once(run_args(tmp_path))

    written = jobs_script.run_once(run_args(tmp_path))
    written += jobs_script.run_once(run_args(tmp_path))

    assert calls == ["7f3c1a2b4d5e4f60"], "the interrupted job was started again"
    assert [r["state"] for r in written] == ["failed"]
    assert written[0]["metrics"]["stage"] == "interrupted" and "interrupted" in written[0]["detail"]
    ledger = jobs_script.read_ledger(tmp_path / "agent-jobs.json")
    assert ledger["7f3c1a2b4d5e4f60"]["state"] == "settled"


def test_an_interrupted_capture_gets_one_more_run_and_no_more(jobs_script, tmp_path, monkeypatch):
    """A capture cut off by a restart is the night's backup, and the manager re-sends
    a failed capture only when the machine was unreachable - so the agent gives it
    one more run, and settles it failed if that one is interrupted too."""
    received(jobs_script, tmp_path, a_job_message(kind="capture"))
    calls = []

    def dies(job, args, progress=None):
        calls.append(job["id"])
        raise RuntimeError("the runner was killed")

    monkeypatch.setattr(jobs_script, "execute", dies)
    for _ in range(2):
        with pytest.raises(RuntimeError):
            jobs_script.run_once(run_args(tmp_path))
    assert jobs_script.read_ledger(tmp_path / "agent-jobs.json")["7f3c1a2b4d5e4f60"]["attempt"] == 2

    written = jobs_script.run_once(run_args(tmp_path))

    assert calls == ["7f3c1a2b4d5e4f60"] * 2
    assert [r["state"] for r in written] == ["failed"] and "last attempt" in written[0]["detail"]

    # Interrupted once and then finished: the second run's answer is the job's.
    other = tmp_path / "other"
    received(jobs_script, other, a_job_message(kind="capture"))
    monkeypatch.setattr(jobs_script, "execute", dies)
    with pytest.raises(RuntimeError):
        jobs_script.run_once(run_args(other))
    monkeypatch.setattr(jobs_script, "execute",
                        lambda job, args, progress=None: {"state": "success", "evidence": "run-2",
                                                           "detail": "", "metrics": {}})
    assert [r["state"] for r in jobs_script.run_once(run_args(other))] == ["success"]

def test_a_second_run_of_the_queue_leaves_it_to_the_first(jobs_script, tmp_path, monkeypatch):
    """With the run lock held, a job marked running is the other runner's, live."""
    import fcntl

    received(jobs_script, tmp_path, a_job_message())
    monkeypatch.setattr(jobs_script, "execute", lambda *a, **k: pytest.fail("ran beside a live runner"))
    with open(tmp_path / jobs_script.RUN_LOCK, "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert jobs_script.run_once(run_args(tmp_path)) == []

def test_a_settled_job_is_not_run_a_second_time(jobs_script, tmp_path, monkeypatch):
    """The re-delivery case, which is the reason this is safe at all."""
    received(jobs_script, tmp_path, a_job_message())
    calls = []

    def counting(job, args, progress=None):
        calls.append(job["id"])
        return {"state": "success", "evidence": "done once", "detail": "", "metrics": {}}

    monkeypatch.setattr(jobs_script, "execute", counting)
    jobs_script.run_once(run_args(tmp_path))

    # The same document arrives again, as a retry or a re-read of the spool.
    received(jobs_script, tmp_path, a_job_message())
    jobs_script.run_once(run_args(tmp_path))

    assert calls == ["7f3c1a2b4d5e4f60"], "the job was executed twice"


def test_a_result_is_written_in_a_shape_the_manager_can_read(jobs_script, tmp_path, monkeypatch):
    """The two halves are tested against each other, not against a fixture."""
    received(jobs_script, tmp_path, a_job_message())
    monkeypatch.setattr(jobs_script, "execute", lambda job, args, progress=None: {
        "state": "success", "evidence": "digest matches", "detail": "re-read 36 runs",
        "metrics": {"seconds": 24.0}})

    jobs_script.run_once(run_args(tmp_path))

    text = (tmp_path / "results" / "7f3c1a2b4d5e4f60.json").read_text()
    document = json.loads(text)
    assert message_problem(document) is None
    assert document["kind"] == "result"
    assert document["from"] == AGENT
    assert document["result"]["state"] == "success"
    assert document["result"]["job"] == "7f3c1a2b4d5e4f60"

    # ...and the manager's own reader accepts it as a result for that job.
    database = Database(str(tmp_path / "manager.db"))
    try:
        database.record_dispatch(job_id="7f3c1a2b4d5e4f60", agent=AGENT, kind="verify",
                                 vm="linux-hv01", created_utc="2026-09-22T20:00:00Z",
                                 payload="{}")
        counts = record_results(database, a_site(), [document])
        assert counts["stored"] == 1
        assert database.get_dispatch("7f3c1a2b4d5e4f60")["state"] == "success"
    finally:
        database.close()


def test_a_kind_this_agent_does_not_implement_says_so(jobs_script, tmp_path):
    """Silence would leave the manager waiting for an answer that is never
    coming; a failure it can read is a fact it can act on.

    `prune` is the example now that `capture` is implemented for kvm: the build's
    set is exactly what the job runner can execute, so the kind that is still only
    a timer's job is the one that answers "I cannot do that".
    """
    from vmbackup.protocol import build_job
    message = build_job(job_id="1122334455667788", agent=AGENT, kind="prune",
                        params={"vm": "linux-hv01"}, manager=MANAGER)
    received(jobs_script, tmp_path, message)

    written = jobs_script.run_once(run_args(tmp_path))

    assert written[0]["state"] == "failed"
    assert "does not implement 'prune'" in written[0]["detail"]


def test_a_job_file_that_cannot_be_read_is_filed_aside_not_retried_for_ever(jobs_script, tmp_path):
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir(parents=True)
    (jobs_dir / "broken.json").write_text("{ truncated", encoding="utf-8")

    written = jobs_script.run_once(run_args(tmp_path))

    assert written == []
    assert (jobs_dir / "bad" / "broken.json").is_file()


def test_the_verify_job_actually_hands_the_recorded_map_to_the_digest(
    jobs_script, tmp_path, monkeypatch
):
    """The bug that made every verify read whole images.

    `digest_status_with_map(..., mapping=None)` means *read everything* — that is
    what `verify --no-map` asks for. Omitting the argument looks like "use whatever
    map exists" and is the opposite. Measured on ACME-VMWARE: 585 s and 64 GiB read
    for an image with 34 MiB of data, against 0.5 s with the map.
    """
    from vmbackup import digest, holes, verify

    run = tmp_path / "repo" / "repository" / "linux-hv01" / "20260922T200832Z"
    run.mkdir(parents=True)
    image = run / "linux-hv01-scsi0-0.raw"
    image.write_bytes(b"x" * 65536)
    recorded = digest.sparse_digest(str(image))
    (run / "manifest.json").write_text(json.dumps({
        "vm": "linux-hv01", "sha256": recorded, "hash_kind": "sparse-v1",
        "created_utc": "2026-09-22T20:08:32Z",
        "disks": [{"key": "scsi0-0", "image": image.name}]}) + "\n", encoding="utf-8")

    sentinel = object()
    seen = {}

    def fake_with_map(path, expected, kind, **kwargs):
        seen["mapping"] = kwargs.get("mapping", sentinel)
        seen["kind"] = kind
        return verify.STATUS_OK, recorded, ""

    monkeypatch.setattr(verify, "digest_status_with_map", fake_with_map)
    monkeypatch.setattr(holes, "load_map", lambda path, **kwargs: "the-recorded-map")

    args = run_args(tmp_path, root=str(tmp_path / "repo"))
    result = jobs_script.verify_image("linux-hv01", {}, args)

    assert result["state"] == "success"
    assert seen["mapping"] == "the-recorded-map", (
        "the map must be passed explicitly: omitting it means 'read the whole image'"
    )
    assert seen["kind"] == "sparse-v1", "and the algorithm the manifest records"


def test_verify_re_reads_the_image_and_compares_it_with_the_manifest(jobs_script, tmp_path):
    """The job that makes the split worth having: the manager cannot see these
    bytes, so it asks the machine that holds them to prove they are unchanged."""
    from vmbackup import digest

    run = tmp_path / "repo" / "repository" / "linux-hv01" / "20260922T200832Z-abc123"
    run.mkdir(parents=True)
    image = run / "linux-hv01-scsi0-0.raw"
    image.write_bytes(b"x" * 65536)
    recorded = digest.sparse_digest(str(image))
    (run / "manifest.json").write_text(json.dumps({
        "vm": "linux-hv01", "sha256": recorded, "created_utc": "2026-09-22T20:08:32Z",
        "disks": [{"key": "scsi0-0", "format": "vhdx", "image": image.name}]}) + "\n",
        encoding="utf-8")
    args = run_args(tmp_path, root=str(tmp_path / "repo"))

    good = jobs_script.verify_image("linux-hv01", {}, args)
    assert good["state"] == "success"
    assert "matches the manifest" in good["evidence"]
    assert good["metrics"]["run"] == "20260922T200832Z-abc123"

    # One byte changed is a failed verification, not an inconclusive one.
    image.write_bytes(b"y" + b"x" * 65535)
    bad = jobs_script.verify_image("linux-hv01", {}, args)
    assert bad["state"] == "failed"
    # The sentence is verify's own, from the one definition of this comparison
    # (verify.digest_status_with_map), rather than a second wording written here.
    assert "do not match the digest recorded" in bad["evidence"]
    assert "b9baf6f65a1e24ca" in bad["evidence"], "and it names what was expected"


def test_verify_of_a_vm_this_agent_does_not_hold_is_a_clear_failure(jobs_script, tmp_path):
    result = jobs_script.verify_image("nosuchvm", {}, run_args(tmp_path))

    assert result["state"] == "failed"
    assert "no run of 'nosuchvm'" in result["detail"]


def test_the_results_command_prints_what_the_manager_reads(jobs_script, tmp_path, capsys):
    received(jobs_script, tmp_path, a_job_message())
    jobs_script.run_once(run_args(tmp_path, root=str(tmp_path / "empty")))

    jobs_script.report_results(tmp_path / "results")

    line = capsys.readouterr().out.strip()
    documents = parse_results(line)
    # Progress and the result arrive on one stream, in the order they happened:
    # the manager routes them by kind, and an agent that only ever produced a
    # result would leave a long job invisible while it ran.
    kinds = [document.get("kind") for document in documents]
    assert kinds[0] == "progress", kinds
    assert kinds[-1] == "result", kinds
    assert all(kind in ("progress", "result") for kind in kinds), kinds
    # The claim is the first thing the manager hears, so a queued job and one
    # being worked on are distinguishable.
    assert documents[0]["progress"]["state"] == "claimed"
    assert documents[0]["progress"]["job"] == "7f3c1a2b4d5e4f60"
    result = [d for d in documents if d["kind"] == "result"][0]
    assert result["result"]["job"] == "7f3c1a2b4d5e4f60"


def test_the_agent_takes_its_name_from_the_configuration_it_was_given(tmp_path):
    """Two names for one agent is how a job is addressed to somebody who does
    not exist."""
    config = tmp_path / "site.yaml"
    config.write_text('site: "ACME-DESK"\nschedules: {}\n', encoding="utf-8")

    assert _name(config, "") == "ACME-DESK"
    assert _name(config, "OVERRIDE") == "OVERRIDE"
    assert _name(tmp_path / "absent.yaml", "") not in ("", None)


def test_a_malformed_site_config_declares_nothing_instead_of_crashing(jobs_script, tmp_path, capsys):
    """Review 2026-12-03: only OSError was caught, so one bad hand edit of site.yaml
    raised in main() before any command - receive, results and the mount guard
    all stopped, and no storage job could be delivered to put it right."""
    import os

    config = tmp_path / "site.yaml"
    config.write_text('site: "ACME-DESK\nstorage: [unclosed\n', encoding="utf-8")
    assert jobs_script.read_site_config(config) == {}
    assert jobs_script.agent_name(config) == os.uname().nodename
    assert not jobs_script.storage_declaration(config).get("mount")
    said = capsys.readouterr()
    assert (said.err + said.out).count("is not valid YAML") == 1, "said once, not on every read"
    config.write_bytes(b"site: \xff\xfe\n")
    assert jobs_script.read_site_config(config) == {}

def _name(config: Path, override: str) -> str:
    spec = importlib.util.spec_from_file_location("vmbackup_site_jobs_name", AGENT_DIR / "site-jobs.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.agent_name(config, override)


def test_the_agent_takes_its_repository_root_from_the_declaration(jobs_script, tmp_path):
    """The location is declared once, in the site config — not guessed by a constant.

    ACME-VMWARE's first dispatched verify answered "no run of 'TEST-IMAGE-VMWARE'
    is stored here" while the image sat in its own repository: the runner had no
    ``--root`` on its command line and fell back to a built-in default. The site
    config already says where the repository is, and the report and the intake
    both read it from there; the runner is a third reader of the same sentence.
    """
    config = tmp_path / "site.yaml"
    config.write_text(
        'site: "ACME-VMWARE"\n'
        "storage:\n"
        '  nas: "10.20.30.2:/lab_storage"\n'
        '  mount: "/mnt/backup"\n'
        '  root: "/mnt/backup/agents/vmware-agent"\n',
        encoding="utf-8",
    )

    assert jobs_script.repository_root(config, "") == "/mnt/backup/agents/vmware-agent"
    # An explicit --root still wins, for an operator running one job by hand.
    assert jobs_script.repository_root(config, "/explicit") == "/explicit"
    # Nothing declared: the old constant, never the empty string.
    assert jobs_script.repository_root(tmp_path / "absent.yaml", "") == jobs_script.DEFAULT_ROOT
    assert jobs_script.repository_root(tmp_path / "absent.yaml", "") != ""


# ---------------------------------------------------------------------------
# progress: what a job says while it is still running
# ---------------------------------------------------------------------------


def a_progress(job_id: str, *, state: str = "running", detail: str = "read 2.0 GiB",
               percent: int = -1, sender: str = AGENT) -> dict:
    from vmbackup.protocol import build_progress

    return build_progress(job_id=job_id, agent=sender, state=state,
                          detail=detail, percent=percent)


def test_progress_is_recorded_against_a_job_this_manager_sent(config_path: Path):
    """A job in flight is distinguishable from one still sitting in a queue."""
    database = a_database(config_path)
    try:
        sent = dispatch(database, a_site(), kind="verify", vm="linux-hv01",
                        run=fake_run(stdout=an_ack().stdout))
        counts = record_results(database, a_site(), [
            a_progress(sent["job"], state="running", detail="read 2.0 GiB in 1 run(s)"),
        ])
        row = database.get_dispatch(sent["job"])
        assert counts["progress"] == 1 and counts["stored"] == 0
        assert row["state"] == "running"
        assert row["progress"] == "read 2.0 GiB in 1 run(s)"
        assert row["progress_utc"]
        # And the job is not settled: only a result may do that.
        from vmbackup.protocol import job_is_settled

        assert not job_is_settled(row["state"])
    finally:
        database.close()


def test_progress_cannot_settle_a_job():
    """The guard that keeps the reporting direction from deciding work is done.

    A terminal state arriving as progress would settle a job invisibly — it would
    simply look finished — so it is refused where it is written and checked again
    where it is read.
    """
    from vmbackup.protocol import build_progress, progress_problem

    for state in ("success", "failed", "cancelled"):
        with pytest.raises(ValueError):
            build_progress(job_id="j", agent=AGENT, state=state)
        assert progress_problem(
            {"protocol": 1, "kind": "progress", "from": AGENT,
             "progress": {"job": "j", "state": state}}
        )
    # A missing state is the agent saying "still running", not "finished".
    assert progress_problem({"protocol": 1, "kind": "progress", "from": AGENT,
                             "progress": {"job": "j"}}) is None
    assert progress_problem({"protocol": 1, "kind": "progress", "from": AGENT,
                             "progress": {}})


def test_progress_arriving_after_the_result_does_not_reopen_the_job(config_path: Path):
    """The race is real: a note written before the result is read after it."""
    database = a_database(config_path)
    try:
        sent = dispatch(database, a_site(), kind="verify", vm="linux-hv01",
                        run=fake_run(stdout=an_ack().stdout))
        record_results(database, a_site(), [
            envelope("result", {"job": sent["job"], "state": "success",
                                "evidence": "digest matches"}, sender=AGENT),
        ])
        counts = record_results(database, a_site(), [a_progress(sent["job"])])
        row = database.get_dispatch(sent["job"])
        assert row["state"] == "success"
        assert row["evidence"] == "digest matches"
        # Counted, not silently dropped and not treated as an error: the manager
        # won a race, which is worth knowing without being a fault.
        assert counts["stale_progress"] == 1 and counts["progress"] == 0
    finally:
        database.close()


def test_a_progress_note_for_nothing_this_manager_sent_is_not_attached(config_path: Path):
    database = a_database(config_path)
    try:
        counts = record_results(database, a_site(), [
            a_progress("never-asked-for"),
            a_progress("also-not", sender="SOMEBODY-ELSE"),
            {"unreadable": "torn line"},
        ])
        assert counts["unmatched"] == 1
        assert counts["foreign"] == 1
        assert counts["unreadable"] == 1
        assert counts["progress"] == 0
    finally:
        database.close()


# ---------------------------------------------------------------------------
# the retry: re-offering what never arrived
# ---------------------------------------------------------------------------


def test_an_undelivered_job_is_re_offered_and_lands_as_offered(config_path: Path):
    """Re-delivery is safe because the agent's ledger is written before it acts."""
    database = a_database(config_path)
    try:
        with pytest.raises(DispatchError):
            dispatch(database, a_site(), kind="verify", vm="linux-hv01",
                     run=fake_run(stderr=b"Connection refused", returncode=255))
        row = database.list_dispatches()[0]
        assert row["state"] == "queued" and row["attempts"] == 1

        outcomes = retry_pending(database, {AGENT: a_site()},
                                 run=fake_run(stdout=an_ack().stdout))
        assert len(outcomes) == 1 and outcomes[0]["delivered"] is True
        assert outcomes[0]["attempts"] == 2
        row = database.get_dispatch(row["id"])
        assert row["state"] == "offered"
        assert row["error"] is None
    finally:
        database.close()


def test_a_job_that_already_arrived_is_not_offered_again(config_path: Path):
    """Only deliveries that failed are retried: once the agent has it, it is the
    agent's business, however long it takes."""
    database = a_database(config_path)
    try:
        dispatch(database, a_site(), kind="verify", vm="linux-hv01",
                 run=fake_run(stdout=an_ack().stdout))
        runner = fake_run(stdout=an_ack().stdout)
        assert retry_pending(database, {AGENT: a_site()}, run=runner) == []
        assert runner.calls == []
    finally:
        database.close()


def test_the_retry_gives_up_rather_than_offering_forever(config_path: Path):
    """A manager with a broken link must stop, and say so, not retry out of sight.

    The job stays `queued` with its last error, which is the honest state: this
    manager has not managed to hand it over.
    """
    database = a_database(config_path)
    try:
        with pytest.raises(DispatchError):
            dispatch(database, a_site(), kind="verify", vm="linux-hv01",
                     run=fake_run(stderr=b"no route to host", returncode=255))
        job_id = database.list_dispatches()[0]["id"]

        for _ in range(4):
            retry_pending(database, {AGENT: a_site()},
                          run=fake_run(stderr=b"no route to host", returncode=255),
                          max_attempts=3)
        row = database.get_dispatch(job_id)
        assert row["attempts"] == 3
        assert row["state"] == "queued"
        assert "no route to host" in row["error"]
        # And once at the bound, it is left alone rather than sent a fourth time.
        runner = fake_run(stdout=an_ack().stdout)
        assert retry_pending(database, {AGENT: a_site()}, max_attempts=3,
                             run=runner) == []
        assert runner.calls == []
    finally:
        database.close()


def test_a_job_for_an_agent_that_is_no_longer_configured_is_never_sent(config_path: Path):
    """The allow-list is the configuration, and it does not say yes any more.

    This can only happen when the configuration changed after the job was
    recorded, and the answer is to report it rather than to send it to a name the
    manager no longer admits.
    """
    database = a_database(config_path)
    try:
        with pytest.raises(DispatchError):
            dispatch(database, a_site(), kind="verify", vm="linux-hv01",
                     run=fake_run(stderr=b"Connection refused", returncode=255))
        runner = fake_run(stdout=an_ack().stdout)
        outcomes = retry_pending(database, {}, run=runner)
        assert runner.calls == []
        assert outcomes[0]["delivered"] is False
        assert "no longer a configured site" in outcomes[0]["error"]
    finally:
        database.close()


def test_a_result_the_agent_keeps_on_purpose_is_not_reported_as_new(config_path: Path):
    """The same result is read again on every fetch, and must not be counted twice.

    The agent keeps its results deliberately, so a manager that said "recorded" on
    every pass would be printing a thing that did not happen every fifteen
    minutes, which is how a log teaches people to stop reading it.
    """
    database = a_database(config_path)
    try:
        sent = dispatch(database, a_site(), kind="verify", vm="linux-hv01",
                        run=fake_run(stdout=an_ack().stdout))
        document = envelope("result", {"job": sent["job"], "state": "success",
                                       "evidence": "digest matches",
                                       "finished_utc": "2026-09-22T21:00:00Z"},
                            sender=AGENT)
        first = record_results(database, a_site(), [document])
        second = record_results(database, a_site(), [document])
        assert first["stored"] == 1 and first["repeat"] == 0
        assert second["stored"] == 0 and second["repeat"] == 1
        # And the record is untouched by re-reading it.
        row = database.get_dispatch(sent["job"])
        assert row["state"] == "success"
        assert row["evidence"] == "digest matches"
        assert row["finished_utc"] == "2026-09-22T21:00:00Z"
    finally:
        database.close()


def test_a_result_that_differs_from_the_one_recorded_replaces_it(config_path: Path):
    """A job re-run and reported again is new information, not a repeat."""
    database = a_database(config_path)
    try:
        sent = dispatch(database, a_site(), kind="verify", vm="linux-hv01",
                        run=fake_run(stdout=an_ack().stdout))
        record_results(database, a_site(), [
            envelope("result", {"job": sent["job"], "state": "failed",
                                "evidence": "digest does NOT match"},
                     sender=AGENT),
        ])
        counts = record_results(database, a_site(), [
            envelope("result", {"job": sent["job"], "state": "success",
                                "evidence": "digest matches"}, sender=AGENT),
        ])
        assert counts["stored"] == 1 and counts["repeat"] == 0
        assert database.get_dispatch(sent["job"])["state"] == "success"
    finally:
        database.close()


def test_the_fetch_round_retries_and_collects_without_failing_a_fetch(
    config_path: Path, monkeypatch
):
    """The timer's own command carries the job channel, and a broken channel must
    not make a healthy site look dead."""
    from vmbackup import cli as cli_module
    from vmbackup import dispatch as dispatch_module

    database = a_database(config_path)
    try:
        with pytest.raises(DispatchError):
            dispatch(database, a_site(), kind="verify", vm="linux-hv01",
                     run=fake_run(stderr=b"Connection refused", returncode=255))

        class Config:
            sites = {AGENT: a_site()}

        def fake_collect(site, **kwargs):
            return [a_progress(database.list_dispatches()[0]["id"], detail="claimed")]

        monkeypatch.setattr(dispatch_module, "retry_pending",
                            lambda db, sites, **kw: [{"job": "j", "agent": AGENT,
                                                      "delivered": True, "attempts": 2,
                                                      "error": ""}])
        monkeypatch.setattr(dispatch_module, "collect_results", fake_collect)
        outcome = cli_module._site_job_round(Config(), database)
        assert outcome["retried"][0]["delivered"] is True
        assert outcome["errors"] == []

        # Now a channel that refuses: reported, and still not an exception.
        monkeypatch.setattr(dispatch_module, "collect_results",
                            lambda site, **kw: (_ for _ in ()).throw(
                                DispatchError("refused")))
        outcome = cli_module._site_job_round(Config(), database)
        assert outcome["collected"] == {}
        assert "refused" in outcome["errors"][0]
    finally:
        database.close()


def test_old_progress_files_are_swept_and_results_are_not(jobs_script, tmp_path):
    """Progress is a stream, so without a bound the agent leaks a file per job.

    Results are deliberately left alone: they are the record of what happened, and
    the manager's table is the thing allowed to forget.
    """
    results = tmp_path / "results"
    results.mkdir()
    # Explicit, increasing mtimes: writing five tiny files can land them all in
    # the same filesystem timestamp tick, and then "the newest two" is not a
    # fact about the files. The sweep still breaks such ties deterministically,
    # but this test is about recency and should say so.
    base = 1_700_000_000
    for index in range(5):
        for suffix in (".progress", ".json"):
            path = results / f"job{index}{suffix}"
            path.write_text("{}\\n", encoding="utf-8")
            os.utime(path, (base + index, base + index))

    removed = jobs_script.sweep_progress(results, keep=2)

    assert removed == 3
    assert sorted(p.name for p in results.glob("*.progress")) == [
        "job3.progress", "job4.progress",
    ]
    # Every result survives the sweep.
    assert len(list(results.glob("*.json"))) == 5


def test_a_parameter_this_kind_does_not_take_is_a_refusal_not_a_traceback(config_path: Path):
    """The builder raises a ValueError; the operator needs a sentence.

    Measured through the UI: a parameter the kind does not accept came back as an
    unhandled ValueError (a 500), while the same mistake typed at the command line
    printed a traceback. Both are the operator's to fix, so both are refusals.
    """
    database = a_database(config_path)
    try:
        with pytest.raises(DispatchError) as refusal:
            dispatch(database, a_site(), kind="verify", vm="linux-hv01",
                     params={"nonsense": 1})
        assert "does not take nonsense" in refusal.value.message
        # Nothing was recorded, because nothing was sent.
        assert database.list_dispatches() == []
    finally:
        database.close()


def test_a_command_shaped_parameter_keeps_the_protocols_own_sentence(config_path: Path):
    """`command` is refused for being a command, not for being unexpected."""
    database = a_database(config_path)
    try:
        with pytest.raises(DispatchError) as refusal:
            dispatch(database, a_site(), kind="verify", vm="linux-hv01",
                     params={"command": "rm -rf /"})
        assert "never commands" in refusal.value.message
        assert "command" in refusal.value.message
        assert database.list_dispatches() == []
    finally:
        database.close()


# ---------------------------------------------------------------------------
# bootcheck: the site's own check, asked for by name
# ---------------------------------------------------------------------------


def a_bootcheck_stub(tmp_path: Path, *, verdict: str, evidence: str = "",
                     exit_code: int = 0, run: str = "run1", fresh: bool = True,
                     settle_on_second_run: bool = False):
    """A stand-in for the site's boot-check script.

    The real one drives WinRM and boots a VM, so it cannot run here. What this pins
    is the contract *around* it: which arguments the runner passes, and what it
    makes of the verdict the script leaves behind. The verdict is the same file the
    site's report reads, so the two cannot disagree — and the run has to exist
    before the script runs, which is why the test makes it rather than the stub.
    """
    script = tmp_path / "stub-bootcheck.py"
    # `finished_utc` is what makes a verdict *this* check's: the runner refuses one
    # older than the job, because the first version reported a seven-hour-old
    # verdict as the answer to a job that had just started.
    stamp = "datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')" if fresh \
        else "'2026-09-22T20:00:00Z'"
    lines = [
        "import datetime, json, pathlib, sys",
        "argv = sys.argv",
        "vm = argv[1]",
        "root = pathlib.Path(argv[argv.index('--root') + 1])",
        "run = root / 'repository' / vm / " + repr(run),
        "run.mkdir(parents=True, exist_ok=True)",
        "(run / 'manifest.json').write_text('{}')",
        "print('restoring the chain')",
    ]
    if settle_on_second_run:
        # The real check starts the boot and returns; a later invocation settles it.
        # The first call is the one that starts it, so the verdict appears only on
        # the second — which is what the runner's poll loop is for.
        lines += [
            "marker = run / 'started.marker'",
            "if not marker.exists():",
            "    marker.write_text('started')",
            "    print('started 1 check(s); the outcome is read on a later tick')",
            "    sys.exit(0)",
        ]
    lines += [
        "(run / 'bootcheck.json').write_text(json.dumps({'status': " + repr(verdict)
        + ", 'evidence': " + repr(evidence) + ", 'finished_utc': " + stamp + "}))",
        f"sys.exit({exit_code})",
    ]
    script.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return script


def a_stored_run(root: Path, vm: str = "v", run: str = "run1",
                 guest_agent: dict | None = None) -> Path:
    """The image a bootcheck job is asked to check: it has to exist first."""
    run_dir = root / "repository" / vm / run
    run_dir.mkdir(parents=True, exist_ok=True)
    manifest = {} if guest_agent is None else {"guest_agent": guest_agent}
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return run_dir


def test_a_bootcheck_job_runs_the_sites_own_check_and_reports_its_verdict(
    jobs_script, tmp_path, monkeypatch
):
    """The manager names a VM; the agent does what its timer would have done."""
    a_stored_run(tmp_path)
    script = a_bootcheck_stub(tmp_path, verdict="passed",
                              evidence="the guest answered: heartbeat OK")
    args = run_args(tmp_path, root=str(tmp_path), bootcheck_script=str(script),
                    bootcheck_grace_seconds=0, bootcheck_poll_seconds=0)
    progress = []

    result = jobs_script.bootcheck_image(
        "v", {}, args, progress=lambda state, detail, percent=-1: progress.append(detail)
    )

    assert result["state"] == "success"
    assert result["evidence"] == "the guest answered: heartbeat OK"
    assert result["metrics"]["verdict"] == "passed"
    assert result["metrics"]["run"] == "run1"
    # The script narrates itself, and those lines are the only progress a six-minute
    # boot has.
    assert any("restoring the chain" in line for line in progress), progress


def test_a_bootcheck_job_refuses_an_image_whose_guest_had_no_agent(
    jobs_script, tmp_path
):
    """Refused before the check runs: the capture already asked the question.

    Measured on VM 10000: the guest was up and its agent never answered, so a
    restored throwaway read 3225 MiB and could be asked nothing. A dispatched
    check of such an image is refused with the reason, and no verdict is written
    — an image that cannot be proved must not acquire a "failed" it did not earn.
    """
    run_dir = a_stored_run(tmp_path, guest_agent={
        "status": "silent", "answering": False, "asked": True,
        "detail": "agent ping failed on the running guest: no agent",
        "source": "qemu-guest-agent", "checked_utc": "2026-09-24T15:35:46Z",
    })
    script = a_bootcheck_stub(tmp_path, verdict="passed")
    args = run_args(tmp_path, root=str(tmp_path), bootcheck_script=str(script),
                    bootcheck_grace_seconds=0, bootcheck_poll_seconds=0)

    result = jobs_script.bootcheck_image("v", {}, args)

    assert result["metrics"]["status"] == "refused"
    assert "cannot be proved to boot" in result["detail"]
    assert not (run_dir / "bootcheck.json").exists(), "a refusal is not a verdict"


def test_a_bootcheck_job_runs_when_the_guest_was_merely_powered_off(
    jobs_script, tmp_path
):
    """`unasked` is not `silent`: the restored guest may start a good agent."""
    a_stored_run(tmp_path, guest_agent={
        "status": "unasked", "answering": False, "asked": False,
        "detail": "the guest was not running",
        "source": "integration-services", "checked_utc": "2026-09-24T15:35:46Z",
    })
    script = a_bootcheck_stub(tmp_path, verdict="passed",
                              evidence="the guest answered: heartbeat OK")
    args = run_args(tmp_path, root=str(tmp_path), bootcheck_script=str(script),
                    bootcheck_grace_seconds=0, bootcheck_poll_seconds=0)

    result = jobs_script.bootcheck_image("v", {}, args)

    assert result["state"] == "success", result
    assert result["metrics"]["verdict"] == "passed"


def test_an_inconclusive_check_is_not_reported_as_a_pass(jobs_script, tmp_path):
    """Not a pass and not a failure of the image: nothing was proved.

    The job states are success and failed, so an inconclusive check is a failed
    *job* — and the detail says which of the two it was, because flattening "did not
    boot" and "never answered" into one word is the conflation the site's report
    exists to avoid.
    """
    a_stored_run(tmp_path)
    script = a_bootcheck_stub(tmp_path, verdict="inconclusive", exit_code=2)
    args = run_args(tmp_path, root=str(tmp_path), bootcheck_script=str(script),
                    bootcheck_grace_seconds=0, bootcheck_poll_seconds=0)

    result = jobs_script.bootcheck_image("v", {}, args)

    assert result["state"] == "failed"
    assert "nothing was proved" in result["detail"]
    assert result["metrics"]["verdict"] == "inconclusive"


def test_a_bootcheck_for_a_vm_with_nothing_stored_says_so(jobs_script, tmp_path):
    """And does not run the script: there is nothing to rebuild."""
    script = a_bootcheck_stub(tmp_path, verdict="passed")
    args = run_args(tmp_path, root=str(tmp_path / "empty"), bootcheck_script=str(script),
                    bootcheck_grace_seconds=0, bootcheck_poll_seconds=0)
    # Deliberately no stored run: there is nothing to rebuild, so the script must
    # not even be reached.

    result = jobs_script.bootcheck_image("nosuchvm", {}, args)

    assert result["state"] == "failed"
    assert "no run of 'nosuchvm' is stored here" in result["detail"]


def test_a_bootcheck_reports_a_missing_script_rather_than_pretending(jobs_script, tmp_path):
    a_stored_run(tmp_path)
    args = run_args(tmp_path, root=str(tmp_path),
                    bootcheck_script=str(tmp_path / "absent.py"),
                    bootcheck_grace_seconds=0, bootcheck_poll_seconds=0)

    result = jobs_script.bootcheck_image("v", {}, args)

    assert result["state"] == "failed"
    assert "not installed" in result["detail"]


def test_the_agent_declares_that_it_accepts_a_bootcheck():
    """The declaration and the implementation are the same fact.

    This is what the manager's site chooser reads: until the tuple said
    `bootcheck`, the button that asks a site to check a VM was correctly disabled.
    """
    pytest.importorskip("vmbackup.sitejobs")  # not in a build of the manager alone
    from vmbackup.sitejobs import IMPLEMENTED_JOB_KINDS

    assert "bootcheck" in IMPLEMENTED_JOB_KINDS
    assert "verify" in IMPLEMENTED_JOB_KINDS
    # Restore is implemented (vmbackup.vmwarerestore) but, like cleanup, only a
    # ready vmware agent declares it: see the readiness test below.
    assert "restore" in IMPLEMENTED_JOB_KINDS


def test_bootcheck_is_declared_only_where_it_can_actually_run(monkeypatch):
    """What the *build* implements and what a *machine* can do are different.

    `bootcheck` exists for Hyper-V (WinRM), kvm (the node restores the archive) and
    vmware (the image is written into a datastore disk and booted over the vSphere
    API). The first two need only what every agent already has; a vmware site needs
    its own account, a scratch datastore and the VDDK stack, so it declares the kind
    only when `bootcheck_readiness` says it can run one. Under-claiming is the
    honest direction to be wrong in: a manager that is not told "yes" sends nothing.
    """
    pytest.importorskip("vmbackup.sitejobsplugins")  # not in a build without vSphere, Proxmox or Hyper-V
    from vmbackup import sitejobs

    assert sitejobs.job_kinds_for("hyperv") == (
        "capture", "verify", "bootcheck", "storage", "verdicts", "pause", "resume", "rename",
        "schedules"
    )
    # kvm also restores, into a new guest on the node (vmbackup.pverestore).
    assert sitejobs.job_kinds_for("kvm") == (
        "capture", "verify", "bootcheck", "storage", "restore", "verdicts", "pause", "resume",
        "schedules"
    )
    for hypervisor in ("", "something-else", None):
        assert "bootcheck" not in sitejobs.job_kinds_for(hypervisor), hypervisor

    # A vmware site with no evidence of readiness does not claim it...
    assert "bootcheck" not in sitejobs.job_kinds_for("vmware")
    assert "bootcheck" not in sitejobs.job_kinds_for(
        "vmware", site={"hypervisor": "vmware"}
    )
    # ...and one that is ready does.
    monkeypatch.setattr(sitejobs, "bootcheck_readiness", lambda site=None: (True, ""))
    assert "bootcheck" in sitejobs.job_kinds_for(
        "vmware", site={"hypervisor": "vmware"}
    )


def test_the_readiness_gate_names_the_first_missing_piece(tmp_path, monkeypatch):
    """A site that cannot check has to say what it lacks, in the order that matters.

    Measured shape on ACME-VMWARE 2026-09-24: VDDK is baked and the plugin loads,
    but the site still has no vSphere account of its own, so the answer is about
    the account rather than about the stack that is already there.
    """
    pytest.importorskip("vmbackup.sitejobsplugins")  # not in a build without vSphere, Proxmox or Hyper-V
    from vmbackup import sitejobs

    ready, reason = sitejobs.bootcheck_readiness({"hypervisor": "vmware"})
    assert ready is False and "datastore" in reason

    ready, reason = sitejobs.bootcheck_readiness(
        {"hypervisor": "vmware", "vmware": {"datastore": "bkp_Vol"}}
    )
    assert ready is False and "vSphere account" in reason

    creds = tmp_path / "creds"
    creds.write_text("username=u\npassword=p\n", encoding="utf-8")
    monkeypatch.setattr(
        "vmbackup.vddk.check",
        lambda **kwargs: {"ready": False, "nbdkit": "", "plugin": "", "library": "",
                          "headers": "", "loads": False},
    )
    ready, reason = sitejobs.bootcheck_readiness(
        {"hypervisor": "vmware",
         "vmware": {"datastore": "bkp_Vol", "creds": str(creds), "reader": "vddk"}}
    )
    assert ready is False and "cannot read a vSphere disk" in reason

    # hyperv and kvm are ready by construction: their paths need only the agent.
    assert sitejobs.bootcheck_readiness({"hypervisor": "kvm"}) == (True, "")

    # The build's set is unchanged; only what a machine declares is gated. A
    # vmware site without readiness declares exactly the two kinds that need no
    # hypervisor capability of its own.
    from vmbackup.sitejobs import IMPLEMENTED_JOB_KINDS

    assert set(IMPLEMENTED_JOB_KINDS) == {
        "capture", "verify", "bootcheck", "storage", "cleanup", "restore", "verdicts", "pause", "resume",
        "offsite", "probe", "rename", "schedules", "survey",
    }
    assert sitejobs.job_kinds_for("vmware") == ("verify", "storage", "verdicts", "pause", "resume",
                                                "rename")


def test_a_bootcheck_sent_to_a_non_hyperv_agent_is_refused_with_a_sentence(jobs_script, tmp_path):
    """The refusal is where the authority is granted, so it is stated, not implied.

    Dispatching is gated by the declaration, but a hand-run `dispatch` (or a stale
    manager) can still name the kind. The agent then answers with why, rather than
    failing inside a WinRM import on a machine nobody can drive to.
    """
    # A hypervisor with no boot-check path at all: refused by name.
    args = type("args", (), {"root": str(tmp_path), "hypervisor": "something-else",
                             "site_config": str(tmp_path / "site.yaml")})()
    result = jobs_script.execute({"kind": "bootcheck", "params": {"vm": "v"}}, args)
    assert result["state"] == "failed"
    assert "a boot check is implemented for" in result["detail"]
    assert "something-else" in result["detail"]

    # A vmware site that is not ready: refused with what it lacks. Measured shape
    # on ACME-VMWARE — the stack is there, the site's own account is not.
    args = type("args", (), {"root": str(tmp_path), "hypervisor": "vmware",
                             "site_config": str(tmp_path / "site.yaml")})()
    result = jobs_script.execute({"kind": "bootcheck", "params": {"vm": "v"}}, args)
    assert result["state"] == "failed"
    assert result["metrics"]["status"] == "refused"
    assert "cannot run a boot check yet" in result["detail"]
    assert "datastore" in result["detail"]
    assert "vmware" in result["detail"]


def test_a_check_that_settles_on_a_later_tick_is_the_jobs_answer(jobs_script, tmp_path):
    """The check is asynchronous: the script starts the boot and returns.

    So the runner starts it and polls, re-running the script — which settles the
    in-flight check from the host's own result rather than starting a second one —
    until a verdict newer than the job exists.
    """
    a_stored_run(tmp_path)
    script = a_bootcheck_stub(tmp_path, verdict="passed", settle_on_second_run=True,
                              evidence="the guest answered: heartbeat OK")
    args = run_args(tmp_path, root=str(tmp_path), bootcheck_script=str(script),
                    bootcheck_grace_seconds=0, bootcheck_poll_seconds=0)

    result = jobs_script.bootcheck_image("v", {}, args)

    assert result["state"] == "success"
    assert result["evidence"] == "the guest answered: heartbeat OK"


def test_a_verdict_from_before_the_job_is_not_the_jobs_answer(jobs_script, tmp_path):
    """The bug this loop was written for, as a test.

    Measured live: the first version reported the previous check's verdict — from
    seven hours earlier — as the result of a job that had just started, because it
    read whatever verdict file existed. A stale answer wearing a fresh timestamp is
    the worst thing this project can produce, so the job now waits, and says it did
    not finish rather than borrowing an older answer.
    """
    a_stored_run(tmp_path)
    script = a_bootcheck_stub(tmp_path, verdict="passed", fresh=False,
                              evidence="from a check seven hours ago")
    args = run_args(tmp_path, root=str(tmp_path), bootcheck_script=str(script),
                    bootcheck_grace_seconds=0, bootcheck_poll_seconds=0)

    result = jobs_script.bootcheck_image("v", {"timeout_seconds": 1}, args)

    assert result["state"] == "failed"
    assert "did not report a verdict within" in result["detail"]
    assert "seven hours ago" not in result.get("evidence", "")


# ---------------------------------------------------------------------------
# storage: re-homing the repository onto the share the operator chose
# ---------------------------------------------------------------------------


def a_storage_move(monkeypatch, tmp_path, *, free_bytes: int | None = None):
    """An old share holding a repository, and an empty new one, all faked.

    Nothing here mounts an NFS server or hashes a real sparse image. What is
    under test is the *order* — preflight, mount, copy, verify, switch the config
    last — and what survives a failure at each stage. `ismount` says the new
    share is already mounted, so the common path needs no mount at all.
    """
    import hashlib
    import shutil

    from vmbackup import digest as digest_module

    old_root = tmp_path / "old" / "vmbackup"
    run_dir = old_root / "repository" / "linux-hv01" / "20260923T000000Z"
    run_dir.mkdir(parents=True)
    image = run_dir / "linux-hv01-scsi0-0.raw"
    image.write_bytes(b"image-bytes" * 512)
    recorded = hashlib.sha256(image.read_bytes()).hexdigest()
    (run_dir / "manifest.json").write_text(json.dumps({
        "vm": "linux-hv01", "sha256": recorded, "created_utc": "2026-09-23T00:00:00Z",
        "disks": [{"key": "scsi0-0", "image": image.name}],
    }) + "\n", encoding="utf-8")

    config = tmp_path / "site.yaml"
    config.write_text(
        "# Written by vmbackup-agent-init\n"
        "site: ACME-DESK\n"
        "storage:\n"
        '  nas: "nas01.lab:/mnt/pool2/msshare"\n'
        '  mount: "/mnt/msshare"\n'
        f'  root: "{old_root}"\n'
        "schedules:\n  linux-hv01:\n    enabled: true\n",
        encoding="utf-8",
    )

    new_mount = tmp_path / "backup"
    new_mount.mkdir()
    new_root = new_mount / "agents" / "desk"

    jobs_script = importlib.util.spec_from_file_location(
        "vmbackup_site_jobs_storage", AGENT_DIR / "site-jobs.py")
    module = importlib.util.module_from_spec(jobs_script)
    jobs_script.loader.exec_module(module)

    free = 10 ** 12 if free_bytes is None else free_bytes
    # A real agent mounts below /mnt; here the new share is a temporary folder.
    from vmbackup import protocol as protocol_module
    monkeypatch.setattr(protocol_module, "STORAGE_MOUNT_PARENT", str(tmp_path))
    monkeypatch.setattr(module.os.path, "ismount", lambda path: True)
    # The old repository is a temporary folder here, not a mount: it answers.
    monkeypatch.setattr(module, "old_repository_problem", lambda mount, root: "")
    monkeypatch.setattr(module, "_ensure_fstab", lambda nas, mount: "fstab entry added")
    monkeypatch.setattr(module.shutil, "disk_usage",
                        lambda path: type("U", (), {"free": free})())
    def fake_sparse_digest(path, *, on_block=None, regions=None, cancel_event=None,
                           factory=None, block_size=None):
        # The real signature is wider than the one call this used to make: the
        # storage move now goes through verify.digest_status_with_map, which
        # passes the recorded map and a cancel event through.
        if on_block is not None:
            for start, end in (regions or []):
                on_block(start, end)
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()

    monkeypatch.setattr(digest_module, "sparse_digest", fake_sparse_digest)
    monkeypatch.setattr(
        module, "_rsync_copy",
        lambda source, dest, **kwargs: (
            shutil.copytree(source, dest, dirs_exist_ok=True), (0, ""))[1],
    )

    args = type("args", (), {"root": str(old_root), "site_config": str(config)})()
    params = {"nas": "10.0.0.5:/backups", "mount": str(new_mount),
              "root": str(new_root)}
    return module, params, args, config, old_root, new_root


def test_storage_copies_verifies_and_switches_the_config_last(monkeypatch, tmp_path):
    """The order is the design: the config moves only after the bytes have.

    And the old location is *not* deleted. The job's sequence ends at "switch the
    config last", so the copy is the migration and the old share is reported as
    no longer the repository rather than silently emptied — this project does not
    destroy the only other copy of anything without being asked to.
    """
    script, params, args, config, old_root, new_root = a_storage_move(monkeypatch, tmp_path)

    result = script.move_storage(params, args)

    assert result["state"] == "success", result
    assert result["metrics"]["runs"] == 1
    assert result["metrics"]["root"] == str(new_root)
    assert (new_root / "repository" / "linux-hv01" / "20260923T000000Z").is_dir()
    declaration = script.storage_declaration(config)
    assert declaration == {"nas": params["nas"], "mount": params["mount"],
                           "root": str(new_root)}
    assert old_root.exists(), "the copy is a migration, not a delete"
    assert "no longer the repository" in result["detail"]
    # The config edit touched the storage block and nothing else.
    text = config.read_text(encoding="utf-8")
    assert text.startswith("# Written by vmbackup-agent-init")
    assert "linux-hv01:" in text


def test_storage_keeps_the_old_location_when_the_new_share_is_too_small(monkeypatch, tmp_path):
    """A preflight failure is the cheap outcome: nothing copied, nothing switched."""
    script, params, args, config, old_root, _ = a_storage_move(
        monkeypatch, tmp_path, free_bytes=1024)

    result = script.move_storage(params, args)

    assert result["state"] == "failed"
    assert result["metrics"]["stage"] == "preflight"
    assert "margin" in result["detail"]
    assert script.storage_declaration(config)["root"] == str(old_root)
    assert "10.0.0.5:/backups" not in config.read_text(encoding="utf-8")


def test_storage_keeps_the_old_location_when_a_digest_does_not_match(monkeypatch, tmp_path):
    """The verification is the point of the copy: unverified bytes are not a move."""
    script, params, args, config, old_root, new_root = a_storage_move(monkeypatch, tmp_path)
    manifest = old_root / "repository" / "linux-hv01" / "20260923T000000Z" / "manifest.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["sha256"] = "0" * 64          # what was recorded no longer matches the bytes
    manifest.write_text(json.dumps(data), encoding="utf-8")

    result = script.move_storage(params, args)

    assert result["state"] == "failed"
    assert result["metrics"]["stage"] == "verify"
    assert "did not verify" in result["detail"]
    assert script.storage_declaration(config)["root"] == str(old_root)
    assert not (new_root.parent / "switched").exists()


def test_storage_refuses_an_intent_it_cannot_read(monkeypatch, tmp_path):
    """Both halves validate; a manager bug must not become a mount on a site."""
    script, params, args, config, old_root, _ = a_storage_move(monkeypatch, tmp_path)
    params["root"] = "/etc"

    result = script.move_storage(params, args)

    assert result["state"] == "failed"
    assert result["metrics"]["stage"] == "validate"
    assert "not inside" in result["detail"]
    assert script.storage_declaration(config)["root"] == str(old_root)


def test_storage_at_the_current_location_is_a_no_op_success(monkeypatch, tmp_path):
    """Declaring what is already in effect must not copy a repository onto itself."""
    script, params, args, config, old_root, _ = a_storage_move(monkeypatch, tmp_path)
    params["mount"] = str(old_root.parent)
    params["root"] = str(old_root)

    result = script.move_storage(params, args)

    assert result["state"] == "success"
    assert result["metrics"]["stage"] == "already"
    assert "already at" in result["evidence"]


def test_storage_takes_down_a_share_it_mounted_when_the_preflight_fails(monkeypatch, tmp_path):
    """A failure that leaves a stray mount is the agent's own second location.

    The config still names the old share, so the new one must not stay mounted
    because this job happened to bring it up.
    """
    script, params, args, config, old_root, _ = a_storage_move(
        monkeypatch, tmp_path, free_bytes=1024)
    state = {"mounted": False, "unmounted": []}

    def ismount(path):
        return state["mounted"]

    def fake_run(argv, **kwargs):
        state["mounted"] = True
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(script.os.path, "ismount", ismount)
    monkeypatch.setattr(script.subprocess, "run", fake_run)
    monkeypatch.setattr(script, "_unmount", lambda point: state["unmounted"].append(str(point)))

    result = script.move_storage(params, args)

    assert result["state"] == "failed"
    assert result["metrics"]["stage"] == "preflight"
    assert state["unmounted"] == [params["mount"]]
    assert script.storage_declaration(config)["root"] == str(old_root)


def test_storage_keeps_the_old_location_when_the_share_will_not_mount(monkeypatch, tmp_path):
    """An unreachable NAS is a failure, not an invitation to write locally."""
    script, params, args, config, old_root, _ = a_storage_move(monkeypatch, tmp_path)
    monkeypatch.setattr(script.os.path, "ismount", lambda path: False)
    monkeypatch.setattr(
        script.subprocess, "run",
        lambda argv, **kwargs: type("R", (), {
            "returncode": 32, "stdout": "",
            "stderr": "mount.nfs: Connection timed out"})(),
    )

    result = script.move_storage(params, args)

    assert result["state"] == "failed"
    assert result["metrics"]["stage"] == "mount"
    assert "Connection timed out" in result["detail"]
    assert script.storage_declaration(config)["root"] == str(old_root)


def test_the_storage_edit_touches_only_the_storage_block(tmp_path):
    """A re-home must not reflow the schedules or the comment header on its way."""
    script = importlib.util.module_from_spec(
        importlib.util.spec_from_file_location("vmbackup_site_jobs_edit", AGENT_DIR / "site-jobs.py"))
    importlib.util.spec_from_file_location(
        "vmbackup_site_jobs_edit", AGENT_DIR / "site-jobs.py").loader.exec_module(script)

    config = tmp_path / "site.yaml"
    config.write_text(
        "# Written by vmbackup-agent-init for site ACME-DESK.\n"
        "site: ACME-DESK\n"
        "storage:\n"
        '  nas: "old:/export"\n'
        '  mount: "/mnt/old"\n'
        '  root: "/mnt/old/vmbackup"\n'
        "grace_seconds: 21600\n"
        "schedules:\n"
        "  linux-hv01:\n"
        '    days: "mon,tue"\n',
        encoding="utf-8",
    )

    script.write_site_storage(config, nas="new:/export", mount="/mnt/new",
                              root="/mnt/new/vmbackup")

    text = config.read_text(encoding="utf-8")
    assert script.storage_declaration(config) == {
        "nas": "new:/export", "mount": "/mnt/new", "root": "/mnt/new/vmbackup"}
    assert "# Written by vmbackup-agent-init for site ACME-DESK." in text
    assert "schedules:" in text and "mon,tue" in text
    assert "grace_seconds: 21600" in text
    assert 'nas: "old:/export"' not in text

    # And a config with no storage block gains one rather than losing its site.
    bare = tmp_path / "bare.yaml"
    bare.write_text("site: ACME-PVE\n", encoding="utf-8")
    script.write_site_storage(bare, nas="new:/export", mount="/mnt/new",
                              root="/mnt/new/vmbackup")
    assert script.storage_declaration(bare)["root"] == "/mnt/new/vmbackup"
    assert "site: ACME-PVE" in bare.read_text(encoding="utf-8")


def test_a_storage_result_settles_the_declaration_that_asked_for_it(config_path: Path):
    """The declaration carries the operator's intent; the agent's result ends it.

    Both outcomes settle it, and neither rewrites the *declaration*: what was
    asked for is the manager's fact and outlives the job that carried it.
    """
    from vmbackup.protocol import STORAGE

    database = a_database(config_path)
    try:
        job_id = "aaaa1111bbbb2222"
        sent = dispatch(
            database, a_site(), kind=STORAGE, vm="",
            params={"nas": "10.0.0.5:/backups", "mount": "/mnt/backup",
                    "root": "/mnt/backup/agents/desk"},
            run=fake_run(stdout=an_ack(job_id).stdout), job_id=job_id,
        )
        database.record_storage_declaration(
            site=AGENT, nas="10.0.0.5:/backups", mount="/mnt/backup",
            root="/mnt/backup/agents/desk", declared_utc="2026-09-23T00:00:00Z",
            declared_by="operator", job_id=job_id,
        )
        assert database.latest_storage_declaration(AGENT)["state"] == "declared"

        record_results(database, a_site(), [
            envelope("result", {"job": sent["job"], "state": "success",
                                "evidence": "1 run(s) verified",
                                "detail": "switched the site config last"},
                     sender=AGENT),
        ])

        declaration = database.latest_storage_declaration(AGENT)
        assert declaration["state"] == "confirmed"
        assert declaration["detail"] == "switched the site config last"
        # The declaration still says what was asked, not what happened.
        assert declaration["root"] == "/mnt/backup/agents/desk"
        assert declaration["declared_by"] == "operator"
    finally:
        database.close()


def test_a_failed_storage_job_settles_the_declaration_as_failed(config_path: Path):
    from vmbackup.protocol import STORAGE

    database = a_database(config_path)
    try:
        job_id = "cccc3333dddd4444"
        dispatch(database, a_site(), kind=STORAGE, vm="",
                 params={"nas": "10.0.0.5:/backups", "mount": "/mnt/backup",
                         "root": "/mnt/backup/agents/desk"},
                 run=fake_run(stdout=an_ack(job_id).stdout), job_id=job_id)
        database.record_storage_declaration(
            site=AGENT, nas="10.0.0.5:/backups", mount="/mnt/backup",
            root="/mnt/backup/agents/desk", declared_utc="2026-09-23T00:00:00Z",
            job_id=job_id,
        )

        record_results(database, a_site(), [
            envelope("result", {"job": job_id, "state": "failed",
                                "detail": "the share has no room"},
                     sender=AGENT),
        ])

        declaration = database.latest_storage_declaration(AGENT)
        assert declaration["state"] == "failed"
        assert declaration["detail"] == "the share has no room"
    finally:
        database.close()


def test_a_superseded_storage_intent_is_not_retried(config_path: Path):
    """The retry repairs delivery; it must not resurrect a replaced decision.

    Measured live: a cut declaration whose delivery failed at 23:46 was retried
    at 23:57 — after two later declarations had been confirmed — and moved the
    repository back to the location the operator had already abandoned. Only the
    newest declaration for a site may be retried.
    """
    from vmbackup.protocol import STORAGE

    database = a_database(config_path)
    try:
        stale, fresh = "aaaa0000aaaa0000", "bbbb1111bbbb1111"
        with pytest.raises(DispatchError):
            dispatch(database, a_site(), kind=STORAGE, vm="",
                     params={"nas": "n:/e", "mount": "/mnt/b", "root": "/mnt/b/old"},
                     run=fake_run(stderr=b"permission denied", returncode=1),
                     job_id=stale)
        database.record_storage_declaration(
            site=AGENT, nas="n:/e", mount="/mnt/b", root="/mnt/b/old",
            declared_utc="2026-09-23T23:46:00Z", job_id=stale)
        # Then the operator declared something else, which is now the newest row.
        database.record_storage_declaration(
            site=AGENT, nas="n:/e", mount="/mnt/b", root="/mnt/b/new",
            declared_utc="2026-09-23T23:50:00Z", job_id=fresh)

        runner = fake_run(stdout=an_ack(stale).stdout)
        outcomes = retry_pending(database, {AGENT: a_site()}, run=runner)

        assert runner.calls == [], "a superseded intent must not be delivered"
        assert outcomes[0]["delivered"] is False
        assert "newer storage declaration" in outcomes[0]["error"]
        row = database.get_dispatch(stale)
        assert row["state"] == "cancelled"
        assert "a newer storage declaration" in row["detail"]
    finally:
        database.close()


def test_the_newest_storage_declaration_is_still_retried(config_path: Path):
    """The guard is about being *superseded*, not about being storage.

    A transient link failure on the current intent must still be repaired, or the
    operator would have to re-declare every time the network blipped.
    """
    from vmbackup.protocol import STORAGE

    database = a_database(config_path)
    try:
        job_id = "bbbb1111bbbb1111"
        with pytest.raises(DispatchError):
            dispatch(database, a_site(), kind=STORAGE, vm="",
                     params={"nas": "n:/e", "mount": "/mnt/b", "root": "/mnt/b/new"},
                     run=fake_run(stderr=b"no route to host", returncode=255),
                     job_id=job_id)
        database.record_storage_declaration(
            site=AGENT, nas="n:/e", mount="/mnt/b", root="/mnt/b/new",
            declared_utc="2026-09-23T23:50:00Z", job_id=job_id)

        runner = fake_run(stdout=an_ack(job_id).stdout)
        outcomes = retry_pending(database, {AGENT: a_site()}, run=runner)

        assert len(runner.calls) == 1
        assert outcomes[0]["delivered"] is True
        assert database.get_dispatch(job_id)["state"] == "offered"
    finally:
        database.close()


# ---------------------------------------------------------------------------
# the storage move's copy and mount, on shares that squash root (2026-10-03)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("rsync") is None, reason="needs rsync")
def test_the_storage_copy_keeps_hard_links_and_holes(jobs_script, tmp_path):
    source = tmp_path / "old"
    (source / "repository" / "vm" / "run1").mkdir(parents=True)
    (source / "repository" / "vm" / "run2").mkdir(parents=True)
    image = source / "repository" / "vm" / "run1" / "disk.raw"
    with open(image, "wb") as handle:
        handle.truncate(64 * 1024 * 1024)
        handle.seek(1024 * 1024)
        handle.write(b"data" * 1024)
    # An intake links an unchanged image into the next run instead of copying it.
    os.link(image, source / "repository" / "vm" / "run2" / "disk.raw")
    dest = tmp_path / "new"
    dest.mkdir()

    code, _last = jobs_script._rsync_copy(source, dest, timeout=60)

    assert code == 0
    first = dest / "repository" / "vm" / "run1" / "disk.raw"
    second = dest / "repository" / "vm" / "run2" / "disk.raw"
    assert first.stat().st_ino == second.stat().st_ino, "a link became a second copy"
    assert first.stat().st_blocks * 512 < 8 * 1024 * 1024, "the holes were filled in"


def test_a_copy_that_prints_nothing_still_stops_at_its_deadline(jobs_script, monkeypatch, tmp_path):
    """Review 2026-12-03: the deadline was checked only when rsync printed a line, and
    it prints one per finished file - so one large image, or a hard-mounted share
    that stopped answering, ran past it until systemd killed the whole unit."""
    import os
    import time

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "rsync"
    # A forked child holds the output pipe too, as rsync's receiver does.
    fake.write_text("#!/bin/sh\nsleep 60 &\nsleep 60\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

    started = time.monotonic()
    code, last = jobs_script._rsync_copy(tmp_path / "a", tmp_path / "b", timeout=1)

    assert code == 124 and "did not finish within 1s" in last
    assert time.monotonic() - started < 15

def test_the_storage_copy_does_not_chown_and_mounts_the_highest_v4(jobs_script, monkeypatch, tmp_path):
    seen = []

    class Done:
        stdout = iter(())

        def wait(self):
            return 0

    def popen(argv, **kwargs):
        seen.append(argv)
        return Done()

    monkeypatch.setattr(jobs_script.subprocess, "Popen", popen)
    jobs_script._rsync_copy(tmp_path, tmp_path / "x", timeout=5)

    argv = seen[0]
    # A share that squashes root refuses every chown back to root (rsync exit 23).
    assert "--no-owner" in argv and "--no-group" in argv and "--numeric-ids" not in argv
    assert "--hard-links" in argv and "--sparse" in argv
    # vers=4: the client negotiates 4.2 where the server has it, 4.1 where not.
    assert jobs_script.STORAGE_MOUNT_OPTIONS.split(",")[0] == "vers=4"


def test_an_agent_stores_the_desks_verdicts_where_retention_reads_them(jobs_script, tmp_path):
    """G3 phase 2. Checked again on the agent: a manager bug must not become this
    agent's retention rule."""
    import argparse
    import json as _json

    from vmbackup import chains

    args = argparse.Namespace(state=str(tmp_path), hypervisor="vmware")
    runs = {"game01.lab_": {"20261014T060626Z": "clean", "20261013T061855Z": "incomplete"}}
    result = jobs_script.execute({"kind": "verdicts", "params": {"runs": runs, "boot_checked": True}}, args)
    assert result["state"] == "success" and result["metrics"] == {"runs": 2, "machines": 1, "clean": 1}
    stored = _json.loads((tmp_path / chains.SCAN_VERDICTS.name).read_text())
    assert stored["runs"] == runs and stored["boot_checked"] is True and stored["received_utc"]
    assert chains.load_verdicts(tmp_path / chains.SCAN_VERDICTS.name)["runs"] == runs

    refused = jobs_script.execute({"kind": "verdicts", "params": {"runs": {"x": {"r": "fine"}},
                                                                 "boot_checked": True}}, args)
    assert refused["state"] == "failed" and "refused" in refused["detail"]
    assert _json.loads((tmp_path / chains.SCAN_VERDICTS.name).read_text())["runs"] == runs, "kept"


def test_past_the_bound_the_newest_results_are_printed_not_the_last_names(jobs_script, tmp_path, capsys):
    """A result file is named by its random job id. Listing "the last 200 names"
    dropped new results at random once an agent held more than 200 (found
    2026-10-21, ACME-DOCKER at 194): the newest written are the ones that count."""
    import os
    import uuid

    results = tmp_path / "results"
    results.mkdir()
    ids = [uuid.uuid4().hex for _ in range(30)]
    for n, job in enumerate(ids):
        path = results / f"{job}.json"
        path.write_text(json.dumps({"kind": "result", "result": {"job": job}}))
        os.utime(path, (1_700_000_000 + n, 1_700_000_000 + n))

    jobs_script.report_results(results, limit=10)

    printed = [json.loads(line)["result"]["job"] for line in capsys.readouterr().out.splitlines()]
    assert printed == ids[-10:], "the ten written last, oldest first"
    assert jobs_script.RESULTS_LIMIT == 1000


def test_the_minute_collection_dials_only_agents_with_a_job_in_flight(config_path: Path, monkeypatch, capsys):
    """vmbackup-collect.timer (2026-10-23): the KVM walk-through's first backup
    finished in a minute and read 'accepted' for 21 more, until the 15-minute
    site round collected it. Every minute, `dispatch --collect --active` asks only
    the agents holding an unsettled job, and says nothing when nothing came."""
    import vmbackup.dispatch as dispatch_module
    from vmbackup import cli

    with config_path.open("a", encoding="utf-8") as handle:
        handle.write("\nsites:\n" + "".join(
            f'  {name}:\n    host: "{host}"\n    user: "operator"\n    id_file: "/etc/vmbackup/site-fetch.key"\n'
            for name, host in (("BUSY", "10.0.0.1"), ("IDLE", "10.0.0.2"))))
    database = Database(str(config_path.parent / "vmbackup.db"))
    try:
        dispatch(database, a_site(name="BUSY"), kind="verify", vm="vm1",
                 run=fake_run(stdout=an_ack(job="ignored").stdout))
        settled = dispatch(database, a_site(name="IDLE"), kind="verify", vm="vm2",
                           run=fake_run(stdout=an_ack(job="ignored").stdout))
        database._conn.execute("UPDATE dispatches SET state='success' WHERE id=?", (settled["job"],))
        database._conn.commit()
    finally:
        database.close()

    dialled = []
    monkeypatch.setattr(dispatch_module, "collect_results", lambda site: dialled.append(site.name) or [])
    code = cli.main(["--config", str(config_path), "dispatch", "--collect", "--active"])
    assert code == 0 and dialled == ["BUSY"]
    assert capsys.readouterr().out == "", "quiet when nothing new came back"

    def unreachable(site):
        raise DispatchError("no route to host")

    monkeypatch.setattr(dispatch_module, "collect_results", unreachable)
    assert cli.main(["--config", str(config_path), "dispatch", "--collect", "--active"]) == 0, \
        "an unreachable agent does not fail the per-minute unit; the site round reports it"
    dialled.clear()
    monkeypatch.setattr(dispatch_module, "collect_results", lambda site: dialled.append(site.name) or [])
    assert cli.main(["--config", str(config_path), "dispatch", "--collect"]) == 0
    assert sorted(dialled) == ["BUSY", "IDLE"], "without --active every configured site is asked, as before"


# --- E24: a storage move that finishes itself ------------------------------------------

def _with_guard(monkeypatch, tmp_path, script, *, starts=True, mounted=True, mount=""):
    units = tmp_path / "units"
    units.mkdir(exist_ok=True)
    (units / script.REPOSITORY_MOUNT_UNIT).write_text("[Service]\n")
    monkeypatch.setattr(script, "SYSTEMD_UNITS", units)
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text("22 1 0:21 / /proc rw - proc proc rw\n"
                         + (f"95 1 0:52 / {mount} rw - nfs4 10.0.0.5:/backups rw\n" if mounted else ""))
    monkeypatch.setattr(script, "MACHINE_MOUNTS", mountinfo)
    calls = []

    def fake_run(argv, **kw):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0 if starts else 1, "", "" if starts else "mount.nfs: timed out")

    monkeypatch.setattr(script.subprocess, "run", fake_run)
    return calls


def test_a_storage_move_mounts_for_the_whole_machine_before_it_succeeds(monkeypatch, tmp_path):
    """The job's own mount namespace is private, so the move starts the guard
    unit, which mounts the switched declaration where every service sees it."""
    script, params, args, config, _, _ = a_storage_move(monkeypatch, tmp_path)
    calls = _with_guard(monkeypatch, tmp_path, script, mount=params["mount"])

    result = script.move_storage(params, args)

    assert result["state"] == "success", result
    assert ["systemctl", "start", script.REPOSITORY_MOUNT_UNIT] in calls
    assert "mounted for the whole machine" in result["detail"]


def test_a_storage_move_the_machine_did_not_mount_is_not_a_success(monkeypatch, tmp_path):
    script, params, args, config, _, new_root = a_storage_move(monkeypatch, tmp_path)
    _with_guard(monkeypatch, tmp_path, script, starts=False, mounted=False, mount=params["mount"])

    result = script.move_storage(params, args)

    assert result["state"] == "failed" and result["metrics"]["stage"] == "host-mount"
    assert "systemctl start vmbackup-repository-mount.service" in result["detail"]
    assert script.storage_declaration(config)["root"] == str(new_root), "the switch itself stands"


def test_an_agent_without_the_guard_is_told_to_reboot(monkeypatch, tmp_path):
    script, params, args, *_ = a_storage_move(monkeypatch, tmp_path)
    monkeypatch.setattr(script, "SYSTEMD_UNITS", tmp_path / "no-units")

    result = script.move_storage(params, args)

    assert result["state"] == "success" and "reboot it" in result["detail"]


def test_the_guard_mounts_the_declared_share_or_refuses(jobs_script, tmp_path):
    config = tmp_path / "site.yaml"
    root = tmp_path / "share" / "vmbackup"
    config.write_text(f'storage:\n  nas: "10.0.0.5:/b"\n  mount: "{tmp_path / "share"}"\n  root: "{root}"\n')
    mounted = {"now": False}
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        if argv[:2] == ["mount", str(tmp_path / "share")]:
            mounted["now"] = True
            root.mkdir(parents=True)
        return subprocess.CompletedProcess(argv, 0, "", "")

    ok, said = jobs_script.ensure_repository_mounted(config, run=run, ismount=lambda p: mounted["now"])
    assert ok and calls == [["mount", str(tmp_path / "share")]] and "holds" in said

    # The share does not come: nothing may write onto the machine's own disk.
    def refuse(argv, **kw):
        return subprocess.CompletedProcess(argv, 32, "", "mount.nfs: Connection timed out")

    ok, said = jobs_script.ensure_repository_mounted(config, run=refuse, ismount=lambda p: False)
    assert not ok and "Connection timed out" in said and "own disk" in said
    # Mounted, but the repository is not on it (the wrong export): refused too.
    import shutil

    shutil.rmtree(root)
    ok, said = jobs_script.ensure_repository_mounted(config, run=refuse, ismount=lambda p: True)
    assert not ok and "is not there" in said
    # Nothing declared: nothing to guard.
    bare = tmp_path / "bare.yaml"
    bare.write_text("site: X\n")
    assert jobs_script.ensure_repository_mounted(bare, run=refuse, ismount=lambda p: False)[0]


def test_the_machine_mount_table_is_read_with_its_escapes(jobs_script, tmp_path):
    info = tmp_path / "mountinfo"
    info.write_text("95 1 0:52 / /mnt/new\\040share rw - nfs4 nas:/b rw\n")
    assert jobs_script.mounted_for_the_machine("/mnt/new share", info)
    assert not jobs_script.mounted_for_the_machine("/mnt/new", info)


def test_a_repository_outside_its_mount_is_refused_by_the_guard(jobs_script, tmp_path):
    config = tmp_path / "site.yaml"
    local = tmp_path / "local-disk" / "vmbackup"
    local.mkdir(parents=True)
    config.write_text(f'storage:\n  nas: "n:/b"\n  mount: "{tmp_path / "share"}"\n  root: "{local}"\n')
    ok, said = jobs_script.ensure_repository_mounted(config, ismount=lambda p: True)
    assert not ok and "not under its declared mount" in said
    assert "not under its declared mount" in jobs_script.repository_problem(config, ismount=lambda p: True)


def test_a_job_that_touches_the_repository_is_not_run_without_its_share(jobs_script, tmp_path, monkeypatch):
    """The script's own check, beside the guard unit: a capture with the share gone
    fails without writing; a storage move - the remedy - is not held back."""
    config = tmp_path / "site.yaml"
    config.write_text(f'storage:\n  nas: "n:/b"\n  mount: "{tmp_path / "share"}"\n  root: "{tmp_path / "share" / "vmbackup"}"\n')
    monkeypatch.setattr(jobs_script.os.path, "ismount", lambda p: False)
    args = type("args", (), {"site_config": str(config), "root": str(tmp_path / "share" / "vmbackup")})()
    for kind in ("capture", "verify", "bootcheck", "restore", "rename"):
        result = jobs_script._execute({"kind": kind, "params": {"vm": "web1"}}, args)
        assert result["state"] == "failed" and result["metrics"]["stage"] == "repository", kind
        assert "is not mounted" in result["detail"]
    assert not (tmp_path / "share").exists(), "nothing created where the share should be"
    moved = []
    monkeypatch.setattr(jobs_script, "move_storage", lambda params, a, progress=None: moved.append(1) or
                        {"state": "success", "evidence": "", "detail": "", "metrics": {}})
    jobs_script._execute({"kind": "storage", "params": {"nas": "n:/c", "mount": "/mnt/c", "root": "/mnt/c/r"}}, args)
    assert moved, "the storage move is the remedy and is not held back"


def test_jobs_that_never_touch_the_repository_run_without_the_share(jobs_script, tmp_path, monkeypatch):
    """Review 2026-10-27: snapshot cleanup, a probe and a survey were refused with the
    share gone - cleanup is wanted most when things are failing."""
    config = tmp_path / "site.yaml"
    config.write_text(f'storage:\n  nas: "n:/b"\n  mount: "{tmp_path / "share"}"\n  root: "{tmp_path / "share" / "r"}"\n')
    monkeypatch.setattr(jobs_script.os.path, "ismount", lambda p: False)
    args = type("args", (), {"site_config": str(config), "root": ""})()
    for kind in ("cleanup", "probe", "survey"):
        result = jobs_script._execute({"kind": kind, "params": {}}, args)
        assert (result.get("metrics") or {}).get("stage") != "repository", (kind, result)
    assert set(jobs_script.REPOSITORY_FREE_KINDS) >= {"storage", "cleanup", "probe", "survey"}



# --- a move away from a share that is not there (review 2026-10-27) ---------------------

def test_a_move_from_an_unreadable_repository_is_refused_not_switched_to_empty(monkeypatch, tmp_path):
    """It measured an unmounted share as empty, switched to the new share and said
    success: the site lost sight of every backup it had."""
    script, params, args, config, old_root, _ = a_storage_move(monkeypatch, tmp_path)
    before = script.storage_declaration(config)
    monkeypatch.setattr(script, "old_repository_problem", lambda mount, root: "/mnt/old is not mounted")

    result = script.move_storage(params, args)

    assert result["state"] == "failed" and result["metrics"]["stage"] == "source"
    assert "/mnt/old is not mounted" in result["detail"] and "start empty" in result["detail"]
    assert script.storage_declaration(config) == before, "nothing switched"


def test_starting_empty_is_a_choice_and_says_what_was_left_behind(monkeypatch, tmp_path):
    script, params, args, config, old_root, new_root = a_storage_move(monkeypatch, tmp_path)
    monkeypatch.setattr(script, "old_repository_problem",
                        lambda mount, root: f"{root} did not answer within 20 s (its share is not responding)")
    copied = []
    monkeypatch.setattr(script, "_rsync_copy", lambda *a, **k: copied.append(1) or (0, ""))

    result = script.move_storage({**params, "start_empty": True}, args)

    assert result["state"] == "success" and result["metrics"]["started_empty"] is True
    assert "STARTED EMPTY" in result["detail"] and "not responding" in result["detail"]
    assert not copied, "nothing is read from a share that does not answer"
    assert script.storage_declaration(config)["root"] == str(new_root)


def test_start_empty_never_drops_a_repository_that_can_be_read(monkeypatch, tmp_path):
    script, params, args, config, old_root, new_root = a_storage_move(monkeypatch, tmp_path)

    result = script.move_storage({**params, "start_empty": True}, args)

    assert result["state"] == "success" and result["metrics"]["started_empty"] is False
    assert result["metrics"]["runs"] == 1, "the readable runs were copied and verified"


def test_the_probe_does_not_wait_for_a_share_that_hangs(jobs_script, tmp_path, monkeypatch):
    """A hard NFS mount whose server is gone waits for ever; the probe runs in its own
    process with a time limit, so the move does not."""
    import time

    real_popen = subprocess.Popen
    monkeypatch.setattr(jobs_script.subprocess, "Popen",
                        lambda argv, **kw: real_popen(["sleep", "30"], **kw))
    started = time.monotonic()
    said = jobs_script._probe_path(tmp_path, timeout=1)
    assert "did not answer within 1 s" in said and time.monotonic() - started < 10
    monkeypatch.setattr(jobs_script.subprocess, "Popen", real_popen)
    assert jobs_script._probe_path(tmp_path / "missing", timeout=5).endswith("No such file or directory")
    assert jobs_script._probe_path(tmp_path, timeout=5) == ""


def test_an_unmounted_old_share_is_named(jobs_script, tmp_path, monkeypatch):
    monkeypatch.setattr(jobs_script, "mounted_for_the_machine", lambda mount, info=None: False)
    assert jobs_script.old_repository_problem("/mnt/old", "/mnt/old/vmbackup") == "/mnt/old is not mounted"
    monkeypatch.setattr(jobs_script, "mounted_for_the_machine", lambda mount, info=None: True)
    monkeypatch.setattr(jobs_script, "_probe_path", lambda path, **k: "")
    assert jobs_script.old_repository_problem("/mnt/old", "/mnt/old/vmbackup") == ""


def test_start_empty_is_a_storage_parameter_and_must_be_a_flag():
    from vmbackup.protocol import storage_problem

    base = {"nas": "10.0.0.5:/b", "mount": "/mnt/b", "root": "/mnt/b/r"}
    assert storage_problem({**base, "start_empty": True}) is None
    assert "true or false" in storage_problem({**base, "start_empty": "yes"})


def test_the_guard_puts_the_push_folders_on_the_share(jobs_script, tmp_path, monkeypatch):
    # ACME-DESK, 2026-10-28: a 23.8 GB delta pushed into /home/push/incoming filled the
    # agent's 30 GiB disk. The folders now live on the share, bound over the same paths.
    import os
    import pwd
    import time

    root = tmp_path / "share" / "vmbackup"
    root.mkdir(parents=True)
    config = tmp_path / "site.yaml"
    config.write_text(f'hypervisor: hyperv\nstorage:\n  nas: "10.0.0.5:/b"\n  mount: "{tmp_path / "share"}"\n'
                      f'  root: "{root}"\n')
    home, jail, state = tmp_path / "home" / "push", tmp_path / "jail", tmp_path / "push-area.json"
    for sub in ("incoming", "bootcheck"):
        (home / sub).mkdir(parents=True)
        (jail / str(home).lstrip("/") / sub).mkdir(parents=True)
    monkeypatch.setattr(pwd, "getpwnam", lambda name: pwd.struct_passwd(("push", "x", 990, 990, "", str(home), "")))
    monkeypatch.setattr(os, "getgrouplist", lambda name, gid: [gid, os.stat(root).st_gid])
    binds, calls = {}, []

    def run(argv, **kw):
        calls.append(argv)
        if argv[:3] == ["mount", "--no-canonicalize", "--bind"]:
            # Mounted on a descriptor: the folder it names is the one that was checked.
            binds[os.path.realpath(argv[-1])] = argv[-2]
        elif argv[0] == "umount":
            binds.pop(argv[1], None)
        elif argv[:4] == ["runuser", "-u", "push", "--"] and argv[4] == "touch":
            Path(argv[5]).touch()
        return subprocess.CompletedProcess(argv, 0, "", "")

    def guard(**kw):
        return jobs_script.ensure_push_area(config, home=home, jail=jail, state=state, run=run,
                                            ismount=lambda p: p in binds,
                                            same_dir=lambda a, b: binds.get(str(a)) == str(b), **kw)

    # A push under way stays where it started: the switch waits.
    fresh = home / "incoming" / "vm-disk.vhdx.part"
    fresh.write_bytes(b"x")
    ok, said = guard()
    assert ok and "postponed" in said and not binds and not state.exists()
    # A day later it is a push that died, and goes; so does a stale staged image.
    old = time.time() - 2 * 86400
    os.utime(fresh, (old, old))
    staged = home / "bootcheck" / "vm-check.vhdx"
    staged.write_bytes(b"x")
    os.utime(staged, (old, old))
    ok, said = guard()
    assert ok and "are on the share" in said, said
    assert not fresh.exists() and not staged.exists()
    area = root / "push"
    jailed = jail / str(home).lstrip("/")
    assert binds == {str(home / "incoming"): str(area / "incoming"), str(home / "bootcheck"): str(area / "bootcheck"),
                     str(jailed / "incoming"): str(area / "incoming"),
                     str(jailed / "bootcheck"): str(area / "bootcheck")}
    assert (os.stat(area / "incoming").st_mode & 0o7777) == 0o2770
    # The folder under the mount is closed to the push account.
    assert (os.stat(home / "incoming").st_mode & 0o777) == 0o755 and os.stat(home / "incoming").st_uid == 0
    assert state.is_file() and not list((area / "incoming").glob(".probe-*"))
    # Already there: nothing is touched.
    calls.clear()
    assert guard()[0] and not [c for c in calls if c[0] in ("mount", "umount")]

    # Once on the share, a guard that cannot put them back there fails closed.
    binds.clear()

    def no_bind(argv, **kw):
        if argv[:3] == ["mount", "--no-canonicalize", "--bind"]:
            return subprocess.CompletedProcess(argv, 32, "", "mount: permission denied")
        return run(argv, **kw)

    ok, said = jobs_script.ensure_push_area(config, home=home, jail=jail, state=state, run=no_bind,
                                            ismount=lambda p: p in binds,
                                            same_dir=lambda a, b: binds.get(str(a)) == str(b))
    assert not ok and "permission denied" in said and "own disk" in said
    # Before it ever was, the same failure leaves the folders where they are.
    state.unlink()
    ok, said = jobs_script.ensure_push_area(config, home=home, jail=jail, state=state, run=no_bind,
                                            ismount=lambda p: p in binds,
                                            same_dir=lambda a, b: binds.get(str(a)) == str(b))
    assert ok and "stay on this machine's own disk" in said
    # The push account owns /home/push: a folder swapped for a symlink is refused,
    # and root neither chowns nor mounts over what it points at.
    elsewhere = tmp_path / "etc"
    elsewhere.mkdir()
    os.chmod(elsewhere, 0o700)
    (home / "incoming").rename(home / "incoming.old")
    (home / "incoming").symlink_to(elsewhere)
    binds.clear()
    calls.clear()
    ok, said = guard()
    assert "not a plain folder" in said, said
    assert (os.stat(elsewhere).st_mode & 0o777) == 0o700
    assert not [c for c in calls if c[0] == "mount"]
    (home / "incoming").unlink()
    (home / "incoming.old").rename(home / "incoming")
    # Not a Hyper-V site: nothing to do.
    config.write_text(config.read_text().replace("hyperv", "libvirt"))
    calls.clear()
    assert guard()[0] and not calls


# --- the jobs folder is the agent account's (review 2026-12-03) -----------------------

def test_a_job_is_never_filed_through_a_symlink(jobs_script, tmp_path):
    """The agent account owns jobs/: it could rename bad/ away, leave a symlink to the
    state folder there, and drop a "job" named retention.json for root to move over
    the real one. The move refuses any folder that is a link or not the runner's."""
    state, jobs = tmp_path / "state", tmp_path / "state" / "jobs"
    jobs.mkdir(parents=True)
    policy = state / "retention.json"
    policy.write_text('{"keep": 30}\n')
    (jobs / "bad").symlink_to(state)
    planted = jobs / "retention.json"
    planted.write_text('{"keep": 1}\n')

    jobs_script._move(planted, jobs / "bad")

    assert policy.read_text() == '{"keep": 30}\n' and planted.exists()
    (jobs / "bad").unlink()
    jobs_script._move(planted, jobs / "bad")
    assert (jobs / "bad" / "retention.json").exists() and not planted.exists()
    assert not (jobs / "bad").is_symlink()


def test_a_job_file_that_is_a_symlink_is_not_read(jobs_script, tmp_path):
    secret = tmp_path / "secret.json"
    secret.write_text('{"not": "a job"}\n')
    link = tmp_path / "abc.json"
    link.symlink_to(secret)
    with pytest.raises(OSError):
        jobs_script._read_job(link)
    plain = tmp_path / "def.json"
    plain.write_text('{"a": 1}\n')
    assert jobs_script._read_job(plain) == '{"a": 1}\n'


def test_the_own_schedule_writes_no_file_through_a_planted_link(jobs_script, tmp_path, monkeypatch):
    """The job id is predictable, so a fixed temporary name in jobs/ could be a
    symlink to /etc/fstab waiting for root to write through it."""
    import sys
    import types

    import vmbackup

    message = {"job": {"id": "own-20261203T0200Z-abc", "note": "missed slot"}}
    fake = types.SimpleNamespace(due_jobs=lambda *a, **k: [message])
    monkeypatch.setitem(sys.modules, "vmbackup.ownsched", fake)
    monkeypatch.setattr(vmbackup, "ownsched", fake, raising=False)
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    victim = tmp_path / "fstab"
    victim.write_text("UUID=x / ext4 defaults 0 1\n")
    (jobs / "own-20261203T0200Z-abc.json.tmp").symlink_to(victim)
    args = type("args", (), {"root": str(tmp_path), "agent": "ACME"})()

    queued = jobs_script.queue_own_schedule(tmp_path, jobs, {}, args, now="2026-12-03T02:05:00Z")

    assert queued == ["own-20261203T0200Z-abc"]
    assert victim.read_text() == "UUID=x / ext4 defaults 0 1\n"
    written = jobs / "own-20261203T0200Z-abc.json"
    assert json.loads(written.read_text()) == message and not written.is_symlink()
    assert (written.stat().st_mode & 0o777) == 0o644
    assert not [p for p in jobs.iterdir() if p.name.startswith(".")]
