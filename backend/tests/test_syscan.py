"""The weekly malware scans of the appliances' own systems (deploy/clamav, vmbackup.syscan).

The scanner on each machine, and the manager's judgement of what they report: an
infected, unfinished, overdue or out-of-date scan is a problem; a machine with no
scanner claims nothing.
"""

import importlib.machinery
import importlib.util
import io
import json
import subprocess
import sys
import tarfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from vmbackup import health, notify, signatures, syscan
from vmbackup.config import DeskConfig

REPO = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 11, 9, 12, 0, tzinfo=timezone.utc).timestamp()


def load():
    loader = importlib.machinery.SourceFileLoader("vmbackup_syscan_tool", str(REPO / "deploy/clamav/vmbackup-syscan"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


tool = load()


def cvd(path: Path, name: str, version: int, built: str = "08 Nov 2026 06-24 +0000") -> Path:
    header = f"ClamAV-VDB:{built}:{version}:355841:90:md5:dsig:builder:1761978420".encode()
    body = io.BytesIO()
    with tarfile.open(fileobj=body, mode="w:gz") as archive:
        info = tarfile.TarInfo(f"{name}.info")
        info.size = 3
        archive.addfile(info, io.BytesIO(b"x\n\n"))
    path.write_bytes(header.ljust(512, b" ") + body.getvalue())
    return path


def signatures_in(folder: Path, built: str = "08 Nov 2026 06-24 +0000") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for number, name in enumerate(("main", "daily", "bytecode")):
        cvd(folder / f"{name}.cvd", name, 60 + number, built)
    return folder


# -- the scanner -------------------------------------------------------------------

def test_it_scans_each_local_filesystem_but_never_backups_or_kernel_views(tmp_path):
    repo_disk = tmp_path / "srv"
    (repo_disk / "vmbackup" / "repository").mkdir(parents=True)
    mounts = "\n".join([
        "/dev/vda1 / ext4 rw 0 0", "proc /proc proc rw 0 0", "/dev/vda2 /boot xfs rw 0 0",
        f"/dev/vdb1 {repo_disk} ext4 rw 0 0",          # an agent's backup disk: it holds a repository
        "nas:/backups /mnt/repo/KVM-A nfs4 ro 0 0", "tmpfs /run tmpfs rw 0 0",
        "/dev/vdc1 /srv/scratch ext4 rw 0 0", "/dev/vda1 / ext4 rw 0 0"])
    assert tool.roots(tool.EXCLUDE, mounts) == ["/", "/boot"]


def test_the_scan_command_stays_on_each_filesystem_and_leaves_out_folders():
    argv = tool.scan_command(Path("/var/lib/clamav"), ["/proc", "/srv/backups", "/a.b+c"], ["/"])
    assert argv[:6] == ["nice", "-n", "19", "ionice", "-c", "3"]
    assert "--cross-fs=no" in argv and "--database=/var/lib/clamav" in argv and argv[-1] == "/"
    assert "--exclude-dir=^/srv/backups(/|$)" in argv and r"--exclude-dir=^/a\.b\+c(/|$)" in argv


def _settings(tmp_path, database):
    return {"database": database, "exclude": tool.EXCLUDE, "state": tmp_path / "state.json", "busy": [],
            "next_work": []}


def test_its_own_clamd_scans_on_every_core_with_the_same_limits_and_folders_left_out():
    conf = tool.clamd_config(Path("/var/lib/vmbackup-syscan/db"), ["/proc", "/srv/backups"],
                             Path("/run/vmbackup-syscan/clamd.sock"), 4)
    for line in ("LocalSocket /run/vmbackup-syscan/clamd.sock", "LocalSocketMode 600", "Foreground yes",
                 "DatabaseDirectory /var/lib/vmbackup-syscan/db", "MaxThreads 4", "MaxFileSize 200M",
                 "MaxScanSize 400M", "CrossFilesystems no", "ExcludePath ^/srv/backups(/|$)"):
        assert line in conf.splitlines()
    # No TCP: only root, on this machine, reaches it.
    assert "TCPSocket" not in conf


def test_clamdscans_summary_is_a_verdict_without_a_file_count():
    parsed = tool.parse("/root/x.com: Eicar-Test-Signature FOUND\n\n----------- SCAN SUMMARY -----------\n"
                        "Infected files: 1\nTime: 41.2 sec (0 m 41 s)\n")
    assert parsed["summarised"] and parsed["scanned_files"] is None and len(parsed["found"]) == 1
    assert not tool.parse("")["summarised"]


def test_a_scan_finds_malware_and_keeps_what_it_found(tmp_path):
    output = ("/home/u/eicar.com: Eicar-Test-Signature FOUND\n\n----------- SCAN SUMMARY -----------\n"
              "Scanned files: 41234\nInfected files: 1\nTotal errors: 2\nData scanned: 3.10 GiB\n")
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, output, "")

    record = tool.scan(_settings(tmp_path, signatures_in(tmp_path / "db")), log=lambda m: None, run=run,
                       mounts="/dev/vda1 / ext4 rw 0 0", use_clamd=False)
    assert record["verdict"] == "infected" and record["found"] == [
        {"path": "/home/u/eicar.com", "signature": "Eicar-Test-Signature"}]
    assert (record["scanned_files"], record["errors"], record["signatures_utc"]) == (41234, 2, "2026-11-08T06:24:00Z")
    assert record["databases"] == {"main": 60, "daily": 61, "bytecode": 62} and len(calls) == 1


def test_a_scan_killed_midway_or_without_signatures_has_no_verdict(tmp_path):
    def killed(argv, **kwargs):
        return subprocess.CompletedProcess(argv, -9, "", "Killed\n")

    record = tool.scan(_settings(tmp_path, signatures_in(tmp_path / "db")), log=lambda m: None, run=killed,
                       mounts="/dev/vda1 / ext4 rw 0 0", use_clamd=False)
    assert record["verdict"] == "error" and record["detail"].startswith("clamscan exited -9")
    empty = tool.scan(_settings(tmp_path, tmp_path / "none"), log=lambda m: None, run=killed, mounts="",
                      use_clamd=False)
    assert empty["verdict"] == "error" and "no signatures" in empty["detail"]


def test_a_scan_is_due_a_week_after_the_last_and_at_once_after_a_failed_one():
    now = datetime(2026, 11, 9, 12, 40, tzinfo=timezone.utc)
    assert tool.due({}, now)
    assert not tool.due({"last": {"verdict": "clean", "finished_utc": "2026-11-03T12:40:00Z"}}, now)
    # Tried daily at about the same time: a week minus a little is due.
    assert tool.due({"last": {"verdict": "clean", "finished_utc": "2026-11-02T13:30:00Z"}}, now)
    assert tool.due({"last": {"verdict": "error", "finished_utc": "2026-11-09T11:00:00Z"}}, now)


def test_settings_come_from_the_defaults_file_and_the_environment_wins(tmp_path, monkeypatch):
    defaults = tmp_path / "vmbackup-syscan"
    defaults.write_text('SYSCAN_DATABASE=/var/lib/vmbackup-syscan/db\nSYSCAN_EXCLUDE=/srv/bootfact\n'
                        'SYSCAN_BUSY_UNITS="vmbackup-jobs.service vmbackup-bootcheck.service"\n'
                        'SYSCAN_NEXT_WORK="/opt/vmbackup/venv/bin/python /usr/local/bin/vmbackup-site-jobs.py next-slot"\n')
    for key in ("SYSCAN_DATABASE", "SYSCAN_EXCLUDE", "SYSCAN_BUSY_UNITS", "SYSCAN_STATE", "SYSCAN_NEXT_WORK"):
        monkeypatch.delenv(key, raising=False)
    conf = tool.settings(defaults)
    assert conf["database"] == Path("/var/lib/vmbackup-syscan/db") and "/srv/bootfact" in conf["exclude"]
    assert conf["busy"] == ["vmbackup-jobs.service", "vmbackup-bootcheck.service"]
    assert conf["next_work"] == ["/opt/vmbackup/venv/bin/python", "/usr/local/bin/vmbackup-site-jobs.py", "next-slot"]
    assert conf["state"] == Path("/var/lib/vmbackup-syscan/state.json")
    monkeypatch.setenv("SYSCAN_STATE", "/var/lib/vmbackup/syscan")
    conf = tool.settings(defaults)
    assert conf["state"] == Path("/var/lib/vmbackup/syscan/state.json") and "/var/lib/vmbackup/syscan" in conf["exclude"]


@pytest.fixture
def sigtool_ok(tmp_path):
    path = tmp_path / "sigtool"
    path.write_text('#!/bin/sh\ncase "$1" in *.cvd) echo "Verification OK." ;; *) echo "not a CVD"; exit 1 ;; esac\n')
    path.chmod(0o755)
    return str(path)


def test_an_agent_takes_only_a_newer_verified_database_named_as_sent(tmp_path, sigtool_ok):
    folder = signatures_in(tmp_path / "db")
    newer = cvd(tmp_path / "sent.cvd", "daily", 99).read_bytes()
    assert tool.receive("daily", io.BytesIO(newer), folder, sigtool_ok)["installed"]
    assert tool.databases(folder)["daily"] == 99
    assert "not newer" in tool.receive("daily", io.BytesIO(newer), folder, sigtool_ok)["detail"]
    assert tool.receive("main", io.BytesIO(cvd(tmp_path / "x.cvd", "daily", 200).read_bytes()), folder,
                        sigtool_ok)["detail"] == "it is not the main database"
    assert not tool.receive("../../etc/passwd", io.BytesIO(newer), folder, sigtool_ok)["installed"]
    assert list((folder / ".incoming").iterdir()) == []


def test_the_job_key_takes_signatures_only_by_exact_name():
    forced = (REPO / "deploy/agent/vmbackup-agent-jobs-forced").read_text()
    assert '"vmbackup-agent-signatures main"|"vmbackup-agent-signatures daily"|"vmbackup-agent-signatures bytecode"|' \
        in forced
    # A database's detached signature (ClamAV 1.5) by its name's shape: handed on as an
    # argument, never evaluated; vmbackup-syscan checks it exactly. Here it is handed on
    # (to this machine's own system scan, or "no system scan"), not refused by the key.
    done = subprocess.run(["sh", str(REPO / "deploy/agent/vmbackup-agent-jobs-forced")],
                          env={"SSH_ORIGINAL_COMMAND": "vmbackup-agent-signatures daily-28195.cvd.sign",
                               "PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
    assert "may only" not in done.stdout and '"installed"' in done.stdout
    for asked in ("vmbackup-agent-signatures ../x", "vmbackup-agent-signatures main; id", "vmbackup-agent-signatures"):
        done = subprocess.run(["sh", str(REPO / "deploy/agent/vmbackup-agent-jobs-forced")],
                              env={"SSH_ORIGINAL_COMMAND": asked, "PATH": "/usr/bin:/bin"},
                              capture_output=True, text=True)
        assert done.returncode == 1 and "may only" in done.stdout


# -- the manager's judgement -------------------------------------------------------

CLEAN = {"installed_utc": "2026-10-01T00:00:00Z", "signatures_utc": "2026-11-09T06:00:00Z",
         "last": {"verdict": "clean", "finished_utc": "2026-11-05T13:00:00Z", "found": []}}


def test_a_recent_clean_scan_with_fresh_signatures_is_no_problem():
    assert syscan.assess(CLEAN, NOW) == ""
    assert syscan.assess(None, NOW) == ""


def test_malware_a_failed_or_an_old_scan_and_old_signatures_are_problems():
    infected = dict(CLEAN, last={"verdict": "infected", "finished_utc": "2026-11-05T13:00:00Z", "found_count": 4,
                                 "found": [{"path": f"/tmp/x{i}", "signature": "Unix.Trojan.Mirai"} for i in range(4)]})
    assert syscan.assess(infected, NOW).startswith(
        "MALWARE found on its own system (2026-11-05T13:00:00Z): 4 file(s): /tmp/x0 (Unix.Trojan.Mirai)")
    assert "(+1 more)" in syscan.assess(infected, NOW)
    failed = dict(CLEAN, last={"verdict": "error", "finished_utc": "2026-11-09T11:00:00Z", "detail": "clamscan exited -9"})
    assert syscan.assess(failed, NOW) == "its system scan did not finish: clamscan exited -9"
    old = dict(CLEAN, last={"verdict": "clean", "finished_utc": "2026-10-30T13:00:00Z"},
               postponed_by=["vmbackup-jobs.service"])
    assert syscan.assess(old, NOW) == "no system scan for 9 day(s); put off while busy (vmbackup-jobs.service)"
    never = {"installed_utc": "2026-10-20T00:00:00Z", "signatures_utc": "2026-11-09T06:00:00Z"}
    assert syscan.assess(never, NOW) == "no system scan yet, 20 day(s) after it was set up"
    assert syscan.assess(dict(never, installed_utc="2026-11-08T00:00:00Z"), NOW) == ""
    stale = dict(CLEAN, signatures_utc="2026-11-06T06:00:00Z")
    assert syscan.assess(stale, NOW) == "signatures 78 h old"
    # A desk's signature age is its freshclam item's to judge.
    assert syscan.assess(stale, NOW, signatures=False) == ""


class _Sites:
    def __init__(self, rows):
        self.rows = rows

    def list_sites(self):
        return self.rows


def test_the_manager_and_its_desks_are_listed_and_counted(tmp_path):
    desks_dir = tmp_path / "desks"
    desks_dir.mkdir()
    bad = dict(CLEAN, last={"verdict": "error", "finished_utc": "2026-11-09T11:00:00Z", "detail": "no signatures"})
    (desks_dir / "ACME-DESK.json").write_text(json.dumps({"desk": "ACME-DESK", "summary": {"system_scan": bad}}))

    class Config:
        desks = {"ACME-DESK": DeskConfig(name="ACME-DESK", host="h", user="root", mounts={})}

    rows = syscan.machines(Config(), None, now=NOW, desks_dir=desks_dir, manager=CLEAN)
    assert [(r["machine"], r["problem"]) for r in rows] == [
        ("manager", ""), ("desk ACME-DESK", "its system scan did not finish: no signatures")]
    assert syscan.summary(rows) == {"system_scans": 2, "system_scan_problem": 1, "system_scan_infected": 0,
                                    "system_scan_detail": "desk ACME-DESK: its system scan did not finish: no signatures"}


def test_an_agents_scan_is_a_problem_of_its_site():
    payload = json.dumps({"system_scan": dict(CLEAN, signatures_utc="2026-11-01T00:00:00Z")})
    section = health.site_system_scan(payload)
    assert syscan.assess(section, NOW).startswith("signatures 204 h old")
    assert health.site_system_scan(json.dumps({"site": "x"})) is None
    problems = health.site_problems({"sites": [{"name": "KVM-A", "admitted": True, "watched": True,
                                                "syscan_problem": "signatures 204 h old"}]}, today="2026-11-09")
    assert problems == [{"site": "KVM-A", "kind": "syscan", "text": "its agent: signatures 204 h old",
                         "key": "2026-11-09"}]
    assert "syscan" in notify.SHORT_SITE_PROBLEMS and "syscan_bad" in health._SITE_ALARMS


def test_the_manager_and_desks_alert_once_a_day_each(monkeypatch):
    queued = []
    monkeypatch.setattr(notify, "transports_for", lambda config, database: ["smtp"])
    monkeypatch.setattr(notify, "_queue", lambda database, transports, **kw: (queued.append(kw), ["smtp"])[1])
    infected = dict(CLEAN, last={"verdict": "infected", "finished_utc": "2026-11-05T13:00:00Z", "found_count": 1,
                                 "found": [{"path": "/root/x", "signature": "Eicar-Test-Signature"}]})
    rows = [{"machine": "manager", "state": infected, "problem": syscan.assess(infected, NOW)},
            {"machine": "desk D", "state": CLEAN, "problem": ""}]
    out = notify.ingest_system_scans(None, None, now=datetime(2026, 11, 9, tzinfo=timezone.utc), rows=rows)
    assert out == ["manager:infected:2026-11-09"] and queued[0]["event"] == "system_scan"
    assert "malware found on an appliance machine" in queued[0]["short"][0]
    assert "/root/x" not in queued[0]["short"][1]


# -- signatures to the agents --------------------------------------------------------

class _Site:
    def __init__(self, name, dispatch="/etc/vmbackup/dispatch.key"):
        self.name, self.host, self.user, self.port = name, "10.255.77.3", "operator", 22
        self.id_file, self.dispatch_id_file, self.timeout_seconds = "/etc/vmbackup/site-fetch.key", dispatch, 30


def test_each_agent_with_a_scan_gets_what_it_lacks_over_its_job_key(tmp_path):
    mirror = signatures_in(tmp_path / "mirror")
    sent = []

    def run(argv, stdin=None, **kwargs):
        sent.append(argv)
        return subprocess.CompletedProcess(argv, 0, b'{"installed": true}\n', b"")

    reports = {"KVM-A": {"system_scan": {"databases": {"main": 60, "daily": 50, "bytecode": 62}}},
               "OLD": {"site": "OLD"}, "NOKEY": {"system_scan": {"databases": {}}}}
    sites = {"KVM-A": _Site("KVM-A"), "OLD": _Site("OLD"), "NOKEY": _Site("NOKEY", dispatch=None)}
    outcomes = signatures.deliver_agents(sites, reports, mirror=mirror, run=run)
    assert outcomes == [{"agent": "KVM-A", "ok": True, "detail": "sent daily 61"}]
    assert sent[0][-1] == "vmbackup-agent-signatures daily" and sent[0][2] == "/etc/vmbackup/dispatch.key"


# -- installing it ------------------------------------------------------------------

def test_every_appliance_installs_the_scan():
    agent = (REPO / "deploy/kvm/agent-firstboot.sh").read_text()
    assert "install-syscan.sh\" --database /var/lib/vmbackup-syscan/db --owner operator" in agent
    assert '--exclude "$REPO_MOUNT" --freshclam-off' in agent
    desk = (REPO / "deploy/restore-workstation/install-desk.sh").read_text()
    assert 'SYSCAN=(--database /var/lib/clamav --busy "vmbackup-scan.service vmbackup-scan-menu.service")' in desk
    assert '("syscan", ["/usr/local/sbin/vmbackup-syscan", "scan", "--if-due"], 3600, None)' in \
        (REPO / "deploy/container/desk-supervise.py").read_text()
    assert '--next-work "/opt/vmbackup/venv/bin/python /usr/local/bin/vmbackup-site-jobs.py next-slot"' in agent
    # Its own clamd on every machine: the distributions' packages that carry one.
    assert "clamav clamav-daemon" in (REPO / "deploy/ubuntu/prepare-agent-guest.sh").read_text()
    assert "clamav-update clamav clamd" in (REPO / "deploy/kvm/manager-firstboot.sh").read_text()
    assert "clamav-update clamav clamd" in (REPO / "deploy/container/Containerfile").read_text()
    # clamdscan is only a recommendation of clamav-daemon, and these take none (found live).
    assert "clamav-daemon clamdscan" in (REPO / "deploy/container/Containerfile.desk").read_text()
    assert "clamav clamav-daemon clamdscan" in (REPO / "deploy/ubuntu/prepare-agent-guest.sh").read_text()
    assert '("syscan", ["/usr/local/sbin/vmbackup-syscan", "scan", "--if-due"], 3600, None)' in \
        (REPO / "deploy/container/supervise.py").read_text()
    assert "--state /var/lib/vmbackup/syscan --no-timer" in (REPO / "deploy/container/Containerfile").read_text()
    manager = (REPO / "deploy/install-units.sh").read_text()
    assert 'clamav/install-syscan.sh" --database /var/lib/clamav --freshclam-off' in manager
    # The first signatures at once, not two hours later.
    assert "systemctl start --no-block vmbackup-signatures.service" in manager
    assert "deploy/clamav/vmbackup-syscan" in (REPO / "deploy/agent/build-agent-update.sh").read_text()
    assert "deploy/clamav" in (REPO / "deploy/restore-workstation/build-desk-update.sh").read_text()


def test_the_scan_is_capped_and_low_priority():
    unit = (REPO / "deploy/clamav/vmbackup-syscan.service").read_text()
    for line in ("MemoryMax=1536M", "Nice=19", "IOSchedulingClass=idle", "SuccessExitStatus=1 2",
                 "ExecStart=/usr/local/sbin/vmbackup-syscan scan --if-due"):
        assert line in unit
    timer = (REPO / "deploy/clamav/vmbackup-syscan.timer").read_text()
    assert "OnCalendar=*-*-* *:20" in timer


def test_the_kvm_manager_has_room_for_a_scan():
    install = (REPO / "deploy/kvm/bootfact-kvm-install.sh").read_text()
    assert "MANAGER_MEMORY_MIB=2560" in install


# -- fitting the scan between backups ----------------------------------------------

def test_a_scan_needs_room_for_as_long_as_the_last_took_and_a_margin():
    assert tool.room_needed({}) == tool.timedelta(hours=2)
    assert tool.room_needed({"last": {"verdict": "clean", "seconds": 2400}}) == tool.timedelta(seconds=3900)
    assert tool.room_needed({"last": {"verdict": "error", "seconds": 5}}) == tool.timedelta(hours=2)


def test_the_next_backup_comes_from_the_agents_command(tmp_path):
    script = tmp_path / "next"
    script.write_text('#!/bin/sh\necho "{\\"vm\\": \\"web01\\", \\"slot_utc\\": \\"2026-11-09T23:00:00Z\\"}"\n')
    script.chmod(0o755)
    upcoming = tool.next_work([str(script)])
    assert upcoming == {"vm": "web01", "slot": datetime(2026, 11, 9, 23, 0, tzinfo=timezone.utc)}
    nothing = tmp_path / "none"
    nothing.write_text("#!/bin/sh\necho null\n")
    nothing.chmod(0o755)
    assert tool.next_work([str(nothing)]) is None and tool.next_work([]) is None
    assert tool.next_work([str(tmp_path / "missing")]) is None


def test_a_scan_waits_when_the_next_backup_is_too_close(tmp_path, monkeypatch, capsys):
    state = tmp_path / "state.json"
    conf = dict(_settings(tmp_path, signatures_in(tmp_path / "db")), state=state, next_work=["x"])
    monkeypatch.setattr(tool, "settings", lambda: conf)
    soon = datetime.now(timezone.utc) + tool.timedelta(minutes=50)
    monkeypatch.setattr(tool, "next_work", lambda command: {"vm": "web01", "slot": soon})
    monkeypatch.setattr(tool, "scan", lambda *a, **k: pytest.fail("must not scan"))
    tool.cmd_scan(type("A", (), {"if_due": True, "json": False})())
    kept = json.loads(state.read_text())
    assert kept["postponed_by"][0].startswith("the backup of web01 at ") and "the scan waits" in capsys.readouterr().out


def test_a_scan_without_signatures_waits_for_them_and_is_no_failed_scan(tmp_path, monkeypatch, capsys):
    """Install recording, 2026-11-10: the agent's first scan ran before the manager
    had sent signatures, and the first dashboard said 'its system scan did not
    finish: no signatures in ... yet'."""
    state = tmp_path / "state.json"
    conf = dict(_settings(tmp_path, tmp_path / "none"), state=state)
    monkeypatch.setattr(tool, "settings", lambda: conf)
    monkeypatch.setattr(tool, "scan", lambda *a, **k: pytest.fail("must not scan"))
    tool.cmd_scan(type("A", (), {"if_due": True, "json": False})())
    kept = json.loads(state.read_text())
    assert "last" not in kept and kept["installed_utc"] and kept["waiting_utc"]
    assert "the scan waits for them" in capsys.readouterr().out
    assert syscan.assess(kept, datetime.now(timezone.utc).timestamp()) == ""


def test_a_new_install_waits_three_hours_for_its_first_signatures():
    fresh = {"installed_utc": "2026-11-09T10:00:00Z", "signatures_utc": ""}
    assert syscan.assess(fresh, NOW) == ""
    assert syscan.assess({"signatures_utc": ""}, NOW) == "", "the scan's timer has not run yet"
    assert syscan.assess(dict(fresh, installed_utc="2026-11-09T08:30:00Z"), NOW) == \
        "no ClamAV signatures yet (the manager sends them)"


def test_the_managers_first_boot_sends_the_first_signatures():
    text = (REPO / "deploy/kvm/manager-firstboot.sh").read_text()
    first = text.index("systemd-run --quiet --on-active=20min --unit=bootfact-first-signatures")
    # The last READY ends an install (the one before it, a manager made to be restored).
    assert text.index('say "the agent reported at') < first < text.rindex('echo "BOOTFACT-READY"')
    # A fresh report first: the round sends only to agents whose report shows a system scan.
    assert "systemctl start vmbackup-sites.service; systemctl start vmbackup-signatures.service" in text[first:]


def test_the_agent_names_its_next_backup_from_its_schedule_copy(tmp_path):
    from vmbackup import ownsched

    assert ownsched.next_slot(tmp_path, datetime(2026, 11, 9, 12, tzinfo=timezone.utc)) is None
    ownsched.store(tmp_path, {"schedules": {
        "web01": {"enabled": 1, "days": "mon,tue,wed,thu,fri,sat,sun", "time_of_day": "23:00", "timezone": "UTC"},
        "db01": {"enabled": 1, "days": "mon,tue,wed,thu,fri,sat,sun", "time_of_day": "21:30", "timezone": "UTC"},
        "off": {"enabled": 0, "days": "mon,tue,wed,thu,fri,sat,sun", "time_of_day": "13:00", "timezone": "UTC"}}},
        received_utc="2026-11-09T00:00:00Z")
    assert ownsched.next_slot(tmp_path, datetime(2026, 11, 9, 12, tzinfo=timezone.utc)) == \
        {"vm": "db01", "slot_utc": "2026-11-09T21:30:00Z"}
    assert "next-slot" in (REPO / "deploy/agent/site-jobs.py").read_text()


# -- under ClamAV's confinement (found on the KVM appliance, 2026-11-02) -----------

def test_the_walk_stays_on_each_filesystem_and_out_of_what_is_left_out(tmp_path):
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc" / "passwd").write_text("x" * 10)
    (tmp_path / "srv" / "backups").mkdir(parents=True)
    (tmp_path / "srv" / "backups" / "disk.qcow2").write_text("y")
    (tmp_path / "link").symlink_to(tmp_path / "etc" / "passwd")
    files = tool.walk([str(tmp_path)], [str(tmp_path / "srv" / "backups")])
    assert files == [(str(tmp_path / "etc" / "passwd"), 10)]


def test_files_are_split_one_list_per_core_by_bytes():
    lists = tool.split([("/a", 100), ("/b", 60), ("/c", 50), ("/d", 1)], 2)
    assert lists == [["/a", "/d"], ["/b", "/c"]]
    assert tool.split([], 4) == [[]]


def test_clamd_is_handed_open_files_one_list_per_core():
    text = (REPO / "deploy/clamav/vmbackup-syscan").read_text()
    # Ubuntu's AppArmor profile lets clamd read hardly any path itself.
    assert '"--fdpass", "--infected", f"--file-list={listing}"' in text and "--multiscan" not in text
    assert 'label([CLAMD_DIR], "antivirus_var_run_t")' in text


def test_the_install_lets_confined_clamav_do_the_scan():
    install = (REPO / "deploy/clamav/install-syscan.sh").read_text()
    assert "setsebool -P antivirus_can_scan_system 1" in install
    # EL10 has no ClamAV policy and no such switch (ACME-WINPC, Rocky 10.2): set only where defined.
    assert "if getsebool antivirus_can_scan_system" in install
    for line in ('echo "/run/vmbackup-syscan/** rwk,"', 'echo "$DATABASE/** rk,"',
                 "apparmor_parser -r /etc/apparmor.d/usr.sbin.clamd"):
        assert line in install


def test_freshclam_on_selinux_gets_clamavs_own_type_each_round(tmp_path, monkeypatch):
    monkeypatch.setattr(signatures.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(signatures.shutil, "chown", lambda *a: None)
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if argv[0].endswith("freshclam"):
            for number, name in enumerate(("main", "daily", "bytecode")):
                cvd(tmp_path / "m" / f"{name}.cvd", name, 60 + number)
        return subprocess.CompletedProcess(argv, 0, "", "")

    assert signatures.refresh(tmp_path / "m", tmp_path / "c.conf", run=run, fetch=lambda url: b"#clamsign-1.0\n")["ok"]
    assert calls[0] == ["selinuxenabled"]
    assert calls[1] == ["chcon", "-R", "-t", "antivirus_db_t", str(tmp_path / "m"), str(tmp_path / "c.conf")]


def test_the_managers_row_says_why_its_signatures_are_missing_and_agents_are_not_listed_twice(tmp_path):
    never = {"installed_utc": "2026-11-09T11:00:00Z", "signatures_utc": "",
             "last": {"verdict": "error", "finished_utc": "2026-11-09T11:00:00Z",
                      "detail": "no signatures in /var/lib/clamav yet (the manager sends them)"}}
    failing = {"ok": False, "detail": "freshclam exited 2: ERROR: Database directory does not exist"}

    class Config:
        desks = {}

    database = _Sites([{"name": "KVM-A", "payload": json.dumps({"system_scan": never})}])
    rows = syscan.machines(Config(), database, now=NOW, desks_dir=tmp_path, manager=never, mirror=failing)
    assert [r["machine"] for r in rows] == ["manager"]
    assert rows[0]["problem"].endswith("the manager's freshclam fails: freshclam exited 2: ERROR: Database "
                                       "directory does not exist")


def test_the_managers_copy_is_epels_own_folder_and_a_volume_of_its_own():
    assert signatures.MIRROR == Path("/var/lib/clamav")
    compose = (REPO / "deploy/container/compose.yaml").read_text()
    assert "- clamav:/var/lib/clamav" in compose and "  clamav: {}" in compose
    assert "--database /var/lib/clamav" in (REPO / "deploy/container/Containerfile").read_text()


def test_every_freshclam_of_the_distribution_is_turned_off_where_the_manager_supplies():
    # EPEL's daily clamav-freshclam-once.timer was on on the production manager and
    # would have patched the folder the manager keeps whole signed files in.
    install = (REPO / "deploy/clamav/install-syscan.sh").read_text()
    assert "systemctl mask clamav-freshclam.service clamav-freshclam-once.timer clamav-freshclam-once.service" in install


def test_the_upgrade_check_lists_only_the_managers_own_new_timers():
    text = (REPO / "deploy/upgrade-manager.sh").read_text()
    assert "grep -o 'vmbackup-[a-z]*\\.timer' \"$REPO/deploy/install-units.sh\"" in text


# -- an existing agent put on the scan (enable-agent-syscan.sh) ----------------------

ENABLE_AGENT = REPO / "deploy/agent/enable-agent-syscan.sh"


def _agent_side() -> str:
    text = ENABLE_AGENT.read_text()
    start = text.index("read -r -d '' REMOTE <<'SH'\n") + len("read -r -d '' REMOTE <<'SH'\n")
    return text[start:text.index("\nSH\n", start)]


def test_enabling_an_agents_scan_parses_and_keeps_its_guards():
    for program in (ENABLE_AGENT.read_text(), _agent_side()):
        assert subprocess.run(["bash", "-n"], input=program, text=True).returncode == 0
    remote = _agent_side()
    # As agent-firstboot.sh: the manager is the only fetcher, the backup disk left out.
    assert "--freshclam-off" in remote and '--exclude "$MOUNT"' in remote
    assert '--owner "$OWNER"' in remote and 'vmbackup-agent-jobs-forced"' in remote
    # The Ubuntu packages' freshclam and clamd are masked before they are installed.
    assert remote.index("systemctl mask clamav-freshclam.service") < remote.index("apt-get install")
    # Refused: a Docker host, too little memory (ACME-DESK and ACME-WINPC had 512 MiB, 2026-11-02).
    assert "refuse \"a Docker site's agent" in remote and '"$memory" -ge "$MIN_MEMORY_MIB"' in remote
    # No way past the floor: --dynamic-memory let ACME-DESK's scan be OOM-killed (2026-11-03).
    assert "DYNAMIC" not in ENABLE_AGENT.read_text() and "hv_balloon" not in remote
    assert remote.index('"$memory" -ge "$MIN_MEMORY_MIB"') < remote.index('if [ "$MODE" = plan ]')
    # --plan stops before anything is installed.
    assert remote.index('if [ "$MODE" = plan ]') < remote.index("apt-get install") < remote.index("install-syscan.sh\" \"${ARGS[@]}")


def test_enabling_an_agents_scan_reads_its_site_yaml(tmp_path):
    remote = _agent_side()
    start = remote.index("<<'PY'\n") + len("<<'PY'\n")
    program = remote[start:remote.index("\nPY\n", start)]
    site = tmp_path / "site.yaml"
    # As vmbackup-agent-init writes it.
    site.write_text('site: ACME-VMWARE\nhypervisor: "vmware"\nstorage:\n  nas: "10.20.30.10:/x"\n'
                    '  mount: "/mnt/vmbackup-vmware"\n  root: "/mnt/vmbackup-vmware/vmbackup"\n')
    run = lambda: subprocess.run([sys.executable, "-", str(site)], input=program, text=True,  # noqa: E731
                                 capture_output=True, check=True).stdout.split()
    assert run() == ["vmware", "/mnt/vmbackup-vmware"]
    site.write_text("site: X\n")
    assert run() == ["-", "-"]


# -- every new agent scans itself (vmbackup-agent-init), not only a KVM appliance's --

def test_agent_init_sets_up_the_scan_or_says_why_not():
    init = (REPO / "deploy/agent/vmbackup-agent-init").read_text()
    section = init[init.index("# --- the weekly scan of this agent's own system"):init.index("# --- turn the agent on")]
    assert subprocess.run(["bash", "-n"], input=section, text=True).returncode == 0
    # As agent-firstboot.sh: the dispatch key's account owns the signatures, the
    # repository is left out, the manager is the only fetcher.
    assert '--owner "$AGENT_USER"' in section and '--exclude "$NAS_MOUNT"' in section
    assert "--freshclam-off" in section and "next-slot" in section
    # Skipped, and said, in this order: no kit, no ClamAV, no dispatch key, too
    # little memory (ACME-DESK's first scan was killed in 2 s on 512 MiB, 2026-11-03).
    reasons = ["no scan kit", "ClamAV is not installed", "no dispatch key", "too little for ClamAV"]
    code = section[section.index('syscan_line=""'):]
    assert [code.index(r) for r in reasons] == sorted(code.index(r) for r in reasons)
    assert "(( memory_mib < 1800 ))" in section
    assert section.index("< 1800") < section.index('bash "$SYSCAN_KIT/install-syscan.sh"')
    assert "system scan   ${syscan_line:-unknown}" in init


def test_the_scan_kit_reaches_every_agent_and_the_kvm_first_boot_passes_its_own():
    assert "deploy/clamav/install-syscan.sh" in (REPO / "deploy/agent/build-agent-update.sh").read_text()
    update = (REPO / "deploy/agent/agent-update-install.sh").read_text()
    assert "install -m 0755 install-syscan.sh vmbackup-syscan /usr/local/lib/vmbackup/clamav/" in update
    firstboot = (REPO / "deploy/kvm/agent-firstboot.sh").read_text()
    assert firstboot.index('export SYSCAN_KIT="$BUNDLE_DIR/deploy/clamav"') < firstboot.index("run vmbackup-agent-init")


def test_the_agent_template_masks_clamavs_own_services_before_installing_them():
    template = (REPO / "deploy/ubuntu/prepare-agent-guest.sh").read_text()
    mask = template.index("for unit in clamav-freshclam.service clamav-daemon.service clamav-daemon.socket")
    assert mask < template.index("nbdkit-plugin-python clamav clamav-daemon clamdscan")
    assert 'ln -sf /dev/null "/etc/systemd/system/$unit"' in template


# --- an agent with no scan says why (2026-11-03: support could not tell
# "never enrolled", "removed on request" and "refused for memory" apart) ---------

def test_the_record_of_no_scan_keeps_the_last_verdict_and_reads_back(tmp_path):
    off, state = tmp_path / "syscan-off.json", tmp_path / "state.json"
    state.write_text(json.dumps({"last": {"verdict": "error", "finished_utc": "2026-11-03T03:22:01Z",
                                          "detail": "clamd killed", "found": []}}))
    record = syscan.write_off("removed", " too little\nmemory ", by="localadmin", memory_mib=504,
                              path=off, scan_state=state, now="2026-11-03T05:19:00Z")
    assert record == {"state": "removed", "reason": "too little memory", "by": "localadmin",
                      "utc": "2026-11-03T05:19:00Z", "memory_mib": 504, "floor_mib": None,
                      "last": {"verdict": "error", "finished_utc": "2026-11-03T03:22:01Z", "detail": "clamd killed"}}
    assert syscan.read_off(off) == record
    # Recorded again once the scan's state is gone: the last verdict stays.
    state.unlink()
    again = syscan.write_off("removed", "the administrator's decision", path=off, scan_state=state)
    assert again["last"]["verdict"] == "error"
    assert syscan.off_text(again).startswith("no system scan: removed ") and "the administrator's decision" in syscan.off_text(again)
    for bad in (("paused", "x"), ("removed", "  ")):
        with pytest.raises(ValueError):
            syscan.write_off(*bad, path=off, scan_state=state)
    assert syscan.read_off(tmp_path / "none.json") is None and syscan.off_text(None) == ""


def test_a_refusal_says_the_memory_it_saw():
    text = syscan.off_text({"state": "refused", "reason": "too little memory for ClamAV's signatures",
                            "by": "localadmin", "utc": "2026-11-03T06:00:00Z", "memory_mib": 504,
                            "floor_mib": 1800, "last": None})
    assert text == ("no system scan: refused 2026-11-03 by localadmin - too little memory for ClamAV's"
                    " signatures (504 MiB, 1800 needed)")


def test_the_agent_records_it_with_site_jobs(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("vmbackup_site_jobs_off", REPO / "deploy/agent/site-jobs.py")
    jobs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(jobs)
    monkeypatch.setattr(syscan, "OFF_FILE", tmp_path / "syscan-off.json")
    monkeypatch.setattr(syscan, "STATE", tmp_path / "no-state.json")
    site = tmp_path / "site.yaml"
    site.write_text("site: ACME-DESK\nhypervisor: hyperv\n")
    common = ["--site-config", str(site), "--package-path", str(REPO / "backend"), "--state", str(tmp_path)]
    assert jobs.main(["syscan-off", *common, "--off", "removed", "--reason", "too little memory",
                      "--by", "localadmin", "--memory-mib", "504"]) == 0
    assert syscan.read_off()["state"] == "removed" and syscan.read_off()["memory_mib"] == 504
    assert jobs.main(["syscan-off", *common, "--off", "removed"]) == 2      # no reason
    assert jobs.main(["syscan-off", *common, "--clear"]) == 0
    assert syscan.read_off() is None


def test_the_report_carries_it_only_where_there_is_no_scanner(tmp_path, monkeypatch):
    intake = (REPO / "deploy/agent/site-intake.py").read_text()
    assert '"system_scan_off": _system_scan_off_section(),' in intake
    spec = importlib.util.spec_from_file_location("vmbackup_site_intake_off", REPO / "deploy/agent/site-intake.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(syscan, "OFF_FILE", tmp_path / "syscan-off.json")
    syscan.write_off("removed", "owner", scan_state=tmp_path / "none")
    assert module._system_scan_off_section(str(tmp_path / "no-tool"))["state"] == "removed"
    (tmp_path / "tool").write_text("")
    assert module._system_scan_off_section(str(tmp_path / "tool")) is None


def test_the_manager_shows_it_and_never_alarms(config_path):
    from vmbackup.config import load_config
    from vmbackup.db import Database

    config_path.write_text(config_path.read_text() + "\nsites:\n  ACME-DESK:\n    host: 192.0.2.7\n    user: admin\n"
                           "  ACME-KVM:\n    host: 192.0.2.8\n    user: admin\n")
    config = load_config(str(config_path))
    database = Database(config.api.database)
    try:
        off = {"state": "removed", "reason": "too little memory", "by": "localadmin",
               "utc": "2026-11-03T05:19:00Z", "memory_mib": 504, "floor_mib": None, "last": None}
        database.record_site_report("ACME-DESK", {"site": "ACME-DESK", "generated_utc": "2026-11-03T05:19:00Z",
                                                "system_scan": None, "system_scan_off": off})
        # A scanner present wins over a stale record.
        database.record_site_report("ACME-KVM", {"site": "ACME-KVM", "generated_utc": "2026-11-03T05:19:00Z",
                                               "system_scan": CLEAN, "system_scan_off": off})
        # At the test's own time: CLEAN's signatures are fresh then, not on whatever day it runs.
        state = health.sites_state(database, configured=set(config.sites), config=config, now_epoch=NOW)
    finally:
        database.close()
    by_name = {s["name"]: s for s in state["sites"]}
    assert by_name["ACME-DESK"]["system_scan_off"] == off and by_name["ACME-DESK"]["syscan_bad"] == 0
    assert by_name["ACME-DESK"]["syscan_off"].startswith("no system scan: removed 2026-11-03 by localadmin")
    assert by_name["ACME-KVM"]["system_scan_off"] is None and by_name["ACME-KVM"]["syscan_off"] == ""
    assert health.sites_summary(state)["sites_syscan_off"] == 1
    assert not [p for p in health.site_problems(state, today="2026-11-03") if p["kind"] == "syscan"]
    page = (REPO / "frontend/src/Views/sites.php").read_text()
    assert "system scan: off" in page and "'syscan_off'" in page


def _remote(script: Path) -> str:
    text = script.read_text()
    start = text.index("read -r -d '' REMOTE <<'SH'\n") + len("read -r -d '' REMOTE <<'SH'\n")
    return text[start:text.index("\nSH\n", start)]


def test_taking_an_agent_off_the_scan_records_why_first():
    script = REPO / "deploy/agent/disable-agent-syscan.sh"
    remote = _remote(script)
    for program in (script.read_text(), remote):
        assert subprocess.run(["bash", "-n"], input=program, text=True).returncode == 0
    assert '[ -n "${REASON// }" ]' in script.read_text()
    # Plan stops before anything; the record is written while the scan's state still exists.
    record = remote.index("syscan-off --off removed")
    assert remote.index('if [ "$MODE" = plan ]') < record < remote.index("rm -rf /var/lib/vmbackup-syscan")
    assert "grep -q syscan-off" in remote and remote.index("grep -q syscan-off") < remote.index('if [ "$MODE" = plan ]')


def test_a_refusal_or_a_first_setup_without_a_scan_is_recorded_and_a_new_scan_clears_it():
    remote = _agent_side()
    refused = remote.index("syscan-off --off refused")
    assert remote.index('[ "$MODE" = apply ]') < refused < remote.index('refuse "$memory MiB is too little')
    init = (REPO / "deploy/agent/vmbackup-agent-init").read_text()
    assert "syscan-off --off not_set_up" in init and init.index('warn "system scan $syscan_line"') < init.index("syscan-off --off not_set_up")
    installer = (REPO / "deploy/clamav/install-syscan.sh").read_text()
    assert "rm -f /var/lib/vmbackup/syscan-off.json" in installer


def test_signatures_as_new_as_clamav_publishes_are_not_old():
    """2026-11-25 to 27: ClamAV published no new daily for two days, and every
    machine said "signatures 48 h old" though each held the newest there was. When
    the manager's last round confirmed that build as ClamAV's newest, its age is
    ClamAV's: nothing is said until a pause past a week, and then it says whose."""
    from vmbackup import signatures, syscan

    now = datetime(2026, 11, 27, 7, 30, tzinfo=timezone.utc).timestamp()
    built = "2026-11-25T06:26:00Z"
    status = {"ok": True, "checked_utc": "2026-11-27T05:40:59Z", "newest_utc": built}
    newest = signatures.confirmed_newest(status, now)
    assert newest == built

    assert syscan.signatures_age_problem(built, now, newest) == "", "ClamAV's newest is not old"
    assert syscan.signatures_age_problem(built, now) == "signatures 49 h old", "unknown upstream: as before"
    behind = "2026-11-24T06:00:00Z"
    assert syscan.signatures_age_problem(behind, now, newest).startswith("signatures 73 h old"), "behind is behind"
    later = datetime(2026, 12, 3, 7, 30, tzinfo=timezone.utc).timestamp()
    still = signatures.confirmed_newest({**status, "checked_utc": "2026-12-03T06:00:00Z"}, later)
    said = syscan.signatures_age_problem(built, later, still)
    assert "ClamAV's newest" in said and "published nothing since 2026-11-25T06:26:00Z" in said

    assert signatures.confirmed_newest({**status, "ok": False}, now) == "", "a failed round confirms nothing"
    assert signatures.confirmed_newest(status, now + 6 * 3600) == "", "an old round confirms nothing"
    state = {"signatures_utc": built, "installed_utc": "2026-11-02T23:29:04Z",
             "last": {"verdict": "clean", "finished_utc": "2026-11-23T03:00:00Z"}}
    assert syscan.assess(state, now, newest_utc=newest) == ""
    assert "signatures 49 h old" in syscan.assess(state, now)


def test_a_round_records_the_build_it_confirmed_as_newest(tmp_path, monkeypatch):
    from vmbackup import signatures

    mirror = tmp_path / "clamav"
    mirror.mkdir()
    for name, version in (("main", 63), ("daily", 28194), ("bytecode", 339)):
        stamp = "25 Nov 2026 06-26 +0000" if name == "daily" else "23 Oct 2026 11-09 +0000"
        (mirror / f"{name}.cvd").write_bytes(f"ClamAV-VDB:{stamp}:{version}:1:90:x:x:raynman:0".ljust(512).encode())
    monkeypatch.setattr(signatures, "refresh", lambda *a, **k: {"ok": True, "detail": "up to date"})
    state = signatures.run_round({}, mirror=mirror, status=tmp_path / "status.json")
    assert state["newest_utc"] == "2026-11-25T06:26:00Z"


def test_an_agent_reporting_its_signature_files_gets_the_one_it_lacks(tmp_path):
    """Ubuntu 24.04's ClamAV 1.5.4 loads a database only beside its .cvd.sign: an
    agent's weekly scan, fed only by the manager, would otherwise never load one."""
    mirror = signatures_in(tmp_path / "mirror")
    for name, version in signatures.mirrored(mirror).items():
        (mirror / signatures.sign_name(name, version)).write_bytes(b"#clamsign-1.0\n")
    sent = []

    def run(argv, stdin=None, **kwargs):
        sent.append(argv[-1])
        return subprocess.CompletedProcess(argv, 0, b'{"installed": true}\n', b"")

    have = signatures.mirrored(mirror)
    reports = {"KVM-A": {"system_scan": {"databases": dict(have), "signed": {}}}}
    outcomes = signatures.deliver_agents({"KVM-A": _Site("KVM-A")}, reports, mirror=mirror, run=run)
    assert sorted(sent) == sorted(f"vmbackup-agent-signatures {signatures.sign_name(n, v)}" for n, v in have.items())
    assert outcomes[0]["ok"]


def test_the_agent_installs_a_signature_only_for_the_version_it_holds(tmp_path):
    folder = tmp_path / "db"
    folder.mkdir()
    cvd(folder / "daily.cvd", "daily", 61)
    sign = b"#clamsign-1.0\n1::pkcs7-pem:AAAA\n"
    assert not tool.receive_sign("daily-62.cvd.sign", io.BytesIO(sign), folder)["installed"]
    assert not tool.receive_sign("daily-61.cvd.sign", io.BytesIO(b"junk"), folder)["installed"]
    assert tool.receive_sign("daily-61.cvd.sign", io.BytesIO(sign), folder)["installed"]
    assert tool.signed(folder) == {"daily": 61}
