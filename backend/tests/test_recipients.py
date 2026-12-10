"""Private and public alert addresses (vmbackup.recipients, 2026-10-22).

A private address gets the full text; a public one a short message - the kind of
problem and the site - that names no machine, host, path or error. The tests
that matter are the leaks: a public address must never be handed the full text,
whatever the event, and a list that cannot be read must not send to nobody.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from vmbackup import notify, recipients
from vmbackup.config import ConfigError, load_config
from vmbackup.db import Database
from vmbackup.errors import BadRequestError
from tests.test_api import API, app_client  # noqa: F401

NOW = datetime(2026, 9, 14, 12, 0, tzinfo=timezone.utc)
SECRET_BITS = ("w11", "qemu-img", "disk 2000", "/repo")


def smtp_config(workspace: Path, *, to=("ops@example.invalid",), to_short=("phone@example.invalid",)):
    config = load_config(str(workspace / "config.yaml"))
    smtp = replace(config.notify.smtp, enabled=True, host="relay.example.invalid",
                   sender="vmbackup@example.invalid", recipients=tuple(to), recipients_short=tuple(to_short))
    digest = replace(config.notify.digest, timezone="UTC", enabled=True)
    return replace(config, notify=replace(config.notify, enabled=True, smtp=smtp, digest=digest))


def failed_job(db: Database, job_id: str = "job1") -> None:
    db.create_job(job_id=job_id, vm="w11", moid="vm-29", status="running", verify=True,
                  backup_type="full", trigger="schedule", kind="backup")
    db.update_job(job_id, status="failed", finished_utc="2026-09-14T02:10:00Z",
                  error="qemu-img convert failed for disk 2000", started_utc="2026-09-14T02:00:00Z")


def write_config(workspace: Path, smtp_block: str) -> Path:
    text = (workspace / "config.yaml").read_text(encoding="utf-8")
    path = workspace / "with-smtp.yaml"
    path.write_text(text + "\nnotify:\n  enabled: true\n  smtp:\n" + smtp_block, encoding="utf-8")
    return path


# -- the file ------------------------------------------------------------------


def test_to_short_is_read_beside_to(config_path: Path, workspace: Path):
    path = write_config(workspace, "    enabled: true\n    host: relay.example.invalid\n"
                                   "    from: vmbackup@example.invalid\n    to: [ops@example.invalid]\n"
                                   "    to_short: phone@example.invalid, desk@example.invalid\n")
    config = load_config(str(path))
    assert config.notify.smtp.recipients == ("ops@example.invalid",)
    assert config.notify.smtp.recipients_short == ("phone@example.invalid", "desk@example.invalid")
    assert recipients.from_config(config) == [
        {"address": "ops@example.invalid", "private": True},
        {"address": "phone@example.invalid", "private": False},
        {"address": "desk@example.invalid", "private": False}]


def test_public_addresses_alone_are_enough(config_path: Path, workspace: Path):
    path = write_config(workspace, "    enabled: true\n    host: relay.example.invalid\n"
                                   "    from: vmbackup@example.invalid\n    to_short: [phone@example.invalid]\n")
    assert load_config(str(path)).notify.smtp.recipients == ()


def test_an_address_cannot_be_both(config_path: Path, workspace: Path):
    path = write_config(workspace, "    enabled: true\n    host: relay.example.invalid\n"
                                   "    from: vmbackup@example.invalid\n    to: [Ops@example.invalid]\n"
                                   "    to_short: [ops@example.invalid]\n")
    with pytest.raises(ConfigError, match="in both"):
        load_config(str(path))


def test_no_address_at_all_is_still_refused(config_path: Path, workspace: Path):
    path = write_config(workspace, "    enabled: true\n    host: relay.example.invalid\n"
                                   "    from: vmbackup@example.invalid\n")
    with pytest.raises(ConfigError, match="at least one recipient"):
        load_config(str(path))


# -- the page's list -----------------------------------------------------------


@pytest.mark.parametrize("entries, said", [
    ([], "at least one"),
    ([{"address": "not an address", "private": True}], "not an e-mail address"),
    ([{"address": "a@b.example", "private": True}, {"address": "A@b.example", "private": False}], "twice"),
    ([{"address": "a@b.example", "private": "yes"}], "private"),
    ("a@b.example", "list"),
])
def test_a_bad_list_is_refused_whole(entries, said):
    with pytest.raises(BadRequestError, match=said):
        recipients.check(entries)


def test_the_page_list_replaces_the_file_and_reset_brings_it_back(config_path: Path, workspace: Path):
    config = smtp_config(workspace)
    db = Database(str(workspace / "r.db"))
    assert recipients.effective(config, db)[1] == "config.yaml"
    recipients.update(config, db, [{"address": "boss@example.invalid", "private": False}], actor="alice")
    entries, source = recipients.effective(config, db)
    assert source == "page" and entries == [{"address": "boss@example.invalid", "private": False}]
    assert recipients.addresses(config, db, private=True) == ()
    recipients.update(config, db, None, reset=True)
    assert recipients.effective(config, db)[1] == "config.yaml"


def test_a_corrupt_stored_list_falls_back_to_the_file(config_path: Path, workspace: Path):
    config = smtp_config(workspace)
    db = Database(str(workspace / "r.db"))
    db.set_setting(recipients.SETTINGS_KEY, json.dumps([{"address": "nope"}]))
    assert recipients.effective(config, db) == (recipients.from_config(config), "config.yaml")


# -- what each row carries -----------------------------------------------------


def test_each_audience_gets_its_own_row(config_path: Path, workspace: Path):
    config = smtp_config(workspace)
    db = Database(str(workspace / "r.db"))
    assert notify.transports_for(config, db) == ["smtp", "smtp-short"]
    failed_job(db)
    notify.ingest_jobs(config, db, since_utc="2026-09-14T00:00:00Z", now=NOW)
    rows = {r["transport"]: r for r in db.recent_notifications(10)}
    assert set(rows) == {"smtp", "smtp-short"}
    assert "w11" in rows["smtp"]["subject"] and "qemu-img" in rows["smtp"]["body"]
    short = rows["smtp-short"]["subject"] + rows["smtp-short"]["body"]
    assert "FAILED" in short
    assert not [bit for bit in SECRET_BITS if bit in short]


def test_only_private_or_only_public_queues_only_that_row(config_path: Path, workspace: Path):
    db = Database(str(workspace / "r.db"))
    assert notify.transports_for(smtp_config(workspace, to_short=()), db) == ["smtp"]
    assert notify.transports_for(smtp_config(workspace, to=()), db) == ["smtp-short"]


def test_a_site_problem_tells_a_public_address_the_kind_and_the_site_only():
    subject, body = notify.short_message(notify.SHORT_SITE_PROBLEMS["malware"], site="ACME-VMWARE")
    assert subject == "[Bootfact Backup] site ACME-VMWARE: has a malware finding in a backup"
    assert "Look at site ACME-VMWARE" in body
    assert "/home" not in body and "mail01" not in body


def test_every_site_problem_kind_has_short_words():
    import inspect

    from vmbackup import health

    kinds = set(__import__("re").findall(r'add\("([a-z_]+)"', inspect.getsource(health.site_problems)))
    assert kinds and kinds <= set(notify.SHORT_SITE_PROBLEMS)


def test_the_short_digest_keeps_the_counts_and_drops_the_body():
    subject, body = notify.short_digest("[Bootfact Backup] daily digest: 1 overdue", True)
    assert subject == "[Bootfact Backup] daily digest: 1 overdue"
    assert "Look at Bootfact Backup" in body


# -- delivery ------------------------------------------------------------------


def test_the_short_row_goes_to_the_public_addresses_only(config_path: Path, workspace: Path, monkeypatch):
    config = smtp_config(workspace)
    db = Database(str(workspace / "r.db"))
    sent = []
    monkeypatch.setattr(notify, "send_smtp", lambda cfg, **kw: sent.append((kw["recipients"], kw["subject"])))
    failed_job(db)
    notify.ingest_jobs(config, db, since_utc="2026-09-14T00:00:00Z", now=NOW)
    notify.flush_outbox(config, db, now=NOW)
    by_to = {to: subject for to, subject in sent}
    assert set(by_to) == {None, ("phone@example.invalid",)}   # None: the file's own private list
    assert "w11" not in by_to[("phone@example.invalid",)]


def test_a_page_list_is_read_when_the_row_is_sent(config_path: Path, workspace: Path, monkeypatch):
    """An address made public after the full row was queued is not sent it."""
    config = smtp_config(workspace, to_short=())
    db = Database(str(workspace / "r.db"))
    failed_job(db)
    notify.ingest_jobs(config, db, since_utc="2026-09-14T00:00:00Z", now=NOW)
    recipients.update(config, db, [{"address": "ops@example.invalid", "private": False}])
    attempted = []

    def refuse_empty(cfg, **kw):
        attempted.append(kw["recipients"])
        if not kw["recipients"]:
            raise notify.NotificationError("no recipient is listed for this message any more")

    monkeypatch.setattr(notify, "send_smtp", refuse_empty)
    notify.flush_outbox(config, db, now=NOW)
    assert attempted == [()]


def test_send_smtp_refuses_an_empty_list(config_path: Path, workspace: Path):
    with pytest.raises(notify.NotificationError, match="no recipient"):
        notify.send_smtp(smtp_config(workspace), subject="s", body="b", event="test", recipients=())


def test_the_test_message_reaches_both_audiences(config_path: Path, workspace: Path):
    config = smtp_config(workspace)
    db = Database(str(workspace / "r.db"))
    notify.enqueue_test(config, db)
    rows = {r["transport"]: r for r in db.recent_notifications(10)}
    assert set(rows) == {"smtp", "smtp-short"}
    assert "short alerts" in rows["smtp-short"]["subject"]


def test_the_api_reads_saves_and_resets_the_list(app_client):
    client, _ = app_client
    first = client.get(f"{API}/notify/recipients")
    assert first.status_code == 200 and first.json()["source"] == "config.yaml"
    refused = client.post(f"{API}/notify/recipients", json={"recipients": [{"address": "x", "private": True}]})
    assert refused.status_code == 400
    saved = client.post(f"{API}/notify/recipients", json={
        "recipients": [{"address": "ops@example.invalid", "private": True},
                       {"address": "phone@example.invalid", "private": False}], "actor": "alice"})
    assert saved.status_code == 200 and saved.json()["source"] == "page"
    assert [e["private"] for e in saved.json()["recipients"]] == [True, False]
    reset = client.post(f"{API}/notify/recipients", json={"reset": True})
    assert reset.json()["source"] == "config.yaml"


# -- a failed job at a site (2026-10-22: these reached nobody until the digest) --


def site_config(workspace: Path, **kw):
    return replace(smtp_config(workspace, **kw), sites={"ACME-TEST": object()})


def failed_dispatch(db: Database, job_id: str = "d1", *, agent: str = "ACME-TEST", kind: str = "capture",
                    detail: str = "NotAuthenticated on disk 2001 of w11",
                    finished: str = "2026-09-14T04:30:00Z", state: str = "failed", evidence: str = "",
                    vm: str = "w11") -> None:
    db.record_dispatch(job_id=job_id, agent=agent, kind=kind, vm=vm,
                       created_utc="2026-09-14T04:00:00Z", payload="{}")
    db.record_result(job_id, status=state, evidence=evidence, detail=detail, finished_utc=finished)


def test_nothing_from_before_the_first_look_is_announced(config_path: Path, workspace: Path):
    config = site_config(workspace)
    db = Database(str(workspace / "r.db"))
    failed_dispatch(db)
    assert notify.ingest_dispatches(config, db, now=NOW) == []
    assert db.get_setting(notify.SETTING_DISPATCH_SINCE) == "2026-09-14T12:00:00Z"
    assert notify.ingest_dispatches(config, db, now=NOW) == []


def test_a_failed_site_backup_is_announced_once_to_each_audience(config_path: Path, workspace: Path):
    config = site_config(workspace)
    db = Database(str(workspace / "r.db"))
    db.set_setting(notify.SETTING_DISPATCH_SINCE, "2026-09-14T00:00:00Z")
    failed_dispatch(db)
    assert notify.ingest_dispatches(config, db, now=NOW) == ["d1", "d1"]
    assert notify.ingest_dispatches(config, db, now=NOW) == []
    rows = {r["transport"]: r for r in db.recent_notifications(10)}
    assert rows["smtp"]["subject"] == "[Bootfact Backup] site ACME-TEST: backup of w11 FAILED"
    assert "NotAuthenticated on disk 2001" in rows["smtp"]["body"]
    assert rows["smtp-short"]["subject"] == "[Bootfact Backup] site ACME-TEST: a backup FAILED"
    assert "w11" not in rows["smtp-short"]["body"] and "NotAuthenticated" not in rows["smtp-short"]["body"]


@pytest.mark.parametrize("change", [
    {"state": "success"}, {"state": "expired"}, {"state": "lost"}, {"kind": "bootcheck"},
    {"agent": "NOT-CONFIGURED"}, {"detail": "w11-pc is unreachable: timed out"},
    {"finished": "2026-09-01T00:00:00Z"},
])
def test_what_is_not_announced(config_path: Path, workspace: Path, change):
    config = site_config(workspace)
    db = Database(str(workspace / "r.db"))
    db.set_setting(notify.SETTING_DISPATCH_SINCE, "2026-09-01T00:00:00Z")
    failed_dispatch(db, **change)
    assert notify.ingest_dispatches(config, db, now=NOW) == []


def test_a_frozen_site_is_not_announced(config_path: Path, workspace: Path, monkeypatch):
    import vmbackup.lifecycle as lifecycle

    config = site_config(workspace)
    db = Database(str(workspace / "r.db"))
    db.set_setting(notify.SETTING_DISPATCH_SINCE, "2026-09-14T00:00:00Z")
    failed_dispatch(db)
    monkeypatch.setattr(lifecycle, "is_watched", lambda name, database: False)
    assert notify.ingest_dispatches(config, db, now=NOW) == []


def test_a_failed_restore_is_announced_as_a_restore(config_path: Path, workspace: Path):
    config = site_config(workspace, to_short=())
    db = Database(str(workspace / "r.db"))
    db.set_setting(notify.SETTING_DISPATCH_SINCE, "2026-09-14T00:00:00Z")
    failed_dispatch(db, kind="restore", detail="restore refused: no space on [scratch]")
    notify.ingest_dispatches(config, db, now=NOW)
    (row,) = db.recent_notifications(10)
    assert row["subject"] == "[Bootfact Backup] site ACME-TEST: restore of w11 FAILED"


def test_a_refused_restore_is_not_announced_a_failed_one_is(config_path: Path, workspace: Path):
    """A restore the agent declined before touching anything (here
    the instant start's network check) reaches no one by e-mail; the page shows it."""
    config = site_config(workspace, to_short=())
    db = Database(str(workspace / "r.db"))
    db.set_setting(notify.SETTING_DISPATCH_SINCE, "2026-09-14T00:00:00Z")
    db.record_dispatch(job_id="r1", agent="ACME-TEST", kind="restore", vm="w11",
                       created_utc="2026-09-14T04:00:00Z", payload="{}")
    db.record_result("r1", status="failed", evidence="", finished_utc="2026-09-14T04:01:00Z",
                     detail="not started connected: the original 'w11' is running on this host",
                     metrics=json.dumps({"status": "refused"}))
    db.record_dispatch(job_id="r2", agent="ACME-TEST", kind="restore", vm="w11",
                       created_utc="2026-09-14T05:00:00Z", payload="{}")
    db.record_result("r2", status="failed", evidence="", finished_utc="2026-09-14T05:04:00Z",
                     detail="virsh blockcopy: error", metrics=json.dumps({"status": "failed"}))
    db.record_dispatch(job_id="c1", agent="ACME-TEST", kind="capture", vm="w11",
                       created_utc="2026-09-14T06:00:00Z", payload="{}")
    db.record_result("c1", status="failed", evidence="", finished_utc="2026-09-14T06:01:00Z",
                     detail="capture refused", metrics=json.dumps({"status": "refused"}))
    assert notify.ingest_dispatches(config, db, now=NOW) == ["r2", "c1"], \
        "a restore that broke and a refused backup still are"


def test_a_failed_storage_move_is_announced(config_path: Path, workspace: Path):
    """Review 2026-10-27: a storage move that failed - one refused because the old
    share is gone, say - reached nobody."""
    config = site_config(workspace, to_short=())
    db = Database(str(workspace / "r.db"))
    db.set_setting(notify.SETTING_DISPATCH_SINCE, "2026-09-14T00:00:00Z")
    failed_dispatch(db, kind="storage", vm="", detail="the current repository /mnt/old cannot be read")
    assert notify.ingest_dispatches(config, db, now=NOW) == ["d1"]
    (row,) = db.recent_notifications(10)
    assert row["subject"] == "[Bootfact Backup] site ACME-TEST: storage move of the repository FAILED"
    assert "cannot be read" in row["body"]


def test_a_failed_docker_restore_check_is_announced_a_refused_one_is_not(config_path: Path, workspace: Path):
    config = site_config(workspace, to_short=())
    db = Database(str(workspace / "r.db"))
    db.set_setting(notify.SETTING_DISPATCH_SINCE, "2026-09-14T00:00:00Z")
    failed_dispatch(db, "d1", kind="bootcheck", vm="portainer",
                    evidence="restore check of portainer from 20261028T000954Z-c9fa4d3a: failed",
                    detail="not proven within 300s: check-portainer-1 (no answer)")
    failed_dispatch(db, "d2", kind="bootcheck", vm="nomad-live",
                    detail="not performed: nomad-live has no health check")
    assert notify.ingest_dispatches(config, db, now=NOW) == ["d1"]
    (row,) = db.recent_notifications(10)
    assert row["subject"] == "[Bootfact Backup] site ACME-TEST: restore check of portainer FAILED"


# -- an unknown count is not a problem ------------------------------------------


def test_an_unknown_count_raises_no_site_problem():
    from vmbackup.health import site_problems

    state = {"sites": [{"name": "ACME-KVM", "admitted": True, "watched": True,
                        "vms_overdue": -1, "bootcheck_failed": -1}]}
    assert site_problems(state, today="2026-10-18") == []
    state["sites"][0].update(vms_overdue=2, bootcheck_failed=1)
    assert {p["kind"] for p in site_problems(state, today="2026-10-18")} == {"overdue", "bootcheck"}


# -- a boot-check test VM left on the hypervisor: e-mailed --


def test_a_kept_throwaway_is_read_from_the_verdict(tmp_path: Path):
    from vmbackup.siteboot import read_verdict

    run = tmp_path / "vmfs-test" / "20261022T030106Z"
    run.mkdir(parents=True)
    (run / "bootcheck.json").write_text(json.dumps({"status": "inconclusive", "kept": True,
                                                    "finished_utc": "2026-10-22T03:30:00Z"}))
    assert read_verdict(run)["kept"] is True
    (run / "bootcheck.json").write_text(json.dumps({"status": "passed"}))
    assert read_verdict(run)["kept"] is False


def test_a_kept_throwaway_is_a_site_problem_once_per_run():
    from vmbackup.health import site_problems

    site = {"name": "ACME-VMWARE", "admitted": True, "watched": True,
            "bootcheck_kept": [{"vm": "vmfs-test", "run": "20261022T030106Z", "status": "inconclusive",
                                "checked_utc": "2026-10-22T03:30:00Z"}]}
    (problem,) = site_problems({"sites": [site]}, today="2026-10-22")
    assert problem["kind"] == "bootcheck_kept"
    assert "vmbackup-bootcheck-vmfs-test" in problem["text"] and "after an inconclusive check" in problem["text"]
    assert problem["key"] == "vmfs-test:20261022T030106Z"
    # The next day is the same alert (no second e-mail); a new kept run is a new one.
    assert site_problems({"sites": [site]}, today="2026-10-23")[0]["key"] == problem["key"]


def test_the_report_block_lists_only_kept_throwaways(tmp_path: Path):
    from vmbackup.health import site_bootchecks

    report = {"bootchecks": {"passed": 1, "inconclusive": 1},
              "vms_detail": [
                  {"name": "a", "bootcheck": {"status": "passed", "run": "r1", "kept": False}},
                  {"name": "b", "bootcheck": {"status": "inconclusive", "run": "r2", "kept": True,
                                              "checked_utc": "2026-10-22T03:30:00Z"}},
                  {"name": "c", "bootcheck": {"status": "failed", "run": "r3"}}]}
    block = site_bootchecks(json.dumps(report))
    assert [v["name"] for v in block["vms"] if v["kept"]] == ["b"]


# -- an instant start still running from its backup (TODO P30's stall alarm) --


def instant_running(db: Database, job_id: str = "i1", *, created: str = "2026-09-14T11:00:00Z",
                    progress: str = "'w11-back' running from 20260914T040000Z-ab12 after 5.1s; moving its disks",
                    instant: bool = True, state: str = "running") -> None:
    params = {"vm": "w11", "instant": True} if instant else {"vm": "w11"}
    db.record_dispatch(job_id=job_id, agent="ACME-TEST", kind="restore", vm="w11", created_utc=created,
                       payload=json.dumps({"job": {"params": params}}))
    db.record_progress(job_id, state=state, detail=progress, percent=-1, at_utc=created)


def test_a_guest_left_running_from_its_backup_is_announced_once(config_path: Path, workspace: Path):
    config = site_config(workspace, to_short=())
    db = Database(str(workspace / "r.db"))
    instant_running(db)
    assert notify.ingest_instant_stalls(config, db, now=NOW) == ["i1"]
    assert notify.ingest_instant_stalls(config, db, now=NOW) == [], "once per job"
    (row,) = db.recent_notifications(10)
    assert row["subject"] == "[Bootfact Backup] site ACME-TEST: w11 still RUNNING FROM ITS BACKUP after 60 min"
    assert "the share is production for it" in row["body"]
    db.record_result("i1", status="failed", evidence="", detail="blockcopy failed",
                     finished_utc="2026-09-14T12:05:00Z")
    db.set_setting(notify.SETTING_DISPATCH_SINCE, "2026-09-14T00:00:00Z")
    assert notify.ingest_dispatches(config, db, now=NOW) == ["i1"], "its failure is still announced"


@pytest.mark.parametrize("change", [
    {"created": "2026-09-14T11:45:00Z"},                        # under half an hour
    {"instant": False},                                         # a plain restore
    {"progress": "serving the backup"},                         # not started from it yet
    {"state": "success"},                                       # finished
])
def test_what_is_not_a_stalled_instant_start(config_path: Path, workspace: Path, change):
    config = site_config(workspace)
    db = Database(str(workspace / "r.db"))
    instant_running(db, **change)
    assert notify.ingest_instant_stalls(config, db, now=NOW) == []
