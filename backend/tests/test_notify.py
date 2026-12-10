"""Notifications: what gets sent, to whom, and what happens when it cannot be.

The failure this feature is guarded against is not "a message was not sent" but
"the appliance believes it is alerting somebody and is not". So the tests that
matter here are about the *negative* cases: a broken transport, a job that failed
in a path nobody instrumented, an appliance that was off while things went wrong,
and a digest that would otherwise quietly stop arriving.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest

from vmbackup.config import load_config
from vmbackup.db import Database
from vmbackup.notify import (
    EVENT_JOB_FAILED,
    EVENT_SCRUB_PROBLEMS,
    EVENT_TEST,
    MAX_BACKLOG_SECONDS,
    SETTING_SINCE,
    NotificationError,
    Notifier,
    digest_due,
    enqueue_digest,
    enqueue_test,
    flush_outbox,
    ingest_jobs,
    ingest_scrub,
    notification_state,
    notification_summary,
    render_digest,
    render_job_outcome,
    render_scrub_outcome,
    render_test,
    webhook_payload,
)
from vmbackup.scrub import STATUS_FAILED, STATUS_OK, STATUS_PROBLEMS

#: The instant these tests live at. `ingest_jobs` refuses to announce anything
#: older than its seven-day backlog bound measured from *now*, so a test that
#: seeds 2026-09-14 has to say when "now" is: otherwise it passes for a week and
#: then fails on the day the seed ages out, for no reason anyone can see.
NOW = datetime(2026, 9, 14, 12, 0, tzinfo=timezone.utc)


def utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=timezone.utc)


def a_config(workspace: Path, **overrides):
    """The fixture config with notifications switched on for a webhook.

    The digest schedule is pinned to UTC so the expected instants below are the
    same on any machine; an empty timezone means server-local time, which would
    make these tests depend on the host clock's zone.
    """
    config = load_config(str(workspace / "config.yaml"))
    digest = replace(config.notify.digest, timezone="UTC")
    notify = replace(
        config.notify,
        enabled=True,
        digest=digest,
        webhook=replace(
            config.notify.webhook, enabled=True, url="https://hooks.example.invalid/x"
        ),
    )
    return replace(config, notify=replace(notify, **overrides))


def digest_config(workspace: Path, **overrides):
    """A config with the daily digest on, pinned to UTC for determinism."""
    base = load_config(str(workspace / "config.yaml")).notify.digest
    return a_config(
        workspace, digest=replace(base, enabled=True, timezone="UTC", **overrides)
    )


def make_db(workspace: Path, name: str = "notify.db") -> Database:
    return Database(str(workspace / name))


def seed_failed_job(
    db: Database,
    *,
    job_id: str = "job1",
    vm: str = "w11",
    status: str = "failed",
    error: str = "qemu-img convert failed for disk 2000",
    finished: str = "2026-09-14T02:10:00Z",
    kind: str = "backup",
    trigger: str = "schedule",
) -> None:
    db.create_job(
        job_id=job_id,
        vm=vm,
        moid="vm-29",
        status="running",
        verify=True,
        backup_type="full",
        trigger=trigger,
        kind=kind,
    )
    db.upsert_disk(
        job_id,
        disk_key="2000",
        status="failed",
        error="conversion failed",
        size_bytes=1024,
        backup_type="full",
    )
    db.update_job(
        job_id, status=status, finished_utc=finished, error=error, started_utc=finished
    )


def seed_scrub(db: Database, *, status: str, problems: int = 0, started: str = "2026-09-14T03:07:00Z"):
    scrub_id = db.start_scrub(when=started)
    db.finish_scrub(
        scrub_id,
        status=status,
        checked=3,
        problems=problems,
        counts={"ok": 3 - problems, "missing": problems} if problems else {"ok": 3},
        problem_images=(
            [
                {
                    "vm": "w11",
                    "disk_key": "2000",
                    "job_id": "job1",
                    "image": "/repo/x.raw",
                    "status": "missing",
                    "detail": "the image file is not on disk",
                }
            ]
            if problems
            else []
        ),
        when=started,
    )
    return scrub_id


# ---------------------------------------------------------------------------
# What gets notified
# ---------------------------------------------------------------------------


def test_a_failed_job_is_queued_once_per_transport(config_path: Path, workspace: Path):
    config = a_config(workspace)
    db = make_db(workspace)
    seed_failed_job(db)

    queued = ingest_jobs(config, db, since_utc="2026-09-14T00:00:00Z", now=NOW)

    assert queued == ["job1"]
    rows = db.recent_notifications(10)
    assert len(rows) == 1
    assert rows[0]["event"] == EVENT_JOB_FAILED
    assert rows[0]["transport"] == "webhook"
    assert rows[0]["status"] == "pending"
    assert "FAILED" in rows[0]["subject"]
    assert "w11" in rows[0]["subject"]


def test_the_same_failure_is_not_announced_twice(config_path: Path, workspace: Path):
    """The scanner runs every minute; the operator must not get a mail a minute."""
    config = a_config(workspace)
    db = make_db(workspace)
    seed_failed_job(db)

    assert ingest_jobs(config, db, since_utc="2026-09-14T00:00:00Z", now=NOW) == ["job1"]
    assert ingest_jobs(config, db, since_utc="2026-09-14T00:00:00Z", now=NOW) == []

    assert len(db.recent_notifications(10)) == 1


def test_both_transports_get_their_own_row(config_path: Path, workspace: Path):
    """A broken webhook must not cause the mail to be sent twice.

    Per-transport rows are what make that true: each is retried on its own.
    """
    config = a_config(workspace)
    config = replace(
        config,
        notify=replace(
            config.notify,
            smtp=replace(
                config.notify.smtp,
                enabled=True,
                host="relay.example.invalid",
                sender="vmbackup@example.invalid",
                recipients=("ops@example.invalid",),
            ),
        ),
    )
    db = make_db(workspace)
    seed_failed_job(db)

    ingest_jobs(config, db, since_utc="2026-09-14T00:00:00Z", now=NOW)

    rows = {row["transport"] for row in db.recent_notifications(10)}
    assert rows == {"smtp", "webhook"}


def test_enabling_notifications_does_not_replay_the_history(
    config_path: Path, workspace: Path
):
    """The fastest way to teach somebody to ignore alerts is a backlog of them."""
    config = a_config(workspace)
    db = make_db(workspace)
    seed_failed_job(db, job_id="old", finished="2026-09-01T02:10:00Z")

    # The watermark is set when the notifier first starts, not when it is asked
    # to scan: anything already finished is in the past.
    assert ingest_jobs(config, db, since_utc="2026-09-14T00:00:00Z", now=NOW) == []


def test_a_backlog_is_bounded(config_path: Path, workspace: Path):
    """An appliance switched back on after a month must not mail a month of news."""
    config = a_config(workspace)
    db = make_db(workspace)
    moment = utc(2026, 9, 14, 12, 0)
    seed_failed_job(db, finished="2026-07-01T02:10:00Z")

    queued = ingest_jobs(
        config,
        db,
        # A watermark far in the past must not resurrect ancient failures.
        since_utc="2020-01-01T00:00:00Z",
        now=moment,
    )

    assert queued == []
    assert MAX_BACKLOG_SECONDS == 7 * 86400


def test_a_recent_failure_behind_the_watermark_is_still_announced(
    config_path: Path, workspace: Path
):
    """The bound trims the backlog, it does not stop normal reporting."""
    config = a_config(workspace)
    db = make_db(workspace)
    seed_failed_job(db, finished="2026-09-14T02:10:00Z")

    queued = ingest_jobs(
        config, db, since_utc="2020-01-01T00:00:00Z", now=utc(2026, 9, 14, 12, 0)
    )

    assert queued == ["job1"]


def test_a_cancelled_job_is_not_notified_by_default(config_path: Path, workspace: Path):
    """A cancel is nearly always the operator who clicked cancel."""
    config = a_config(workspace)
    db = make_db(workspace)
    seed_failed_job(db, status="cancelled", error="Cancelled by operator")

    assert ingest_jobs(config, db, since_utc="2026-09-14T00:00:00Z", now=NOW) == []


def test_a_cancelled_job_is_notified_when_asked(config_path: Path, workspace: Path):
    config = a_config(workspace, on_cancel=True)
    db = make_db(workspace)
    seed_failed_job(db, status="cancelled", error="Cancelled by operator")

    queued = ingest_jobs(config, db, since_utc="2026-09-14T00:00:00Z", now=NOW)

    assert queued == ["job1"]
    assert "cancelled" in db.recent_notifications(1)[0]["subject"]


def test_an_unnotified_job_is_found_whatever_its_kind(config_path: Path, workspace: Path):
    """Restores are derived from the same table, so they are covered for free."""
    config = a_config(workspace)
    db = make_db(workspace)
    seed_failed_job(db, job_id="r1", kind="restore", vm="w11", trigger="manual")

    assert ingest_jobs(config, db, since_utc="2026-09-14T00:00:00Z", now=NOW) == ["r1"]
    assert "restore" in db.recent_notifications(1)[0]["subject"]


def test_nothing_is_queued_when_notifications_are_off(config_path: Path, workspace: Path):
    config = load_config(str(workspace / "config.yaml"))
    db = make_db(workspace)
    seed_failed_job(db)

    assert ingest_jobs(config, db, since_utc="2026-09-14T00:00:00Z", now=NOW) == []
    assert db.recent_notifications(5) == []


def test_a_scrub_that_found_problems_is_notified(config_path: Path, workspace: Path):
    config = a_config(workspace)
    db = make_db(workspace)
    seed_scrub(db, status=STATUS_PROBLEMS, problems=1)

    assert ingest_scrub(config, db) is not None

    row = db.recent_notifications(1)[0]
    assert row["event"] == EVENT_SCRUB_PROBLEMS
    assert "1 stored image(s) failed verification" in row["subject"]
    assert "w11" in row["body"]
    assert "not restorable" in row["body"]


def test_a_clean_scrub_is_not_notified(config_path: Path, workspace: Path):
    """Good news every night is how people learn to ignore the sender."""
    config = a_config(workspace)
    db = make_db(workspace)
    seed_scrub(db, status=STATUS_OK)

    assert ingest_scrub(config, db) is None
    assert db.recent_notifications(5) == []


def test_a_failed_scrub_is_notified_as_a_failure_not_as_clean(
    config_path: Path, workspace: Path
):
    """It found nothing because it never looked, and must not read as 'clean'."""
    config = a_config(workspace)
    db = make_db(workspace)
    scrub_id = db.start_scrub(when="2026-09-14T03:07:00Z")
    db.finish_scrub(scrub_id, status=STATUS_FAILED, error="OSError: not mounted")

    ingest_scrub(config, db)

    row = db.recent_notifications(1)[0]
    assert "did not finish" in row["subject"]
    assert "NOT been verified" in row["body"]
    assert "not mounted" in row["body"]


def test_the_same_scrub_is_not_notified_twice(config_path: Path, workspace: Path):
    config = a_config(workspace)
    db = make_db(workspace)
    seed_scrub(db, status=STATUS_PROBLEMS, problems=1)

    assert ingest_scrub(config, db) is not None
    assert ingest_scrub(config, db) is None


def test_scrub_notifications_can_be_switched_off(config_path: Path, workspace: Path):
    config = a_config(workspace, on_scrub_problems=False)
    db = make_db(workspace)
    seed_scrub(db, status=STATUS_PROBLEMS, problems=1)

    assert ingest_scrub(config, db) is None


# ---------------------------------------------------------------------------
# The digest
# ---------------------------------------------------------------------------


def test_the_digest_names_the_vms_that_need_attention(config_path: Path, workspace: Path):
    """'1 VM is overdue' makes the reader open the UI; naming it does not."""
    config = a_config(workspace)
    db = make_db(workspace)
    seed_failed_job(db, vm="w11", finished="2026-09-14T02:10:00Z")
    db.upsert_schedule(
        "w11",
        {
            "enabled": True,
            "time_of_day": "02:00",
            "days": "mon,tue,wed,thu,fri,sat,sun",
            "full_on": "sun",
            "timezone": "UTC",
        },
    )

    subject, body, worrying = render_digest(config, db, now=utc(2026, 9, 14, 12, 0))

    assert worrying is True
    assert "w11" in body
    assert "Last run failed" in body
    # The subject must agree with the body.
    assert "last run failed" in subject
    assert "everything is protected" not in subject


def test_a_healthy_appliance_says_so(config_path: Path, workspace: Path):
    config = a_config(workspace)
    db = make_db(workspace)

    subject, body, worrying = render_digest(config, db, now=utc(2026, 9, 14, 12, 0))

    assert worrying is False
    assert subject == "[Bootfact Backup] daily digest: everything is protected"
    assert "Overdue            0" in body


def test_the_digest_is_due_once_per_slot(config_path: Path, workspace: Path):
    config = digest_config(workspace)
    db = make_db(workspace)

    # Nothing has ever been sent, so the most recent slot is already owed —
    # catch-up, exactly as for the integrity scrub.
    assert digest_due(config, db, now=utc(2026, 9, 14, 6, 0)) == utc(2026, 9, 13, 7, 0)

    # Deal with that slot, and the next is not owed until its own time.
    assert enqueue_digest(config, db, now=utc(2026, 9, 14, 6, 0)) is not None
    assert digest_due(config, db, now=utc(2026, 9, 14, 6, 30)) is None
    assert digest_due(config, db, now=utc(2026, 9, 14, 7, 0)) == utc(2026, 9, 14, 7, 0)


def test_a_sent_digest_is_not_sent_again(config_path: Path, workspace: Path):
    config = digest_config(workspace)
    db = make_db(workspace)

    assert enqueue_digest(config, db, now=utc(2026, 9, 14, 7, 30)) is not None
    assert enqueue_digest(config, db, now=utc(2026, 9, 14, 8, 0)) is None
    # ... and tomorrow's slot is a different one.
    assert enqueue_digest(config, db, now=utc(2026, 9, 15, 7, 30)) is not None


def test_a_missed_digest_is_caught_up_rather_than_lost(config_path: Path, workspace: Path):
    """The digest is computed at send time, so a late one is still accurate."""
    config = digest_config(workspace)
    db = make_db(workspace)

    # The 07:00 slot, noticed at 23:00 the same day.
    assert digest_due(config, db, now=utc(2026, 9, 14, 23, 0)) == utc(2026, 9, 14, 7, 0)
    # And after a restart the next morning, the previous day is still owed.
    assert digest_due(config, db, now=utc(2026, 9, 15, 6, 0)) == utc(2026, 9, 14, 7, 0)


def test_a_failed_digest_blocks_only_its_own_slot(config_path: Path, workspace: Path):
    """Otherwise one permanently undeliverable digest would end the heartbeat."""
    config = digest_config(workspace)
    db = make_db(workspace)

    first = enqueue_digest(config, db, now=utc(2026, 9, 14, 7, 30))
    assert first == "2026-09-14T07:00:00Z"

    assert digest_due(config, db, now=utc(2026, 9, 15, 7, 30)) == utc(2026, 9, 15, 7, 0)


def test_a_disabled_digest_is_never_due(config_path: Path, workspace: Path):
    config = a_config(workspace)
    db = make_db(workspace)

    assert digest_due(config, db, now=utc(2026, 9, 14, 7, 30)) is None


def test_only_when_problems_skips_a_clean_digest(config_path: Path, workspace: Path):
    config = digest_config(workspace, only_when_problems=True)
    db = make_db(workspace)

    assert enqueue_digest(config, db, now=utc(2026, 9, 14, 7, 30)) is None
    # Nothing was recorded, so once something breaks the digest is still owed.
    assert digest_due(config, db, now=utc(2026, 9, 14, 9, 0)) == utc(2026, 9, 14, 7, 0)


# ---------------------------------------------------------------------------
# Delivery
# ---------------------------------------------------------------------------


def test_a_delivered_notification_is_recorded_as_sent(
    config_path: Path, workspace: Path, monkeypatch
):
    config = a_config(workspace)
    db = make_db(workspace)
    sent: List[Dict[str, Any]] = []

    monkeypatch.setattr(
        "vmbackup.notify.send_webhook",
        lambda *a, **kw: sent.append(kw),
    )

    enqueue_test(config, db)
    results = flush_outbox(config, db)

    assert results == {"sent": 1, "retrying": 0, "failed": 0}
    assert len(sent) == 1
    row = db.recent_notifications(1)[0]
    assert row["status"] == "sent"
    assert row["sent_utc"] is not None
    assert row["attempts"] == 0


def test_a_failed_delivery_is_retried_with_a_growing_delay(
    config_path: Path, workspace: Path, monkeypatch
):
    config = a_config(workspace, retry_seconds=60)
    db = make_db(workspace)

    def refuse(*args, **kwargs):
        raise NotificationError("connection refused")

    monkeypatch.setattr("vmbackup.notify.send_webhook", refuse)

    enqueue_test(config, db)
    moment = utc(2026, 9, 14, 12, 0)

    first = flush_outbox(config, db, now=moment)
    assert first == {"sent": 0, "retrying": 1, "failed": 0}

    row = db.recent_notifications(1)[0]
    assert row["status"] == "pending"
    assert row["attempts"] == 1
    assert row["last_error"] == "connection refused"
    assert row["next_attempt_utc"] == "2026-09-14T12:01:00Z"

    # Not due yet, so nothing is attempted.
    assert flush_outbox(config, db, now=moment) == {
        "sent": 0,
        "retrying": 0,
        "failed": 0,
    }

    # One minute later it is due again, and the backoff has doubled.
    flush_outbox(config, db, now=moment + timedelta(seconds=60))
    row = db.recent_notifications(1)[0]
    assert row["attempts"] == 2
    assert row["next_attempt_utc"] == "2026-09-14T12:03:00Z"


def test_a_permanent_failure_gives_up_and_is_visible(
    config_path: Path, workspace: Path, monkeypatch
):
    """The state that must never be silent: the appliance cannot reach anybody."""
    config = a_config(workspace, max_attempts=2, retry_seconds=5)
    db = make_db(workspace)

    def refuse(*args, **kwargs):
        raise NotificationError("relay refused")

    monkeypatch.setattr("vmbackup.notify.send_webhook", refuse)

    enqueue_test(config, db)
    moment = utc(2026, 9, 14, 12, 0)

    flush_outbox(config, db, now=moment)
    results = flush_outbox(config, db, now=moment + timedelta(seconds=10))

    assert results["failed"] == 1
    row = db.recent_notifications(1)[0]
    assert row["status"] == "failed"
    assert row["attempts"] == 2

    state = notification_state(config, db, now=moment)
    assert state["failed"] == 1
    assert notification_summary(state)["notify_failed"] == 1


def test_one_transports_failure_does_not_stop_another(
    config_path: Path, workspace: Path, monkeypatch
):
    """A broken webhook must not cost the mail."""
    config = a_config(workspace)
    config = replace(
        config,
        notify=replace(
            config.notify,
            smtp=replace(
                config.notify.smtp,
                enabled=True,
                host="relay.example.invalid",
                sender="vmbackup@example.invalid",
                recipients=("ops@example.invalid",),
            ),
        ),
    )
    db = make_db(workspace)

    def refuse(*args, **kwargs):
        raise NotificationError("webhook is down")

    monkeypatch.setattr("vmbackup.notify.send_webhook", refuse)
    monkeypatch.setattr("vmbackup.notify.send_smtp", lambda *a, **kw: None)

    enqueue_test(config, db)
    results = flush_outbox(config, db)

    assert results["sent"] == 1
    assert results["retrying"] == 1
    by_transport = {
        row["transport"]: row["status"] for row in db.recent_notifications(5)
    }
    assert by_transport == {"smtp": "sent", "webhook": "pending"}


def test_an_unexpected_transport_error_is_contained(
    config_path: Path, workspace: Path, monkeypatch
):
    """A bug in a transport must not take the notifier thread down with it."""
    config = a_config(workspace)
    db = make_db(workspace)

    def explode(*args, **kwargs):
        raise ValueError("a bug in the transport")

    monkeypatch.setattr("vmbackup.notify.send_webhook", explode)

    enqueue_test(config, db)
    results = flush_outbox(config, db)

    assert results["failed"] == 1
    row = db.recent_notifications(1)[0]
    assert row["status"] == "failed"
    assert "ValueError" in row["last_error"]


def test_the_webhook_payload_is_self_contained():
    payload = webhook_payload(
        event=EVENT_JOB_FAILED,
        subject="[Bootfact Backup] backup of w11 FAILED",
        body="the long text",
        notification={
            "id": 7,
            "vm": "w11",
            "subject_id": "job1",
            "created_utc": "2026-09-14T02:10:00Z",
        },
    )

    assert payload["event"] == "job_failed"
    assert payload["vm"] == "w11"
    assert payload["subject_id"] == "job1"
    assert payload["notification_id"] == 7
    assert payload["text"] == "the long text"
    # A chat webhook should be able to render something without knowing our
    # models, so the text is repeated verbatim.
    assert json.dumps(payload)


def test_the_smtp_message_carries_filterable_headers(
    config_path: Path, workspace: Path, monkeypatch
):
    """So these can be filed automatically rather than filtered by subject."""
    config = a_config(workspace)
    config = replace(
        config,
        notify=replace(
            config.notify,
            smtp=replace(
                config.notify.smtp,
                enabled=True,
                host="relay.example.invalid",
                port=25,
                sender="vmbackup@example.invalid",
                recipients=("ops@example.invalid", "oncall@example.invalid"),
                starttls=False,
                timeout_seconds=1,
            ),
        ),
    )

    captured = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            captured["host"] = host

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def ehlo(self):
            return None

        def send_message(self, message, to_addrs=None):
            captured["message"] = message
            captured["to_addrs"] = to_addrs

    monkeypatch.setattr("smtplib.SMTP", FakeSMTP)

    from vmbackup.notify import send_smtp

    send_smtp(
        config,
        subject="[Bootfact Backup] test",
        body="hello",
        event=EVENT_TEST,
    )

    message = captured["message"]
    assert message["X-VMBackup-Event"] == "test"
    assert message["Auto-Submitted"] == "auto-generated"
    assert captured["to_addrs"] == ["ops@example.invalid", "oncall@example.invalid"]


# ---------------------------------------------------------------------------
# The Notifier
# ---------------------------------------------------------------------------


def test_the_first_start_records_a_watermark(config_path: Path, workspace: Path):
    """So switching notifications on does not replay the whole history."""
    config = a_config(workspace)
    db = make_db(workspace)
    seed_failed_job(db, job_id="ancient", finished="2026-01-01T00:00:00Z")

    notifier = Notifier(config, db)
    notifier.start()
    try:
        since = db.get_setting(SETTING_SINCE)
        assert since is not None
        assert notifier.tick()["sent"] == 0
        # The ancient failure is behind the watermark and is not announced.
        assert db.recent_notifications(5) == []
    finally:
        notifier.stop()


def test_the_watermark_does_not_move_on_restart(config_path: Path, workspace: Path):
    config = a_config(workspace)
    db = make_db(workspace)

    first = Notifier(config, db)
    first.start()
    first.stop()
    original = db.get_setting(SETTING_SINCE)

    second = Notifier(config, db)
    second.start()
    second.stop()

    assert db.get_setting(SETTING_SINCE) == original


def test_a_disabled_notifier_does_not_start_a_thread(config_path: Path, workspace: Path):
    config = load_config(str(workspace / "config.yaml"))
    notifier = Notifier(config, make_db(workspace))

    notifier.start()

    assert notifier._thread is None
    assert notifier.tick() == {"sent": 0, "retrying": 0, "failed": 0}


def test_a_tick_announces_and_delivers(
    config_path: Path, workspace: Path, monkeypatch
):
    """The whole path in one call: scan, queue, deliver, record."""
    config = a_config(workspace)
    db = make_db(workspace)
    db.set_setting(SETTING_SINCE, "2026-09-14T00:00:00Z")
    seed_failed_job(db, finished="2026-09-14T02:10:00Z")

    delivered: List[Dict[str, Any]] = []
    monkeypatch.setattr(
        "vmbackup.notify.send_webhook", lambda *a, **kw: delivered.append(kw)
    )

    results = Notifier(config, db).tick(now=utc(2026, 9, 14, 12, 0))

    assert results["sent"] == 1
    assert len(delivered) == 1
    assert db.recent_notifications(1)[0]["status"] == "sent"


def test_a_tick_keeps_going_when_building_notifications_fails(
    config_path: Path, workspace: Path, monkeypatch
):
    """The outbox flush must still run: an alert already queued is still due."""
    config = a_config(workspace)
    db = make_db(workspace)
    enqueue_test(config, db)

    def explode(*args, **kwargs):
        raise RuntimeError("scan blew up")

    monkeypatch.setattr("vmbackup.notify.ingest_jobs", explode)
    monkeypatch.setattr("vmbackup.notify.send_webhook", lambda *a, **kw: None)

    results = Notifier(config, db).tick(now=utc(2026, 9, 14, 12, 0))

    assert results["sent"] == 1


# ---------------------------------------------------------------------------
# What monitoring is told
# ---------------------------------------------------------------------------


def test_the_state_reports_capability_not_configuration(
    config_path: Path, workspace: Path
):
    """`enabled` answers "can this appliance reach anybody?"."""
    configured_but_toothless = replace(
        load_config(str(workspace / "config.yaml")).notify,
        enabled=True,
        webhook=replace(
            load_config(str(workspace / "config.yaml")).notify.webhook, enabled=False
        ),
    )
    config = replace(
        load_config(str(workspace / "config.yaml")), notify=configured_but_toothless
    )
    state = notification_state(config, make_db(workspace))

    assert state["configured"] is True
    assert state["enabled"] is False
    assert state["transports"] == []


def test_the_summary_numbers_are_always_integers(config_path: Path, workspace: Path):
    """A Zabbix trigger that has to cope with null is a trigger that stops working."""
    config = a_config(workspace)
    state = notification_state(config, make_db(workspace))

    for key, value in notification_summary(state).items():
        assert isinstance(value, int), f"{key} is {type(value).__name__}"


def test_the_state_never_leaks_the_webhook_url(config_path: Path, workspace: Path):
    """It is as sensitive as the API token when it carries a hook token."""
    config = a_config(workspace)
    config = replace(
        config,
        notify=replace(
            config.notify,
            webhook=replace(
                config.notify.webhook,
                url="https://hooks.example.invalid/services/SECRETTOKEN",
            ),
        ),
    )

    state = notification_state(config, make_db(workspace))

    assert "SECRETTOKEN" not in json.dumps(state)
    assert "hooks.example.invalid" not in json.dumps(state)


def test_the_settings_view_exposes_no_addresses(config_path: Path, workspace: Path):
    config = a_config(workspace)
    config = replace(
        config,
        notify=replace(
            config.notify,
            webhook=replace(
                config.notify.webhook, url="https://hooks.example.invalid/T0KEN"
            ),
            smtp=replace(
                config.notify.smtp,
                enabled=True,
                host="relay.internal",
                sender="vmbackup@internal",
                recipients=("ops@internal",),
            ),
        ),
    )

    sanitized = config.sanitized()

    assert sanitized["notify_enabled"] is True
    assert sanitized["notify_transports"] == ["smtp", "webhook"]
    assert "T0KEN" not in json.dumps(sanitized)
    assert "relay.internal" not in json.dumps(sanitized)
    assert "ops@internal" not in json.dumps(sanitized)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def test_a_job_message_says_what_broke_and_what_is_still_safe():
    subject, body = render_job_outcome(
        {
            "id": "abc",
            "vm": "mail01",
            "kind": "backup",
            "status": "failed",
            "trigger": "schedule",
            "started_utc": "2026-09-14T02:00:00Z",
            "finished_utc": "2026-09-14T02:10:00Z",
            "backup_type": "incremental",
            "error": "qemu-img convert failed for disk 2000 (exit code 1)",
            "disks": [
                {"disk_key": "2000", "status": "failed", "error": "conversion failed"},
                {"disk_key": "2001", "status": "skipped", "error": None},
            ],
        }
    )

    assert subject == "[Bootfact Backup] backup of mail01 FAILED"
    assert "qemu-img convert failed" in body
    assert "incremental" in body
    assert "schedule" in body
    # The reader's first question after "it failed" is "am I still protected?".
    assert "previous good backup is unaffected" in body
    assert "2001  skipped" in body


def test_a_cancelled_message_reads_differently_from_a_failure():
    subject, body = render_job_outcome(
        {"id": "abc", "vm": "w11", "kind": "backup", "status": "cancelled"}
    )

    assert "was cancelled" in subject
    assert "FAILED" not in subject


def test_a_scrub_message_lists_the_failing_images():
    subject, body = render_scrub_outcome(
        {
            "status": STATUS_PROBLEMS,
            "checked": 25,
            "problems": 3,
            "counts": {"ok": 22, "missing": 2, "mismatch": 1},
            "last_started_utc": "2026-09-14T03:07:00Z",
            "last_finished_utc": "2026-09-14T03:14:00Z",
            "problem_images": [
                {
                    "vm": "w11",
                    "disk_key": "2000",
                    "status": "missing",
                    "detail": "the image file is not on disk",
                }
            ],
        }
    )

    assert "3 stored image(s) failed verification" in subject
    assert "22  ok" in body
    assert "the image file is not on disk" in body
    # The list is capped, and the message must say so rather than look complete.
    assert "and 2 more (list truncated)" in body


def test_the_test_message_says_what_it_proves(config_path: Path, workspace: Path):
    subject, body = render_test(a_config(workspace))

    assert subject == "[Bootfact Backup] test notification"
    assert "webhook" in body
    assert "can reach you" in body


def test_the_managers_host_can_send_an_alert_through_the_managers_transports(
    config_path: Path, workspace: Path, monkeypatch
):
    """The Docker install's weekly refresh, when it fails or is undone (2026-10-31)."""
    from vmbackup.notify import EVENT_HOST, enqueue_alert

    config = a_config(workspace)
    db = make_db(workspace)
    sent: List[Dict[str, Any]] = []
    monkeypatch.setattr("vmbackup.notify.send_webhook", lambda *a, **kw: sent.append(kw))

    assert enqueue_alert(config, db, "the weekly refresh failed and was undone",
                         "bootfact-manager:abc-202611011200 did not serve")
    results = flush_outbox(config, db)

    assert results["sent"] == 1 and len(sent) == 1
    row = db.recent_notifications(1)[0]
    assert row["event"] == EVENT_HOST
    assert row["subject"] == "[Bootfact Backup] the weekly refresh failed and was undone"
    with pytest.raises(ValueError):
        enqueue_alert(config, db, "   ")
