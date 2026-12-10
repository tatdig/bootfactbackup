"""ClamAV's signatures fetched by the manager and handed to the desks (vmbackup.signatures).

The desk trusts ClamAV's signature on each file, never the manager: these tests
check both halves, and the desk's own checks against a real .cvd where this
machine has one (ClamAV installed).
"""

import importlib.machinery
import importlib.util
import io
import json
import shutil
import subprocess
import tarfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from vmbackup import desks, signatures
from vmbackup.config import DeskConfig

REPO = Path(__file__).resolve().parents[2]
DESK = DeskConfig(name="ACME-DESK", host="198.51.100.20", user="root", mounts={"KVM-A": "KVM-A"})


def load(name):
    path = REPO / "deploy" / "restore-workstation" / name
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_") + "_sigs", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


scan = load("vmbackup-scan")


def cvd(path: Path, name: str, version: int) -> Path:
    """A database shaped like ClamAV's: a 512-byte header, then a gzipped tar naming it."""
    header = f"ClamAV-VDB:01 Nov 2026 06-27 +0000:{version}:355841:90:md5:dsig:builder:1761978420".encode()
    body = io.BytesIO()
    with tarfile.open(fileobj=body, mode="w:gz") as archive:
        info = tarfile.TarInfo(f"{name}.info")
        data = f"ClamAV-VDB:{version}\n".encode()
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
    path.write_bytes(header.ljust(512, b" ") + body.getvalue())
    return path


SIGN = b"#clamsign-1.0\n230::pkcs7-pem:MIIafQYJKoZIhvcNAQcC\n"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """ClamAV's servers are never asked from a test: each signature file "downloads" as SIGN."""
    asked = []
    monkeypatch.setattr(signatures, "_download", lambda url: asked.append(url) or SIGN)
    return asked


@pytest.fixture
def sigtool_ok(tmp_path):
    tool = tmp_path / "sigtool"
    # As ClamAV 1.5's: a file not named .cvd is "not a CVD" (found live, 2026-11-02).
    tool.write_text('#!/bin/sh\ncase "$1" in *.cvd) echo "Verification OK." ;; *) echo "not a CVD"; exit 1 ;; esac\n')
    tool.chmod(0o755)
    return str(tool)


# -- the manager ---------------------------------------------------------------

def test_the_header_gives_the_version(tmp_path):
    assert signatures.header_version(cvd(tmp_path / "daily.cvd", "daily", 28171)) == 28171
    (tmp_path / "junk.cvd").write_bytes(b"not a database")
    assert signatures.header_version(tmp_path / "junk.cvd") is None
    assert signatures.header_version(tmp_path / "missing.cvd") is None


def _freshclam(mirror, code=1, names=("main", "daily", "bytecode")):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        for number, name in enumerate(names):
            cvd(Path(mirror) / f"{name}.cvd", name, 100 + number)
        return subprocess.CompletedProcess(argv, code, "freshclam said\n", "")
    return run, calls


def test_freshclam_keeps_whole_files_in_its_own_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(signatures.shutil, "which", lambda name: "/usr/bin/freshclam")
    monkeypatch.setattr(signatures.shutil, "chown", lambda *a: None)
    mirror, conf = tmp_path / "clamav", tmp_path / "freshclam.conf"
    run, calls = _freshclam(mirror)
    outcome = signatures.refresh(mirror, conf, run=run)
    assert outcome == {"ok": True, "detail": "main 100, daily 101, bytecode 102"}
    assert calls[-1] == ["/usr/bin/freshclam", f"--config-file={conf}", "--stdout"]
    text = conf.read_text()
    # Patched .cld files carry no signature: the desks would refuse them.
    assert "ScriptedUpdates no" in text and f"DatabaseDirectory {mirror}" in text
    assert "DatabaseMirror database.clamav.net" in text


def test_a_failing_or_missing_freshclam_is_reported_not_raised(tmp_path, monkeypatch):
    monkeypatch.setattr(signatures.shutil, "chown", lambda *a: None)
    monkeypatch.setattr(signatures.shutil, "which", lambda name: None)
    assert "not installed" in signatures.refresh(tmp_path / "m", tmp_path / "c")["detail"]
    monkeypatch.setattr(signatures.shutil, "which", lambda name: "/usr/bin/freshclam")
    run, _ = _freshclam(tmp_path / "m", code=62, names=())
    outcome = signatures.refresh(tmp_path / "m", tmp_path / "c", run=run)
    assert not outcome["ok"] and "exited 62" in outcome["detail"]
    run, _ = _freshclam(tmp_path / "m2", code=0, names=("main", "bytecode"))
    outcome = signatures.refresh(tmp_path / "m2", tmp_path / "c", run=run)
    assert not outcome["ok"] and "daily.cvd" in outcome["detail"]


def _desk_record(out, name, databases):
    out.mkdir(exist_ok=True)
    summary = {"verdicts": []}
    if databases is not None:
        summary["databases"] = databases
    (out / f"{name}.json").write_text(json.dumps({"desk": name, "summary": summary}))


def test_each_desk_gets_only_what_is_newer_on_its_scan_key(tmp_path):
    mirror, out = tmp_path / "mirror", tmp_path / "desks"
    mirror.mkdir()
    for name, version in (("main", 62), ("daily", 28171), ("bytecode", 339)):
        cvd(mirror / f"{name}.cvd", name, version)
    _desk_record(out, "ACME-DESK", {"main": 62, "daily": 28160, "bytecode": 339})
    _desk_record(out, "OLD-DESK", None)
    sent = []

    def run(argv, stdin=None, **kwargs):
        sent.append((argv, stdin.read()[:10]))
        return subprocess.CompletedProcess(argv, 0, b'{"installed": true, "detail": "ok"}\n', b"")

    outcomes = signatures.deliver({"ACME-DESK": DESK, "OLD-DESK": DESK}, mirror=mirror, desks_dir=out, run=run)
    assert outcomes == [{"desk": "ACME-DESK", "ok": True, "detail": "sent daily 28171"},
                        {"desk": "OLD-DESK", "ok": True, "detail": "takes no signatures (its own freshclam)"}]
    argv, head = sent[0]
    # Asked for by name; the desk's forced command reads it from SSH_ORIGINAL_COMMAND.
    assert argv[-1] == "signatures daily" and argv[-2] == "root@198.51.100.20" and head == b"ClamAV-VDB"
    assert "StrictHostKeyChecking=yes" in argv and len(sent) == 1


def test_a_desk_that_refuses_is_a_failure_of_that_desk_only(tmp_path):
    mirror, out = tmp_path / "mirror", tmp_path / "desks"
    mirror.mkdir()
    cvd(mirror / "daily.cvd", "daily", 28171)
    _desk_record(out, "A", {"daily": 1})
    _desk_record(out, "B", {"daily": 1})

    def run(argv, stdin=None, **kwargs):
        if argv[-2].startswith("bad@"):
            return subprocess.CompletedProcess(argv, 1, b'{"installed": false, "detail": "does not verify"}\n', b"")
        return subprocess.CompletedProcess(argv, 0, b'{"installed": true}\n', b"")

    bad = DeskConfig(name="A", host="h", user="bad", mounts={})
    outcomes = signatures.deliver({"A": bad, "B": DESK}, mirror=mirror, desks_dir=out, run=run)
    assert outcomes[0] == {"desk": "A", "ok": False, "detail": "A: daily not installed: does not verify"}
    assert outcomes[1]["ok"] and outcomes[1]["detail"] == "sent daily 28171"


def test_the_round_keeps_when_signatures_last_came(tmp_path, monkeypatch):
    monkeypatch.setattr(signatures.shutil, "which", lambda name: "/usr/bin/freshclam")
    monkeypatch.setattr(signatures.shutil, "chown", lambda *a: None)
    mirror, status = tmp_path / "mirror", tmp_path / "status.json"
    run, _ = _freshclam(mirror)
    state = signatures.run_round({}, mirror=mirror, status=status, conf=tmp_path / "c", run=run,
                                 desks_dir=tmp_path / "desks")
    assert state["ok"] and state["updated_utc"] == state["checked_utc"]
    failing, _ = _freshclam(mirror, code=62, names=())
    later = signatures.run_round({}, mirror=mirror, status=status, conf=tmp_path / "c", run=failing,
                                 desks_dir=tmp_path / "desks")
    assert not later["ok"] and later["updated_utc"] == state["updated_utc"]
    assert json.loads(status.read_text())["detail"].startswith("freshclam exited 62")


FRESH = {"active": "active", "enabled": "enabled", "signatures": "ClamAV 1.5.4/28148/Fri Oct  9 02:25:40 2026",
         "signatures_utc": "2026-10-09T06:25:40Z"}


def test_a_desk_the_manager_supplies_is_judged_by_its_signatures_age_alone():
    now = datetime(2026, 10, 9, 14, 0, tzinfo=timezone.utc).timestamp()
    supplied = dict(FRESH, active="inactive", enabled="disabled", source="manager")
    assert desks.freshclam_problem({"freshclam": supplied}, now, {"ok": True}) == ""
    old = dict(supplied, signatures_utc="2026-10-06T06:25:40Z")
    problem = desks.freshclam_problem({"freshclam": old}, now, {"ok": False, "detail": "freshclam exited 62"})
    assert problem.startswith("signatures 79 h old") and "the manager's freshclam fails: freshclam exited 62" in problem
    assert "has not fetched" in desks.freshclam_problem({"freshclam": old}, now, {})


# -- the desk ------------------------------------------------------------------

def test_the_desk_reports_the_version_of_each_database(tmp_path):
    cvd(tmp_path / "main.cvd", "main", 62)
    cvd(tmp_path / "daily.cvd", "daily", 28100)
    cvd(tmp_path / "daily.cld", "daily", 28171)
    assert scan.databases(tmp_path) == {"main": 62, "daily": 28171}


def test_the_desk_installs_a_newer_database_and_drops_freshclams_copy(tmp_path, sigtool_ok):
    folder = tmp_path / "clamav"
    folder.mkdir()
    cvd(folder / "daily.cld", "daily", 28160)
    sent = cvd(tmp_path / "sent.cvd", "daily", 28171)
    outcome = scan.receive_signatures("daily", io.BytesIO(sent.read_bytes()), folder, sigtool_ok)
    assert outcome == {"name": "daily", "installed": True, "version": 28171, "detail": "daily 28171 installed"}
    assert scan.databases(folder) == {"daily": 28171} and not (folder / "daily.cld").exists()
    assert sorted(p.name for p in folder.iterdir() if not p.name.startswith(".")) == ["daily.cvd"]
    assert list((folder / ".bootfact-incoming").iterdir()) == []


def test_the_desk_refuses_an_older_a_misnamed_or_an_unknown_database(tmp_path, sigtool_ok):
    folder = tmp_path / "clamav"
    folder.mkdir()
    cvd(folder / "daily.cvd", "daily", 28171)
    same = cvd(tmp_path / "same.cvd", "daily", 28171).read_bytes()
    assert "not newer" in scan.receive_signatures("daily", io.BytesIO(same), folder, sigtool_ok)["detail"]
    # A newer daily sent as main would leave the desk without its main database.
    daily = cvd(tmp_path / "d.cvd", "daily", 28200).read_bytes()
    assert scan.receive_signatures("main", io.BytesIO(daily), folder, sigtool_ok)["detail"] == \
        "it is not the main database"
    assert not scan.receive_signatures("bootfact-allowed", io.BytesIO(daily), folder, sigtool_ok)["installed"]
    assert scan.receive_signatures("daily", io.BytesIO(b"junk"), folder, sigtool_ok)["detail"] == \
        "not a ClamAV database"
    assert sorted(p.name for p in folder.iterdir() if not p.name.startswith(".")) == ["daily.cvd"]
    assert list((folder / ".bootfact-incoming").iterdir()) == []


def test_the_desk_refuses_what_clamavs_signature_does_not_cover(tmp_path):
    folder = tmp_path / "clamav"
    folder.mkdir()
    tool = tmp_path / "sigtool"
    tool.write_text("#!/bin/sh\necho 'Verification FAILED.'\nexit 1\n")
    tool.chmod(0o755)
    sent = cvd(tmp_path / "sent.cvd", "daily", 28171).read_bytes()
    assert scan.receive_signatures("daily", io.BytesIO(sent), folder, str(tool))["detail"] == \
        "ClamAV's signature on it does not verify"
    assert [p.name for p in folder.iterdir()] == [".bootfact-incoming"]


REAL = Path("/var/lib/clamav/bytecode.cvd")


@pytest.mark.skipif(not (REAL.is_file() and shutil.which("sigtool")), reason="no ClamAV database here")
def test_a_real_database_verifies_and_one_changed_byte_does_not(tmp_path):
    assert scan.cvd_problem(REAL, "bytecode") == ""
    assert scan.cvd_problem(REAL, "daily") == "it is not the daily database"
    changed = bytearray(REAL.read_bytes())
    changed[-100] ^= 0x01
    (tmp_path / "bytecode.cvd").write_bytes(bytes(changed))
    assert scan.cvd_problem(tmp_path / "bytecode.cvd", "bytecode") != ""


def test_the_fetch_key_takes_a_delivery_by_the_command_asked_for(monkeypatch):
    got = []
    monkeypatch.setattr(scan, "from_sudo", lambda: False)
    monkeypatch.setattr(scan, "cmd_signatures", lambda name: (got.append(name), (_ for _ in ()).throw(SystemExit(0))))
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "signatures daily")
    with pytest.raises(SystemExit):
        scan.cmd_exchange(None)
    assert got == ["daily"]


def test_the_summary_carries_the_databases_and_where_signatures_come_from():
    text = (REPO / "deploy/restore-workstation/vmbackup-scan").read_text()
    assert '"databases": databases()' in text
    assert '"source": "manager" if FROM_MANAGER.exists() else "freshclam"' in text
    # clamdscan --reload is refused by ClamAV 1.5's clamd (found live, 2026-11-02).
    assert 'systemctl("reload", CLAMD_UNIT)' in text and '"--reload"' not in text


def test_freshclam_stays_off_on_a_desk_the_manager_supplies():
    install = (REPO / "deploy/restore-workstation/install-desk.sh").read_text()
    assert "if [[ -f /var/lib/vmbackup-scan/signatures-from-manager ]]; then\n  systemctl disable --now clamav-freshclam" \
        in install
    supervise = (REPO / "deploy/container/desk-supervise.py").read_text()
    assert 'OFF_WHEN = {"freshclam": Path("/var/lib/vmbackup-scan/signatures-from-manager")}' in supervise
    systemctl = (REPO / "deploy/container/desk-systemctl").read_text()
    assert "FROM_MANAGER=/var/lib/vmbackup-scan/signatures-from-manager" in systemctl


# -- installing it -------------------------------------------------------------

def test_the_manager_has_freshclam_and_runs_the_round_every_two_hours():
    assert "clamav-update clamav" in (REPO / "deploy/container/Containerfile").read_text()
    assert "clamav-update" in (REPO / "deploy/kvm/manager-firstboot.sh").read_text()
    assert '("signatures", [VMBACKUP, "signatures"], 2 * 3600, None)' in \
        (REPO / "deploy/container/supervise.py").read_text()
    install = (REPO / "deploy/install-units.sh").read_text()
    # The manager's own weekly scan needs them too: on wherever ClamAV is installed.
    assert "systemctl enable vmbackup-signatures.timer >/dev/null && systemctl restart vmbackup-signatures.timer" \
        in install and "grep -q '^desks:'" not in install
    unit = (REPO / "deploy/systemd/vmbackup-signatures.service").read_text()
    assert "ExecStart=/opt/vmbackup-venv/bin/vmbackup signatures" in unit and "ReadWritePaths=/var/lib/vmbackup" in unit


def test_a_desk_not_heard_from_yet_is_not_a_failed_round(tmp_path):
    # A new install's first round runs before the manager has fetched its desk
    # (the KVM appliance, 2026-11-02): the unit was left failed for nothing.
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    cvd(mirror / "daily.cvd", "daily", 28171)
    outcomes = signatures.deliver({"ACME-DESK": DESK}, mirror=mirror, desks_dir=tmp_path / "none")
    assert outcomes == [{"desk": "ACME-DESK", "ok": True, "detail": "not fetched yet: the next round"}]


# -- the detached signatures ClamAV 1.5 loads each database beside --------------------

def test_the_manager_fetches_each_files_signature_and_drops_older_ones(tmp_path, no_network):
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    for name, version in (("main", 63), ("daily", 28195), ("bytecode", 339)):
        cvd(mirror / f"{name}.cvd", name, version)
    (mirror / "daily-28194.cvd.sign").write_bytes(SIGN)
    assert signatures.fetch_signs(mirror) == []
    assert sorted(p.name for p in mirror.glob("*.sign")) == [
        "bytecode-339.cvd.sign", "daily-28195.cvd.sign", "main-63.cvd.sign"]
    assert "https://database.clamav.net/daily-28195.cvd.sign" in no_network
    assert signatures.signed(mirror) == {"main": 63, "daily": 28195, "bytecode": 339}
    asked = len(no_network)
    signatures.fetch_signs(mirror)
    assert len(no_network) == asked, "a signature already here is not fetched again"


def test_a_missing_or_wrong_signature_fails_the_round(tmp_path, monkeypatch):
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    cvd(mirror / "daily.cvd", "daily", 28195)
    monkeypatch.setattr(signatures, "_download", lambda url: b"<html>not found</html>")
    assert "refused: not a ClamAV signature file" in signatures.fetch_signs(mirror)[0]

    def offline(url):
        raise OSError("no route to host")

    monkeypatch.setattr(signatures, "_download", offline)
    assert "no route to host" in signatures.fetch_signs(mirror)[0]
    assert not list(mirror.glob("*.sign"))


def test_a_desk_that_takes_signatures_gets_the_one_it_lacks(tmp_path):
    """ACME-RESTORE-VMW, 2026-11-28: daily 28195 there, its signature not."""
    mirror, out = tmp_path / "mirror", tmp_path / "desks"
    mirror.mkdir()
    out.mkdir()
    for name, version in (("main", 63), ("daily", 28195), ("bytecode", 339)):
        cvd(mirror / f"{name}.cvd", name, version)
    signatures.fetch_signs(mirror)
    summary = {"verdicts": [], "databases": {"main": 63, "daily": 28195, "bytecode": 339},
               "signed": {"main": 63, "bytecode": 339}}
    (out / "VMW.json").write_text(json.dumps({"desk": "VMW", "summary": summary}))
    newer = dict(summary, databases={"main": 63, "daily": 28190, "bytecode": 339}, signed={"main": 63, "bytecode": 339})
    (out / "NEW.json").write_text(json.dumps({"desk": "NEW", "summary": newer}))
    old = {"verdicts": [], "databases": {"main": 63, "daily": 28190, "bytecode": 339}}
    (out / "OLD.json").write_text(json.dumps({"desk": "OLD", "summary": old}))
    sent = []

    def run(argv, stdin=None, **kwargs):
        sent.append((argv[-2], argv[-1]))
        return subprocess.CompletedProcess(argv, 0, b'{"installed": true}\n', b"")

    desks_ = {name: DeskConfig(name=name, host="h", user=name.lower(), mounts={}) for name in ("VMW", "NEW", "OLD")}
    outcomes = {o["desk"]: o["detail"] for o in signatures.deliver(desks_, mirror=mirror, desks_dir=out, run=run)}
    assert outcomes["VMW"] == "sent daily-28195.cvd.sign"
    assert outcomes["NEW"] == "sent daily 28195, daily-28195.cvd.sign", "the file, then its signature"
    assert outcomes["OLD"] == "sent daily 28195", "a desk that takes no signature files is sent none"
    assert ("vmw@h", "signatures daily-28195.cvd.sign") in sent


def test_the_desk_installs_a_signature_only_for_the_version_it_holds(tmp_path):
    folder = tmp_path / "clamav"
    folder.mkdir()
    cvd(folder / "daily.cvd", "daily", 28195)
    (folder / "daily-28190.cvd.sign").write_bytes(SIGN)
    wrong = scan.receive_sign("daily-28196.cvd.sign", io.BytesIO(SIGN), folder)
    assert not wrong["installed"] and "version 28195, not 28196" in wrong["detail"]
    junk = scan.receive_sign("daily-28195.cvd.sign", io.BytesIO(b"<html>"), folder)
    assert not junk["installed"]
    assert not scan.receive_sign("../etc-1.cvd.sign", io.BytesIO(SIGN), folder)["installed"]
    done = scan.receive_sign("daily-28195.cvd.sign", io.BytesIO(SIGN), folder)
    assert done["installed"] and (folder / "daily-28195.cvd.sign").read_bytes() == SIGN
    assert not (folder / "daily-28190.cvd.sign").exists(), "the older signature goes"
    assert scan.signed(folder) == {"daily": 28195}


def test_the_desk_reports_it_cannot_scan_and_the_manager_says_so():
    problem = desks.freshclam_problem({"freshclam": {"source": "manager", "signatures_utc": "2026-11-28T00:00:00Z"},
                                       "engine_problem": "clamscan cannot scan: Can't verify database integrity"},
                                      datetime(2026, 11, 28, 12, tzinfo=timezone.utc).timestamp())
    assert problem.startswith("its scans cannot run: clamscan cannot scan: Can't verify database integrity")
