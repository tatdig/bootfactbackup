"""The weekly proof report: is every machine's backup actually good?

One short message, per site and per machine: when it was last backed up, whether
its backup was proved to start, what the malware scan said, and its last
known-good backup - with anything missing or stale said in plain words at
the top. It is written for a reader who does not watch the monitoring: a
manager, or a client. The administrator has the daily digest and the alerts.

Everything comes from what the manager already holds - the schedules' health
(:func:`vmbackup.health.vm_health`), the agents' reports and the operator
desktops' scan verdicts - so the report cannot tell a different story from the
dashboard.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from .health import vm_health
from .siteboot import BOOT_CHECKED_KINDS

SUBJECT_PREFIX = "[Bootfact Backup]"

#: How a known-good backup was proved, in words.
PROOF_WORDS = {"boot+clean": "started and scanned clean", "boot": "started",
               "clean": "scanned clean"}


def _parse(stamp: Any) -> Optional[datetime]:
    try:
        return datetime.strptime(str(stamp), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _day(stamp: Any, zone) -> str:
    """'Tue 13 Oct' in the reader's time zone; '-' when there is no date."""
    moment = _parse(stamp)
    return moment.astimezone(zone).strftime("%a %d %b") if moment else "-"


def _site_reports(database) -> Dict[str, Dict[str, Any]]:
    reports = {}
    for row in database.list_sites():
        try:
            report = json.loads(row.get("payload") or "null")
        except (TypeError, ValueError):
            continue
        if isinstance(report, dict):
            reports[str(row.get("name") or "")] = report
    return reports


def build(config, database, *, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Every scheduled machine, grouped by site, with what proves it and what is wrong."""
    from . import desks  # noqa: PLC0415

    moment = now or datetime.now(timezone.utc)
    health = [vm for vm in vm_health(config, database, now_epoch=moment.timestamp()) if vm.get("scheduled")]
    reports = _site_reports(database)
    scans = desks.verdicts_by_site(desks.DESKS_DIR)

    sites: Dict[str, List[Dict[str, Any]]] = {}
    for vm in sorted(health, key=lambda v: (str(v.get("agent") or ""), str(v.get("name") or ""))):
        name, site = str(vm.get("name") or ""), str(vm.get("agent") or "") or "this manager"
        report = reports.get(site) or {}
        detail = next((d for d in report.get("vms_detail") or [] if isinstance(d, dict) and d.get("name") == name), {})
        boot = detail.get("bootcheck") if isinstance(detail.get("bootcheck"), dict) else {}
        good = detail.get("last_known_good") if isinstance(detail.get("last_known_good"), dict) else None
        scan = ((scans.get(site) or {}).get("vms") or {}).get(name) or {}
        bootchecks = report.get("bootchecks") if isinstance(report.get("bootchecks"), dict) else {}
        # Where a machine can have proof at all: boot-checked agents, or a site the
        # desks scan (its report then carries their verdicts).
        provable = str(report.get("hypervisor") or "") in BOOT_CHECKED_KINDS or bool(bootchecks.get("verdicts_utc"))

        issues: List[str] = []
        if vm.get("never_backed_up"):
            issues.append("it has never been backed up")
        elif vm.get("overdue"):
            issues.append("no backup within its schedule")
        # The schedule's last run failed - unless a backup succeeded after it (a
        # capture sent by hand once the cause was fixed).
        attempted = str((database.get_schedule(name) or {}).get("last_run_utc") or "")
        if vm.get("last_failed") and not (vm.get("last_success_utc") and attempted
                                          and str(vm["last_success_utc"]) > attempted):
            issues.append("its last backup failed" + (f" ({vm.get('last_error')})" if vm.get("last_error") else ""))
        if vm.get("skipped_something"):
            issues.append("its last backup left something out ("
                          + "; ".join(vm.get("last_skipped") or []) + ")")
        if boot.get("status") == "failed":
            issues.append("its backup did not start in the last test")
        if scan.get("verdict") == "infected":
            issues.append("malware was found in its newest scanned backup")
        elif scan.get("verdict") in ("incomplete", "unscannable"):
            issues.append("its last malware scan could not read everything"
                          + (f" ({scan['detail']})" if scan.get("detail") else ""))
        if provable and good is not None and not good.get("run"):
            issues.append("no backup is proved good yet")

        sites.setdefault(site, []).append({
            "name": name,
            "last_backup_utc": vm.get("last_success_utc") or "",
            "boot": str(boot.get("status") or ""),
            "boot_utc": str(boot.get("checked_utc") or ""),
            "scan": str(scan.get("verdict") or ""),
            "scan_utc": str(scan.get("scanned_utc") or ""),
            "known_good_utc": str((good or {}).get("created_utc") or ""),
            "known_good_proof": str((good or {}).get("proof") or ""),
            "provable": provable,
            "issues": issues,
        })

    machines = [row for rows in sites.values() for row in rows]
    return {
        "generated_utc": moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sites": [{"name": name, "machines": rows,
                   "scrub": (reports.get(name) or {}).get("scrub") if isinstance(
                       (reports.get(name) or {}).get("scrub"), dict) else None}
                  for name, rows in sorted(sites.items())],
        "machines": len(machines),
        "attention": sum(1 for row in machines if row["issues"]),
        "proved": sum(1 for row in machines if row["known_good_utc"] and not row["issues"]),
    }


def render(report: Dict[str, Any], *, zone=None) -> Tuple[str, str]:
    """The report as ``(subject, body)``, plain text a non-technical reader can follow."""
    zone = zone or datetime.now().astimezone().tzinfo
    count, attention = report["machines"], report["attention"]
    subject = (f"{SUBJECT_PREFIX} weekly proof: {count} machine(s), "
               + (f"{attention} need attention" if attention else "all backed up and proved"))

    lines = [f"Backups as of {_day(report['generated_utc'], zone)}: {count} machine(s), "
             f"{report['proved']} with a backup proved good, {attention} needing attention.", ""]
    if attention:
        lines += ["Needs attention", "---------------"]
        for site in report["sites"]:
            for row in site["machines"]:
                if row["issues"]:
                    lines.append(f"  {row['name']} ({site['name']}): {'; '.join(row['issues'])}.")
        lines.append("")

    lines += ["Per machine", "-----------",
              "  last backup / started in a test / malware scan / last backup proved good"]
    for site in report["sites"]:
        lines += ["", f"{site['name']}"]
        for row in site["machines"]:
            boot = {"passed": "yes", "failed": "NO", "inconclusive": "unclear"}.get(row["boot"], "not tested")
            scan = {"clean": "clean", "infected": "MALWARE", "incomplete": "incomplete",
                    "unscannable": "could not scan"}.get(row["scan"], "not scanned")
            good = (f"{_day(row['known_good_utc'], zone)} ({PROOF_WORDS.get(row['known_good_proof'], 'proved')})"
                    if row["known_good_utc"] else "none yet" if row["provable"] else "not checked")
            lines.append(f"  {row['name']}: backed up {_day(row['last_backup_utc'], zone)} / "
                         f"started: {boot}"
                         + (f" ({_day(row['boot_utc'], zone)})" if row["boot_utc"] else "")
                         + f" / scan: {scan}"
                         + (f" ({_day(row['scan_utc'], zone)})" if row["scan_utc"] else "")
                         + f" / proved good: {good}")
        scrub = site.get("scrub")
        if scrub and scrub.get("finished_utc"):
            bad = int(scrub.get("bad") or 0)
            lines.append(f"  Stored backups re-read {_day(scrub['finished_utc'], zone)}: "
                         + (f"{bad} no longer match what was written." if bad else
                            f"all {scrub.get('runs', 0)} intact."))

    lines += ["",
              "\"Started in a test\": the backup was restored as a separate, disconnected machine "
              "and it came up. \"Malware scan\": the backup was checked for known malware. "
              "\"Proved good\": the newest backup that passed the checks its machine can have."]
    return subject, "\n".join(lines)


__all__ = ["build", "render"]
