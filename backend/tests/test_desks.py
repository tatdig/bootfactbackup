"""Restore desks' malware-scan verdicts reaching the manager (G4 phase 2)."""

import importlib.machinery
import importlib.util
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from test_registry import SITE, database, report  # noqa: F401 - the fixture
from vmbackup import desks
from vmbackup.config import ConfigError, DeskConfig, _parse_desks
from vmbackup.health import site_problems, sites_state, sites_summary

HERE = Path(__file__).resolve().parents[2]
DESK = DeskConfig(name="ACME-RESTORE", host="192.0.2.65", user="admin", mounts={"hyv": SITE, "baremetal": "ACME-WINPC"})


def verdict(vm, verdict="clean", backup="2026-10-08T06:00:00Z", mount="hyv", names=()):
    return {"mount": mount, "vm": vm, "run": "r-" + backup, "backup_utc": backup, "scanned_utc": "2026-10-08T13:00:00Z",
            "verdict": verdict, "found": len(names), "names": list(names), "signatures": "ClamAV 1.5.4/28147"}


def keep(tmp_path, *verdicts, fetched="2026-10-08T13:05:00Z", generated="2026-10-08T13:00:00Z"):
    out = tmp_path / "desks"
    out.mkdir(exist_ok=True)
    (out / "ACME-RESTORE.json").write_text(json.dumps({
        "desk": "ACME-RESTORE", "fetched_utc": fetched, "mounts": DESK.mounts,
        "summary": {"desk": "acme-restore", "generated_utc": generated, "verdicts": list(verdicts)}}))
    return out


def test_a_desk_needs_its_mounts_mapped_to_sites():
    parsed = _parse_desks({"ACME-RESTORE": {"host": "192.0.2.65", "user": "admin", "mounts": {"hyv": "ACME-DESK"}}})
    assert parsed["ACME-RESTORE"].report_path == "/var/lib/vmbackup-scan/summary.json"
    assert parsed["ACME-RESTORE"].id_file == "/etc/vmbackup/site-fetch.key"
    with pytest.raises(ConfigError, match="mounts"):
        _parse_desks({"ACME-RESTORE": {"host": "h", "user": "admin"}})


def test_the_fetch_keeps_each_desks_summary_and_one_failure_stops_no_other(tmp_path):
    other = DeskConfig(name="ACME-RESTORE-VMW", host="192.0.2.184", user="admin", mounts={"vmware": "ACME-VMWARE"})

    def run(argv, **kwargs):
        host = argv[argv.index("--") + 1]
        if "192.0.2.184" in host:
            return subprocess.CompletedProcess(argv, 255, b"", b"Connection timed out")
        assert argv[-1] == "cat -- /var/lib/vmbackup-scan/summary.json"
        return subprocess.CompletedProcess(argv, 0, json.dumps({"verdicts": [verdict("linux-hv01")]}).encode(), b"")

    results = desks.fetch_desks({"ACME-RESTORE": DESK, "ACME-RESTORE-VMW": other}, out_dir=tmp_path, run=run)
    assert [(r["desk"], r["ok"]) for r in results] == [("ACME-RESTORE", True), ("ACME-RESTORE-VMW", False)]
    kept = json.loads((tmp_path / "ACME-RESTORE.json").read_text())
    assert kept["mounts"] == DESK.mounts and kept["summary"]["verdicts"][0]["vm"] == "linux-hv01"


def test_what_counts_is_each_machines_newest_scanned_backup(tmp_path):
    out = keep(tmp_path,
               verdict("linux-hv01", "infected", backup="2026-10-06T06:00:00Z", names=["Win.Trojan.X"]),
               verdict("linux-hv01", "clean", backup="2026-10-08T06:00:00Z"),       # newer and clean: no alarm
               verdict("W11", "infected", backup="2026-10-08T06:00:00Z", mount="baremetal", names=["Eicar"]),
               verdict("ghost", "infected", mount="not-mapped"))                     # unknown mount: ignored
    by_site = desks.verdicts_by_site(out)
    assert by_site[SITE]["infected"] == 0 and by_site[SITE]["vms"]["linux-hv01"]["verdict"] == "clean"
    assert by_site["ACME-WINPC"]["infected_vms"] == ["W11"]
    assert set(by_site) == {SITE, "ACME-WINPC"}


def test_an_incomplete_scan_reaches_the_manager_with_its_reason(tmp_path):
    """2026-12-09: mail01's scan was incomplete and the manager could not say
    why - the desk's summary carried no reason. What a desk sends is bounded."""
    out = keep(tmp_path,
               dict(verdict("mail01", "incomplete"),
                    detail="not mounted, so not scanned: /srv/data (PARTUUID=0bad)",
                    not_mounted=["/srv/data (PARTUUID=0bad)"]),
               dict(verdict("loud", "incomplete"), detail="x" * 5000, not_mounted=["y" * 900] * 50),
               verdict("linux-hv01"))
    by_site = desks.verdicts_by_site(out)
    entry = by_site[SITE]
    assert entry["incomplete"] == 2 and entry["incomplete_vms"] == ["loud", "mail01"]
    assert entry["vms"]["mail01"]["detail"] == "not mounted, so not scanned: /srv/data (PARTUUID=0bad)"
    assert entry["vms"]["mail01"]["not_mounted"] == ["/srv/data (PARTUUID=0bad)"]
    assert len(entry["vms"]["loud"]["detail"]) == 400
    assert len(entry["vms"]["loud"]["not_mounted"]) == 10 and len(entry["vms"]["loud"]["not_mounted"][0]) == 200
    assert entry["vms"]["linux-hv01"]["detail"] == "" and entry["vms"]["linux-hv01"]["not_mounted"] == [], \
        "a desk older than the fields: nothing, not an error"


def test_an_infected_newest_backup_is_a_site_alarm_and_an_alert(database, tmp_path):  # noqa: F811
    database.record_site_report(SITE, report(generated_utc="2026-10-08T13:00:00Z"))
    out = keep(tmp_path, verdict("linux-hv01", "infected", names=["Win.Trojan.X"]))
    now = datetime(2026, 10, 8, 13, 10, tzinfo=timezone.utc).timestamp()
    state = sites_state(database, configured={SITE}, now_epoch=now, desks_dir=out)
    site = next(s for s in state["sites"] if s["name"] == SITE)
    assert site["scan_infected"] == 1 and site["scan_infected_vms"] == ["linux-hv01"]
    assert "INFECTED" in site["scan_problem"]
    assert sites_summary(state)["sites_scan_infected"] == 1
    problems = [p for p in site_problems(state, today="2026-10-08") if p["kind"] == "malware"]
    assert problems and "linux-hv01" in problems[0]["text"]


def test_a_desk_that_stopped_reporting_is_stale(tmp_path):
    out = keep(tmp_path, verdict("linux-hv01"), generated="2026-10-06T13:00:00Z")
    now = datetime(2026, 10, 8, 13, 10, tzinfo=timezone.utc).timestamp()
    # A manager that does not know its own build claims nothing about the desk's release.
    state = desks.desks_state({"ACME-RESTORE": DESK}, out_dir=out, now=now, manager_build={"commit": "", "built_utc": ""})
    assert state["desks"] == [{"name": "ACME-RESTORE", "fetched_utc": "2026-10-08T13:05:00Z",
                               "signatures": "", "signatures_utc": "", "freshclam": "",
                               "freshclam_problem": state["desks"][0]["freshclam_problem"],
                               "summary_utc": "2026-10-06T13:00:00Z", "verdicts": 1,
                               "release": "", "release_problem": "", "mount_problem": "",
                               "stale_problem": "its malware-scan summary is 2 days old: its nightly scan has stopped",
                               "stale": 1}]
    assert (state["configured"], state["stale"]) == (1, 1)
    assert desks.desks_state({"NEVER": DESK}, out_dir=out, now=now)["stale"] == 1, "never fetched is stale"


def test_zabbix_alarms_per_site_on_malware_and_warns_on_a_quiet_desk():
    import yaml
    template = yaml.safe_load((HERE / "deploy" / "monitoring" / "zabbix_template.yaml").read_text())["zabbix_export"]["templates"][0]
    rule = next(r for r in template["discovery_rules"] if r["key"] == "vmbackup.sites.discovery")
    triggers = {t["expression"].split("/")[-1]: t for t in rule["trigger_prototypes"]}
    assert triggers["vmbackup.site.scan_infected[{#SITE}])>0"]["priority"] == "HIGH"
    stale = next(i for i in template["items"] if i["key"] == "vmbackup.desks.stale")
    assert stale["triggers"][0]["priority"] == "WARNING"


def test_the_desk_summary_names_each_verdicts_repository_mount():
    loader = importlib.machinery.SourceFileLoader("vmbackup_scan", str(HERE / "deploy" / "restore-workstation" / "vmbackup-scan"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    scan = importlib.util.module_from_spec(spec)
    loader.exec_module(scan)
    assert scan.mount_of("/mnt/repo/baremetal/repository/PC-TEST01/20261008T061438Z-97aa7233") == "baremetal"
    assert scan.mount_of("/elsewhere/x") == ""


def test_a_verdict_without_a_recent_full_scan_is_counted_outdated(tmp_path):
    fresh = dict(verdict("linux-hv01"), scan_kind="changes", full_scan_utc="2026-10-05T13:00:00Z")
    old = dict(verdict("W11", mount="baremetal"), scan_kind="changes", full_scan_utc="2026-09-28T13:00:00Z")
    legacy = verdict("ACME-DOCKER")  # from before changes-only scans: its own scan was a full one
    out = keep(tmp_path, fresh, old, legacy)
    now = datetime(2026, 10, 8, 13, 10, tzinfo=timezone.utc).timestamp()
    by_site = desks.verdicts_by_site(out, now=now)
    assert by_site[SITE]["full_outdated"] == 0 and by_site["ACME-WINPC"]["full_outdated"] == 1
    assert by_site[SITE]["vms"]["linux-hv01"]["scan_kind"] == "changes"


FRESH = {"active": "active", "enabled": "enabled", "signatures": "ClamAV 1.5.4/28148/Fri Oct  9 02:25:40 2026",
         "signatures_utc": "2026-10-09T06:25:40Z"}


def test_freshclam_stopped_disabled_or_old_signatures_is_a_desk_problem():
    now = datetime(2026, 10, 9, 14, 0, tzinfo=timezone.utc).timestamp()
    assert desks.freshclam_problem({"freshclam": FRESH}, now) == ""
    assert desks.freshclam_problem({"freshclam": dict(FRESH, active="inactive", enabled="disabled")}, now) == \
        "freshclam is inactive; freshclam is disabled at boot"
    old = desks.freshclam_problem({"freshclam": dict(FRESH, signatures_utc="2026-10-06T06:25:40Z")}, now)
    assert old.startswith("signatures 79 h old")
    assert "does not report" in desks.freshclam_problem({"verdicts": []}, now)


def test_the_manager_counts_desks_with_a_freshclam_problem(tmp_path):
    out = tmp_path / "desks"
    out.mkdir()
    for name, state in (("ACME-RESTORE", dict(FRESH, active="inactive")), ("ACME-RESTORE-VMW", FRESH)):
        (out / f"{name}.json").write_text(json.dumps({
            "desk": name, "fetched_utc": "2026-10-09T13:55:00Z", "mounts": {},
            "summary": {"generated_utc": "2026-10-09T13:30:00Z", "freshclam": state, "verdicts": []}}))
    now = datetime(2026, 10, 9, 14, 0, tzinfo=timezone.utc).timestamp()
    state = desks.desks_state({"ACME-RESTORE": DESK, "ACME-RESTORE-VMW": DESK}, out_dir=out, now=now)
    assert state["freshclam_problem"] == 1 and state["freshclam_detail"] == "ACME-RESTORE: freshclam is inactive"
    assert state["desks"][1]["signatures_utc"] == "2026-10-09T06:25:40Z"


def test_zabbix_warns_when_a_desk_stops_updating_signatures():
    import yaml
    template = yaml.safe_load((HERE / "deploy" / "monitoring" / "zabbix_template.yaml").read_text())["zabbix_export"]["templates"][0]
    items = {i["key"]: i for i in template["items"]}
    trigger = items["vmbackup.desks.freshclam_problem"]["triggers"][0]
    assert trigger["priority"] == "WARNING" and "freshclam_problem)>0" in trigger["expression"]
    assert items["vmbackup.desks.freshclam_detail"]["preprocessing"][0]["parameters"] == ["$.summary.desks_freshclam_detail"]


def test_the_problem_text_names_the_files_and_what_the_check_found():
    from vmbackup.health import infected_text

    unchecked = {"found": 4, "files": [{"path": f"/C/f{i}.dll"} for i in range(4)]}
    assert infected_text("W11", unchecked) == (
        "newest backup of W11 INFECTED (malware found: 4 file(s): /C/f0.dll, /C/f1.dll, /C/f2.dll (+1 more)); "
        "not checked yet: Check a malware finding on the operator desktop")
    checked = dict(unchecked, check="all 4 file(s) signed by Microsoft and unchanged: likely a false positive")
    assert infected_text("W11", checked).endswith("checked: all 4 file(s) signed by Microsoft and unchanged: "
                                                  "likely a false positive")
    assert infected_text("old", {"found": 1}) == ("newest backup of old INFECTED (malware found: 1 file(s)); "
                                                  "not checked yet: Check a malware finding on the operator desktop")


def test_the_fetch_sends_the_allow_list_to_each_desk(tmp_path):
    sent = []

    def run(argv, **kwargs):
        sent.append(kwargs.get("input"))
        return subprocess.CompletedProcess(argv, 0, json.dumps({"generated_utc": "x", "verdicts": []}).encode(), b"")

    import subprocess
    allowed = [{"sha256": "a" * 64, "bytes": 5, "name": "C:/Windows/x.dll", "allowed_by": "admin"}]
    desks.fetch_desks({"ACME-RESTORE": DESK}, out_dir=tmp_path / "d", run=run, allowed=allowed)
    assert json.loads(sent[0]) == {"allowed": [{"sha256": "a" * 64, "bytes": 5, "name": "x.dll"}]}
    desks.fetch_desks({"ACME-RESTORE": DESK}, out_dir=tmp_path / "d", run=run)
    assert sent[1] == b"", "no list given: nothing sent, the desk keeps its own"


# --------------------------------------------------------------- G3 phase 2
def run(vm, status="clean", backup="2026-10-08T06:00:00Z", mount="hyv"):
    """A verdict whose run is named as the repositories name runs."""
    return dict(verdict(vm, status, backup=backup, mount=mount),
                run=backup.replace("-", "").replace(":", ""))


def _with_mounts(out, mounted):
    path = out / "ACME-RESTORE.json"
    record = json.loads(path.read_text())
    record["summary"]["mounts"] = mounted
    path.write_text(json.dumps(record))
    return out


def test_each_scanned_site_gets_every_runs_verdict_and_an_unmounted_one_nothing(tmp_path):
    out = keep(tmp_path, run("linux-hv01", backup="2026-10-12T23:00:00Z"),
               run("linux-hv01", "infected", backup="2026-10-13T23:00:00Z"),
               run("PC-TEST01", "incomplete", mount="baremetal"),
               run("PC-TEST01", mount="baremetal"),                      # same run: the worst wins
               run("../x", mount="hyv"))                                     # an odd name is skipped
    assert desks.scan_lists(out) == {}, "a desk older than 'mounts' says nothing: nothing is sent"
    _with_mounts(out, {"hyv": True, "baremetal": False})
    assert desks.scan_lists(out) == {SITE: {"linux-hv01": {"20261012T230000Z": "clean",
                                                         "20261013T230000Z": "infected"}}}
    _with_mounts(out, {"hyv": True, "baremetal": True})
    assert desks.scan_lists(out)["ACME-WINPC"] == {"PC-TEST01": {"20261008T060000Z": "incomplete"}}


def test_a_list_is_sent_once_per_change_and_only_to_an_agent_that_takes_it(database, tmp_path):  # noqa: F811
    from test_registry import report as a_report
    from vmbackup.config import SiteConfig

    out = _with_mounts(keep(tmp_path, run("linux-hv01")), {"hyv": True, "baremetal": False})
    site = SiteConfig(name=SITE, host="192.0.2.1", user="admin", id_file="/k", port=22, timeout_seconds=30)
    sent = []

    def send(db, target, *, kind, vm, params):
        sent.append((target.name, kind, vm, params))

    database.record_site_report(SITE, a_report(capabilities={"job_kinds": ["capture", "verify"]}))
    assert desks.send_scan_lists({SITE: site}, database, out_dir=out, send=send)[0]["sent"] is False
    assert sent == [], "an agent that does not declare verdicts keeps phase 1"

    database.record_site_report(SITE, a_report(capabilities={"job_kinds": ["capture", "verdicts"]}))
    desks.send_scan_lists({SITE: site}, database, out_dir=out, send=send)
    assert sent == [(SITE, "verdicts", "", {"runs": {"linux-hv01": {"20261008T060000Z": "clean"}},
                                             "boot_checked": True})]
    desks.send_scan_lists({SITE: site}, database, out_dir=out, send=send)
    assert len(sent) == 1, "unchanged: no second job"
    out = keep(tmp_path, run("linux-hv01"), run("linux-hv01", "infected", backup="2026-10-09T06:00:00Z"))
    _with_mounts(out, {"hyv": True})
    desks.send_scan_lists({SITE: site}, database, out_dir=out, send=send)
    assert len(sent) == 2, "a new verdict: sent again"
