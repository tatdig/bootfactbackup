"""vmbackup-scan: backups scanned for malware with ClamAV on the restore workstation."""

import importlib.machinery
import importlib.util
import json
from datetime import datetime, timezone
import os
import shutil
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[2] / "deploy" / "restore-workstation"


def load(name):
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_"), str(HERE / name))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


scan = load("vmbackup-scan")


@pytest.fixture(autouse=True)
def _no_system_scan(tmp_path, monkeypatch):
    """The summary asks vmbackup-syscan for its state where it is installed: on a
    machine that has it (the manager, since 2026-11-02) that was one more command
    in the tests that count them."""
    monkeypatch.setattr(scan, "SYSCAN", tmp_path / "no-vmbackup-syscan")


def test_clamscan_output_becomes_a_verdict(tmp_path):
    into = tmp_path / "w11"
    output = (f"{into}/C/Users/u/Downloads/eicar.com: Eicar-Test-Signature FOUND\n\n"
              "----------- SCAN SUMMARY -----------\nKnown viruses: 3627519\nEngine version: 1.5.4\n"
              "Scanned directories: 120\nScanned files: 4096\nInfected files: 1\nTotal errors: 0\n"
              "Data scanned: 812.33 MiB\n")
    parsed = scan.parse(output, into)
    assert parsed["found"] == [{"path": "/C/Users/u/Downloads/eicar.com", "signature": "Eicar-Test-Signature"}]
    assert (parsed["scanned_files"], parsed["data_scanned"], parsed["errors"]) == (4096, "812.33 MiB", 0)
    assert scan.describe({"verdict": "infected", "found": parsed["found"]}) == \
        "INFECTED: 1 file(s): Eicar-Test-Signature"


def test_each_filesystem_is_scanned_once_and_never_the_containers(tmp_path):
    computer = tmp_path / "pc"
    for name in ("backup-volume", "647aa08a-1", "52dc9354-1", ".shadow-copies"):
        (computer / name).mkdir(parents=True)
    os.symlink("647aa08a-1", computer / "C")
    assert [p.name for p in scan.scan_paths(computer, "computer")] == ["52dc9354-1", "647aa08a-1"]
    linux = tmp_path / "lx"
    for name in ("root", "boot-efi"):
        (linux / name).mkdir(parents=True)
    assert [p.name for p in scan.scan_paths(linux, "linux")] == ["boot-efi", "root"]
    assert scan.scan_paths(tmp_path / "vm", "disk") == [tmp_path / "vm"]


def test_verdicts_are_kept_on_the_workstation_per_run_and_version(monkeypatch, tmp_path):
    monkeypatch.setattr(scan, "VERDICTS", tmp_path / "v")
    run = "/mnt/repo/baremetal/repository/PC-TEST01/20261008T061438Z-97aa7233"
    assert scan.verdict_path(run) == tmp_path / "v" / "PC-TEST01" / "20261008T061438Z-97aa7233.json"
    assert scan.verdict_path(run, "1").name == "20261008T061438Z-97aa7233-v1.json"


def test_the_scan_closes_what_it_opened_even_when_clamscan_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(scan, "VERDICTS", tmp_path / "v")
    monkeypatch.setattr(scan, "WORK", tmp_path / "work")
    monkeypatch.setattr(scan.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(scan, "signatures", lambda: "ClamAV 1.5.4/28147")
    calls = []

    def browse(*args):
        calls.append(args)
        if args[0] == "open":
            (Path(args[3]) / "root").mkdir(parents=True, exist_ok=True)
        return scan.subprocess.CompletedProcess(args, 0, "", "")

    def run(argv, **kwargs):
        raise OSError("clamscan crashed")

    monkeypatch.setattr(scan, "browse", browse)
    monkeypatch.setattr(scan.subprocess, "run", run)
    record = {"vm": "acme-pve", "run": "/mnt/repo/baremetal/repository/acme-pve/r1", "kind": "linux"}
    try:
        scan.scan(record, log=lambda m: None)
    except OSError:
        pass
    assert [c[0] for c in calls] == ["open", "close"]


def test_the_release_runs_before_the_shares_go_at_shutdown():
    unit = (HERE / "vmbackup-release.service").read_text()
    assert "After=remote-fs.target network-online.target" in unit and "ExecStop=/usr/local/bin/vmbackup-release" in unit
    release = (HERE / "vmbackup-release").read_text()
    assert "/mnt/browse/* /run/vmbackup-scan/*" in release and "vmbackup-recovery stop" in release
    timer = (HERE / "vmbackup-scan.timer").read_text()
    assert "OnCalendar=*:0/15" in timer and "nightly" in (HERE / "vmbackup-scan.service").read_text(), \
        "every quarter hour it asks whether the window allows a scan"
    service = (HERE / "vmbackup-scan.service").read_text()
    assert "SuccessExitStatus=2" in service and "vmbackup-scan nightly" in service


def test_the_menu_offers_scans_and_shows_verdicts():
    menu = (HERE / "vmbackup-browse-menu").read_text()
    assert '("scan", "  Scan a backup for malware (ClamAV)")' in menu and '("results", "  Scan results")' in menu
    assert "scan_label(r)" in menu and "[INFECTED, scanned" in menu
    browse = (HERE / "vmbackup-browse").read_text()
    assert "def open_linux" in browse and '--index-folders' in browse


def test_the_wallpaper_says_only_what_is_true_of_this_desk(monkeypatch, tmp_path):
    wall = load("vmbackup-wallpaper")
    repo = tmp_path / "repo"
    for name in ("baremetal", "hyv", "pve"):
        (repo / name).mkdir(parents=True)
    monkeypatch.setattr(wall, "REPOS", repo)
    assert wall.site_kinds() == ["physical computers", "Hyper-V VMs", "Proxmox VMs"]
    source = (HERE / "vmbackup-wallpaper").read_text()
    assert "gethostname" not in source, "a screenshot identifies the product, not the site"
    # On the acme-kvm desk (2026-11-14) it offered computer recovery, which its menu does not.
    assert not any("recovery" in line for line in wall.desk_jobs(False))
    assert any("prepare computer recovery" in line for line in wall.desk_jobs(True))
    assert 'recovery=shutil.which("vmbackup-recovery") is not None' in source, "the menu's own test"


def test_the_wallpaper_never_breaks_a_login():
    source = (HERE / "vmbackup-wallpaper").read_text()
    assert "a wallpaper must never break a login" in source and "return 0" in source
    setup = (HERE / "vmbackup-desktop-setup").read_text()
    assert "wallpaper()" in setup and "timeout=60" in setup


def _fake_desk(monkeypatch, tmp_path, files):
    """A desk whose backups open as the directories in ``files`` (run -> {path: text})."""
    monkeypatch.setattr(scan, "VERDICTS", tmp_path / "v")
    monkeypatch.setattr(scan, "WORK", tmp_path / "work")
    monkeypatch.setattr(scan, "SUMMARY", tmp_path / "v" / "summary.json")
    monkeypatch.setattr(scan.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(scan, "signatures", lambda: "ClamAV 1.5.4/28147")
    monkeypatch.setattr(scan, "freshclam_state", lambda: {"active": "active"})
    commands = []

    def browse(*args):
        if args[0] == "open":
            for rel, text in files[Path(args[1]).name].items():
                target = Path(args[3]) / "root" / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text)
                os.utime(target, (1_700_000_000, 1_700_000_000))
        else:
            shutil.rmtree(args[1], ignore_errors=True)
        return scan.subprocess.CompletedProcess(args, 0, "", "")

    def run(argv, **kwargs):
        listed = []
        for arg in argv:
            if arg.startswith("--file-list="):
                listed = Path(arg.split("=", 1)[1]).read_text().split()
        commands.append((argv, listed))
        return scan.subprocess.CompletedProcess(argv, 0, "Scanned files: %d\nTotal errors: 0\n" % len(listed), "")

    monkeypatch.setattr(scan, "browse", browse)
    monkeypatch.setattr(scan.subprocess, "run", run)
    return commands


def test_a_later_backup_is_scanned_only_where_it_changed(monkeypatch, tmp_path):
    files = {"r1": {"etc/a": "a", "etc/b": "b"}, "r2": {"etc/a": "a", "etc/b": "bb", "etc/c": "c"}}
    commands = _fake_desk(monkeypatch, tmp_path, files)
    base = {"vm": "lx", "kind": "linux"}
    first = scan.scan(dict(base, run="/mnt/repo/baremetal/repository/lx/r1", created_utc="2026-10-07T06:00:00Z"),
                      log=lambda m: None)
    assert first["scan_kind"] == "full" and first["verdict"] == "clean"
    assert [Path(p).name for p in commands[0][1]] == ["a", "b"], "a full scan lists every file"
    assert scan.index_path("/mnt/repo/baremetal/repository/lx/r1").is_file()
    second = scan.scan(dict(base, run="/mnt/repo/baremetal/repository/lx/r2", created_utc="2026-10-08T06:00:00Z"),
                       log=lambda m: None)
    assert second["scan_kind"] == "changes" and second["baseline"] == "r1"
    assert second["changed_files"] == 2 and second["full_scan_utc"] == first["full_scan_utc"]
    assert [Path(p).name for p in commands[1][1]] == ["b", "c"], "the unchanged file is not read"
    summary = json.loads((tmp_path / "v" / "summary.json").read_text())
    assert {v["run"]: v["scan_kind"] for v in summary["verdicts"]} == {"r1": "full", "r2": "changes"}


def test_a_full_scan_comes_back_weekly_and_after_anything_but_clean(monkeypatch, tmp_path):
    files = {"r1": {"etc/a": "a"}, "r2": {"etc/a": "a"}}
    commands = _fake_desk(monkeypatch, tmp_path, files)
    base = {"vm": "lx", "kind": "linux"}
    r1 = dict(base, run="/mnt/repo/baremetal/repository/lx/r1", created_utc="2026-10-07T06:00:00Z")
    r2 = dict(base, run="/mnt/repo/baremetal/repository/lx/r2", created_utc="2026-10-08T06:00:00Z")
    first = scan.scan(r1, log=lambda m: None)
    last = scan._utc(first["full_scan_utc"])
    own_day = [last + d * 86400 for d in range(1, 7)
               if datetime.fromtimestamp(last + d * 86400, timezone.utc).weekday() == scan.full_day("lx")]
    assert all(scan.full_due(first, now=last + d * 86400) is (last + d * 86400 in own_day) for d in range(1, 7))
    assert scan.full_due(first, now=last + 7 * 86400) is True
    # The baseline's full scan is a week old: the next backup gets a full scan.
    path = scan.verdict_path(r1["run"])
    path.write_text(json.dumps(dict(first, full_scan_utc="2026-09-30T00:00:00Z", scanned_utc="2026-09-30T00:00:00Z")))
    assert scan.scan(r2, log=lambda m: None)["scan_kind"] == "full"
    # A baseline that was not clean is never compared with.
    path.write_text(json.dumps(dict(first, verdict="incomplete")))
    scan.verdict_path(r2["run"]).unlink()
    assert scan.baseline_for(r2) is None
    # Asked for in full, it is full.
    assert scan.scan(r2, log=lambda m: None, mode="full")["scan_kind"] == "full"
    assert all("--recursive" not in argv and len(listed) == 1 for argv, listed in commands)


def test_a_full_scan_hands_the_engine_only_regular_files(monkeypatch, tmp_path):
    # clamd counted /dev/null, mysql.sock and the like as errors: every full scan of
    # a Linux machine came out "incomplete" (2026-10-10 on).
    commands = _fake_desk(monkeypatch, tmp_path, {"r1": {"etc/a": "a", "dev/.keep": ""}})
    browse = scan.browse

    def with_specials(*args):
        result = browse(*args)
        if args[0] == "open":
            os.mkfifo(Path(args[3]) / "root" / "dev" / "initctl")
            os.symlink("/etc/a", Path(args[3]) / "root" / "etc" / "link")
        return result

    monkeypatch.setattr(scan, "browse", with_specials)
    record = scan.scan({"vm": "lx", "kind": "linux", "run": "/mnt/repo/baremetal/repository/lx/r1",
                        "created_utc": "2026-10-07T06:00:00Z"}, log=lambda m: None)
    assert record["verdict"] == "clean" and record["scanned_files"] == 2
    assert sorted(Path(p).name for p in commands[0][1]) == [".keep", "a"]


def test_a_file_list_is_split_by_size_one_part_per_core():
    parts = scan.split_listing(["a", "b", "c", "d"], [100, 60, 50, 10], 2)
    assert parts == [["a", "d"], ["b", "c"]], "about equal bytes each"
    assert scan.split_listing(["a"], [1], 4) == [["a"]], "never an empty part"


def test_clamd_scans_the_list_in_parallel_parts_joined_into_one_result(monkeypatch, tmp_path):
    # clamdscan hands clamd a file list one file at a time: one list was one thread.
    files = {"r1": {f"etc/f{n}": "x" * n for n in range(1, 9)}}
    commands = _fake_desk(monkeypatch, tmp_path, files)
    monkeypatch.setitem(scan.ENGINE, "name", "clamd")
    monkeypatch.setattr(scan.os, "cpu_count", lambda: 4)
    fake = scan.subprocess.run

    def run(argv, **kwargs):
        done = fake(argv, **kwargs)
        listed = commands[-1][1]
        flagged = [p for p in listed if p.endswith("/f8")]
        if flagged:
            return scan.subprocess.CompletedProcess(argv, 1, f"{flagged[0]}: X FOUND\nTotal errors: 0\n", "")
        if any(p.endswith("/f7") for p in listed):
            return scan.subprocess.CompletedProcess(argv, 2, "Total errors: 1\n", "f7: unreadable\n")
        return done

    monkeypatch.setattr(scan.subprocess, "run", run)
    # A VM disk's files (an archive run is streamed instead, TODO P52).
    record = scan.scan({"vm": "lx", "kind": "disk", "run": "/mnt/repo/baremetal/repository/lx/r1",
                        "created_utc": "2026-10-07T06:00:00Z"}, log=lambda m: None)
    assert len(commands) == 4 and sorted(Path(p).name for _, listed in commands for p in listed) == \
        sorted(f"f{n}" for n in range(1, 9)), "every file once, in four parts"
    assert all("--multiscan" in argv and "--fdpass" in argv for argv, _ in commands)
    assert record["verdict"] == "infected" and record["found"] == [{"path": "/root/etc/f8", "signature": "X"}]
    assert record["errors"] == 1 and record["scanned_files"] == 8
    assert record["data_scanned"] == "36 B", "clamdscan says no size: the files' own, 1 + 2 + ... + 8 bytes"
    assert not list((tmp_path / "work").glob("*.files*")), "the part lists are removed"


def test_each_machine_has_its_own_day_for_the_full_scan():
    # 2026-10-12 is a Monday. Monday 13:30 UTC, the last full scan last Thursday.
    monday = scan._utc("2026-10-12T13:30:00Z")
    thursday = scan._utc("2026-10-08T13:30:00Z")
    on_monday = next(vm for vm in (f"vm{n}" for n in range(100)) if scan.full_day(vm) == 0)
    on_friday = next(vm for vm in (f"vm{n}" for n in range(100)) if scan.full_day(vm) == 4)
    assert scan.full_due({"vm": on_monday, "full_scan_utc": "2026-10-08T13:30:00Z"}, now=monday)
    assert not scan.full_due({"vm": on_friday, "full_scan_utc": "2026-10-08T13:30:00Z"}, now=monday)
    assert not scan.full_due({"vm": on_monday, "full_scan_utc": "2026-10-12T13:31:00Z"}, now=monday + 3600), \
        "not twice on its day"
    assert scan.full_due({"vm": on_friday, "full_scan_utc": "2026-10-05T13:30:00Z"}, now=monday), \
        "a week is the limit whatever the day"
    assert len({scan.full_day(f"machine-{n}") for n in range(40)}) == 7, "spread over the whole week"
    assert thursday < monday


def test_an_infected_backup_is_a_baseline_and_its_flagged_files_are_read_again(monkeypatch, tmp_path):
    files = {"r1": {"etc/a": "a", "etc/bad": "x"}, "r2": {"etc/a": "a", "etc/bad": "x", "etc/new": "n"}}
    commands = _fake_desk(monkeypatch, tmp_path, files)
    monkeypatch.setattr(scan, "full_due", lambda record, now=None: False)
    fake = scan.subprocess.run

    def run(argv, **kwargs):
        done = fake(argv, **kwargs)
        bad = [p for p in commands[-1][1] if p.endswith("/bad")]
        return scan.subprocess.CompletedProcess(argv, 1, f"{bad[0]}: X FOUND\nTotal errors: 0\n", "") if bad else done

    monkeypatch.setattr(scan.subprocess, "run", run)
    monkeypatch.setattr(scan, "check_files", lambda record, into, log: {"files": []})
    base = {"vm": "lx", "kind": "linux"}
    first = scan.scan(dict(base, run="/mnt/repo/baremetal/repository/lx/r1", created_utc="2026-10-07T06:00:00Z"),
                      log=lambda m: None)
    assert first["verdict"] == "infected"
    second = scan.scan(dict(base, run="/mnt/repo/baremetal/repository/lx/r2", created_utc="2026-10-08T06:00:00Z"),
                       log=lambda m: None)
    assert second["scan_kind"] == "changes" and second["baseline"] == "r1"
    assert sorted(Path(p).name for p in commands[1][1]) == ["bad", "new"], "the change and the flagged file"
    assert second["verdict"] == "infected" and second["flagged_again"] == 1
    # One that could not read every file is no baseline.
    path = scan.verdict_path("/mnt/repo/baremetal/repository/lx/r1")
    path.write_text(json.dumps(dict(first, errors=3)))
    scan.verdict_path("/mnt/repo/baremetal/repository/lx/r2").unlink()
    assert scan.baseline_for(dict(base, run="/mnt/repo/baremetal/repository/lx/r2",
                                  created_utc="2026-10-08T06:00:00Z")) is None


def test_a_hard_linked_file_is_scanned_once_and_reported_under_every_path(monkeypatch, tmp_path):
    commands = _fake_desk(monkeypatch, tmp_path, {"r1": {"Windows/System32/x.dll": "MZ", "Windows/ok.dll": "ok"}})
    browse = scan.browse

    def with_link(*args):
        result = browse(*args)
        if args[0] == "open":
            sxs = Path(args[3]) / "root" / "Windows" / "WinSxS"
            sxs.mkdir()
            os.link(Path(args[3]) / "root" / "Windows" / "System32" / "x.dll", sxs / "x.dll")
        return result

    fake = scan.subprocess.run

    def run(argv, **kwargs):
        done = fake(argv, **kwargs)
        x = [p for p in commands[-1][1] if p.endswith("x.dll")]
        return scan.subprocess.CompletedProcess(argv, 1, f"{x[0]}: X FOUND\nScanned files: 2\n"
                                                         "Total errors: 0\n", "") if x else done

    monkeypatch.setattr(scan, "browse", with_link)
    monkeypatch.setattr(scan.subprocess, "run", run)
    monkeypatch.setattr(scan, "check_files", lambda record, into, log: {"files": []})
    record = scan.scan({"vm": "w", "kind": "linux", "run": "/mnt/repo/baremetal/repository/w/r1",
                        "created_utc": "2026-10-07T06:00:00Z"}, log=lambda m: None)
    listed = commands[0][1]
    assert len(listed) == 2 and sum(p.endswith("x.dll") for p in listed) == 1, "the linked file once"
    assert sorted(f["path"] for f in record["found"]) == ["/root/Windows/System32/x.dll", "/root/Windows/WinSxS/x.dll"]
    assert record["hard_links_once"] == 1 and record["scanned_files"] == 3


def test_files_that_only_look_alike_are_both_scanned():
    links = {"a": (1, 7, 10, 5), "b": (1, 7, 10, 5), "c": (2, 7, 10, 5)}
    assert scan.one_per_file(["a", "b", "c", "d"], links) == (["a", "c", "d"], {"a": ["b"]})


def _repository(monkeypatch, tmp_path, mounted=True):
    """A desk with a repository share 'docker' (real or only autofs) and three verdicts."""
    repo = tmp_path / "repo"
    monkeypatch.setattr(scan, "REPO_ROOT", repo)
    monkeypatch.setattr(scan, "VERDICTS", tmp_path / "v")
    (repo / "docker" / "repository" / "av" / "kept").mkdir(parents=True)
    mounts = tmp_path / "mounts"
    mounts.write_text(f"systemd-1 {repo / 'docker'} autofs rw 0 0\n"
                      + (f"nas:/vmbackup-docker {repo / 'docker'} nfs4 ro 0 0\n" if mounted else ""))
    monkeypatch.setattr(scan, "MOUNTS", mounts)
    for vm, run in (("av", "kept"), ("av", "pruned"), ("gone-machine", "r1")):
        record = {"vm": vm, "run": str(repo / "docker" / "repository" / vm / run), "verdict": "infected"}
        scan.verdict_path(record["run"]).parent.mkdir(parents=True, exist_ok=True)
        scan.verdict_path(record["run"]).write_text(json.dumps(record))
        scan.index_path(record["run"]).write_text("")
    return repo


def test_a_verdict_whose_backup_retention_removed_is_dropped(monkeypatch, tmp_path):
    # av-busybox, 2026-10-09: the infected run was pruned by the agent's retention
    # minutes after its scan, and its verdict kept the alarm up for days.
    repo = _repository(monkeypatch, tmp_path)
    dropped = scan.prune_gone()
    assert len(dropped) == 1 and " av pruned infected" in dropped[0]
    assert not scan.verdict_path(str(repo / "docker" / "repository" / "av" / "pruned")).exists()
    assert not scan.index_path(str(repo / "docker" / "repository" / "av" / "pruned")).exists()
    assert scan.verdict_path(str(repo / "docker" / "repository" / "av" / "kept")).exists()
    assert scan.verdict_path(str(repo / "docker" / "repository" / "gone-machine" / "r1")).exists(), \
        "no machine directory: cannot tell, kept"
    assert "the backup is gone" in (tmp_path / "v" / "pruned.log").read_text()


def test_nothing_is_dropped_unless_the_repository_is_really_mounted(monkeypatch, tmp_path):
    _repository(monkeypatch, tmp_path, mounted=False)
    assert scan.prune_gone() == [], "autofs alone, or the directory an unmounted share leaves"
    assert len(list((tmp_path / "v").glob("*/*.json"))) == 3
    monkeypatch.setattr(scan, "REPO_ROOT", tmp_path / "nowhere")
    assert scan.repository_mounted("docker") is False


def test_nothing_changed_is_clean_without_running_clamscan(monkeypatch, tmp_path):
    files = {"r1": {"etc/a": "a"}, "r2": {"etc/a": "a"}}
    commands = _fake_desk(monkeypatch, tmp_path, files)
    base = {"vm": "lx", "kind": "linux"}
    scan.scan(dict(base, run="/mnt/repo/baremetal/repository/lx/r1", created_utc="2026-10-07T06:00:00Z"),
              log=lambda m: None)
    second = scan.scan(dict(base, run="/mnt/repo/baremetal/repository/lx/r2", created_utc="2026-10-08T06:00:00Z"),
                       log=lambda m: None)
    assert second["verdict"] == "clean" and second["changed_files"] == 0 and len(commands) == 1


def test_the_signature_date_is_kept_in_utc(monkeypatch):
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        assert scan.signatures_utc("ClamAV 1.5.4/28148/Fri Oct  9 02:25:40 2026") == "2026-10-09T06:25:40Z"
        assert scan.signatures_utc("ClamAV 1.5.4") == ""
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()


def test_clamd_scans_by_passed_descriptors_in_parallel_and_clamscan_keeps_its_limits(monkeypatch):
    monkeypatch.setitem(scan.ENGINE, "name", "clamd")
    assert scan.scan_command([Path("/run/x/root")], None) == \
        ["clamdscan", "--fdpass", "--multiscan", "--infected", "/run/x/root"]
    assert scan.scan_command([], Path("/run/x.files"))[-1] == "--file-list=/run/x.files"
    monkeypatch.setitem(scan.ENGINE, "name", "clamscan")
    assert scan.scan_command([Path("/run/x/root")], None) == \
        ["clamscan", "--infected", *scan.LIMITS, "--recursive", "/run/x/root"]
    assert "--recursive" not in scan.scan_command([], Path("/run/x.files"))


def _clamd_host(monkeypatch, running, answers):
    calls = []

    def systemctl(*args):
        calls.append(args)
        code = 0 if args[0] != "is-active" or running else 3
        return scan.subprocess.CompletedProcess(args, code, "", "")

    def run(argv, **kwargs):
        calls.append(tuple(argv))
        return scan.subprocess.CompletedProcess(argv, 0 if answers else 1, "", "" if answers else "no socket")

    monkeypatch.setattr(scan, "systemctl", systemctl)
    monkeypatch.setattr(scan.subprocess, "run", run)
    monkeypatch.setattr(scan.shutil, "which", lambda name: "/usr/bin/" + name)
    return calls


def test_clamd_is_started_for_a_batch_and_stopped_after_it(monkeypatch):
    calls = _clamd_host(monkeypatch, running=False, answers=True)
    with scan.engine(log=lambda m: None) as name:
        assert name == "clamd"
        with scan.engine(log=lambda m: None) as inner:      # a scan inside the batch reuses it
            assert inner == "clamd"
    assert scan.ENGINE["name"] == "clamscan"
    assert [c for c in calls if c[0] in ("start", "stop")] == \
        [("start", scan.CLAMD_UNIT), ("stop", scan.CLAMD_UNIT, scan.CLAMD_SOCKET)]


def test_a_clamd_already_running_is_left_running_and_a_silent_one_falls_back(monkeypatch):
    calls = _clamd_host(monkeypatch, running=True, answers=True)
    with scan.engine(log=lambda m: None):
        pass
    assert not [c for c in calls if c[0] in ("start", "stop")]
    calls = _clamd_host(monkeypatch, running=False, answers=False)
    with scan.engine(log=lambda m: None) as name:
        assert name == "clamscan"
    assert ("stop", scan.CLAMD_UNIT, scan.CLAMD_SOCKET) in calls, "what was started is stopped again"


def test_a_clamd_that_will_not_start_falls_back_at_once(monkeypatch):
    calls = _clamd_host(monkeypatch, running=False, answers=True)
    original = scan.systemctl

    def systemctl(*args):
        result = original(*args)
        return scan.subprocess.CompletedProcess(args, 1, "", "masked") if args[0] == "start" else result

    monkeypatch.setattr(scan, "systemctl", systemctl)
    with scan.engine(log=lambda m: None) as name:
        assert name == "clamscan"
    assert not [c for c in calls if c and c[0] == "clamdscan"], "no two-minute ping"


def test_a_backup_left_open_by_a_killed_scan_is_closed_first(monkeypatch, tmp_path):
    files = {"r1": {"etc/a": "a"}}
    _fake_desk(monkeypatch, tmp_path, files)
    calls = []
    fake = scan.browse
    monkeypatch.setattr(scan, "browse", lambda *a: (calls.append(a[0]), fake(*a))[1])
    monkeypatch.setattr(scan, "BROWSE_STATE", tmp_path / "state")
    (tmp_path / "state").mkdir()
    (tmp_path / "work" / "lx-r1").mkdir(parents=True)
    record = scan.scan({"vm": "lx", "kind": "linux", "run": "/mnt/repo/baremetal/repository/lx/r1"}, log=lambda m: None)
    assert calls[:1] == ["open"], "an empty directory from a clean close is not a leftover"
    (tmp_path / "state" / "lx-r1.json").write_text("[]")       # browse still records it open
    calls.clear()
    record = scan.scan({"vm": "lx", "kind": "linux", "run": "/mnt/repo/baremetal/repository/lx/r1"}, log=lambda m: None)
    assert calls[:2] == ["close", "open"] and record["verdict"] == "clean"


def test_a_docker_project_opens_and_scans_archive_by_archive(monkeypatch, tmp_path):
    browse = load("vmbackup-browse")
    run = tmp_path / "repository" / "eicar-test" / "r1"
    run.mkdir(parents=True)
    names = ["definition.tar.zst", "volume-eicar_data.tar.zst"]
    for name in names:
        (run / name).write_bytes(b"x")
    data = {"source": "docker", "vm": "eicar-test", "disks": [{"key": n, "image": n} for n in names]}
    mounted = []
    monkeypatch.setattr(browse, "STATE", tmp_path / "state")
    monkeypatch.setattr(browse, "RATARMOUNT_INDEX", tmp_path / "index")
    monkeypatch.setattr(browse, "ratarmount_binary", lambda: "ratarmount")
    monkeypatch.setattr(browse, "sh", lambda *argv, **kw: mounted.append(argv))
    into = tmp_path / "open"
    browse.open_linux(run, data, into)
    assert [Path(a[-1]).name for a in mounted] == ["definition", "volume-eicar_data"]
    assert all("ro,allow_other,default_permissions" in a for a in mounted)
    assert browse.run_kind(data) == "archive"
    assert [p.name for p in scan.scan_paths(into, "archive")] == ["definition", "volume-eicar_data"]
    source = (HERE / "vmbackup-browse").read_text()
    assert 'in ("linux-ssh", "docker")' in source and "docker runs are archives, not disks" not in source
    menu = (HERE / "vmbackup-browse-menu").read_text()
    assert menu.count('("disk", "computer", "linux", "archive")') == 2, "open and scan offer Docker projects"


OSSL_OK = """Current message digest    : AB12
Calculated message digest : AB12
Signer's certificate:
	Signer #0:
		Subject: /C=US/ST=Washington/L=Redmond/O=Microsoft Corporation/CN=Microsoft Corporation
	Timestamp time: Oct  2 06:54:59 2025 GMT
"""


def _ossl(monkeypatch, now_text, at_time_text=None):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        text = at_time_text if ("-time" in argv and at_time_text is not None) else now_text
        return scan.subprocess.CompletedProcess(argv, 0, text, "")

    monkeypatch.setattr(scan.subprocess, "run", run)
    return calls


def test_a_microsoft_file_unchanged_since_signing_is_a_likely_false_positive(monkeypatch, tmp_path):
    f = tmp_path / "msedge.dll"
    f.write_bytes(b"MZ")
    # Today the short-lived signing certificate has expired; at its timestamp it was valid.
    calls = _ossl(monkeypatch, OSSL_OK + "Error: certificate has expired\nSignature verification: failed\n",
                  OSSL_OK + "Signature verification: ok\n")
    result = scan.authenticode(f, tmp_path / "roots.pem")
    assert result == {"signer": "Microsoft Corporation", "signed_utc": "2025-10-02T06:54:59Z", "result": "microsoft"}
    assert calls[1][-2:] == ["-time", str(int(scan.datetime(2025, 10, 2, 6, 54, 59, tzinfo=scan.timezone.utc).timestamp()))]


def test_anything_short_of_genuine_microsoft_is_treated_as_real(monkeypatch, tmp_path):
    f = tmp_path / "x.exe"
    f.write_bytes(b"MZ")
    _ossl(monkeypatch, OSSL_OK.replace("Calculated message digest : AB12", "Calculated message digest : CD34"))
    assert scan.authenticode(f, tmp_path / "r")["result"] == "modified"
    _ossl(monkeypatch, "No signature found\n")
    assert scan.authenticode(f, tmp_path / "r")["result"] == "unsigned"
    other = OSSL_OK.replace("O=Microsoft Corporation/CN=Microsoft Corporation", "O=Contoso Ltd/CN=Contoso Ltd")
    _ossl(monkeypatch, other + "Signature verification: failed\n", other + "Signature verification: failed\n")
    assert scan.authenticode(f, tmp_path / "r") ["result"] == "other-signer"
    # A certificate that only *says* Microsoft, but does not chain to the pinned roots.
    _ossl(monkeypatch, OSSL_OK + "Signature verification: failed\n", OSSL_OK + "Signature verification: failed\n")
    assert scan.authenticode(f, tmp_path / "r")["result"] == "unverified"
    assert scan.authenticode(tmp_path / "gone.dll", tmp_path / "r")["result"] == "missing"


def test_only_microsofts_two_pinned_roots_are_trusted(tmp_path):
    shipped = HERE / "microsoft-roots.pem"
    assert scan.pinned_roots(shipped) == shipped
    one = tmp_path / "one.pem"
    one.write_text(shipped.read_text().split("-----END CERTIFICATE-----")[0] + "-----END CERTIFICATE-----\n")
    try:
        scan.pinned_roots(one)
    except SystemExit:
        pass
    else:
        raise AssertionError("a roots file without both pinned certificates must be refused")


def test_a_check_opens_the_backup_read_only_and_keeps_its_result(monkeypatch, tmp_path):
    monkeypatch.setattr(scan, "VERDICTS", tmp_path / "v")
    monkeypatch.setattr(scan, "WORK", tmp_path / "work")
    monkeypatch.setattr(scan, "SUMMARY", tmp_path / "v" / "summary.json")
    monkeypatch.setattr(scan, "freshclam_state", lambda: {})
    monkeypatch.setattr(scan, "signatures", lambda: "ClamAV 1.5.4/28148")
    monkeypatch.setattr(scan.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(scan, "pinned_roots", lambda: tmp_path / "roots.pem")
    calls = []

    def browse(*args):
        calls.append(args[0])
        if args[0] == "open":
            target = Path(args[3]) / "647aa08a-1" / "Windows"
            target.mkdir(parents=True)
            (target / "msedge.dll").write_bytes(b"MZ-edge")
        return scan.subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(scan, "browse", browse)
    monkeypatch.setattr(scan, "authenticode", lambda path, roots: {"result": "microsoft", "signer": "Microsoft Corporation",
                                                                     "signed_utc": "2025-10-02T06:54:59Z"})
    record = {"vm": "W11", "run": "/mnt/repo/baremetal/repository/W11/r1", "version": "", "kind": "computer",
              "verdict": "infected", "found": [{"path": "/647aa08a-1/Windows/msedge.dll",
                                                "signature": "Win.Packed.Mikey-9859574-0"}]}
    scan.verdict_path(record["run"]).parent.mkdir(parents=True)
    checked = scan.check(record, log=lambda m: None)
    assert calls == ["open", "close"]
    assert checked["check"]["likely_false_positive"] and "likely a false positive" in checked["check"]["summary"]
    assert checked["check"]["files"][0]["sha256"] == scan.hashlib.sha256(b"MZ-edge").hexdigest()
    summary = json.loads((tmp_path / "v" / "summary.json").read_text())["verdicts"][0]
    assert summary["files"] == [{"path": "/647aa08a-1/Windows/msedge.dll",
                                 "signature": "Win.Packed.Mikey-9859574-0", "check": "microsoft",
                                 "sha256": scan.hashlib.sha256(b"MZ-edge").hexdigest(), "bytes": 7,
                                 "signer": "Microsoft Corporation"}]
    assert summary["likely_false_positive"] is True


def _infected_desk(monkeypatch, tmp_path):
    """A desk whose one backup holds a flagged msedge.dll, its scan in the log ``commands``."""
    commands = _fake_desk(monkeypatch, tmp_path, {"r1": {"Windows/msedge.dll": "MZ-edge", "Windows/ok.dll": "ok"}})

    def run(argv, **kwargs):
        listed = []
        for arg in argv:
            if arg.startswith("--file-list="):
                listed = Path(arg.split("=", 1)[1]).read_text().split()
        commands.append((argv, listed))
        flagged = next(p for p in listed if p.endswith("msedge.dll"))
        return scan.subprocess.CompletedProcess(argv, 1, f"{flagged}: Win.Packed.Mikey-9859574-0 FOUND\n"
                                                         "Scanned files: 2\nTotal errors: 0\n", "")

    monkeypatch.setattr(scan.subprocess, "run", run)
    return {"vm": "W11", "kind": "linux", "run": "/mnt/repo/baremetal/repository/W11/r1",
            "created_utc": "2026-10-10T06:00:00Z"}


def test_an_infected_scan_is_checked_at_once_while_the_backup_is_open(monkeypatch, tmp_path):
    run = _infected_desk(monkeypatch, tmp_path)
    monkeypatch.setattr(scan, "pinned_roots", lambda: tmp_path / "roots.pem")
    checked = []
    monkeypatch.setattr(scan, "authenticode", lambda path, roots: checked.append(path.read_bytes()) or
                        {"result": "microsoft", "signer": "Microsoft Corporation", "signed_utc": ""})
    record = scan.scan(run, log=lambda m: None)
    assert record["verdict"] == "infected" and checked == [b"MZ-edge"], "read from the open backup"
    assert record["check"]["likely_false_positive"] and "check_problem" not in record
    kept = json.loads(scan.verdict_path(run["run"]).read_text())
    assert kept["check"]["files"][0]["sha256"] == scan.hashlib.sha256(b"MZ-edge").hexdigest()
    # So a file the manager already allowed turns it clean at the next exchange.
    assert scan.apply_allowlist([{"sha256": kept["check"]["files"][0]["sha256"], "bytes": 7}]) == ["W11"]


def test_a_check_that_cannot_run_leaves_the_verdict_infected_and_says_why(monkeypatch, tmp_path):
    run = _infected_desk(monkeypatch, tmp_path)
    monkeypatch.setattr(scan.shutil, "which", lambda name: None if name == "osslsigncode" else "/usr/bin/" + name)
    record = scan.scan(run, log=lambda m: None)
    assert record["verdict"] == "infected" and "check" not in record and record["check_problem"]
    assert not (tmp_path / "work" / "W11-r1").exists(), "the backup is closed all the same"


def test_the_desk_offers_the_check_and_ships_what_it_needs():
    menu = (HERE / "vmbackup-browse-menu").read_text()
    assert '("check", "  Check a malware finding (genuine Microsoft files?)")' in menu
    install = (HERE / "install-desk.sh").read_text()
    assert "/usr/local/lib/vmbackup/microsoft-roots.pem" in install and "osslsigncode" in install


SHA = "01d704f26702ff87800736fc9e4e112cf95bb7e68fc63d9406fad6cf384c2313"


def test_the_allow_list_from_the_manager_is_refused_unless_well_formed():
    ok = scan.parse_allowlist(json.dumps({"allowed": [{"sha256": SHA.upper(), "bytes": 299954744, "name": "msedge.dll"}]}))
    assert ok == [{"sha256": SHA, "bytes": 299954744, "name": "msedge.dll"}]
    assert scan.parse_allowlist("") == []
    for bad in ('{"allowed": [{"sha256": "abc", "bytes": 1}]}',
                json.dumps({"allowed": [{"sha256": SHA, "bytes": 0}]}),
                json.dumps({"allowed": [{"sha256": SHA, "bytes": True}]}),
                json.dumps({"allowed": [{"sha256": SHA, "bytes": "12"}]}),
                '["not", "an", "object"]'):
        try:
            scan.parse_allowlist(bad)
        except ValueError:
            continue
        raise AssertionError(bad)
    weird = scan.parse_allowlist(json.dumps({"allowed": [{"sha256": SHA, "bytes": 5, "name": "a:b\nc;rm -rf"}]}))
    assert weird[0]["name"] == "a_b_c_rm_-rf", "a name cannot break the .sfp line"


def test_the_allowed_db_is_clamavs_sha256_list_written_only_on_change(tmp_path):
    db = tmp_path / "bootfact-allowed.sfp"
    entries = [{"sha256": SHA, "bytes": 299954744, "name": "msedge.dll"}]
    assert scan.write_allowed_db(entries, db) is True
    assert db.read_text() == f"{SHA}:299954744:Bootfact-allowed-msedge.dll\n"
    assert scan.write_allowed_db(entries, db) is False
    assert scan.write_allowed_db([], db) is True and not db.exists(), "an empty list removes it"


def test_an_infected_verdict_is_clean_only_when_every_finding_is_allowed(monkeypatch, tmp_path):
    monkeypatch.setattr(scan, "VERDICTS", tmp_path / "v")
    (tmp_path / "v" / "W11").mkdir(parents=True)
    other = "fe1658851933108acc45e6e80dd2705dda9c51f3e2bd6ded3c7971e22b1db95e"
    record = {"vm": "W11", "run": "/mnt/repo/baremetal/repository/W11/r1", "verdict": "infected",
              "found": [{"path": "/C/a.dll", "signature": "X"}, {"path": "/C/b.sys", "signature": "Y"}],
              "check": {"files": [{"path": "/C/a.dll", "sha256": SHA, "bytes": 10, "result": "microsoft"},
                                  {"path": "/C/b.sys", "sha256": other, "bytes": 20, "result": "microsoft"}]}}
    path = tmp_path / "v" / "W11" / "r1.json"
    path.write_text(json.dumps(record))
    assert scan.apply_allowlist([{"sha256": SHA, "bytes": 10, "name": "a"}]) == []
    assert json.loads(path.read_text())["verdict"] == "infected", "one finding still not allowed"
    assert scan.apply_allowlist([{"sha256": SHA, "bytes": 10, "name": "a"},
                                 {"sha256": other, "bytes": 99, "name": "b"}]) == [], "the size must match too"
    assert scan.apply_allowlist([{"sha256": SHA, "bytes": 10, "name": "a"},
                                 {"sha256": other, "bytes": 20, "name": "b"}]) == ["W11"]
    after = json.loads(path.read_text())
    assert after["verdict"] == "clean" and after["found"] == [] and len(after["allowed_findings"]) == 2


def test_the_exchange_takes_the_list_on_stdin_and_prints_the_summary(monkeypatch, tmp_path, capsys):
    import io

    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.setattr(scan, "VERDICTS", tmp_path / "v")
    monkeypatch.setattr(scan, "SUMMARY", tmp_path / "v" / "summary.json")
    monkeypatch.setattr(scan, "ALLOWED_DB", tmp_path / "allowed.sfp")
    monkeypatch.setattr(scan, "freshclam_state", lambda: {})
    monkeypatch.setattr(scan, "signatures", lambda: "ClamAV 1.5.4/28148")
    monkeypatch.setattr(scan.sys, "stdin", io.StringIO(json.dumps({"allowed": [{"sha256": SHA, "bytes": 3}]})))
    scan.cmd_exchange(None)
    assert json.loads(capsys.readouterr().out)["verdicts"] == []
    assert (tmp_path / "allowed.sfp").read_text().startswith(SHA + ":3:")
    monkeypatch.setattr(scan.sys, "stdin", io.StringIO("garbage"))
    scan.cmd_exchange(None)
    out = capsys.readouterr()
    assert "refused the allow-list" in out.err and (tmp_path / "allowed.sfp").exists(), "a bad list changes nothing"


def test_the_desktop_launcher_wears_bootfacts_mark():
    launcher = (HERE / "vmbackup-browse.desktop").read_text()
    assert "Icon=/usr/share/icons/hicolor/scalable/apps/bootfact-backup.svg" in launcher
    install = (HERE / "install-desk.sh").read_text()
    assert "/usr/share/icons/hicolor/scalable/apps/bootfact-backup.svg" in install


def test_the_summary_says_which_shares_are_really_mounted(monkeypatch, tmp_path):
    # G3 phase 2: a site whose share is not mounted here is not being scanned,
    # whatever verdicts are left from before (Docker on ACME-RESTORE-VMW).
    repo = _repository(monkeypatch, tmp_path, mounted=False)
    (repo / "vmware").mkdir()
    mounts = tmp_path / "mounts"
    mounts.write_text(mounts.read_text() + f"nas:/vmbackup-vmware {repo / 'vmware'} nfs4 ro 0 0\n")
    monkeypatch.setattr(scan, "SUMMARY", tmp_path / "v" / "summary.json")
    monkeypatch.setattr(scan, "signatures", lambda: "ClamAV 1.5.4/28152")
    monkeypatch.setattr(scan, "freshclam_state", lambda: {})
    scan.write_summary()
    assert json.loads((tmp_path / "v" / "summary.json").read_text())["mounts"] == {"docker": False, "vmware": True}


def test_the_summary_says_why_a_scan_is_incomplete(monkeypatch, tmp_path):
    _repository(monkeypatch, tmp_path)
    monkeypatch.setattr(scan, "SUMMARY", tmp_path / "v" / "summary.json")
    monkeypatch.setattr(scan, "signatures", lambda: "ClamAV 1.5.4/28152")
    monkeypatch.setattr(scan, "freshclam_state", lambda: {})
    run = "/mnt/repo/vmware/repository/mail01/r1"
    path = scan.verdict_path(run)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"vm": "mail01", "run": run, "verdict": "incomplete",
                                "detail": "not mounted, so not scanned: /srv/data (PARTUUID=0bad)",
                                "not_mounted": ["/srv/data (PARTUUID=0bad)"],
                                "scanned_utc": "2026-12-09T07:46:04Z"}))
    scan.write_summary()
    sent = json.loads((tmp_path / "v" / "summary.json").read_text())["verdicts"]
    mine = next(v for v in sent if v["vm"] == "mail01")
    assert mine["detail"] == "not mounted, so not scanned: /srv/data (PARTUUID=0bad)"
    assert mine["not_mounted"] == ["/srv/data (PARTUUID=0bad)"]


def test_the_nightly_batch_scans_the_cheapest_machines_first(monkeypatch, tmp_path, capsys):
    # 2026-10-14: mail01's first full scan (1.1 million files) took hours,
    # and game01, app01 and w11 waited behind it, alphabetically after it.
    import argparse

    monkeypatch.setattr(scan, "VERDICTS", tmp_path / "v")
    past = {"mail01": 21000, "game01": 1400, "w11": 60}
    for vm, seconds in past.items():
        path = scan.verdict_path(f"/mnt/repo/vmware/repository/{vm}/r0")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"vm": vm, "run": f"/mnt/repo/vmware/repository/{vm}/r0", "verdict": "clean",
                                    "scan_kind": "full", "seconds": seconds,
                                    "scanned_utc": "2026-10-13T13:30:00Z"}))
    newest = {vm: {"vm": vm, "run": f"/mnt/repo/vmware/repository/{vm}/r1", "kind": "disk",
                   "created_utc": "2026-10-14T06:00:00Z"} for vm in ("dc-kvm", *past)}
    order = []
    monkeypatch.setattr(scan, "scan", lambda run, mode="auto", log=print: order.append(run["vm"]) or
                        {"vm": run["vm"], "verdict": "clean", "seconds": 1, "scanned_files": 1, "data_scanned": ""})

    scan.newest_batch(newest, argparse.Namespace(json=False))

    assert order == ["w11", "game01", "mail01", "dc-kvm"], "never scanned goes last"
    assert "order: w11 (~60s), game01 (~1400s), mail01 (~21000s), dc-kvm (never scanned)" \
        in capsys.readouterr().out


def test_with_json_the_output_is_the_json_alone_and_progress_goes_to_stderr(monkeypatch, capsys):
    """`scan RUN --json` printed its progress first, so its output was not JSON (found
    on the first KVM desk, 2026-11-01)."""
    import contextlib

    @contextlib.contextmanager
    def engine(log=print):
        log("starting clamd (loading the signatures once for this batch)")
        yield "clamdscan"

    def fake_scan(run, version="", log=print, mode="auto"):
        log("opening the backup read-only")
        return {"vm": "a1-test", "verdict": "clean", "seconds": 1.0, "files": 3}

    monkeypatch.setattr(scan, "locked", lambda: None)
    monkeypatch.setattr(scan, "engine", engine)
    monkeypatch.setattr(scan, "resolve", lambda run: {"vm": "a1-test", "run": run})
    monkeypatch.setattr(scan, "scan", fake_scan)
    args = type("A", (), {"run": "/mnt/repo/x/repository/a1-test/r1", "version": "", "full": False, "json": True})()
    try:
        scan.cmd_scan(args)
    except SystemExit:
        pass
    out, err = capsys.readouterr()
    assert json.loads(out)["verdict"] == "clean"
    assert "starting clamd" in err and "opening the backup" in err
    args.json = False
    try:
        scan.cmd_scan(args)
    except SystemExit:
        pass
    out, _ = capsys.readouterr()
    assert "starting clamd" in out and "a1-test: " in out, "without --json, everything is for a person"


def test_without_fuse_a_docker_backup_is_unpacked_read_only_and_closing_deletes_it(monkeypatch, tmp_path):
    """The Docker desk runs with no added capability, so no FUSE (decided 2026-11-01):
    its archives are unpacked to be opened."""
    import subprocess as sp

    browse = load("vmbackup-browse")
    run = tmp_path / "repository" / "app" / "r1"
    run.mkdir(parents=True)
    src = tmp_path / "src" / "data"
    src.mkdir(parents=True)
    (src / "readme.txt").write_text("hello\n")
    sp.run(f"tar -C {src.parent} -cf - data | zstd -q -o {run / 'volume-app_data.tar.zst'}", shell=True, check=True)
    # A database dump is a plain compressed file, not a tar (seen on the Docker host's pgapp).
    sp.run(f"printf 'CREATE TABLE t (x int);\\n' | zstd -q -o {run / 'dump-all-databases.sql.zst'}", shell=True, check=True)
    data = {"source": "docker", "vm": "app", "disks": [
        {"key": "volume-app_data.tar.zst", "image": "volume-app_data.tar.zst"},
        {"key": "dump:db", "image": "dump-all-databases.sql.zst"}]}
    monkeypatch.setattr(browse, "STATE", tmp_path / "state")
    monkeypatch.setattr(browse, "FUSE", tmp_path / "no-such-device")
    into = tmp_path / "open"
    browse.open_linux(run, data, into)
    opened = into / "volume-app_data" / "data" / "readme.txt"
    assert opened.read_text() == "hello\n"
    assert not os.access(opened, os.W_OK) or os.geteuid() == 0
    assert oct(opened.stat().st_mode & 0o222) == "0o0", "made read-only"
    dump = into / "dump-all-databases.sql.zst" / "dump-all-databases.sql"
    assert dump.read_text() == "CREATE TABLE t (x int);\n", "where ratarmount showed it"
    steps = json.loads((tmp_path / "state" / "open.json").read_text())
    assert steps == [["extract", str(into / "volume-app_data")], ["extract", str(into / "dump-all-databases.sql.zst")]]
    assert browse.unwind([tuple(s) for s in steps]) == []
    assert not (into / "volume-app_data").exists() and not dump.exists(), "closing deletes the copies"


def test_a_clean_verdict_says_its_size_only_when_there_is_one():
    # On acme-kvm (2026-11-14) a clamd scan read "clean (97585 files, )": clamdscan says no size.
    assert scan.describe({"verdict": "clean", "scanned_files": 97585, "data_scanned": "3.10 GiB"}) == \
        "clean (97585 files, 3.10 GiB)"
    assert scan.describe({"verdict": "clean", "scanned_files": 97585, "data_scanned": ""}) == "clean (97585 files)"
    assert scan.data_text(round(3.1 * 1024 ** 3)) == "3.10 GiB" and scan.data_text(1536) == "1.50 KiB"
    assert scan.data_text(0) == "0 B"


def test_a_scan_that_could_not_list_every_file_is_never_clean(tmp_path, monkeypatch):
    """2026-11-28, with the desks' repositories mounted soft: a NAS outage of over a
    minute turns reads into errors. os.walk skipped an unreadable folder in silence,
    and a file it never listed was never scanned - yet the scan could say clean. The
    walk now records what it could not read, and any of it makes the verdict
    incomplete; what was found still makes it infected."""
    into = tmp_path / "vm"
    (into / "C" / "ok").mkdir(parents=True)
    (into / "C" / "ok" / "a.txt").write_text("a")
    (into / "C" / "ok" / "b.txt").write_text("b")
    real_lstat, real_walk = scan.os.lstat, scan.os.walk

    def lstat(path, *a, **k):
        if str(path).endswith("b.txt"):
            raise OSError(5, "Input/output error")
        return real_lstat(path, *a, **k)

    def walk(top, *a, onerror=None, **k):
        if onerror is not None:
            onerror(OSError(5, "Input/output error", str(into / "C" / "gone")))
        yield from real_walk(top, *a, **k)

    monkeypatch.setattr(scan.os, "lstat", lstat)
    monkeypatch.setattr(scan.os, "walk", walk)
    unread = []
    entries = scan.walk(into, [into / "C"], {}, unread)
    assert list(entries) == ["C/ok/a.txt"]
    assert any(u.startswith("C/gone: Input/output error") for u in unread)
    assert any(u.startswith("C/ok/b.txt: Input/output error") for u in unread)

    source = (HERE / "vmbackup-scan").read_text()
    assert 'elif code == 0 and not unread and not not_mounted:' in source and 'record["verdict"] = "incomplete"' in source


# --- the backup window (the project's design notes, decision 5) ----------------------------------

def _window(ready=True, start="2026-11-29T05:00:00Z", until="2026-11-29T13:00:00Z", received="2026-11-29T06:00:00Z"):
    return {"ready": ready, "start_utc": start, "until_utc": until, "why": "ACME-VMWARE: captures and boot checks done",
            "received_utc": received}


def _at(stamp):
    return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def test_the_exchange_keeps_the_window_drops_it_on_null_and_leaves_it_when_unsaid(monkeypatch, tmp_path, capsys):
    import io

    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.setattr(scan, "VERDICTS", tmp_path / "v")
    monkeypatch.setattr(scan, "SUMMARY", tmp_path / "v" / "summary.json")
    monkeypatch.setattr(scan, "SCAN_WINDOW", tmp_path / "v" / "window.json")
    monkeypatch.setattr(scan, "ALLOWED_DB", tmp_path / "allowed.sfp")
    monkeypatch.setattr(scan, "freshclam_state", lambda: {})
    monkeypatch.setattr(scan, "signatures", lambda: "ClamAV 1.5.4/28148")

    def exchange(message):
        monkeypatch.setattr(scan.sys, "stdin", io.StringIO(json.dumps(message)))
        scan.cmd_exchange(None)
        return capsys.readouterr()

    block = {k: v for k, v in _window().items() if k != "received_utc"}
    exchange({"allowed": [], "scan": block})
    kept = json.loads((tmp_path / "v" / "window.json").read_text())
    assert kept["ready"] is True and kept["until_utc"] == "2026-11-29T13:00:00Z" and kept["received_utc"]
    assert "captures and boot checks done" in kept["why"], "the reason is kept readable"
    exchange({"allowed": []})
    assert (tmp_path / "v" / "window.json").exists(), "a manager that says nothing leaves the window"
    out = exchange({"allowed": [], "scan": {"ready": "yes"}})
    assert "refused the scan window" in out.err and (tmp_path / "v" / "window.json").exists()
    exchange({"allowed": [], "scan": None})
    assert not (tmp_path / "v" / "window.json").exists(), "null: no window, the fixed time"


def test_a_ready_window_scans_until_production_and_once():
    plan = scan.scan_plan(_at("2026-11-29T07:00:00Z"), _window(), {})
    assert plan["scan"] and plan["until"] == _at("2026-11-29T13:00:00Z")
    done = {"key": plan["key"], "finished": True}
    assert not scan.scan_plan(_at("2026-11-29T08:00:00Z"), _window(), done)["scan"], "once per window"
    stopped = {"key": plan["key"], "finished": False}
    assert scan.scan_plan(_at("2026-11-29T08:00:00Z"), _window(), stopped)["scan"], "a failed run tries again"


def test_no_scan_before_ready_or_in_production():
    waiting = scan.scan_plan(_at("2026-11-29T06:10:00Z"), _window(ready=False), {})
    assert not waiting["scan"] and waiting["why"].startswith("not ready")
    assert not scan.scan_plan(_at("2026-11-29T13:00:00Z"), _window(), {})["scan"], "production has started"
    assert not scan.scan_plan(_at("2026-11-29T04:59:00Z"), _window(), {})["scan"]


def test_a_manager_not_heard_from_carries_its_last_window_forward_and_starts_halfway():
    old = _window(ready=False, received="2026-11-26T06:00:00Z", start="2026-11-26T05:00:00Z",
                  until="2026-11-26T13:00:00Z")
    early = scan.scan_plan(_at("2026-11-29T07:00:00Z"), old, {})
    assert not early["scan"] and "not heard from" in early["why"]
    halfway = scan.scan_plan(_at("2026-11-29T09:00:00Z"), old, {})
    assert halfway["scan"] and halfway["until"] == _at("2026-11-29T13:00:00Z")
    assert not scan.scan_plan(_at("2026-11-29T14:00:00Z"), old, {})["scan"]


def test_without_a_window_the_fixed_time_once_a_day(monkeypatch):
    local = datetime.now().astimezone().tzinfo
    morning = datetime(2026, 11, 29, 9, 0, tzinfo=local)
    assert not scan.scan_plan(morning, {}, {})["scan"]
    later = datetime(2026, 11, 29, 9, 45, tzinfo=local)
    plan = scan.scan_plan(later, {}, {})
    assert plan["scan"] and plan["until"] is None and plan["key"] == "2026-11-29"
    assert not scan.scan_plan(later, {}, {"key": "2026-11-29", "finished": True})["scan"]


def test_the_batch_starts_no_machine_after_the_stop_time(monkeypatch, capsys):
    import types

    monkeypatch.setattr(scan, "verdict_path", lambda run, version="": Path("/nonexistent") / run)
    monkeypatch.setattr(scan, "verdicts_list", lambda: [])
    monkeypatch.setattr(scan, "scan", lambda *a, **k: pytest.fail("nothing may start after production begins"))
    args = types.SimpleNamespace(json=False, until="2000-01-01T00:00:00Z")
    assert scan.newest_batch({"web1": {"run": "r1", "vm": "web1"}}, args) == []
    assert "stopping: the time given" in capsys.readouterr().err


def test_a_stopped_scan_goes_on_from_its_last_chunk_when_the_backup_is_the_same(monkeypatch, tmp_path):
    """Stopped at production start (the desk's window), a big machine must not start
    again from nothing every night and never get a verdict."""
    files = {"r1": {f"etc/f{n}": str(n) for n in range(5)}}
    commands = _fake_desk(monkeypatch, tmp_path, files)
    monkeypatch.setattr(scan, "CHUNK_FILES", 2)
    real = scan.subprocess.run
    calls = {"n": 0}

    def stopped_in_the_second_chunk(argv, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise KeyboardInterrupt("production starts")
        return real(argv, **kwargs)

    monkeypatch.setattr(scan.subprocess, "run", stopped_in_the_second_chunk)
    run = {"vm": "lx", "kind": "linux", "run": "/mnt/repo/baremetal/repository/lx/r1",
           "created_utc": "2026-10-07T06:00:00Z"}
    with pytest.raises(KeyboardInterrupt):
        scan.scan(run, log=lambda m: None)
    assert not scan.verdict_path(run["run"]).exists(), "a stopped scan records no verdict"
    left = scan.unfinished()
    assert left[0]["vm"] == "lx" and left[0]["chunks_done"] == 1 and left[0]["chunks"] == 3
    assert left[0]["nights"] == 1
    monkeypatch.setattr(scan.subprocess, "run", real)
    said = []
    record = scan.scan(run, log=said.append)
    assert record["verdict"] == "clean" and record["scanned_files"] == 5
    assert record["resumed"]["chunks_before"] == 1 and any("going on from chunk 2 of 3" in s for s in said)
    first_files = [Path(p).name for p in commands[0][1]]
    later = [Path(p).name for _, listed in commands[1:] for p in listed]
    assert first_files == ["f0", "f1"] and later == ["f2", "f3", "f4"], "the finished chunk is not read again"
    assert scan.unfinished() == [], "a verdict ends it"


def test_a_newer_backup_or_another_file_list_starts_again(monkeypatch, tmp_path):
    files = {"r1": {f"etc/f{n}": str(n) for n in range(4)}, "r2": {f"etc/f{n}": str(n) for n in range(4)}}
    _fake_desk(monkeypatch, tmp_path, files)
    monkeypatch.setattr(scan, "CHUNK_FILES", 2)
    r1 = {"vm": "lx", "kind": "linux", "run": "/mnt/repo/baremetal/repository/lx/r1",
          "created_utc": "2026-10-07T06:00:00Z"}
    scan.write_progress("lx-r1", {"vm": "lx", "run": r1["run"], "digest": "other list", "chunks_done": 1,
                                  "chunks": 2, "found": [], "nights": 1})
    record = scan.scan(r1, log=lambda m: None)
    assert "resumed" not in record, "a different file list is scanned from the start"
    scan.write_progress("lx-r1", {"vm": "lx", "run": r1["run"], "digest": "x", "chunks_done": 1, "chunks": 2})
    r2 = dict(r1, run="/mnt/repo/baremetal/repository/lx/r2", created_utc="2026-10-08T06:00:00Z")
    scan.scan(dict(r2), log=lambda m: None, mode="full")
    assert scan.unfinished() == [], "a newer backup's scan ends the older one's progress"


def test_a_clamd_that_cannot_scan_falls_back_to_clamscan(monkeypatch, tmp_path):
    """2026-11-28: clamd answered the batch's ping, refused its databases and exited;
    98 scans then recorded 'incomplete' for files never read."""
    monkeypatch.setattr(scan, "WORK", tmp_path / "work")
    monkeypatch.setitem(scan.ENGINE, "name", "clamd")
    tried = []

    def run(argv, **kwargs):
        tried.append(argv[0])
        if argv[0] == "clamdscan":
            return scan.subprocess.CompletedProcess(argv, 2, "", "ERROR: Could not connect to clamd on LocalSocket")
        return scan.subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(scan.subprocess, "run", run)
    said = []
    assert scan.engine_check(log=said.append) == ""
    assert tried == ["clamdscan", "clamscan"] and scan.ENGINE["name"] == "clamscan"
    assert "clamd does not scan" in said[0] and not list((tmp_path / "work").iterdir())


def test_when_no_engine_can_scan_nothing_is_recorded_and_the_reason_is_reported(monkeypatch, tmp_path, capsys):
    import types

    monkeypatch.setattr(scan, "VERDICTS", tmp_path / "v")
    monkeypatch.setattr(scan, "WORK", tmp_path / "work")
    monkeypatch.setattr(scan, "SUMMARY", tmp_path / "v" / "summary.json")
    monkeypatch.setattr(scan, "LOCK", tmp_path / "lock")
    monkeypatch.setattr(scan, "signatures", lambda: "ClamAV 1.5.4/28195")
    monkeypatch.setattr(scan, "freshclam_state", lambda: {})
    monkeypatch.setattr(scan, "runs", lambda: [{"vm": "web1", "run": "/mnt/repo/x/repository/web1/r1",
                                               "created_utc": "2026-11-28T05:00:00Z"}])
    monkeypatch.setattr(scan, "engine", lambda log=print: __import__("contextlib").nullcontext("clamscan"))
    monkeypatch.setitem(scan.ENGINE, "name", "clamscan")
    monkeypatch.setattr(scan.subprocess, "run", lambda argv, **k: scan.subprocess.CompletedProcess(
        argv, 2, "", "LibClamAV Error: cli_cvdverify: Can't verify database integrity"))
    monkeypatch.setattr(scan, "newest_batch", lambda *a: pytest.fail("nothing may be scanned"))
    with pytest.raises(SystemExit):
        scan.cmd_newest(types.SimpleNamespace(json=False, until=""))
    assert "nothing scanned: clamscan cannot scan" in capsys.readouterr().err
    summary = json.loads((tmp_path / "v" / "summary.json").read_text())
    assert "Can't verify database integrity" in summary["engine_problem"] and summary["verdicts"] == []


def test_an_incomplete_verdict_is_scanned_again_the_next_night(monkeypatch, tmp_path):
    """2026-11-29, ACME-RESTORE: four computers with no newer backup kept the
    'incomplete' of a night ClamAV could not run, until their weekly full."""
    import types

    files = {"r1": {"etc/a": "a"}}
    _fake_desk(monkeypatch, tmp_path, files)
    run = {"vm": "lx", "kind": "linux", "run": "/mnt/repo/baremetal/repository/lx/r1",
           "created_utc": "2026-10-07T06:00:00Z"}
    path = scan.verdict_path(run["run"])
    path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(scan, "verdicts_list", lambda: [])
    scanned = []
    monkeypatch.setattr(scan, "scan", lambda r, log=None, mode="auto": scanned.append(mode) or
                        {"vm": r["vm"], "verdict": "clean", "seconds": 1})
    args = types.SimpleNamespace(json=True, until="")
    for verdict in ("incomplete", "unscannable"):
        path.write_text(json.dumps({"vm": "lx", "run": run["run"], "verdict": verdict,
                                    "scanned_utc": scan.datetime.now(scan.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                    "full_scan_utc": scan.datetime.now(scan.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}))
        scanned.clear()
        scan.newest_batch({"lx": run}, args)
        assert scanned == ["auto"], verdict
    path.write_text(json.dumps({"vm": "lx", "run": run["run"], "verdict": "clean",
                                "scanned_utc": scan.datetime.now(scan.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                "full_scan_utc": scan.datetime.now(scan.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}))
    scanned.clear()
    monkeypatch.setattr(scan, "full_due", lambda record, now=None: False)
    scan.newest_batch({"lx": run}, args)
    assert scanned == [], "a clean verdict stands until its full scan is due"


def test_a_machine_with_no_scan_history_is_placed_by_its_size_not_last(monkeypatch, tmp_path, capsys):
    """2026-12-01: four Docker projects whose verdicts had gone with their old backups
    waited behind mail01's all-night scan and were not reached."""
    import types

    small, big = tmp_path / "small", tmp_path / "big"
    for folder, disks in ((small, [{"image": "volume.tar.zst", "bytes": 50 * 1024 ** 2}]),
                          (big, [{"image": "big.raw", "bytes_stored": 400 * 1024 ** 3}])):
        folder.mkdir()
        (folder / "manifest.json").write_text(json.dumps({"disks": disks}))
    assert scan.size_estimate({"run": str(small)}) == 10.0, "50 MiB at 5 MiB/s"
    assert scan.size_estimate({"run": str(tmp_path / "none")}) is None
    monkeypatch.setattr(scan, "verdict_path", lambda run, version="": Path("/nonexistent") / run)
    monkeypatch.setattr(scan, "verdicts_list", lambda: [{"vm": "mail", "seconds": 23000, "scan_kind": "full",
                                                         "scanned_utc": "2026-12-01T10:55:51Z"}])
    monkeypatch.setattr(scan, "baseline_for", lambda run, version="": None)
    order = []
    monkeypatch.setattr(scan, "scan", lambda run, log=None, mode="auto": order.append(run["vm"]) or
                        {"vm": run["vm"], "verdict": "clean", "seconds": 1})
    scan.newest_batch({"mail": {"vm": "mail", "run": str(big)}, "cpuchain-live": {"vm": "cpuchain-live", "run": str(small)},
                       "unknown": {"vm": "unknown", "run": str(tmp_path / "none")}},
                      types.SimpleNamespace(json=True, until=""))
    assert order == ["cpuchain-live", "mail", "unknown"]
# --- TODO P52: archives unpacked for a scan, and an incomplete verdict that says why ----

def test_an_incomplete_verdict_names_the_files_the_engine_could_not_scan(tmp_path):
    out = ("/x/open/definition/containers/tdcoin.json: Failed to open file ERROR\n"
           "/x/open/definition/images/45.json: Failed to open file ERROR\n"
           "----------- SCAN SUMMARY -----------\nInfected files: 0\nTotal errors: 2\n")
    got = scan.parse(out, Path("/x/open"))
    assert got["failed"] == [{"path": "/definition/containers/tdcoin.json", "reason": "Failed to open file"},
                             {"path": "/definition/images/45.json", "reason": "Failed to open file"}]
    assert got["errors"] == 2 and got["found"] == []


def test_the_stop_says_what_stopped_it(monkeypatch, capsys):
    import types

    monkeypatch.setattr(scan, "verdict_path", lambda run, version="": Path("/nonexistent") / run)
    monkeypatch.setattr(scan, "verdicts_list", lambda: [])
    monkeypatch.setattr(scan, "scan", lambda *a, **k: pytest.fail("nothing starts"))
    scan.newest_batch({"a": {"run": "r", "vm": "a"}}, types.SimpleNamespace(json=False, until="2000-01-01T00:00:00Z"))
    assert "stopping: the time given at 2000-01-01T00:00:00Z" in capsys.readouterr().err
    scan.newest_batch({"a": {"run": "r", "vm": "a"}}, types.SimpleNamespace(
        json=False, until="2000-01-01T00:00:00Z", until_reason="production starts"))
    assert "stopping: production starts at" in capsys.readouterr().err


# --- TODO P52: archives read as a stream, each file handed to clamd ---------------------

class FakeClamd:
    """A clamd on a Unix socket that speaks INSTREAM: FOUND for a file holding MARK."""
    MARK = b"MALWARE-MARK"

    def __init__(self, path):
        import socket
        import threading
        import uuid

        path = Path(path).with_name(f"clamd-{uuid.uuid4().hex[:8]}.sock")
        self.path, self.files = str(path), []
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(self.path)
        self.server.listen(8)
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            with conn:
                command = b""
                while not command.endswith(b"\0"):
                    command += conn.recv(1)
                data = b""
                while True:
                    size = int.from_bytes(self.exact(conn, 4), "big")
                    if not size:
                        break
                    data += self.exact(conn, size)
                self.files.append(data)
                conn.sendall(b"stream: Test.Mark FOUND\0" if self.MARK in data else b"stream: OK\0")

    @staticmethod
    def exact(conn, n):
        out = b""
        while len(out) < n:
            out += conn.recv(n - len(out))
        return out


def a_docker_run(tmp_path, files, *, dump=b""):
    """A Docker run: a bind archive of FILES ({path: bytes}, a hard link as ('link', target))."""
    import io
    import subprocess as sp
    import tarfile

    run = tmp_path / "repository" / "lucent-live" / "r1"
    run.mkdir(parents=True)
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for path, body in files.items():
            info = tarfile.TarInfo("./" + path)
            info.mtime = 1_700_000_000
            if isinstance(body, tuple):
                info.type, info.linkname = tarfile.LNKTYPE, "./" + body[1]
                tar.addfile(info)
            else:
                info.size = len(body)
                tar.addfile(info, io.BytesIO(body))
    (run / "bind-var_data.tar.zst").write_bytes(sp.run(["zstd", "-q", "-c"], input=raw.getvalue(),
                                                       capture_output=True, check=True).stdout)
    disks = [{"image": "bind-var_data.tar.zst"}]
    if dump:
        (run / "dump-db.dump.zst").write_bytes(sp.run(["zstd", "-q", "-c"], input=dump, capture_output=True,
                                                      check=True).stdout)
        disks.append({"image": "dump-db.dump.zst"})
    (run / "manifest.json").write_text(json.dumps({"source": "docker", "vm": "lucent-live", "disks": disks}))
    return run


def streamed(monkeypatch, tmp_path, run, **kw):
    clamd = FakeClamd(tmp_path / "clamd.sock")
    monkeypatch.setattr(scan, "VERDICTS", tmp_path / "v")
    monkeypatch.setattr(scan, "SUMMARY", tmp_path / "v" / "summary.json")
    monkeypatch.setattr(scan, "WORK", tmp_path / "work")
    monkeypatch.setattr(scan, "signatures", lambda: "ClamAV 1.5.4/28197")
    monkeypatch.setattr(scan, "freshclam_state", lambda: {})
    monkeypatch.setattr(scan, "clamd_socket", lambda: clamd.path)
    monkeypatch.setitem(scan.ENGINE, "name", "clamd")
    monkeypatch.setattr(scan, "browse", lambda *a: pytest.fail(f"nothing is mounted for a clean stream: {a}"))
    record = scan.scan({"vm": "lucent-live", "kind": "archive", "run": str(run), "created_utc": "2026-11-30T05:02:39Z"},
                       log=lambda m: None, **kw)
    return record, clamd


def test_a_docker_backup_is_read_as_a_stream_with_nothing_mounted(monkeypatch, tmp_path):
    """lucent-live's 592 MiB took 547 s through ratarmount (2026-11-30): one pass instead."""
    run = a_docker_run(tmp_path, {"chain/blk0001.dat": b"x" * 5000, "chain/peers.dat": b"peers",
                                  "chain/again.dat": ("link", "chain/peers.dat")}, dump=b"CREATE TABLE t;\n")
    record, clamd = streamed(monkeypatch, tmp_path, run)
    assert record["verdict"] == "clean" and record["read"] == "streamed" and record["engine"] == "clamd"
    assert record["scanned_files"] == 3, "two files, the hard link once, and the dump"
    assert sorted(clamd.files) == sorted([b"x" * 5000, b"peers", b"CREATE TABLE t;\n"])
    index = scan.read_index(scan.index_path(str(run), ""))
    assert index["bind-var_data/chain/peers.dat"] == (5, 1_700_000_000)
    assert index["bind-var_data/chain/again.dat"] == (5, 1_700_000_000), "keyed as a mounted scan keys it"
    assert "dump-db.dump.zst/dump-db.dump" in index


def test_a_finding_in_a_stream_names_its_path_and_every_link(monkeypatch, tmp_path):
    run = a_docker_run(tmp_path, {"www/shell.php": FakeClamd.MARK, "www/copy.php": ("link", "www/shell.php")})
    checked = []
    monkeypatch.setattr(scan, "check_files", lambda record, into, log: checked.append(into) or {"files": []})
    clamd = FakeClamd(tmp_path / "c.sock")
    monkeypatch.setattr(scan, "VERDICTS", tmp_path / "v")
    monkeypatch.setattr(scan, "SUMMARY", tmp_path / "v" / "summary.json")
    monkeypatch.setattr(scan, "WORK", tmp_path / "work")
    monkeypatch.setattr(scan, "signatures", lambda: "ClamAV 1.5.4/28197")
    monkeypatch.setattr(scan, "freshclam_state", lambda: {})
    monkeypatch.setattr(scan, "clamd_socket", lambda: clamd.path)
    monkeypatch.setitem(scan.ENGINE, "name", "clamd")
    opened = []
    monkeypatch.setattr(scan, "browse", lambda *a: opened.append(a[0]) or scan.subprocess.CompletedProcess(a, 0, "", ""))
    record = scan.scan({"vm": "lucent-live", "kind": "archive", "run": str(run)}, log=lambda m: None)
    assert record["verdict"] == "infected"
    assert {f["path"] for f in record["found"]} == {"/bind-var_data/www/shell.php", "/bind-var_data/www/copy.php"}
    assert opened == ["open", "close"] and checked, "only a finding opens the backup, for its check"


def test_a_later_stream_scans_only_what_changed(monkeypatch, tmp_path):
    first = a_docker_run(tmp_path / "a", {"d/one": b"1", "d/two": b"2"})
    record, clamd = streamed(monkeypatch, tmp_path, first)
    assert record["verdict"] == "clean" and len(clamd.files) == 2
    monkeypatch.setattr(scan, "baseline_for", lambda run, version: record)
    later = a_docker_run(tmp_path / "b", {"d/one": b"1", "d/two": b"22", "d/three": b"3"})
    record2, clamd2 = streamed(monkeypatch, tmp_path, later)
    assert record2["scan_kind"] == "changes" and sorted(clamd2.files) == [b"22", b"3"]
    assert record2["changed_files"] == 2


def test_a_file_over_the_limit_is_not_scanned_and_a_broken_archive_is_incomplete(monkeypatch, tmp_path):
    run = a_docker_run(tmp_path, {"big.bin": b"z" * 100, "small": b"s"})
    monkeypatch.setattr(scan, "STREAM_MAX", 50)
    record, clamd = streamed(monkeypatch, tmp_path, run)
    assert record["verdict"] == "clean" and record["too_large"] == 1 and clamd.files == [b"s"]
    broken = tmp_path / "x"
    run2 = a_docker_run(broken, {"a": b"a"})
    (run2 / "bind-var_data.tar.zst").write_bytes(b"not zstd at all")
    record2, _ = streamed(monkeypatch, broken, run2)
    assert record2["verdict"] == "incomplete" and "/bind-var_data" in record2["detail"]


# --- a VM's mount that dies, and closing past one (2026-11-30, deb12-bios on acme-kvm) ----

def a_vm_browse(monkeypatch, tmp_path):
    import types

    browse = load("vmbackup-browse")
    run = tmp_path / "repository" / "deb12-bios" / "r2"
    run.mkdir(parents=True)
    image = run / "deb12-bios-vda.raw"
    image.write_bytes(b"x")
    data = {"source": "libvirt", "vm": "deb12-bios", "disks": [{"key": "vda", "image": image.name}]}
    monkeypatch.setattr(browse, "STATE", tmp_path / "state")
    monkeypatch.setattr(browse, "BROWSE", tmp_path / "browse")
    (tmp_path / "browse").mkdir()
    monkeypatch.setattr(browse, "resolve", lambda target: (run, data))
    monkeypatch.setattr(browse, "disk_chain", lambda run, disk: [image])
    monkeypatch.setattr(browse, "image_format", lambda image: "raw")
    monkeypatch.setattr(browse.time, "sleep", lambda s: None)
    monkeypatch.setattr(browse, "placed", lambda target: Path(target))   # its own place check, not under test
    args = types.SimpleNamespace(run=str(run), into=str(tmp_path / "browse" / "deb12-test"), version="", debug=True)
    return browse, args


def test_guestmount_writes_to_a_log_and_a_mount_that_dies_at_once_is_said(monkeypatch, tmp_path):
    browse, args = a_vm_browse(monkeypatch, tmp_path)
    seen = {}

    def run(argv, **kw):
        if argv[0] == "guestmount":
            seen["stdout"], seen["env"] = kw.get("stdout"), kw.get("env") or {}
            kw["stderr"].write("libguestfs: error: appliance closed the connection\n")
            return browse.subprocess.CompletedProcess(argv, 0, None, None)
        return browse.subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(browse.subprocess, "run", run)
    monkeypatch.setattr(browse, "dead", lambda path: True)       # guestmount gone at once
    with pytest.raises(SystemExit):
        browse.cmd_open(args)
    assert hasattr(seen["stdout"], "write") and not isinstance(seen["stdout"], int), "a file, never a pipe"
    assert seen["env"].get("LIBGUESTFS_DEBUG") == "1", "--debug asks libguestfs for its trace"
    log = (tmp_path / "state" / "deb12-test.guestmount.log").read_text()
    assert "appliance closed the connection" in log
    assert not (tmp_path / "state" / "deb12-test.json").exists(), "nothing recorded as open"


def test_close_gets_past_a_dead_mount(monkeypatch, tmp_path):
    import types

    browse, _ = a_vm_browse(monkeypatch, tmp_path)
    stale = tmp_path / "browse" / "deb12-test"
    stale.mkdir()
    ran = []
    monkeypatch.setattr(browse, "dead", lambda path: Path(path) == stale and not ran)
    monkeypatch.setattr(browse.subprocess, "run", lambda argv, **kw: ran.append(argv) or
                        browse.subprocess.CompletedProcess(argv, 0, "", ""))
    browse.cmd_close(types.SimpleNamespace(dir=""))
    assert ["umount", "-l", str(stale)] in ran
    assert not stale.exists(), "detached and its folder removed"


# --- a root that fstab names in a way the desk's libguestfs cannot place (2026-12-06) ----

DEB12_FSTAB = """\
# /etc/fstab: static file system information
PARTUUID=d9413143-392e-4920-98e7-8a8526a1c233 / ext4 rw,discard,errors=remount-ro,x-systemd.growfs 0 1
PARTUUID=8c53f40a-fdcf-49e5-aad1-7523aaba0ce4 /boot/efi vfat defaults 0 0
LABEL=data /srv/data ext4 defaults 0 2
"""
DEB12_BLKID = {
    "/dev/sda1": {"TYPE": "ext4", "PART_ENTRY_UUID": "d9413143-392e-4920-98e7-8a8526a1c233"},
    "/dev/sda15": {"TYPE": "vfat", "PART_ENTRY_UUID": "8C53F40A-FDCF-49E5-AAD1-7523AABA0CE4"},
    "/dev/sdb": {"TYPE": "ext4", "LABEL": "data", "UUID": "5e0d"},
}


def test_a_debian_cloud_images_fstab_is_placed_by_partuuid_and_label():
    """deb12-bios on acme-kvm: the desk's libguestfs 1.52 placed only /srv/data, so /
    was never mounted and every scan of it was incomplete."""
    browse = load("vmbackup-browse")
    mounts, left = browse.placed_by_fstab(DEB12_FSTAB, "/dev/sda1", DEB12_BLKID)
    assert mounts == [("/dev/sda1", "/"), ("/dev/sda15", "/boot/efi"), ("/dev/sdb", "/srv/data")]
    assert left == []


def test_fstab_by_device_name_by_path_and_what_is_not_on_these_disks():
    browse = load("vmbackup-browse")
    fstab = ("/dev/vda1 / ext4 defaults 0 1\n"
             "/dev/disk/by-uuid/5e0d /srv/data/ ext4 defaults 0 2\n"
             "/dev/vda2 none swap sw 0 0\n"
             "nas:/export /mnt/nas nfs defaults 0 0\n"
             "/srv/data/www /var/www none bind 0 0\n"
             "UUID=gone /opt ext4 defaults 0 2\n"
             "/dev/vda3 /var ext4 defaults 0 2  # a comment\n")
    blkids = {"/dev/sda1": {}, "/dev/sda3": {}, "/dev/sdb": {"UUID": "5E0D"}}
    mounts, left = browse.placed_by_fstab(fstab, "/dev/sda1", blkids)
    assert mounts == [("/dev/sda1", "/"), ("/dev/sda3", "/var"), ("/dev/sdb", "/srv/data")], "parents first"
    assert left == ["/opt (UUID=gone)"], "what cannot be placed is said, never guessed"


def fished_guest(browse, fstab, blkids, inspected, mounted, fished=None, roots="/dev/sda1"):
    """A fake subprocess.run: guestfish answering for one guest, guestmount counted."""
    def run(argv, **kw):
        if argv[0] == "guestmount":
            mounted.append(argv)
            return browse.subprocess.CompletedProcess(argv, 0, None, None)
        if argv[0] == "guestfish":
            if fished is not None:
                fished.append(kw["input"])
            out = (f"@roots\n{roots}\n@filesystems\n" + "".join(f"{d}: ext4\n" for d in blkids)
                   + "/dev/sda14: unknown\n")
            if "mount-ro" in kw["input"]:
                out = ("/dev/sda1\n@inspected\n" + "".join(f"{w}: {d}\n" for w, d in inspected.items())
                       + "@fstab\n" + fstab + "".join(
                           f"@blkid {device}\n" + "".join(f"{k}: {v}\n" for k, v in fields.items())
                           for device, fields in blkids.items()))
            return browse.subprocess.CompletedProcess(argv, 0, out, "")
        return browse.subprocess.CompletedProcess(argv, 0, "", "")
    return run


def test_open_places_the_mounts_itself_when_inspection_leaves_the_root_out(monkeypatch, tmp_path, capsys):
    """deb12-bios on the desk's libguestfs 1.52: inspection placed /srv/data alone. The
    desk's placing mounts all three at once, without the -i mount that dies first."""
    browse, args = a_vm_browse(monkeypatch, tmp_path)
    into = Path(args.into)
    mounted, fished = [], []
    monkeypatch.setattr(browse.subprocess, "run",
                        fished_guest(browse, DEB12_FSTAB, DEB12_BLKID, {"/srv/data": "/dev/sdb"}, mounted, fished))
    monkeypatch.setattr(browse, "dead", lambda path: False)
    monkeypatch.setattr(browse.os.path, "ismount", lambda path: Path(path) == into and len(mounted) == 1)
    browse.cmd_open(args)
    assert mounted[0][-7:] == ["-m", "/dev/sda1:/", "-m", "/dev/sda15:/boot/efi", "-m", "/dev/sdb:/srv/data",
                               str(into)]
    assert "inspect-get-mountpoints /dev/sda1" in fished[1] and "mount-ro /dev/sda1 /" in fished[1]
    assert "-blkid /dev/sdb" in fished[1] and "-blkid /dev/sda14" not in fished[1], "no blkid of what has none"
    out = capsys.readouterr().out
    assert "placed here: / /dev/sda1, /boot/efi /dev/sda15, /srv/data /dev/sdb" in out and "opened deb12-bios" in out
    assert "not mounted" not in out


def test_open_by_inspection_says_what_the_guests_fstab_mounts_and_nobody_placed(monkeypatch, tmp_path, capsys):
    """Inspection places / and the desk places nothing more: guestmount -i as before.
    The data disk the backup holds but neither could place is said, not passed over."""
    browse, args = a_vm_browse(monkeypatch, tmp_path)
    into = Path(args.into)
    mounted = []
    fstab = "UUID=r00t / ext4 defaults 0 1\n/dev/disk/by-id/virtio-data /srv/data ext4 defaults 0 2\n"
    monkeypatch.setattr(browse.subprocess, "run",
                        fished_guest(browse, fstab, {"/dev/sda1": {"UUID": "r00t"}, "/dev/sdb": {"UUID": "da7a"}},
                                     {"/": "/dev/sda1"}, mounted))
    monkeypatch.setattr(browse, "dead", lambda path: False)
    monkeypatch.setattr(browse.os.path, "ismount", lambda path: Path(path) == into and bool(mounted))
    browse.cmd_open(args)
    assert len(mounted) == 1 and mounted[0][-2:] == ["-i", str(into)]
    out = capsys.readouterr().out
    assert "not mounted: /srv/data (/dev/disk/by-id/virtio-data)" in out and "not in this backup" not in out


def test_a_disk_left_out_of_the_backup_is_said_and_not_counted_against_it(monkeypatch, tmp_path, capsys):
    """pve.not_backed_up, vzdump's backup=0: fstab names a disk the backup does not
    hold. Every filesystem it does hold is mounted, so nothing in it goes unread."""
    browse, args = a_vm_browse(monkeypatch, tmp_path)
    into = Path(args.into)
    mounted = []
    fstab = "UUID=r00t / ext4 defaults 0 1\nUUID=scr4tch /scratch ext4 defaults,nofail 0 2\n"
    monkeypatch.setattr(browse.subprocess, "run",
                        fished_guest(browse, fstab, {"/dev/sda1": {"UUID": "r00t"}}, {"/": "/dev/sda1"}, mounted))
    monkeypatch.setattr(browse, "dead", lambda path: False)
    monkeypatch.setattr(browse.os.path, "ismount", lambda path: Path(path) == into and bool(mounted))
    browse.cmd_open(args)
    out = capsys.readouterr().out
    assert "not in this backup: /scratch (UUID=scr4tch)" in out and "not mounted" not in out


def test_open_by_inspection_says_what_guestmount_skipped(monkeypatch, tmp_path, capsys):
    browse, args = a_vm_browse(monkeypatch, tmp_path)
    into = Path(args.into)
    mounted = []
    fake = fished_guest(browse, DEB12_FSTAB, DEB12_BLKID,
                        {"/": "/dev/sda1", "/boot/efi": "/dev/sda15", "/srv/data": "/dev/sdb"}, mounted)

    def run(argv, **kw):
        if argv[0] == "guestmount":
            kw["stderr"].write("libguestfs: error: mount_options: /srv/data: mount point is not a directory\n"
                               "guestmount: some filesystems could not be mounted (ignored)\n")
        return fake(argv, **kw)

    monkeypatch.setattr(browse.subprocess, "run", run)
    monkeypatch.setattr(browse, "dead", lambda path: False)
    monkeypatch.setattr(browse.os.path, "ismount", lambda path: Path(path) == into and bool(mounted))
    browse.cmd_open(args)
    assert mounted[0][-2:] == ["-i", str(into)]
    assert "not mounted: mount_options: /srv/data: mount point is not a directory" in capsys.readouterr().out


def test_open_leaves_to_inspection_what_only_it_can_place(monkeypatch, tmp_path, capsys):
    """LVM: the guest's /dev/mapper names mean nothing to this desk's placing, but
    inspection places them; nothing is said missing, and -i mounts them."""
    browse, args = a_vm_browse(monkeypatch, tmp_path)
    into = Path(args.into)
    mounted = []
    fstab = ("/dev/mapper/rl-root / xfs defaults 0 0\nUUID=b007 /boot xfs defaults 0 0\n"
             "/dev/mapper/rl-home /home xfs defaults 0 0\n/dev/mapper/rl-swap none swap defaults 0 0\n")
    inspected = {"/": "/dev/rl/root", "/boot": "/dev/sda1", "/home": "/dev/rl/home"}
    monkeypatch.setattr(browse.subprocess, "run",
                        fished_guest(browse, fstab, {"/dev/sda1": {"UUID": "b007"}, "/dev/rl/root": {},
                                                     "/dev/rl/home": {}}, inspected, mounted, roots="/dev/rl/root"))
    monkeypatch.setattr(browse, "dead", lambda path: False)
    monkeypatch.setattr(browse.os.path, "ismount", lambda path: Path(path) == into and bool(mounted))
    browse.cmd_open(args)
    assert len(mounted) == 1 and mounted[0][-2:] == ["-i", str(into)]
    assert "not mounted" not in capsys.readouterr().out


def test_a_scan_of_a_backup_opened_in_part_is_never_clean(monkeypatch, tmp_path):
    files = {"r1": {"etc/a": "a"}}
    _fake_desk(monkeypatch, tmp_path, files)
    fake = scan.browse

    def browse(*args):
        done = fake(*args)
        if args[0] == "open":
            done = scan.subprocess.CompletedProcess(done.args, 0, (done.stdout or "")
                                                    + "not mounted: /srv/data (PARTUUID=0bad)\n", "")
        return done

    monkeypatch.setattr(scan, "browse", browse)
    record = scan.scan({"vm": "lx", "kind": "linux", "run": "/mnt/repo/baremetal/repository/lx/r1"}, log=lambda m: None)
    assert record["verdict"] == "incomplete"
    assert record["not_mounted"] == ["/srv/data (PARTUUID=0bad)"]
    assert "not mounted, so not scanned: /srv/data (PARTUUID=0bad)" in record["detail"]
    assert scan.NOT_MOUNTED == load("vmbackup-browse").NOT_MOUNTED, "one line, read as it is written"


def test_open_falls_back_to_the_root_alone_and_says_what_it_left(monkeypatch, tmp_path, capsys):
    browse, args = a_vm_browse(monkeypatch, tmp_path)
    into = Path(args.into)
    mounted = []

    def run(argv, **kw):
        if argv[0] == "guestmount":
            mounted.append(argv)
        elif argv[0] == "guestfish":
            out = ("@roots\n/dev/sda1\n@filesystems\n/dev/sda1: ext4\n/dev/sdb: ext4\n"
                   if "mount-ro" not in kw["input"] else
                   "@fstab\nLABEL=data /srv/data ext4 defaults 0 2\n@blkid /dev/sda1\n@blkid /dev/sdb\nLABEL: data\n")
            return browse.subprocess.CompletedProcess(argv, 0, out, "")
        return browse.subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(browse.subprocess, "run", run)
    monkeypatch.setattr(browse, "dead", lambda path: len(mounted) in (1, 2))   # -i and the full set die
    monkeypatch.setattr(browse.os.path, "ismount", lambda path: Path(path) == into and len(mounted) == 3)
    browse.cmd_open(args)
    assert mounted[2][-3:] == ["-m", "/dev/sda1:/", str(into)]
    assert "not mounted: /srv/data (/dev/sdb)" in capsys.readouterr().out


def test_open_with_no_single_system_to_place_still_says_the_mount_died(monkeypatch, tmp_path):
    browse, args = a_vm_browse(monkeypatch, tmp_path)
    mounted = []

    def run(argv, **kw):
        if argv[0] == "guestmount":
            mounted.append(argv)
        if argv[0] == "guestfish":
            return browse.subprocess.CompletedProcess(argv, 0, "@roots\n@filesystems\n/dev/sda: ext4\n", "")
        return browse.subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(browse.subprocess, "run", run)
    monkeypatch.setattr(browse, "dead", lambda path: True)
    with pytest.raises(SystemExit):
        browse.cmd_open(args)
    assert len(mounted) == 1, "nothing placed: no second mount"
