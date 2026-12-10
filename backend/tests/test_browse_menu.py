"""The restore workstation's desktop menu (vmbackup-browse-menu).

The dialogs and vmbackup-browse are stood in for: what matters is that the
choice a person makes is the run that gets opened, that the file manager is
pointed at it, and that cancelling at any step changes nothing.
"""

import importlib.machinery
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

MENU = Path(__file__).resolve().parent.parent.parent / "deploy" / "restore-workstation" / "vmbackup-browse-menu"

RUNS = [
    {"vm": "w11", "run": "/mnt/repo/vmware/repository/w11/20261004T060128Z", "created_utc": "2026-10-04T06:01:28Z",
     "hypervisor": "vmware", "kind": "disk", "backup_type": "full", "chain_length": 1, "disks": 1},
    {"vm": "w11", "run": "/mnt/repo/vmware/repository/w11/20261007T061453Z", "created_utc": "2026-10-07T06:14:53Z",
     "hypervisor": "vmware", "kind": "disk", "backup_type": "incremental", "chain_length": 4, "disks": 1},
    {"vm": "LAPTOP", "run": "/mnt/repo/baremetal/repository/LAPTOP/r1", "created_utc": "2026-10-07T06:01:00Z",
     "hypervisor": "windows", "kind": "computer", "backup_type": None, "chain_length": 1, "disks": 1},
    {"vm": "gitlab", "run": "/mnt/repo/docker/repository/gitlab/r1", "created_utc": "2026-10-07T06:07:00Z",
     "hypervisor": "docker", "kind": "archive", "backup_type": None, "chain_length": 1, "disks": 0},
]


@pytest.fixture
def m(tmp_path, monkeypatch):
    loader = importlib.machinery.SourceFileLoader("browse_menu", str(MENU))
    spec = importlib.util.spec_from_loader("browse_menu", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    module.BROWSE = tmp_path / "browse"
    module.BROWSE.mkdir()
    module.calls, module.shown, module.files = [], [], []

    def browse(*args):
        module.calls.append(args)
        if args[:2] == ("list", "--json"):
            return SimpleNamespace(returncode=0, stdout=json.dumps(RUNS), stderr="")
        if args[0] == "versions":
            return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(
                [{"version": "", "label": "newest"}, {"version": "2", "label": "version 2", "created": "10/04/2026"}]))
        if args[0] == "open":
            name = Path(args[1]).parent.name + "-" + Path(args[1]).name + (f"-v{args[3]}" if len(args) > 3 else "")
            (module.BROWSE / name).mkdir()
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[0] == "close":
            Path(args[1]).rmdir()
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        raise AssertionError(args)

    monkeypatch.setattr(module, "browse", browse)
    monkeypatch.setattr(module, "open_files", lambda path: module.files.append(path))
    return module


def answering(m, monkeypatch, answers):
    """Each dialog takes the next answer: a tag, or None for Cancel."""
    queue = list(answers)

    def whiptail(*args, **kw):
        m.shown.append(args)
        if args[0] in ("--msgbox", "--infobox"):
            return 0, ""
        answer = queue.pop(0)
        return (1, "") if answer is None else (0, answer)

    monkeypatch.setattr(m, "whiptail", whiptail)


# ---------------------------------------------------------------------------
# the main menu: grouped, no tags shown, nothing past the box
# ---------------------------------------------------------------------------


def test_the_main_menu_is_grouped_and_fits_its_box(m):
    last = [{"vm": "w11", "created_utc": "2026-10-14T06:06:00Z"}]
    items = m.main_items(2, last, sharing=False)
    tags = [tag for tag, _ in items]
    assert len(tags) == len(set(tags))
    headings = [text for tag, text in items if tag.startswith("_")]
    # whiptail takes any argument starting with "-" for an option and will not start
    assert not any(part.startswith("-") for item in items for part in item)
    assert [h.split()[1] for h in headings[:3]] == ["Files", "Whole-computer", "Malware"]
    assert all(len(text) <= m.MAIN_TEXT_WIDTH for _, text in items)
    assert tags.index("open") < tags.index("r1") < tags.index("_recovery") < tags.index("recover")
    assert ("close", "  Close backups (2 open)") in items
    shared = dict(m.main_items(0, [], sharing=True))
    assert "steps" in shared and "unshare" in shared and "recover" not in shared


def test_no_computer_recovery_where_its_tool_is_not_installed(m):
    """A desk for KVM and Docker sites (the release) has no vmbackup-recovery."""
    items = dict(m.main_items(0, [], sharing=False, recovery=False))
    assert "_recovery" not in items and "recover" not in items
    assert "open" in items and "scan" in items and "check" in items


def test_a_heading_does_nothing_and_quit_leaves(m, monkeypatch):
    monkeypatch.setattr(m, "recovery_state", lambda: {})
    monkeypatch.setattr(m, "recent", lambda: [])
    asked = []
    monkeypatch.setattr(m, "scan_results", lambda: asked.append("results"))
    answering(m, monkeypatch, ["_files", "results", "quit"])
    assert m.main() == 0
    assert asked == ["results"]
    menus = [a for a in m.shown if a[0] == "--menu"]
    assert len(menus) == 3 and "no backup open" in menus[0][1]


def test_container_archives_are_offered_and_labelled(m, monkeypatch):
    # Docker projects open archive by archive (ratarmount) like a Linux computer.
    answering(m, monkeypatch, [None])
    m.open_backup()
    offered = m.shown[0]
    assert "w11" in offered and "LAPTOP" in offered
    assert "gitlab" in offered and any("[container archive]" in str(a) for a in offered)


def test_the_date_chosen_is_the_run_opened_and_the_file_manager_follows(m, monkeypatch):
    answering(m, monkeypatch, ["w11", "1"])          # newest first: 1 is 10-07
    m.open_backup()

    assert ("open", RUNS[1]["run"]) in m.calls
    assert m.files == [m.BROWSE / "w11-20261007T061453Z"]
    dates = m.shown[1]
    assert "incremental (full + 3 change set(s))" in " ".join(dates)
    assert dates.index(next(a for a in dates if "incremental" in a)) < \
        dates.index(next(a for a in dates if "   full" in a))
    # Each backup says whether it has been scanned for malware (vmbackup-scan, G4).
    assert all("[not scanned]" in a for a in dates if "   full" in a or "incremental" in a)


def test_a_windows_computer_asks_for_the_version(m, monkeypatch):
    answering(m, monkeypatch, ["LAPTOP", "1", "2"])  # its only run, then "version 2"
    m.open_backup()

    assert ("versions", RUNS[2]["run"], "--json") in m.calls
    assert ("open", RUNS[2]["run"], "--version", "2") in m.calls
    assert m.files and m.files[0].name.endswith("-v2")


def test_the_newest_version_opens_without_a_version_flag(m, monkeypatch):
    answering(m, monkeypatch, ["LAPTOP", "1", "1"])
    m.open_backup()
    assert ("open", RUNS[2]["run"]) in m.calls


@pytest.mark.parametrize("answers", [[None], ["w11", None], ["LAPTOP", "1", None]])
def test_cancelling_at_any_step_opens_nothing(m, monkeypatch, answers):
    answering(m, monkeypatch, answers)
    m.open_backup()
    assert not [c for c in m.calls if c[0] == "open"]
    assert m.files == []


def test_close_closes_what_was_ticked(m, monkeypatch):
    for name in ("w11-a", "w11-b", "LAPTOP-r1"):
        (m.BROWSE / name).mkdir()
    answering(m, monkeypatch, ['"w11-a" "LAPTOP-r1"'])
    m.close_backups()

    assert sorted(p.name for p in m.BROWSE.iterdir()) == ["w11-b"]


def test_times_are_shown_in_the_machines_own_zone(m, monkeypatch):
    monkeypatch.setenv("TZ", "America/New_York")
    import time
    time.tzset()
    try:
        assert m.local("2026-10-07T06:14:53Z") == "2026-10-07 02:14 EDT"
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()


# --------------------------------------------------------------------------- recent


def test_an_opened_backup_is_remembered_newest_first_and_capped(m, monkeypatch, tmp_path):
    m.RECENT = tmp_path / "state" / "recent.json"
    for run in RUNS[:2]:
        m.remember(run, "")
    m.remember(RUNS[2], "2")
    m.remember(RUNS[0], "")                      # again: moves to the top, not a duplicate

    entries = m.recent()
    assert [(e["vm"], e["version"]) for e in entries] == [("w11", ""), ("LAPTOP", "2"), ("w11", "")]
    assert entries[0]["run"] == RUNS[0]["run"] and entries[2]["run"] == RUNS[1]["run"]
    for i in range(10):
        m.remember(dict(RUNS[0], run=f"/x/{i}"), "")
    assert len(m.recent()) == m.RECENT_KEEP


def test_opening_from_the_menu_puts_it_on_the_recent_list(m, monkeypatch, tmp_path):
    m.RECENT = tmp_path / "recent.json"
    answering(m, monkeypatch, ["w11", "1"])
    m.open_backup()
    assert m.recent()[0]["run"] == RUNS[1]["run"]


def test_a_recent_backup_that_was_pruned_is_taken_off_the_list(m, monkeypatch, tmp_path):
    m.RECENT = tmp_path / "recent.json"
    gone = dict(RUNS[0], run=str(tmp_path / "w11" / "gone"))
    m.remember(gone, "")
    answering(m, monkeypatch, [])

    m.reopen(m.recent()[0])

    assert m.recent() == []
    assert not [c for c in m.calls if c[0] == "open"]


def test_a_recent_backup_still_open_is_just_shown_again(m, monkeypatch, tmp_path):
    m.RECENT = tmp_path / "recent.json"
    run_dir = tmp_path / "repo" / "w11" / "20261007T061453Z"
    run_dir.mkdir(parents=True)
    entry = dict(RUNS[1], run=str(run_dir))
    (m.BROWSE / "w11-20261007T061453Z").mkdir()
    monkeypatch.setattr(m.os.path, "ismount", lambda p: True)

    m.reopen(entry)

    assert m.files == [m.BROWSE / "w11-20261007T061453Z"]
    assert not [c for c in m.calls if c[0] == "open"]


def test_a_recent_backup_the_desk_account_cannot_read_is_reopened_not_crashed(m, monkeypatch, tmp_path):
    """2026-10-19, W11 on ACME-RESTORE-VMW: the repositories are closed to the desk
    account, so stat()ing the run raised PermissionError and the menu died.
    Whether a run is kept is asked of vmbackup-browse, which runs as root."""
    m.RECENT = tmp_path / "recent.json"
    m.remember(RUNS[1], "")
    real_is_dir = m.Path.is_dir

    def is_dir(self):
        if str(self).startswith(str(Path(RUNS[1]["run"]).parent)):
            raise PermissionError(13, "denied")
        return real_is_dir(self)

    monkeypatch.setattr(m.Path, "is_dir", is_dir)
    answering(m, monkeypatch, [])

    m.reopen(m.recent()[0])

    assert ("open", RUNS[1]["run"]) in m.calls
    assert m.recent()[0]["run"] == RUNS[1]["run"]


def test_an_open_offsite_copy_is_found_by_its_offsite_name(m, monkeypatch, tmp_path):
    run = "/mnt/repo/offsite/ACME-VMWARE/repository/w11/20261007T061453Z"
    (m.BROWSE / "w11-20261007T061453Z-offsite").mkdir()
    monkeypatch.setattr(m.os.path, "ismount", lambda p: True)

    m.reopen(dict(RUNS[1], run=run))

    assert m.files == [m.BROWSE / "w11-20261007T061453Z-offsite"]


# --------------------------------------------------------------------------- copy to scratch


@pytest.fixture
def cp(tmp_path, monkeypatch):
    path = MENU.with_name("vmbackup-copy-to-scratch")
    loader = importlib.machinery.SourceFileLoader("copy_out", str(path))
    spec = importlib.util.spec_from_loader("copy_out", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    module.BROWSE = tmp_path / "browse"
    module.SCRATCH = tmp_path / "scratch" / "restored"
    module.told = []
    monkeypatch.setattr(module, "tell", lambda text, urgent=False: module.told.append((text, urgent)))
    monkeypatch.setattr(module.subprocess, "Popen", lambda *a, **k: None)
    backup = module.BROWSE / "w11-20261007T061453Z"
    (backup / "etc" / "conf.d").mkdir(parents=True)
    (backup / "etc" / "hosts").write_text("127.0.0.1 localhost\n")
    (backup / "etc" / "conf.d" / "a.conf").write_text("x\n")
    return module


def test_a_file_and_a_folder_are_copied_into_the_backups_own_scratch_folder(cp):
    backup = cp.BROWSE / "w11-20261007T061453Z"

    assert cp.main([str(backup / "etc" / "hosts"), str(backup / "etc" / "conf.d")]) == 0

    target = cp.SCRATCH / "w11-20261007T061453Z"
    assert (target / "hosts").read_text() == "127.0.0.1 localhost\n"
    assert (target / "conf.d" / "a.conf").read_text() == "x\n"
    assert "Copied 2 item(s)" in cp.told[-1][0]


def test_a_second_copy_never_overwrites_the_first(cp):
    hosts = cp.BROWSE / "w11-20261007T061453Z" / "etc" / "hosts"
    cp.main([str(hosts)])
    cp.main([str(hosts)])
    cp.main([str(hosts.parent / "conf.d")])
    cp.main([str(hosts.parent / "conf.d")])

    names = sorted(p.name for p in (cp.SCRATCH / "w11-20261007T061453Z").iterdir())
    assert names == ["conf.d", "conf.d (2)", "hosts", "hosts (2)"]


def test_copies_get_ordinary_permissions_whatever_the_backup_presented(cp):
    """A Windows backup read through ntfs-3g shows everything as 0777 (seen
    2026-10-08 restoring PC-TEST01's older version); copies are 0755/0644."""
    import os
    import stat

    etc = cp.BROWSE / "w11-20261007T061453Z" / "etc"
    for path in (etc / "hosts", etc / "conf.d", etc / "conf.d" / "a.conf"):
        os.chmod(path, 0o777)
    os.utime(etc / "hosts", (1_000_000_000, 1_000_000_000))

    assert cp.main([str(etc / "hosts"), str(etc / "conf.d")]) == 0

    target = cp.SCRATCH / "w11-20261007T061453Z"
    mode = lambda p: stat.S_IMODE(os.stat(p).st_mode)
    assert mode(target / "hosts") == 0o644 and mode(target / "conf.d" / "a.conf") == 0o644
    assert mode(target / "conf.d") == 0o755
    assert os.stat(target / "hosts").st_mtime == 1_000_000_000, "the backup's own time is kept"


def test_nothing_outside_an_open_backup_is_copied(cp, tmp_path):
    outside = tmp_path / "secret.txt"
    outside.write_text("no")

    assert cp.main([str(outside)]) == 1
    assert not cp.SCRATCH.exists()
    assert cp.told[-1][1] is True


# --------------------------------------------------------------------------- desktop setup


@pytest.fixture
def setup(tmp_path, monkeypatch):
    path = MENU.with_name("vmbackup-desktop-setup")
    loader = importlib.machinery.SourceFileLoader("desktop_setup", str(path))
    spec = importlib.util.spec_from_loader("desktop_setup", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    module.ACTIONS = tmp_path / ".config" / "Thunar" / "uca.xml"
    module.SYSTEM_ACTIONS = tmp_path / "none.xml"
    return module


def test_the_thunar_action_is_added_once_and_the_users_own_are_kept(setup):
    setup.ACTIONS.parent.mkdir(parents=True)
    setup.ACTIONS.write_text('<?xml version="1.0" encoding="UTF-8"?>\n<actions>\n<action><icon>utilities-terminal</icon>'
                             '<name>Open Terminal Here</name><unique-id>1-1</unique-id>'
                             '<command>exo-open --working-directory %f --launch TerminalEmulator</command>'
                             '<directories/></action>\n</actions>\n')
    setup.thunar_action()
    setup.thunar_action()

    import xml.etree.ElementTree as ET
    actions = ET.parse(setup.ACTIONS).getroot().findall("action")
    ids = [a.findtext("unique-id") for a in actions]
    assert ids == ["1-1", "vmbackup-copy-to-scratch"]
    ours = actions[1]
    assert ours.findtext("command") == "vmbackup-copy-to-scratch %F"
    assert ours.find("directories") is not None and ours.find("other-files") is not None


def test_a_user_without_an_actions_file_gets_one(setup):
    setup.thunar_action()
    assert "vmbackup-copy-to-scratch" in setup.ACTIONS.read_text()
