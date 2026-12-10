"""Telling somebody when something breaks.

Before this, the appliance computed ``overdue``, ``last_failed`` and
``scrub_problems`` and told nobody: a failed backup was visible only to whoever
opened the UI or happened to be watching Zabbix. This module is the part that
reaches out.

Four decisions shape it, and each follows from the failure mode being guarded
against — which is not "a message was not sent" but **"the appliance believes it
is alerting somebody and is not"**, because that removes the reason to go and
look.

**The outbox is a table, not a queue.** One row per (event, subject, transport),
written before any delivery is attempted. A restart does not lose an alert that
has already been decided on, "did we tell anybody?" survives the process, and a
unique index makes the whole thing idempotent — which matters because the scanner
below runs every minute.

**Notifications are derived from database state, not fired from hooks.** A job's
outcome is read back from the ``jobs`` table rather than pushed from the code
that finishes it. That way a job that failed in a path nobody thought to
instrument — a worker crash, or a job marked failed at startup after a reboot —
is still noticed. Hooks only cover the paths their author remembered.

**A transport failure is per-transport.** A broken webhook must not cause the
mail to be sent twice. Rows are retried with a backoff and, after
``max_attempts``, left in ``failed`` where ``/monitor`` reports them and a Zabbix
trigger fires.

**The digest is a heartbeat.** By default it is sent every day whether or not
anything is wrong, because then its *absence* is also an alarm. Silence from a
backup appliance should never be ambiguous.

See ``docs/NOTIFICATIONS.md``.
"""

from __future__ import annotations

import json
import re
import smtplib
import ssl
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Any, Dict, List, Optional, Tuple

from . import __version__
from .config import Config
from .db import Database
from .errors import VmbackupError
from .health import (
    has_problems,
    health_summary,
    protection_problems,
    site_problems,
    sites_state,
    vm_health,
)
from .logging_setup import LoggerLike, NullLogger
from .snapaudit import describe as describe_snapshot
from .snapaudit import old_snapshot_state
from .scheduler import latest_slot, next_instant
from .scrub import (
    COMPLETED_STATUSES,
    STATUS_FAILED,
    STATUS_NEVER,
    STATUS_PROBLEMS,
    scrub_state,
)
from .util import age_seconds, to_iso, utcnow, utcnow_iso

#: What every subject starts with, so a mail filter can pick these out. The
#: product's name as people see it; the code underneath is still `vmbackup`.
SUBJECT_PREFIX = "[Bootfact Backup]"

EVENT_JOB_FAILED = "job_failed"
EVENT_JOB_CANCELLED = "job_cancelled"
EVENT_SCRUB_PROBLEMS = "scrub_problems"
EVENT_SCRUB_FAILED = "scrub_failed"
EVENT_SITE_PROBLEM = "site_problem"
#: An instant start whose guest runs from the backup longer than it should (TODO P30).
EVENT_INSTANT_STALLED = "instant_stalled"
EVENT_UNRESTORABLE = "backup_unrestorable"
EVENT_OLD_SNAPSHOT = "old_snapshot"
EVENT_DIGEST = "digest"
#: The weekly proof report (P3, vmbackup.proof), to its own recipients if set.
EVENT_PROOF = "proof"
EVENT_TEST = "test"
#: Something the manager's own host reports through it (``vmbackup notify --alert``):
#: the Docker install's weekly refresh, when it failed or was undone.
EVENT_HOST = "host"
#: The manager's or a desk's weekly scan of its own system (an agent's is a site problem).
EVENT_SYSTEM_SCAN = "system_scan"

#: What a public address is told about each kind of desk problem (vmbackup.desks).
DESK_PROBLEMS = {
    "stale": "a restore desk has stopped reporting",
    "update": "an appliance machine runs an older release",
    "mount": "a restore desk does not mount a repository",
}

#: The two e-mail rows an event gets (vmbackup.recipients): the full text for the
#: private addresses, a short one for the public addresses.
TRANSPORT_SMTP = "smtp"
TRANSPORT_SMTP_SHORT = "smtp-short"

#: What a public address is told about each kind of site problem: the kind, in
#: words, never the machine, host, path or error the full text carries.
SHORT_SITE_PROBLEMS = {
    "stale": "has stopped reporting",
    "error": "reports an error",
    "share": "has a problem with its backup storage",
    "malware": "has a malware finding in a backup",
    "proxmox": "has a hypervisor problem",
    "host": "has a problem on its agent machine",
    "repository": "is running out of backup space",
    "syscan": "has a malware scan problem on its agent machine",
    "inventory": "sees no machines on its hypervisor",
    "logging": "has a logging problem",
    "scrub": "has a backup integrity problem",
    "bootcheck": "has a backup that failed its boot check",
    "bootcheck_stale": "has boot proofs that are getting old",
    "bootcheck_stalled": "has backups whose boot checks have stopped",
    "bootcheck_kept": "has a boot-check test VM left on its hypervisor",
    "offsite": "has offsite copies that are late",
    "archive": "has machines without this month's archive copy",
    "offsite_bucket": "has an offsite bucket that is not removing old copies",
    "renamed": "has a renamed machine",
    "overdue": "has backups that are overdue",
}

#: Where the record of "from when are job outcomes notified?" lives.
SETTING_SINCE = "notify.since_utc"
#: From when a failed job at a site is announced: set the first time it is looked
#: for, so a manager that learns to announce them does not replay the last week.
SETTING_DISPATCH_SINCE = "notify.dispatch_since_utc"
#: The site jobs whose failure is announced one by one. A failed boot check is the
#: site problem "failed their boot check"; offsite copies have their own alarm.
DISPATCH_KINDS_ANNOUNCED = ("capture", "restore", "storage", "bootcheck")
#: Of the boot checks, only a Docker restore check's failed verdict is announced
#: here: every other boot check reaches the site's report and its own alert, and a
#: check refused (no health check, nothing stored) is a decision, not a failure.
_DOCKER_CHECK_FAILED = re.compile(r"^restore check of .+: failed$")
#: What each announced kind is called in the alert.
_DISPATCH_WHAT = {"capture": "backup", "storage": "storage move", "bootcheck": "restore check"}
#: A machine that did not answer is retried every 30 minutes (vmbackup.scheduler):
#: announcing each try would mail a sleeping laptop's night. The overdue alarm
#: catches one that never answers.
_UNREACHABLE = re.compile(r"\bis unreachable: ")

#: How old a failure may be and still be worth announcing.
#:
#: Jobs that failed while the appliance was switched off are still real failures
#: nobody was told about, so they are notified on the next start. But an
#: appliance that has been in a cupboard for a month should not wake up and mail
#: a month of old news, so the backlog is bounded.
MAX_BACKLOG_SECONDS = 7 * 86400

#: How many outbox rows a single pass will attempt.
BATCH_SIZE = 20

#: Delivered rows are pruned after this long. Failures are kept: they are the
#: evidence that something could not be delivered.
KEEP_SENT_DAYS = 30

#: Longest a single delivery may take before the transport gives up.
MAX_RETRY_SECONDS = 3600


class NotificationError(VmbackupError):
    """A message could not be delivered."""

    code = "notification_failed"
    http_status = 502


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _friendly_age(seconds: Optional[int]) -> str:
    if seconds is None:
        return "never"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def _underlined(title: str) -> str:
    return f"{title}\n{'-' * len(title)}"


def transports_for(config: Config, database: Optional[Database]) -> List[str]:
    """The outbox rows an event gets: ``smtp`` while a private address is listed,
    ``smtp-short`` while a public one is, then the webhook."""
    from .recipients import effective  # noqa: PLC0415

    names = config.notify.transports()
    if TRANSPORT_SMTP not in names:
        return names
    entries, _ = effective(config, database)
    if not entries:
        return names   # no list to split (a configuration without its smtp section)
    out = [TRANSPORT_SMTP] if any(e["private"] for e in entries) else []
    if any(not e["private"] for e in entries):
        out.append(TRANSPORT_SMTP_SHORT)
    return out + [n for n in names if n != TRANSPORT_SMTP]


def short_message(what: str, *, site: str = "") -> Tuple[str, str]:
    """The subject and body a public address gets: what happened, where to look."""
    where = f"site {site}" if site else "Bootfact Backup"
    subject = f"{SUBJECT_PREFIX} {what}" if not site else f"{SUBJECT_PREFIX} site {site}: {what}"
    body = "\n".join([
        f"{what[:1].upper()}{what[1:]}." if not site else f"Site {site} {what}.",
        "",
        f"Look at {where} in the Bootfact web interface for the details.",
        "This address gets short messages only; machine names and errors are not sent to it.",
    ])
    return subject, body


def short_digest(subject: str, worrying: bool) -> Tuple[str, str]:
    """The digest for a public address: its headline (counts only, never a name)."""
    headline = subject.replace(SUBJECT_PREFIX, "").strip()
    subject_out, body = short_message(headline)
    if not worrying:
        body = body.replace("for the details.", "if you want the details.")
    return subject_out, body


def _queue(database: Database, transports: List[str], *, event: str, subject_id: str,
           subject: str, body: str, short: Tuple[str, str], vm: str = "",
           when: Optional[str] = None) -> List[str]:
    """One outbox row per transport; the short row carries only the short text."""
    created_on = []
    for transport in transports:
        text = short if transport == TRANSPORT_SMTP_SHORT else (subject, body)
        kwargs = {"when": when} if when else {}
        created = database.enqueue_notification(
            event=event, subject_id=subject_id, vm=vm, transport=transport,
            subject=text[0], body=text[1], **kwargs)
        if created is not None:
            created_on.append(transport)
    return created_on


def render_job_outcome(job: Dict[str, Any]) -> Tuple[str, str]:
    """The subject and body for a job that has just finished badly."""
    vm = job.get("vm") or "?"
    kind = job.get("kind") or "backup"
    status = job.get("status") or "failed"
    trigger = job.get("trigger") or "manual"

    if status == "cancelled":
        subject = f"{SUBJECT_PREFIX} {kind} of {vm} was cancelled"
    else:
        subject = f"{SUBJECT_PREFIX} {kind} of {vm} FAILED"

    lines = [
        f"The {kind} job for '{vm}' ended as '{status}'.",
        "",
        f"  VM          {vm}",
        f"  Job         {job.get('id')}",
        f"  Kind        {kind}",
        f"  Status      {status}",
        f"  Started by  {trigger}",
        f"  Started     {job.get('started_utc') or job.get('created_utc')}",
        f"  Finished    {job.get('finished_utc')}",
    ]
    if kind == "backup":
        lines.append(f"  Type        {job.get('backup_type') or 'full'}")

    error = job.get("error")
    if error:
        lines += ["", _underlined("What went wrong"), error]

    disks = job.get("disks") or []
    if disks:
        lines += ["", _underlined("Disks")]
        for disk in disks:
            detail = f"  {disk.get('disk_key')}  {disk.get('status')}"
            if disk.get("error"):
                detail += f"  ({disk['error']})"
            lines.append(detail)

    lines += [
        "",
        "The previous good backup is unaffected and remains restorable.",
        "Job log: /var/log/vmbackup/",
    ]

    return subject, "\n".join(lines)


def render_scrub_outcome(scrub: Dict[str, Any]) -> Tuple[str, str]:
    """The subject and body for an integrity sweep that found or hit trouble."""
    status = scrub.get("status")
    checked = scrub.get("checked") or 0
    problems = scrub.get("problems") or 0

    if status == STATUS_FAILED:
        subject = SUBJECT_PREFIX + " integrity verification did not finish"
        intro = (
            "The scheduled integrity sweep ran but could not complete, so the "
            "stored images have NOT been verified."
        )
    else:
        subject = f"{SUBJECT_PREFIX} {problems} stored image(s) failed verification"
        intro = (
            "The scheduled integrity sweep found stored images that cannot be "
            "relied on. A backup you may be counting on is not restorable."
        )

    lines = [
        intro,
        "",
        f"  Started   {scrub.get('last_started_utc')}",
        f"  Finished  {scrub.get('last_finished_utc')}",
        f"  Checked   {checked} image(s)",
        f"  Problems  {problems}",
    ]

    counts = scrub.get("counts") or {}
    if counts:
        lines += ["", _underlined("By outcome")]
        for name in sorted(counts):
            lines.append(f"  {counts[name]:5}  {name}")

    images = scrub.get("problem_images") or []
    if images:
        lines += ["", _underlined("Failing images")]
        for image in images:
            lines.append(
                f"  {image.get('vm') or '?':24} disk {image.get('disk_key') or '?':5} "
                f"{image.get('status')}"
            )
            if image.get("detail"):
                lines.append(f"      {image['detail']}")
        if problems > len(images):
            lines.append(
                f"  ... and {problems - len(images)} more (list truncated)"
            )

    error = scrub.get("error")
    if error:
        lines += ["", _underlined("What went wrong"), error]

    lines += [
        "",
        "Run 'vmbackup verify' on the appliance for the full detail. Images "
        "reported as 'removed' were pruned or deleted on purpose and are not "
        "a fault.",
    ]

    return subject, "\n".join(lines)


def render_digest(
    config: Config,
    database: Database,
    *,
    now: Optional[datetime] = None,
) -> Tuple[str, str, bool]:
    """The daily state-of-protection message.

    Returns ``(subject, body, has_problems)``. Everything here comes from
    :mod:`vmbackup.health`, the same computation `/monitor` serves, so the digest
    and the dashboard cannot tell different stories.
    """
    moment = now or utcnow()
    now_epoch = moment.timestamp()

    scrub = scrub_state(config, database, now=moment)
    vms = vm_health(config, database, now_epoch=now_epoch, scrub=scrub)
    summary = health_summary(vms)
    problems = protection_problems(vms)
    worrying = has_problems(problems)

    # Remote sites, from the same helper the per-site alerts use.
    site_list: List[Dict[str, str]] = []
    site_count = len(getattr(config, "sites", None) or {})
    if site_count:
        state = sites_state(database, configured=set(config.sites), now_epoch=now_epoch, config=config)
        site_list = site_problems(state, today=moment.strftime("%Y-%m-%d"))
        worrying = worrying or bool(site_list)

    # Snapshots anybody left on any VM, from the last scan.
    snaps = old_snapshot_state(config, database, now_epoch=now_epoch)
    worrying = worrying or bool(snaps["count"])

    # The NAS snapshots that make each backup share recoverable.
    from .nassnaps import nas_snapshot_state  # noqa: PLC0415

    nas = nas_snapshot_state(config, database, now_epoch=now_epoch)
    nas_wrong = [row for row in nas["datasets"] if row["problem"]]
    worrying = worrying or bool(nas_wrong)

    if worrying:
        # Built from the problems that are actually present. A subject reading
        # "0 overdue, 0 failed" while the body lists something else teaches the
        # reader to distrust the subject — the one part they always see.
        headline: List[str] = []
        for key, label in (
            ("unrestorable", "with no restorable backup"),
            ("scrub_problem_images", "image(s) failing verification"),
            ("overdue", "overdue"),
            ("last_failed", "last run failed"),
            ("skipped", "succeeded but skipped something"),
            ("never_backed_up", "scheduled but never backed up"),
            ("definition_missing", "without a VM definition"),
        ):
            count = len(problems[key])
            if count:
                headline.append(f"{count} {label}")
        if site_list:
            headline.append(f"{len(site_list)} site problem(s)")
        if snaps["count"]:
            headline.append(f"{snaps['count']} old snapshot(s)")
        if nas_wrong:
            headline.append(f"{len(nas_wrong)} backup dataset(s) without a recent NAS snapshot")
        subject = SUBJECT_PREFIX + " daily digest: " + ", ".join(headline)
    else:
        subject = SUBJECT_PREFIX + " daily digest: everything is protected"

    lines = [
        f"Protection state at {to_iso(moment)}.",
        "",
        _underlined("Summary"),
        f"  VMs known          {summary['vms_total']}",
        f"  Scheduled          {summary['vms_scheduled']}",
        f"  Overdue            {summary['vms_overdue']}",
        f"  Never backed up    {summary['vms_never_backed_up']}",
        f"  Last run failed    {summary['vms_last_failed']}",
        f"  Skipped something  {summary.get('vms_skipped_something', 0)}",
        f"  Not restorable     {summary.get('vms_unrestorable', 0)}",
        f"  Oldest good backup {_friendly_age(summary['oldest_success_age_seconds'])} ago",
    ]

    def section(title: str, entries: List[Dict[str, Any]], detail) -> None:
        if not entries:
            return
        lines.extend(["", _underlined(title)])
        for vm in entries:
            lines.append(f"  {vm['name']}: {detail(vm)}")

    section(
        "No restorable backup (the newest backup cannot be restored from disk)",
        problems.get("unrestorable") or [],
        lambda vm: (
            f"{vm.get('restore_problem') or 'not restorable'}; newest restorable point: "
            f"{vm.get('restorable_point_utc') or 'none'}"
        ),
    )
    section(
        "Overdue (no successful backup within their schedule)",
        problems["overdue"],
        lambda vm: (
            f"last success {_friendly_age(vm['last_success_age_seconds'])} ago, "
            f"allowed {_friendly_age(vm['max_gap_seconds'])}"
        ),
    )
    section(
        "Scheduled but never backed up",
        problems["never_backed_up"],
        lambda vm: "nothing is protected",
    )
    section(
        "Last run failed",
        problems["last_failed"],
        lambda vm: f"{vm['last_status']}: {vm['last_error'] or 'no reason recorded'}",
    )
    section(
        "Succeeded, but skipped something (part of the machine is not in the backup)",
        problems.get("skipped") or [],
        lambda vm: "; ".join(vm.get("last_skipped") or []) or "skipped something",
    )
    section(
        "Images that failed integrity verification",
        problems["scrub_problem_images"],
        lambda vm: f"{vm['scrub_problem_images']} image(s)",
    )
    section(
        "Backed up without the VM definition",
        problems["definition_missing"],
        lambda vm: "only a similar VM could be rebuilt, not this one",
    )

    if nas["configured"]:
        lines += ["", _underlined("NAS snapshots of the backup shares")]
        if nas_wrong:
            lines += [f"  {row['nas']} {row['dataset']}: {row['problem']}" for row in nas_wrong]
        else:
            lines.append(f"  All {nas['count']} dataset(s) have a snapshot within {nas['max_age_hours']} h.")

    if site_count:
        lines += ["", _underlined("Remote sites")]
        if site_list:
            lines += [f"  {item['site']}: {item['text']}" for item in site_list]
        else:
            lines.append(f"  All {site_count} site(s) reporting, no problems.")

    if snaps["enabled"]:
        lines += ["", _underlined(f"Snapshots older than {snaps['threshold_days']} days")]
        lines += [f"  {describe_snapshot(entry)}" for entry in snaps["snapshots"]]
        # What was looked at, so "none" is never read as "none anywhere".
        vcenter = snaps.get("vcenter") or "the manager's vCenter"
        vcenter_old = sum(1 for entry in snaps["snapshots"] if not entry.get("site"))
        if not snaps.get("vcenter_configured", True):
            pass  # no vCenter on this manager: the sites' lines below are the whole picture
        elif not snaps["checked"]:
            last = snaps["scanned_utc"]
            lines.append(
                f"  vCenter {vcenter}: could not check: "
                + (f"the last good scan is from {last}" if last else "no scan has completed")
                + (f"; last error: {snaps['error']}" if snaps["error"] else "")
                + "."
            )
        else:
            lines.append(f"  vCenter {vcenter}: {vcenter_old or 'none'} old on {snaps['vms_scanned']} VM(s)"
                         + (f" ({snaps['templates']} on templates, not counted)" if snaps.get("templates") else "")
                         + ".")
        if snaps["unreadable"]:
            lines.append(f"  vCenter {vcenter}: could not read: {', '.join(snaps['unreadable'])}")
        for row in snaps.get("sites") or []:
            if row["state"] == "vcenter":
                continue
            if row["state"] == "none":
                lines.append(f"  {row['site']} ({row['hypervisor']}): no snapshots to check.")
            elif row["state"] == "not_reported":
                lines.append(f"  {row['site']} ({row['hypervisor']}): not checked - its agent does not list "
                             "them yet (update it).")
            elif row["state"] == "unreadable":
                lines.append(f"  {row['site']} ({row['hypervisor']}): could not check - its agent could not "
                             "list its hypervisor's VMs.")
            else:
                found = sum(1 for entry in snaps["snapshots"] if entry.get("site") == row["site"])
                lines.append(f"  {row['site']} ({row['hypervisor']}): {found or 'none'} old on {row['vms']} VM(s)"
                             + (f"; could not read: {', '.join(row['unreadable'])}" if row["unreadable"] else "")
                             + ".")

    lines += ["", _underlined("Repository integrity")]
    if not scrub["enabled"]:
        lines.append("  Scheduled verification is switched off.")
    elif scrub["status"] == STATUS_NEVER:
        lines.append("  No sweep has run yet.")
    else:
        lines.append(
            f"  Last sweep: {scrub['status']}, {scrub['checked']} image(s) checked "
            f"{_friendly_age(scrub['last_age_seconds'])} ago"
        )
        if scrub["status"] in COMPLETED_STATUSES and scrub["problems"]:
            lines.append(f"  {scrub['problems']} image(s) failed verification.")
        if scrub["status"] == STATUS_FAILED:
            lines.append(f"  The last sweep did not finish: {scrub['error']}")

    stats = database.notification_stats()
    lines += ["", _underlined("Delivery")]
    lines.append(f"  Transport(s)   {', '.join(config.notify.transports()) or 'none'}")
    lines.append(f"  Sent           {stats['sent']}")
    lines.append(f"  Pending        {stats['pending']}")
    lines.append(f"  Failed         {stats['failed']}")
    if stats["last_error"]:
        lines.append(f"  Last error     {stats['last_error']}")

    lines += [
        "",
        "This digest is sent every day so that its absence is itself a signal: "
        "if it stops arriving, the appliance is not running.",
    ]

    return subject, "\n".join(lines), worrying


def render_test(config: Config) -> Tuple[str, str]:
    """A message that proves the pipeline works, and says what it proves."""
    transports = ", ".join(config.notify.transports()) or "none"
    subject = SUBJECT_PREFIX + " test notification"
    body = "\n".join(
        [
            "This is a test notification from Bootfact Backup.",
            "",
            f"  Appliance        {config.vsphere.host}",
            f"  Config           {config.path}",
            f"  Transport(s)     {transports}",
            f"  Sent at          {utcnow_iso()}",
            f"  Version          {__version__}",
            "",
            "If you are reading this, the appliance can reach you. Failures of "
            "backup and restore jobs, integrity-verification problems and the "
            "daily digest will arrive the same way.",
        ]
    )
    return subject, body


# ---------------------------------------------------------------------------
# Transports
# ---------------------------------------------------------------------------


def send_smtp(
    config: Config,
    *,
    subject: str,
    body: str,
    event: str,
    log: Optional[LoggerLike] = None,
    recipients: Optional[Tuple[str, ...]] = None,
) -> None:
    """Deliver one message. Raises :class:`NotificationError` on any failure."""
    logger = log or NullLogger()
    smtp = config.notify.smtp
    if recipients is None:
        recipients = tuple(smtp.recipients)
        # The proof report may go to a reader who gets none of the alerts.
        if event == EVENT_PROOF and config.notify.proof.recipients:
            recipients = tuple(config.notify.proof.recipients)
    if not recipients:
        raise NotificationError("no recipient is listed for this message any more")

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = smtp.sender
    message["To"] = ", ".join(recipients)
    # A header a mail rule can filter on, so these can be filed automatically.
    message["X-VMBackup-Event"] = event
    message["Auto-Submitted"] = "auto-generated"
    message.set_content(body)

    context = ssl.create_default_context()
    if not smtp.verify_ssl:
        # Documented as a weakening. An internal relay with a self-signed
        # certificate is the usual reason, and the alternative is no mail at all.
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE

    password = ""
    if smtp.user:
        password = config.notify.smtp_password()

    try:
        if smtp.implicit_tls:
            with smtplib.SMTP_SSL(
                smtp.host, smtp.port, timeout=smtp.timeout_seconds, context=context
            ) as client:
                _login_and_send(client, smtp, password, message, recipients)
        else:
            with smtplib.SMTP(
                smtp.host, smtp.port, timeout=smtp.timeout_seconds
            ) as client:
                client.ehlo()
                if smtp.starttls:
                    client.starttls(context=context)
                    client.ehlo()
                _login_and_send(client, smtp, password, message, recipients)
    except (smtplib.SMTPException, OSError, ssl.SSLError) as exc:
        raise NotificationError(
            f"SMTP delivery to {smtp.host}:{smtp.port} failed: {exc}"
        ) from None

    logger.debug(
        f"Notification '{subject}' sent by SMTP to {len(recipients)} recipient(s)"
    )


def _login_and_send(client, smtp, password: str, message: EmailMessage, recipients=None) -> None:
    if smtp.user:
        client.login(smtp.user, password)
    client.send_message(message, to_addrs=list(recipients if recipients is not None else smtp.recipients))


def webhook_payload(
    *,
    event: str,
    subject: str,
    body: str,
    notification: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """The JSON body a webhook receives.

    A flat, stable shape: an integration should not have to version-match the
    appliance's internal models. ``text`` repeats the mail body so a chat webhook
    can render something useful without parsing anything.
    """
    row = notification or {}
    return {
        "appliance": "vmbackup",
        "version": __version__,
        "event": event,
        "subject": subject,
        "text": body,
        "created_utc": row.get("created_utc") or utcnow_iso(),
        "vm": row.get("vm"),
        "subject_id": row.get("subject_id"),
        "notification_id": row.get("id"),
    }


def send_webhook(
    config: Config,
    *,
    event: str,
    subject: str,
    body: str,
    notification: Optional[Dict[str, Any]] = None,
    log: Optional[LoggerLike] = None,
) -> None:
    """POST the notification as JSON. Raises on any failure."""
    logger = log or NullLogger()
    webhook = config.notify.webhook
    url = config.notify.webhook_url()
    # urllib would also open file: and ftp: URLs; a webhook is only ever http(s).
    if not url.lower().startswith(("https://", "http://")):
        raise NotificationError("the webhook URL must start with https:// or http://")

    payload = webhook_payload(
        event=event, subject=subject, body=body, notification=notification
    )
    data = json.dumps(payload).encode("utf-8")

    request = urllib.request.Request(url, data=data, method="POST")  # noqa: S310 - http(s) only, checked above
    request.add_header("Content-Type", "application/json")
    request.add_header("User-Agent", f"vmbackup/{__version__}")
    for name, value in webhook.headers.items():
        request.add_header(name, value)

    context = None
    if url.lower().startswith("https") and not webhook.verify_ssl:
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE

    try:
        with urllib.request.urlopen(  # noqa: S310 - http(s) only, checked above
            request, timeout=webhook.timeout_seconds, context=context
        ) as response:
            status = getattr(response, "status", 200)
            if status >= 300:
                raise NotificationError(
                    f"webhook returned HTTP {status}"
                )
    except urllib.error.HTTPError as exc:
        # The body usually says why, and "400" alone sends people to the server
        # logs for something the server already told us.
        detail = ""
        try:
            detail = exc.read(500).decode("utf-8", errors="replace").strip()
        except Exception:  # pragma: no cover - defensive
            pass
        raise NotificationError(
            f"webhook returned HTTP {exc.code}" + (f": {detail}" if detail else "")
        ) from None
    except (urllib.error.URLError, OSError, ssl.SSLError) as exc:
        raise NotificationError(f"webhook delivery failed: {exc}") from None

    logger.debug(f"Notification '{subject}' posted to the webhook")


def deliver(
    config: Config,
    notification: Dict[str, Any],
    *,
    log: Optional[LoggerLike] = None,
    database: Optional[Database] = None,
) -> None:
    """Send one outbox row through the transport it was queued for.

    The addresses are read when it is sent, so a public address taken off the
    list gets nothing more, and one made private gets its next message in full.
    """
    from .recipients import addresses, stored  # noqa: PLC0415

    transport = notification.get("transport")
    subject = notification.get("subject") or ""
    body = notification.get("body") or ""
    event = notification.get("event") or ""

    if transport in (TRANSPORT_SMTP, TRANSPORT_SMTP_SHORT):
        if transport == TRANSPORT_SMTP_SHORT:
            recipients = addresses(config, database, private=False)
        elif event == EVENT_PROOF and config.notify.proof.recipients:
            recipients = tuple(config.notify.proof.recipients)
        else:
            # None: the file's own list (send_smtp reads notify.smtp.to).
            recipients = addresses(config, database, private=True) if stored(database) is not None else None
        send_smtp(config, subject=subject, body=body, event=event, log=log, recipients=recipients)
        return

    if transport == "webhook":
        send_webhook(
            config,
            event=notification.get("event") or "",
            subject=subject,
            body=body,
            notification=notification,
            log=log,
        )
        return

    raise NotificationError(f"unknown notification transport: {transport!r}")


# ---------------------------------------------------------------------------
# What to notify about
# ---------------------------------------------------------------------------


def ingest_jobs(
    config: Config,
    database: Database,
    *,
    since_utc: Optional[str],
    now: Optional[datetime] = None,
    log: Optional[LoggerLike] = None,
) -> List[str]:
    """Queue notifications for job outcomes that have not been announced.

    Driven by the ``jobs`` table rather than by hooks in the code that finishes a
    job, so a failure in any path — including one added later by somebody who did
    not know this module exists — is still announced.
    """
    logger = log or NullLogger()
    notify = config.notify
    transports = transports_for(config, database)
    if not transports:
        return []

    statuses = []
    if notify.on_failure:
        statuses.append("failed")
    if notify.on_cancel:
        statuses.append("cancelled")
    if not statuses:
        return []

    horizon = None
    if since_utc:
        parsed = _parse_iso(since_utc)
        if parsed is not None:
            horizon = min(parsed, (now or utcnow()) - timedelta(seconds=0))
    if horizon is None:
        horizon = (now or utcnow()) - timedelta(seconds=MAX_BACKLOG_SECONDS)

    # Never announce anything older than the backlog bound, however long the
    # watermark has been in place.
    floor = (now or utcnow()) - timedelta(seconds=MAX_BACKLOG_SECONDS)
    if horizon < floor:
        horizon = floor

    queued: List[str] = []
    for job in database.jobs_needing_notification(
        since_utc=_iso(horizon), statuses=statuses
    ):
        subject, body = render_job_outcome(job)
        event = (
            EVENT_JOB_CANCELLED if job["status"] == "cancelled" else EVENT_JOB_FAILED
        )
        kind = job.get("kind") or "backup"
        short = short_message(f"a {kind} was cancelled" if job["status"] == "cancelled"
                              else f"a {kind} FAILED")
        for transport in _queue(database, transports, event=event, subject_id=str(job["id"]),
                                subject=subject, body=body, short=short, vm=str(job.get("vm") or ""),
                                when=job.get("finished_utc") or utcnow_iso()):
            queued.append(job["id"])
            logger.info(
                f"Queued a {event} notification for {job.get('vm')} "
                f"(job {job['id']}) via {transport}"
            )

    return queued


def render_dispatch_failure(job: Dict[str, Any]) -> Tuple[str, str]:
    """The full text for a failed job at a site, for the private addresses."""
    site = str(job.get("agent") or "?")
    what = _DISPATCH_WHAT.get(str(job.get("kind") or ""), str(job.get("kind") or "job"))
    # A storage move is about the site's repository, not one machine.
    vm = str(job.get("vm") or "") or ("the repository" if job.get("kind") == "storage" else "?")
    subject = f"{SUBJECT_PREFIX} site {site}: {what} of {vm} FAILED"
    reason = str(job.get("detail") or job.get("error") or "").strip() or "the agent gave no reason"
    lines = [
        f"The {what} of '{vm}' at site {site} failed.",
        "",
        f"  Site        {site}",
        f"  Machine     {vm}",
        f"  Job         {job.get('id')}",
        f"  Sent        {job.get('created_utc')}",
        f"  Finished    {job.get('finished_utc')}",
        "",
        _underlined("What went wrong"),
        reason,
        "",
        "The previous good backup is unaffected and remains restorable.",
        "The Jobs page shows the job; the runbook's 'A backup failed overnight' lists the usual causes.",
    ]
    return subject, "\n".join(lines)


def _refused(job: Dict[str, Any]) -> bool:
    """Whether a site job was declined before it did anything (``metrics.status``)."""
    try:
        metrics = json.loads(job.get("metrics") or "{}")
    except (TypeError, ValueError):
        return False
    return isinstance(metrics, dict) and metrics.get("status") == "refused"


def ingest_dispatches(
    config: Config,
    database: Database,
    *,
    now: Optional[datetime] = None,
    log: Optional[LoggerLike] = None,
) -> List[str]:
    """Queue one alert per failed backup or restore at a site.

    The manager's own jobs table is empty since it stopped backing up (TODO P27),
    so a site's failed night used to reach nobody until the digest. Same rules as
    :func:`ingest_jobs`: once per job, nothing from before the watermark, nothing
    older than the backlog bound, frozen sites and unreachable machines left out.
    """
    from .lifecycle import is_watched  # noqa: PLC0415

    logger = log or NullLogger()
    if not config.notify.on_failure:
        return []
    transports = transports_for(config, database)
    if not transports:
        return []
    moment = now or utcnow()
    since = database.get_setting(SETTING_DISPATCH_SINCE)
    if not since:
        database.set_setting(SETTING_DISPATCH_SINCE, _iso(moment))
        logger.info(f"Failed site jobs are announced from {_iso(moment)}; earlier ones are not")
        return []
    floor = _iso(moment - timedelta(seconds=MAX_BACKLOG_SECONDS))
    queued: List[str] = []
    for job in database.failed_dispatches_needing_notification(
            since_utc=max(since, floor), kinds=list(DISPATCH_KINDS_ANNOUNCED)):
        agent = str(job.get("agent") or "")
        if agent not in (getattr(config, "sites", None) or {}) or not is_watched(agent, database):
            continue
        if _UNREACHABLE.search(str(job.get("detail") or "")):
            continue
        if job.get("kind") == "bootcheck" and not _DOCKER_CHECK_FAILED.match(str(job.get("evidence") or "")):
            continue
        if job.get("kind") == "restore" and _refused(job):
            # No alert for a refused restore (2026-10-28). The agent declined
            # before touching anything (a twin of a running original, a name taken,
            # no backup seen to boot), and a restore is always sent by hand from the
            # page, which shows the reason to the person who sent it.
            continue
        subject, body = render_dispatch_failure(job)
        what = _DISPATCH_WHAT.get(str(job.get("kind") or ""), str(job.get("kind") or "job"))
        short = short_message(f"a {what} FAILED", site=agent)
        for transport in _queue(database, transports, event=EVENT_JOB_FAILED, subject_id=str(job["id"]),
                                subject=subject, body=body, short=short, vm=str(job.get("vm") or ""),
                                when=str(job.get("finished_utc") or "") or None):
            queued.append(str(job["id"]))
            logger.info(f"Queued a failed-{what} notification for {job.get('vm')} at {agent} "
                        f"(job {job['id']}) via {transport}")
    return queued


#: How long a guest started from its backup may run from it before the move to the
#: host's storage counts as stalled. A 15 GiB guest moved in under 4 minutes on
#: acme-kvm (2026-10-28); half an hour is far past a healthy move, and short enough
#: that the share - production for that guest until the move ends - is not
#: forgotten.
INSTANT_STALL_SECONDS = 30 * 60


def ingest_instant_stalls(
    config: Config,
    database: Database,
    *,
    now: Optional[datetime] = None,
    log: Optional[LoggerLike] = None,
) -> List[str]:
    """Queue one alert per instant start still running from its backup after
    :data:`INSTANT_STALL_SECONDS` (TODO P30's stall alarm).

    Until every disk has moved, the new guest reads and writes over the network
    to the site's backup share: a lost share is a crashed guest. The job's
    progress says when it started from the backup; one that never started is a
    slow job, not a guest at risk, and is left to the failure alert.
    """
    from .lifecycle import is_watched  # noqa: PLC0415

    logger = log or NullLogger()
    if not config.notify.on_failure:
        return []
    transports = transports_for(config, database)
    if not transports:
        return []
    moment = now or utcnow()
    cutoff = _iso(moment - timedelta(seconds=INSTANT_STALL_SECONDS))
    queued: List[str] = []
    for job in database.unsettled_dispatches(kind="restore", created_before=cutoff):
        try:
            params = (json.loads(job.get("payload") or "{}").get("job") or {}).get("params") or {}
        except (ValueError, AttributeError):
            continue
        progress = str(job.get("progress") or "")
        if params.get("instant") is not True or (" running from " not in progress and " moved to " not in progress):
            continue
        agent = str(job.get("agent") or "")
        if agent not in (getattr(config, "sites", None) or {}) or not is_watched(agent, database):
            continue
        started = _parse_iso(str(job.get("created_utc") or ""))
        minutes = int((moment - started).total_seconds() // 60) if started else INSTANT_STALL_SECONDS // 60
        vm = str(job.get("vm") or "")
        subject = f"{SUBJECT_PREFIX} site {agent}: {vm} still RUNNING FROM ITS BACKUP after {minutes} min"
        body = "\n".join([
            _underlined(f"Instant recovery of {vm} has not finished moving"),
            "",
            f"Site:      {agent}",
            f"Job:       {job.get('id')}",
            f"Sent:      {job.get('created_utc')}",
            f"Progress:  {progress}",
            "",
            "The new guest runs from the site's backup share until every disk has moved to",
            "the host's storage. Until then the share is production for it: if the share or",
            "the agent goes away, the guest crashes. A healthy move takes minutes.",
            "",
            "Look at the job on the Jobs page and at the host (virsh domjobinfo, or",
            "virsh blockjob <guest> <disk> --info). Do not restart the agent or unmount",
            "the share while the guest runs from it.",
        ])
        short = short_message(f"{vm} still running from its backup", site=agent)
        for transport in _queue(database, transports, event=EVENT_INSTANT_STALLED,
                                subject_id=f"{job['id']}:stalled", subject=subject, body=body, short=short, vm=vm):
            queued.append(str(job["id"]))
            logger.info(f"Queued an instant-start stall notification for {vm} at {agent} "
                        f"(job {job['id']}) via {transport}")
    return queued


def ingest_scrub(
    config: Config,
    database: Database,
    *,
    log: Optional[LoggerLike] = None,
) -> Optional[str]:
    """Queue a notification for the newest integrity sweep, if it warrants one.

    Only the newest is considered: an appliance that was off while three sweeps
    failed needs to hear about the current state, not three times about history.
    """
    logger = log or NullLogger()
    if not config.notify.on_scrub_problems:
        return None

    transports = transports_for(config, database)
    if not transports:
        return None

    scrub = scrub_state(config, database)
    status = scrub.get("status")

    if status == STATUS_FAILED:
        event = EVENT_SCRUB_FAILED
    elif status == STATUS_PROBLEMS:
        event = EVENT_SCRUB_PROBLEMS
    else:
        # 'ok', 'running' and 'never' are not worth a message.
        return None

    subject_id = str(scrub.get("last_started_utc") or status)
    subject, body = render_scrub_outcome(scrub)

    short = short_message("integrity verification did not finish" if event == EVENT_SCRUB_FAILED
                          else "stored backups failed integrity verification")
    queued = None
    for transport in _queue(database, transports, event=event, subject_id=subject_id,
                            subject=subject, body=body, short=short):
        queued = subject_id
        logger.info(f"Queued an integrity notification ({event}) via {transport}")

    return queued


def ingest_sites(
    config: Config,
    database: Database,
    *,
    now: Optional[datetime] = None,
    log: Optional[LoggerLike] = None,
) -> List[str]:
    """Queue a notification for each problem a remote site has, once.

    A site that went quiet used to be visible only on the Agents page: on
    2026-09-24 all three sites went stale and stayed so for a week. The outbox's
    unique (event, subject, transport) index plus the key from
    :func:`site_problems` decide how often each kind is sent.
    """
    logger = log or NullLogger()
    if not getattr(config.notify, "on_site_problems", True):
        return []
    transports = transports_for(config, database)
    if not transports or not getattr(config, "sites", None):
        return []
    moment = now or utcnow()
    state = sites_state(database, configured=set(config.sites), now_epoch=moment.timestamp(), config=config)
    queued: List[str] = []
    for problem in site_problems(state, today=moment.strftime("%Y-%m-%d")):
        subject_id = f"{problem['site']}:{problem['kind']}:{problem['key']}"
        subject = f"{SUBJECT_PREFIX} site {problem['site']}: {problem['text']}"[:200]
        body = "\n".join([
            f"Remote site {problem['site']} {problem['text']}.",
            "",
            "Seen by the appliance from the site's own report. The Agents page shows",
            "the full report; this alert is sent once per "
            + ("silence." if problem["kind"] == "stale" else
               "distinct error." if problem["kind"] == "error" else "day while it lasts."),
        ])
        short = short_message(SHORT_SITE_PROBLEMS.get(problem["kind"], "needs attention"),
                              site=problem["site"])
        for transport in _queue(database, transports, event=EVENT_SITE_PROBLEM, subject_id=subject_id,
                                subject=subject, body=body, short=short):
            queued.append(subject_id)
            logger.info(f"Queued a site notification ({subject_id}) via {transport}")
    return queued


def ingest_system_scans(
    config: Config,
    database: Database,
    *,
    now: Optional[datetime] = None,
    log: Optional[LoggerLike] = None,
    rows: Optional[List[Dict[str, Any]]] = None,
) -> List[str]:
    """Queue a notification for the manager's or a desk's system-scan problem
    (vmbackup.syscan), or a desk the manager has stopped hearing from, left on an
    older release or not mounting a repository it is configured for
    (vmbackup.desks), once a day while it stands;
    an agent's comes as a site problem."""
    from . import syscan  # noqa: PLC0415

    logger = log or NullLogger()
    transports = transports_for(config, database)
    if not transports:
        return []
    moment = now or utcnow()
    queued: List[str] = []
    if rows is None:
        from .desks import desks_state  # noqa: PLC0415

        rows = syscan.machines(config, database, now=moment.timestamp())
        # A desk the manager has stopped hearing from, left on an older release
        # than the manager's, or not mounting a repository it is configured for
        # (vmbackup.desks).
        rows += [{"machine": f"desk {r['name']}", "state": {}, "problem": r[field], "kind": kind}
                 for r in desks_state(getattr(config, "desks", {}) or {}, now=moment.timestamp())["desks"]
                 for field, kind in (("stale_problem", "stale"), ("release_problem", "update"),
                                    ("mount_problem", "mount"))
                 if r[field]]
    for row in rows:
        if not row["problem"]:
            continue
        if row.get("kind") in DESK_PROBLEMS:
            kind = row["kind"]
            subject_id = f"{row['machine']}:{kind}:{moment.strftime('%Y-%m-%d')}"
            for transport in _queue(database, transports, event=EVENT_SYSTEM_SCAN, subject_id=subject_id,
                                    subject=f"{SUBJECT_PREFIX} {row['machine']}: {row['problem']}"[:200],
                                    body=f"The {row['machine']}: {row['problem']}.\n\nSent once a day while it lasts.",
                                    short=short_message(DESK_PROBLEMS[kind])):
                queued.append(subject_id)
                logger.info(f"Queued a desk {kind} notification ({subject_id}) via {transport}")
            continue
        infected = (row["state"].get("last") or {}).get("verdict") == "infected"
        subject_id = f"{row['machine']}:{'infected' if infected else 'scan'}:{moment.strftime('%Y-%m-%d')}"
        subject = f"{SUBJECT_PREFIX} {row['machine']}: {row['problem']}"[:200]
        body = "\n".join([
            f"The {row['machine']}'s weekly malware scan of its own system: {row['problem']}.",
            "",
            "From vmbackup-syscan on that machine (docs/ADMIN-GUIDE.md, malware scans of the",
            "appliances). Sent once a day while it lasts.",
        ])
        short = short_message("malware found on an appliance machine" if infected
                              else "a malware scan problem on an appliance machine")
        for transport in _queue(database, transports, event=EVENT_SYSTEM_SCAN, subject_id=subject_id,
                                subject=subject, body=body, short=short):
            queued.append(subject_id)
            logger.info(f"Queued a system scan notification ({subject_id}) via {transport}")
    return queued


def ingest_unrestorable(
    config: Config,
    database: Database,
    *,
    now: Optional[datetime] = None,
    log: Optional[LoggerLike] = None,
    vms: Optional[List[Dict[str, Any]]] = None,
) -> List[str]:
    """Queue a notification for each scheduled VM with no restorable backup.

    Once per VM per newest backup: a new backup that is still not restorable is
    news, the same state on the next tick is not. Measured 2026-10-01: two VMs
    showed "success" while their incrementals pointed at deleted parents.
    """
    logger = log or NullLogger()
    if not getattr(config.notify, "on_unrestorable", True):
        return []
    transports = transports_for(config, database)
    if not transports:
        return []
    if vms is None:
        vms = vm_health(config, database, now_epoch=(now or utcnow()).timestamp())
    queued: List[str] = []
    for vm in vms:
        if not vm.get("no_restorable_backup"):
            continue
        subject_id = f"{vm['name']}:{vm.get('newest_held_job_id') or 'none'}"
        point = vm.get("restorable_point_utc")
        subject = f"{SUBJECT_PREFIX} {vm['name']}: no restorable backup"
        body = "\n".join([
            f"The newest backup of {vm['name']} cannot be restored from what is on disk:",
            f"  {vm.get('restore_problem') or 'not restorable'}",
            "",
            (f"The newest point that can be restored is {point}." if point
             else "No held backup of this VM can be restored."),
            "Its next scheduled run goes full automatically when the chain is not intact.",
        ])
        short = short_message("a scheduled machine has no restorable backup")
        for transport in _queue(database, transports, event=EVENT_UNRESTORABLE, subject_id=subject_id,
                                subject=subject, body=body, short=short, vm=str(vm["name"])):
            queued.append(subject_id)
            logger.info(f"Queued an unrestorable-backup notification for {vm['name']} via {transport}")
    return queued


def ingest_old_snapshots(
    config: Config,
    database: Database,
    *,
    now: Optional[datetime] = None,
    log: Optional[LoggerLike] = None,
) -> List[str]:
    """Queue one notification per snapshot that has crossed the age threshold.

    Keyed on VM, name and creation time, so a snapshot is announced once, and a
    new snapshot with a reused name is announced again.
    """
    logger = log or NullLogger()
    if not getattr(config.notify, "on_old_snapshots", True):
        return []
    transports = transports_for(config, database)
    if not transports:
        return []
    state = old_snapshot_state(config, database, now_epoch=(now or utcnow()).timestamp())
    queued: List[str] = []
    for entry in state["snapshots"]:
        subject_id = f"{entry['vm']}:{entry['snapshot']}:{entry['created_utc']}"
        subject = (
            f"{SUBJECT_PREFIX} {entry['vm']}: snapshot \"{entry['snapshot']}\" is "
            f"{entry['age_days']} days old"
        )
        body = "\n".join([
            f"A snapshot on {entry['vm']} is older than {state['threshold_days']} days:",
            f"  {describe_snapshot(entry)}",
            "",
            "A snapshot is not a backup. The VM keeps writing to a growing delta, which",
            "costs performance and datastore space, and removing it later takes longer.",
            "If nothing needs it, delete it in vSphere (Snapshots > Manage).",
            "This is sent once per snapshot; the daily digest lists it until it is gone.",
        ])
        short = short_message(f"a machine carries a snapshot older than {state['threshold_days']} days")
        for transport in _queue(database, transports, event=EVENT_OLD_SNAPSHOT, subject_id=subject_id,
                                subject=subject, body=body, short=short, vm=entry["vm"]):
            queued.append(subject_id)
            logger.info(f"Queued an old-snapshot notification for {entry['vm']} via {transport}")
    return queued


def digest_due(
    config: Config,
    database: Database,
    *,
    now: Optional[datetime] = None,
) -> Optional[datetime]:
    """The digest slot that is owed, or None.

    Catch-up semantics, like the integrity scrub and for the same reason: the
    digest is *computed at send time*, so a late one is still accurate, and
    skipping it would cost a day of the heartbeat. Each slot has its own
    ``subject_id``, so a digest that fails permanently blocks only that day.
    """
    digest = config.notify.digest
    if not (config.notify.usable() and digest.enabled):
        return None

    moment = now or utcnow()
    slot = latest_slot(
        time_of_day=digest.time_of_day,
        days=digest.days,
        timezone_name=digest.timezone,
        now=moment,
    )
    if slot is None:
        return None

    # Any row for this slot — sent, pending or failed — means it has been dealt
    # with. Retrying a failed delivery is the outbox's job, not the scheduler's.
    existing = database.latest_notification_for_subject(EVENT_DIGEST, _iso(slot))
    if existing is not None:
        return None

    return slot


def enqueue_digest(
    config: Config,
    database: Database,
    *,
    log: Optional[LoggerLike] = None,
    now: Optional[datetime] = None,
    force: bool = False,
) -> Optional[str]:
    """Build and queue the digest for the owed slot.

    With ``only_when_problems`` set, a clean repository queues nothing — and
    records that decision nowhere, so the next tick rebuilds and re-decides. That
    is deliberate: the state can change during the day, and a digest that was
    skipped at 07:00 because everything was fine should not be sent at 15:00
    because something broke. That case is already covered by the job-failure
    notification.
    """
    logger = log or NullLogger()
    moment = now or utcnow()
    slot = moment if force else digest_due(config, database, now=moment)
    if slot is None:
        return None

    subject, body, worrying = render_digest(config, database, now=moment)
    if config.notify.digest.only_when_problems and not worrying and not force:
        logger.debug("Digest skipped: only_when_problems is set and all is well")
        return None

    subject_id = _iso(slot)
    queued = None
    for _ in _queue(database, transports_for(config, database), event=EVENT_DIGEST,
                    subject_id=subject_id, subject=subject, body=body,
                    short=short_digest(subject, worrying)):
        queued = subject_id
    if queued:
        logger.info(f"Queued the daily digest for {subject_id}")

    return queued


def proof_due(config: Config, database: Database, *, now: Optional[datetime] = None) -> Optional[datetime]:
    """The proof report's slot that is owed, or None (catch-up, like the digest)."""
    proof = config.notify.proof
    if not (config.notify.usable() and proof.enabled):
        return None
    slot = latest_slot(time_of_day=proof.time_of_day, days=proof.days,
                       timezone_name=proof.timezone, now=now or utcnow())
    if slot is None or database.latest_notification_for_subject(EVENT_PROOF, _iso(slot)) is not None:
        return None
    return slot


def enqueue_proof(config: Config, database: Database, *, log: Optional[LoggerLike] = None,
                  now: Optional[datetime] = None, force: bool = False) -> Optional[str]:
    """Build and queue the weekly proof report for its owed slot (or now, with
    ``force``). E-mail only: it is written for a person to read."""
    from .proof import build, render  # noqa: PLC0415

    logger = log or NullLogger()
    moment = now or utcnow()
    # A forced send takes the owed slot when there is one, so the Notifier's
    # catch-up of that slot cannot send the same report again (2026-10-14:
    # enabling it and sending one by hand produced two, a minute apart).
    slot = proof_due(config, database, now=moment)
    if slot is None and force:
        slot = moment
    if slot is None:
        return None
    zone = None
    if config.notify.proof.timezone:
        from zoneinfo import ZoneInfo  # noqa: PLC0415

        zone = ZoneInfo(config.notify.proof.timezone)
    subject, body = render(build(config, database, now=moment), zone=zone)
    subject_id = _iso(slot)
    if TRANSPORT_SMTP not in config.notify.transports():
        logger.warning("Proof report not queued: it is e-mail only and notify.smtp is off")
        return None
    # Its own list (notify.proof.to) gets it whole; otherwise the private
    # addresses do, and the public ones the short form.
    rows = ([TRANSPORT_SMTP] if config.notify.proof.recipients else
            [t for t in transports_for(config, database) if t in (TRANSPORT_SMTP, TRANSPORT_SMTP_SHORT)])
    short_subject = subject.replace(SUBJECT_PREFIX, "").strip()
    if _queue(database, rows, event=EVENT_PROOF, subject_id=subject_id, subject=subject, body=body,
              short=short_message(short_subject)):
        logger.info(f"Queued the weekly proof report for {subject_id}")
        return subject_id
    return None


def enqueue_test(
    config: Config,
    database: Database,
    *,
    log: Optional[LoggerLike] = None,
) -> List[int]:
    """Queue a test message through every enabled transport."""
    subject, body = render_test(config)
    short = short_message("test message: this address receives the short alerts")
    created: List[int] = []
    for transport in transports_for(config, database):
        text = short if transport == TRANSPORT_SMTP_SHORT else (subject, body)
        identifier = database.enqueue_notification(
            event=EVENT_TEST,
            # Unique per attempt, so a second test run is not deduplicated away.
            subject_id=utcnow_iso(),
            transport=transport,
            subject=text[0],
            body=text[1],
        )
        if identifier is not None:
            created.append(identifier)

    return created


def enqueue_alert(
    config: Config,
    database: Database,
    what: str,
    detail: str = "",
) -> List[str]:
    """Queue a one-off alert from the manager's host, through every enabled transport.

    ``what`` is the headline, in the words the short alerts use (no machine names:
    a public address gets it as it is); ``detail`` goes only to the full ones.
    """
    what = " ".join(what.split())
    if not what:
        raise ValueError("an alert needs a headline")
    subject = f"{SUBJECT_PREFIX} {what}"
    body = "\n".join([f"{what[:1].upper()}{what[1:]}.", ""] + ([detail.strip(), ""] if detail.strip() else [])
                      + ["Sent by the manager's host (vmbackup notify --alert)."])
    return _queue(database, transports_for(config, database), event=EVENT_HOST,
                  subject_id=utcnow_iso(), subject=subject, body=body, short=short_message(what))


def flush_outbox(
    config: Config,
    database: Database,
    *,
    now: Optional[datetime] = None,
    log: Optional[LoggerLike] = None,
) -> Dict[str, int]:
    """Attempt delivery of every outbox row that is due.

    One transport's failure never stops another row, and a failure is recorded
    with a backoff rather than retried immediately: a relay that is down stays
    down for a while, and hammering it helps nobody.
    """
    logger = log or NullLogger()
    moment = now or utcnow()
    results = {"sent": 0, "retrying": 0, "failed": 0}

    for row in database.ready_notifications(now=_iso(moment), limit=BATCH_SIZE):
        try:
            deliver(config, row, log=logger, database=database)
        except NotificationError as exc:
            attempts = int(row.get("attempts") or 0) + 1
            final = attempts >= config.notify.max_attempts
            delay = min(
                config.notify.retry_seconds * (2 ** (attempts - 1)),
                MAX_RETRY_SECONDS,
            )
            database.mark_notification_failed(
                int(row["id"]),
                error=str(exc),
                next_attempt_utc=_iso(moment + timedelta(seconds=delay)),
                final=final,
            )
            if final:
                results["failed"] += 1
                logger.error(
                    f"Notification {row['id']} ({row['event']}/{row['transport']}) "
                    f"gave up after {attempts} attempt(s): {exc}"
                )
            else:
                results["retrying"] += 1
                logger.warning(
                    f"Notification {row['id']} ({row['event']}/{row['transport']}) "
                    f"failed, retrying in {delay}s: {exc}"
                )
        except Exception as exc:  # noqa: BLE001 - a transport bug must not kill the loop
            database.mark_notification_failed(
                int(row["id"]),
                error=f"{type(exc).__name__}: {exc}",
                next_attempt_utc=None,
                final=True,
            )
            results["failed"] += 1
            logger.error(f"Notification {row['id']} raised unexpectedly: {exc}")
        else:
            database.mark_notification_sent(int(row["id"]), when=_iso(moment))
            results["sent"] += 1
            logger.info(
                f"Notification '{row['subject']}' delivered via {row['transport']}"
            )

    return results


class Notifier:
    """Runs the outbox, the failure scan and the daily digest on one thread.

    Shaped like :class:`vmbackup.scheduler.Scheduler` and
    :class:`vmbackup.scrub.Scrubber`: a daemon thread, a poll loop, and a
    ``tick`` that takes an explicit ``now`` so the behaviour is testable without
    a clock or a mail server.
    """

    def __init__(
        self,
        config: Config,
        database: Database,
        log: Optional[LoggerLike] = None,
    ) -> None:
        self.config = config
        self.db = database
        self.log: LoggerLike = log or NullLogger()

        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._pruned_utc: Optional[str] = None

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if not self.config.notify.usable():
            if self.config.notify.enabled:
                self.log.warning(
                    "Notifications are enabled but no transport is configured; "
                    "nothing will be sent"
                )
            else:
                self.log.info("Notifications are disabled in the configuration")
            return

        # Record the point from which job outcomes are announced, once. Without
        # it, switching notifications on would replay every failure in the
        # history — the fastest way to teach an operator to ignore the alerts.
        since = self.db.get_setting(SETTING_SINCE)
        if not since:
            since = utcnow_iso()
            self.db.set_setting(SETTING_SINCE, since)
            self.log.info(
                f"Notifications start from {since}; earlier job outcomes are not "
                "announced"
            )

        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="vmbackup-notifier", daemon=True
        )
        self._thread.start()
        self.log.info(
            "Notifier started (transports: "
            f"{', '.join(self.config.notify.transports())}, "
            f"digest: {'on' if self.config.notify.digest.enabled else 'off'})"
        )

    def stop(self, timeout: int = 10) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None

    def _loop(self) -> None:
        interval = max(5, self.config.notify.poll_seconds)
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:  # pragma: no cover - defensive
                self.log.error(f"Notifier tick failed: {exc}")
            if self._stop.wait(interval):
                break

    # -- the work ----------------------------------------------------------

    def tick(self, now: Optional[datetime] = None) -> Dict[str, int]:
        """One pass: announce, digest, deliver."""
        moment = now or utcnow()
        if not self.config.notify.usable():
            return {"sent": 0, "retrying": 0, "failed": 0}

        try:
            ingest_jobs(
                self.config,
                self.db,
                since_utc=self.db.get_setting(SETTING_SINCE),
                now=moment,
                log=self.log,
            )
            ingest_dispatches(self.config, self.db, now=moment, log=self.log)
            ingest_instant_stalls(self.config, self.db, now=moment, log=self.log)
            ingest_scrub(self.config, self.db, log=self.log)
            ingest_sites(self.config, self.db, now=moment, log=self.log)
            ingest_system_scans(self.config, self.db, now=moment, log=self.log)
            ingest_unrestorable(self.config, self.db, now=moment, log=self.log)
            ingest_old_snapshots(self.config, self.db, now=moment, log=self.log)
            enqueue_digest(self.config, self.db, log=self.log, now=moment)
            enqueue_proof(self.config, self.db, log=self.log, now=moment)
        except Exception as exc:  # noqa: BLE001 - never lose the outbox flush
            self.log.error(f"Could not build notifications: {exc}")

        results = flush_outbox(self.config, self.db, now=moment, log=self.log)

        self._maybe_prune(moment)
        return results

    def _maybe_prune(self, moment: datetime) -> None:
        """Drop delivered rows once a day; failures are kept as evidence."""
        stamp = _iso(moment)
        if self._pruned_utc and stamp[:10] == self._pruned_utc[:10]:
            return
        self._pruned_utc = stamp
        try:
            removed = self.db.prune_notifications(days=KEEP_SENT_DAYS, when=stamp)
        except Exception as exc:  # pragma: no cover - defensive
            self.log.debug(f"Could not prune delivered notifications: {exc}")
            return
        if removed:
            self.log.debug(f"Pruned {removed} delivered notification(s)")


# ---------------------------------------------------------------------------
# What monitoring is told
# ---------------------------------------------------------------------------


def notification_state(
    config: Config, database: Database, *, now: Optional[datetime] = None
) -> Dict[str, Any]:
    """The notification block for ``/monitor``.

    ``enabled`` is the honest answer to "can this appliance reach anybody?", not
    "is the feature switched on". An appliance with ``notify.enabled: true`` and
    no transport reports ``enabled: false``, because that is the state that
    matters to whoever is relying on the alerts.
    """
    moment = now or utcnow()
    stats = database.notification_stats()
    notify = config.notify

    state: Dict[str, Any] = {
        "configured": notify.enabled,
        "enabled": notify.usable(),
        "transports": notify.transports(),
        "events": {
            "on_failure": notify.on_failure,
            "on_cancel": notify.on_cancel,
            "on_scrub_problems": notify.on_scrub_problems,
            "on_site_problems": notify.on_site_problems,
            "on_unrestorable": notify.on_unrestorable,
            "on_old_snapshots": getattr(notify, "on_old_snapshots", True),
        },
        "since_utc": database.get_setting(SETTING_SINCE),
        "pending": int(stats["pending"]),
        "sent": int(stats["sent"]),
        "failed": int(stats["failed"]),
        "last_sent_utc": stats["last_sent_utc"],
        "last_sent_age_seconds": age_seconds(stats["last_sent_utc"], moment.timestamp()),
        "last_error": stats["last_error"],
        "last_error_utc": stats["last_error_utc"],
        "digest": {
            "enabled": bool(notify.digest.enabled and notify.usable()),
            "schedule": (
                f"{notify.digest.time_of_day} on {notify.digest.days}"
                if notify.digest.enabled
                else "off"
            ),
            "only_when_problems": notify.digest.only_when_problems,
            "next_due_utc": None,
        },
    }

    if state["digest"]["enabled"]:
        digest = notify.digest
        schedule = {
            "enabled": 1,
            "time_of_day": digest.time_of_day,
            "days": digest.days,
            "timezone": digest.timezone,
        }
        due = digest_due(config, database, now=moment)
        state["digest"]["next_due_utc"] = to_iso(
            due if due is not None else next_instant(schedule, moment)
        )

    return state


def notification_summary(state: Dict[str, Any]) -> Dict[str, int]:
    """One number per alarm, so a trigger never has to iterate."""
    return {
        "notify_enabled": 1 if state.get("enabled") else 0,
        # Delivery that has permanently failed. This is the alarm that matters:
        # it means the appliance cannot reach anybody and is not saying so.
        "notify_failed": int(state.get("failed") or 0),
        "notify_pending": int(state.get("pending") or 0),
    }


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)

    return parsed


def _iso(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


__all__ = [
    "BATCH_SIZE",
    "EVENT_DIGEST",
    "EVENT_HOST",
    "EVENT_JOB_CANCELLED",
    "EVENT_JOB_FAILED",
    "EVENT_SCRUB_FAILED",
    "EVENT_SCRUB_PROBLEMS",
    "EVENT_TEST",
    "KEEP_SENT_DAYS",
    "MAX_BACKLOG_SECONDS",
    "NotificationError",
    "Notifier",
    "SETTING_DISPATCH_SINCE",
    "SETTING_SINCE",
    "deliver",
    "digest_due",
    "enqueue_alert",
    "enqueue_digest",
    "enqueue_test",
    "flush_outbox",
    "ingest_dispatches",
    "ingest_jobs",
    "ingest_scrub",
    "notification_state",
    "notification_summary",
    "render_digest",
    "render_job_outcome",
    "render_scrub_outcome",
    "render_test",
    "send_smtp",
    "send_webhook",
    "webhook_payload",
]
