"""The support bundle (vmbackup.supportbundle, 2026-10-23): prepared as a folder the
user reviews, packaged after a second check; secrets always removed, names
replaced unless kept, the key to them never inside.

The cases are the leaks found by making one from the real manager: names that
were only in reports (the NAS, the syslog server), VM names glued to suffixes
(``w11-000001.vmdk``, ``a1-test_VARS.fd``), VMware datastores, Docker images.
"""

from __future__ import annotations

import json
import tarfile
from pathlib import Path
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from vmbackup import supportbundle as sb

SECRET = "f3a9c1d2e4b5a6978877665544332211"


@pytest.fixture(autouse=True)
def seal_key(tmp_path_factory, monkeypatch):
    """A throwaway sealing key: bundles in these tests are sealed to it, not to ours."""
    import subprocess

    root = tmp_path_factory.mktemp("seal")
    key, cert = root / "k.pem", root / "c.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out",
                    str(cert), "-days", "2", "-subj", "/CN=test"], check=True, capture_output=True)
    monkeypatch.setattr(sb, "SEAL_CERT", cert.read_text())
    return key, cert


def opened(bundle: Path, seal_key) -> tarfile.TarFile:
    """The sealed bundle, as support opens it (bootfact-support)."""
    import io
    import subprocess

    key, cert = seal_key
    plain = subprocess.run(["openssl", "cms", "-decrypt", "-binary", "-inform", "DER", "-in", str(bundle),
                            "-inkey", str(key), "-recip", str(cert)], check=True, capture_output=True).stdout
    return tarfile.open(fileobj=io.BytesIO(plain))
KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHlNjPbX8NKFNzbLlfKd6RRBd1rafXlWPJYfa1HOm59y admin@laptop"
# Put together at run time: the public export refuses a private-key header anywhere.
PEM = "-----BEGIN OPENSSH " + "PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\n-----END OPENSSH " + "PRIVATE KEY-----"


def a_redactor(**kw) -> sb.Redactor:
    r = sb.Redactor(**kw)
    r.add_secret(SECRET)
    for kind, name in (("site", "ACME-KVM"), ("vm", "a1-test"), ("vm", "w11"), ("vm", "appsrv.lab_")):
        r.add_name(kind, name)
    r.add_host("operator@kvm1.lab.example:/mnt/x")
    return r


def test_secrets_go_always_even_with_names_kept():
    r = a_redactor(keep_names=True)
    text = r.text(f"token {SECRET}\n{KEY}\n{PEM}\npassword: hunter2hunter\nX-API-Token: abc\n"
                  "smtp://bob:pw@mail.x/ to ops@example.com")
    for bad in (SECRET, "AAAAC3Nza", "b3BlbnNzaC1rZXkt", "hunter2hunter", "bob:pw", "ops@example.com"):
        assert bad not in text, bad
    assert "ssh-ed25519 <key>" in text and "<private key>" in text and "<email>" in text
    assert r.text("a1-test on ACME-KVM") == "a1-test on ACME-KVM"


def test_names_are_replaced_stably_including_glued_ones():
    r = a_redactor()
    text = r.text("w11-000001.vmdk; a1-test_VARS.fd; [x] appsrv.lab_-000001.vmdk; a1-test again; "
                  "nas.lab.example:/export; 203.0.113.20 and 10.255.77.2 and 127.0.0.1")
    assert "w11" not in text and "a1-test" not in text and "appsrv" not in text and "lab.example" not in text
    assert text.count(r.names["a1-test"]) == 2, "the same name, the same placeholder"
    assert "-000001.vmdk" in text and "_VARS.fd" in text, "only the name goes, not its suffix"
    assert "10.255.77.2" in text and "127.0.0.1" in text, "the private agent network and loopback are ours"
    assert "203.0.113.20" not in text and "ipaddr-1" in text
    assert "hostname-" in text, "another host in a domain seen is the user's too (the NAS)"


def test_an_address_ending_a_sentence_is_hidden_and_one_left_is_a_leak():
    """vCenter's "Cannot synchronize host 192.0.2.80." went out as written: the
    address pattern refused one followed by a dot, and the leak check did not look
    for addresses at all (2026-11-06)."""
    r = sb.Redactor()
    text = r.text("Cannot synchronize host 203.0.113.80. Version 1.2.3.4.5 stays; ours 10.255.77.2.")
    assert "203.0.113.80" not in text and "ipaddr-1." in text
    assert "1.2.3.4.5" in text and "10.255.77.2." in text
    assert r.leaks(text) == []
    assert r.leaks("Cannot synchronize host 203.0.113.80.") == ["the name '203.0.113.80'"], "learned: once"
    fresh = sb.Redactor()
    assert fresh.leaks("only here: 198.51.100.7.") == ["the address '198.51.100.7'"], "never learned"
    assert "198.51.100.7" not in fresh.names, "checking learns nothing: the key stays as it was"


def test_placeholders_cannot_be_mistaken_for_vmware_ids_and_numbers_stay():
    r = sb.Redactor()
    r.add_name("vm", "web1")
    r.add_name("vm", "10000")   # a Proxmox VMID: hiding it would take every 10000
    assert r.text("vm-65 is web1; 10000 bytes") == "vm-65 is vmname-1; 10000 bytes"


def test_datastores_images_and_reported_hosts_are_learned():
    report = {"inventory": {"vms": [{"id": "vm-1062", "name": "dc01"}]},
              "logging": {"forward": {"host": "syslog.corp.lan"}},
              "storage": {"nas": "nas01.corp.lan:/mnt/media/x"},
              "projects": [{"name": "billing", "image": "registry:5000/billing-api:2"}]}
    assert set(sb._vm_names(report)) == {"dc01", "billing"}
    assert set(sb._hosts_in(report)) == {"syslog.corp.lan", "nas01.corp.lan:/mnt/media/x"}
    assert ("image", "billing-api") in set(sb._other_names(report))
    r = sb.Redactor()
    r.learn_from_text("active file [fast_ssd] vm-65/dc01-000001.vmdk")
    assert r.names == {"fast_ssd": "datastorename-1"}


# --------------------------------------------------------------------------- the two steps


class FakeDatabase:
    def __init__(self):
        report = {"site": "ACME-KVM", "vms_detail": [{"name": "a1-test"}],
                  "logging": {"forward": {"host": "syslog.lab.example"}}}
        self.sites = [{"name": "ACME-KVM", "last_report_utc": "2026-10-23T00:00:00Z",
                       "payload": json.dumps(report)}]

    def list_sites(self):
        return self.sites

    def list_dispatches(self, limit=50):
        return [{"vm": "a1-test", "agent": "ACME-KVM"}]


def a_config(tmp_path: Path):
    secret = tmp_path / "api.token"
    secret.write_text(SECRET + "\n")
    path = tmp_path / "config.yaml"
    path.write_text(f'api:\n  token_file: "{secret}"\nsites:\n  ACME-KVM:\n    host: "203.0.113.36"\n'
                    '    user: "operator"\n')
    return SimpleNamespace(path=str(path), sites={"ACME-KVM": SimpleNamespace(host="203.0.113.36", user="operator")},
                           vsphere=SimpleNamespace(configured=False, host=""),
                           journals=SimpleNamespace(dir=str(tmp_path / "journals")),
                           api=SimpleNamespace(token_file=str(secret), host="127.0.0.1", port=1))


def fake_run(argv, **kw):
    return SimpleNamespace(returncode=0, stdout=f"{' '.join(argv)}: a1-test at 203.0.113.36 token={SECRET}\n",
                           stderr="")


def collected(tmp_path, **kw):
    config = a_config(tmp_path)
    files, redactor, problems = sb.collect(
        config, FakeDatabase(), run=fake_run, api=lambda c, p: json.dumps({"path": p, "vm": "a1-test"}),
        doctor=lambda path: "doctor: ok for ACME-KVM", **kw)
    return config, files, redactor


def test_prepare_writes_a_folder_and_the_key_beside_it(tmp_path):
    config, files, redactor = collected(tmp_path)
    folder, key = sb.prepare(files, redactor, tmp_path / "out" / "support")
    assert key == tmp_path / "out" / "support.names.txt" and key.parent == folder.parent
    assert (folder / "REVIEW.txt").is_file() and (folder / "manager" / "config.yaml").is_file()
    assert (folder / "agents" / "sitename-1" / "report.json").is_file(), "the site's folder is renamed too"
    everything = "\n".join(p.read_text() for p in folder.rglob("*") if p.is_file())
    for bad in (SECRET, "a1-test", "ACME-KVM", "203.0.113.36", "syslog.lab.example"):
        assert bad not in everything, bad
    assert "a1-test" in key.read_text() and "ACME-KVM" in key.read_text()


def test_package_refuses_a_name_the_user_added_then_packs_and_says_what_changed(tmp_path, seal_key):
    config, files, redactor = collected(tmp_path)
    folder, _key = sb.prepare(files, redactor, tmp_path / "support")
    (folder / "manager" / "system.txt").unlink()
    (folder / "manager" / "doctor.txt").write_text("edited\n")
    (folder / "notes.txt").write_text("it began when a1-test moved\n")
    with pytest.raises(sb.BundleLeak, match="notes.txt: the name 'a1-test'"):
        sb.package(folder, config)
    (folder / "notes.txt").write_text(f"it began when {redactor.names['a1-test']} moved; token {SECRET}\n")
    with pytest.raises(sb.BundleLeak, match="a secret"):
        sb.package(folder, config)
    (folder / "notes.txt").write_text(f"it began when {redactor.names['a1-test']} moved\n")
    bundle, changes = sb.package(folder, config)
    assert changes == {"removed": ["manager/system.txt"], "edited": ["manager/doctor.txt"], "added": ["notes.txt"]}
    assert bundle.name == "support.tar.gz.p7m" and not (tmp_path / "support.tar.gz").exists(), \
        "sealed by default, and no unsealed copy left beside it"
    with opened(bundle, seal_key) as tar:
        names = tar.getnames()
        manifest = json.load(tar.extractfile("support/manifest.json"))
    assert "support/REVIEW.txt" not in names and "support/notes.txt" in names
    assert manifest["reviewed"] == changes and "prepared" not in manifest
    assert not any(n.endswith(".names.txt") for n in names), "the key never goes in"


def test_package_without_the_key_refuses(tmp_path):
    config, files, redactor = collected(tmp_path)
    folder, key = sb.prepare(files, redactor, tmp_path / "support")
    key.unlink()
    with pytest.raises(FileNotFoundError, match="names.txt is missing"):
        sb.package(folder, config)


def test_once_packed_the_key_stays_and_the_terminal_says_what_it_is_for(tmp_path, seal_key):
    """Support answers in placeholders: the key stays where the bundle was made, so
    the answers can be read back (on a manager, by its support case: P32)."""
    config, files, redactor = collected(tmp_path)
    folder, key = sb.prepare(files, redactor, tmp_path / "support")
    listing = sb.key_listing(key)
    assert {"placeholder": redactor.names["a1-test"], "name": "a1-test"} in listing["rows"]
    sb.package(folder, config)
    said = "\n".join(sb.key_handover(key))
    assert key.is_file() and str(key) in said and "never send it" in said
    sb.package(folder, config)  # and it can be packaged again


def test_with_names_kept_there_is_no_key_and_names_stay(tmp_path):
    config, files, redactor = collected(tmp_path, keep_names=True)
    folder, key = sb.prepare(files, redactor, tmp_path / "support")
    assert key is None and "a1-test" in (folder / "manager" / "system.txt").read_text()
    assert SECRET not in (folder / "manager" / "system.txt").read_text()
    bundle, _ = sb.package(folder, config, sealed=False)
    assert bundle.name == "support.tar.gz" and tarfile.is_tarfile(bundle), "--no-seal: plain, as asked"


def test_a_sealed_bundle_is_unreadable_without_the_key_and_tampering_is_caught(tmp_path, seal_key):
    import subprocess

    config, files, redactor = collected(tmp_path)
    folder, _key = sb.prepare(files, redactor, tmp_path / "support")
    bundle, _ = sb.package(folder, config)
    assert not tarfile.is_tarfile(bundle) and b"manager/" not in bundle.read_bytes()
    data = bytearray(bundle.read_bytes())
    data[len(data) // 2] ^= 0x01
    bundle.write_bytes(bytes(data))
    key, cert = seal_key
    done = subprocess.run(["openssl", "cms", "-decrypt", "-binary", "-inform", "DER", "-in", str(bundle),
                           "-inkey", str(key), "-recip", str(cert)], capture_output=True)
    assert done.returncode != 0, "AES-GCM: a changed byte is refused, not decrypted into garbage"


def test_the_shipped_certificate_is_ours_and_current():
    import subprocess

    done = subprocess.run(["openssl", "x509", "-noout", "-subject", "-enddate"], input=sb.SEAL_CERT_SHIPPED,
                          capture_output=True, text=True, check=True)
    assert sb.SEAL_NAME in done.stdout and "Bootfact Backup" in done.stdout


# --------------------------------------------------------------------------- the Support page's API


def test_the_page_flow_prepare_read_remove_package_download_delete(config_path, token, tmp_path, monkeypatch,
                                                                    seal_key):
    import base64

    from fastapi.testclient import TestClient

    import vmbackup.api as api_module

    store = tmp_path / "support"
    monkeypatch.setattr(sb, "STORE", str(store))
    monkeypatch.setattr(sb, "STORE_KEEP", 2)

    offered = []

    def fake_collect(config, database, *, days, keep_names, problem="", learning=False):
        offered.append(learning)
        if learning and keep_names:
            raise ValueError("a bundle is learning material only with its names hidden")
        r = sb.Redactor(keep_names=keep_names)
        r.add_name("vm", "a1-test")
        files = {"manager/notes.txt": r.text("a1-test is fine"), "manager/other.txt": "x\n",
                 "manifest.json": json.dumps({"created_utc": "2026-10-23T12:00:00Z", "days": days,
                                              "names": "kept" if keep_names else "replaced"}) + "\n"}
        return files, r, []

    monkeypatch.setattr(sb, "collect", fake_collect)
    stamps = iter(["20261023T120000Z", "20261023T120001Z", "20261023T120002Z"])
    monkeypatch.setattr(sb, "default_name", lambda now=None: f"bootfact-support-{next(stamps)}")
    app = api_module.create_app(str(config_path))
    with TestClient(app) as client:
        client.headers.update({"X-API-Token": token})
        made = client.post("/api/v1/support-bundles", json={"days": 2}).json()
        bid = made["id"]
        assert bid == "bootfact-support-20261023T120000Z"
        files = client.get(f"/api/v1/support-bundles/{bid}").json()["files"]
        assert [f["path"] for f in files] == ["manager/notes.txt", "manager/other.txt", "manifest.json"]
        read = client.get(f"/api/v1/support-bundles/{bid}/file", params={"path": "manager/notes.txt"}).json()
        assert read["text"] == "vmname-1 is fine"
        assert client.get(f"/api/v1/support-bundles/{bid}/file",
                          params={"path": "../" + bid + ".names.txt"}).status_code == 404, "never the key"
        assert client.post(f"/api/v1/support-bundles/{bid}/file/delete",
                           json={"path": "manifest.json"}).status_code == 404
        assert client.post(f"/api/v1/support-bundles/{bid}/file/delete",
                           json={"path": "manager/other.txt"}).status_code == 200
        listed = client.get(f"/api/v1/support-bundles/{bid}").json()["files"]
        assert {"path": "manager/other.txt", "bytes": 0, "removed": True} in listed
        assert client.get(f"/api/v1/support-bundles/{bid}/download").status_code == 404, "not packaged yet"
        packed = client.post(f"/api/v1/support-bundles/{bid}/package").json()
        assert packed["changes"]["removed"] == ["manager/other.txt"]
        got = client.get(f"/api/v1/support-bundles/{bid}/download").json()
        assert got["filename"] == bid + ".tar.gz.p7m"
        sealed_file = tmp_path / got["filename"]
        sealed_file.write_bytes(base64.b64decode(got["content_b64"]))
        with opened(sealed_file, seal_key) as tar:
            assert f"{bid}/manager/notes.txt" in tar.getnames()
        key = client.get(f"/api/v1/support-bundles/{bid}/download", params={"part": "key"}).json()
        assert "a1-test" in base64.b64decode(key["content_b64"]).decode()
        shown = client.get(f"/api/v1/support-bundles/{bid}/key").json()
        assert {"placeholder": "vmname-1", "name": "a1-test"} in shown["rows"] and "a1-test" in shown["text"]
        # Two more: only the newest STORE_KEEP stay.
        client.post("/api/v1/support-bundles", json={"learning": True})
        client.post("/api/v1/support-bundles", json={"keep_names": True})
        assert offered == [False, True, False], "the learning-material leave reaches collect"
        assert [b["id"] for b in client.get("/api/v1/support-bundles").json()["bundles"]] == [
            "bootfact-support-20261023T120002Z", "bootfact-support-20261023T120001Z"]
        assert not (store / (bid + ".names.txt")).exists() and not (store / (bid + ".tar.gz.p7m")).exists()
        assert client.post("/api/v1/support-bundles/bootfact-support-20261023T120001Z/delete").status_code == 200
        assert client.get("/api/v1/support-bundles/../etc").status_code == 404
        assert client.post("/api/v1/support-bundles", json={"days": 99}).status_code == 400, "at most 14 days"
        both = client.post("/api/v1/support-bundles", json={"keep_names": True, "learning": True})
        assert both.status_code == 400 and "names hidden" in both.text


def test_public_images_and_defaults_are_words_not_names():
    """Found in a real bundle (2026-10-23): the public image 'registry' renamed /sites'
    own 'registry' field, and 'mariadb' would hide the database's unit."""
    report = {"projects": [{"name": "app", "image": "registry:2"}, {"name": "db", "image": "mariadb:10"},
                           {"name": "pool", "image": "nas.lan:5000/mining-pool:1"}],
              "storage": {"datastore": "datastore1"}}
    assert set(sb._other_names(report)) == {("image", "mining-pool"), ("datastore", "datastore1")}
    r = sb.Redactor()
    for kind, name in sb._other_names(report):
        r.add_name(kind, name)
    assert r.text('{"registry": 1} mining-pool datastore1 mariadb.service') == \
        '{"registry": 1} imagename-1 datastore1 mariadb.service'


def test_a_vm_name_that_is_also_a_hosts_first_label_takes_the_whole_host():
    r = sb.Redactor()
    r.add_name("vm", "appsrv")
    r.add_name("vm", "appsrv.lab_")
    r.add_host("docker01.lab")
    out = r.text("appsrv.lab is up; appsrv.lab_-000001.vmdk; appsrv stopped")
    assert ".lab " not in out and "appsrv" not in out
    assert out.startswith("hostname-") and out.endswith(r.names["appsrv"] + " stopped")
    assert r.names["appsrv.lab_"] + "-000001.vmdk" in out


def test_a_kvm_hosts_bundle_hides_its_guests_but_not_ours_and_packs_without_a_configuration(tmp_path):
    raw = tmp_path / "raw"
    (raw / "host").mkdir(parents=True)
    (raw / "names.txt").write_text("vm payroll\nvm bootfact-manager\nhost kvm7.corp.example\nsite KVM-KVM7\n")
    (raw / "host" / "guests.txt").write_text("payroll on kvm7.corp.example (also nas.corp.example), "
                                             "bootfact-manager on 10.255.77.3, site KVM-KVM7, 10.1.2.3\n")
    files, redactor = sb.collect_host(raw)
    text = files["host/guests.txt"]
    assert "payroll" not in text and "corp.example" not in text and "10.1.2.3" not in text
    assert "KVM-KVM7" not in text
    assert "bootfact-manager on 10.255.77.3" in text
    assert "KVM host" in files["README.txt"] and "KVM host" in files["manifest.json"]
    folder, key = sb.prepare(files, redactor, tmp_path / "f", review=sb.HOST_REVIEW)
    assert "--support-package" in (folder / "REVIEW.txt").read_text()
    bundle, changes = sb.package(folder, None, sealed=False)
    assert bundle.name.endswith(".tar.gz") and changes == {"removed": [], "edited": [], "added": []}


def test_terminal_escapes_and_control_characters_never_reach_a_bundle(tmp_path):
    """A VM's console is full of colour codes, and support's analyzer refuses a bundle
    with control characters in it (they could drive the reader's terminal)."""
    raw = tmp_path / "raw"
    (raw / "host").mkdir(parents=True)
    (raw / "names.txt").write_text("")
    (raw / "host" / "console-bootfact-agent.txt").write_text(
        "[\x1b[0;32m  OK  \x1b[0m] Started \x1b[0;1;39mcloud-init\x1b[0m.\r\nbell\x07 \x1b]0;title\x07done\tok\n")
    files, redactor = sb.collect_host(raw, keep_names=True)
    folder, _ = sb.prepare(files, redactor, tmp_path / "f", review=sb.HOST_REVIEW)
    text = (folder / "host" / "console-bootfact-agent.txt").read_text()
    assert text == "[  OK  ] Started cloud-init.\nbell done\tok\n"
    (folder / "notes.txt").write_text("added by hand \x1b[31mred\x1b[0m\n")
    bundle, _ = sb.package(folder, None, sealed=False)
    import tarfile

    with tarfile.open(bundle) as tar:
        for member in tar.getmembers():
            data = tar.extractfile(member).read()
            assert not any(b < 32 and b not in (9, 10) for b in data), member.name


# --------------------------------------------------------------------------- journals: the window asked for


def journal_lines(start: datetime, hours: int, every_minutes: int = 10):
    """A timer's unit every ``every_minutes``, as journalctl -o short-iso prints it."""
    lines = []
    for n in range(hours * 60 // every_minutes):
        at = (start + timedelta(minutes=n * every_minutes)).strftime("%Y-%m-%dT%H:%M:%S+0000")
        lines += [f"{at} agent systemd[1]: Starting vmbackup-jobs.service - Claim and run jobs...",
                  f"{at} agent vmbackup-jobs[9]: claimed 0 jobs",
                  f"{at} agent systemd[1]: vmbackup-jobs.service: Deactivated successfully.",
                  f"{at} agent systemd[1]: Finished vmbackup-jobs.service - Claim and run jobs."]
    return lines


def test_a_journal_leaves_out_routine_runs_keeps_failures_and_says_what_it_covers():
    """Support's G1/G7 (2026-11-03): 3 days asked, 1 shipped, nothing said, and two
    thirds of every journal systemd saying a run went well."""
    now = datetime(2026, 11, 3, 12, tzinfo=timezone.utc)
    lines = journal_lines(now - timedelta(days=3), 72) + [
        "2026-11-03T11:59:00+0000 agent systemd[1]: vmbackup-jobs.service: Main process exited, status=1/FAILURE",
        "2026-11-03T11:59:00+0000 agent systemd[1]: vmbackup-jobs.service: Failed with result 'exit-code'.",
        "2026-11-03T11:59:00+0000 agent systemd[1]: vmbackup-jobs.service: Consumed 29.279s CPU time.",
        "-- No entries --"]
    journal = sb._Journal("journalctl -u vmbackup-*")
    journal.add(SimpleNamespace(returncode=0, stdout="\n".join(lines) + "\n", stderr=""))
    text = journal.text()
    assert "Deactivated successfully" not in text and "Finished vmbackup" not in text and "Starting" not in text
    assert "status=1/FAILURE" in text and "Failed with result" in text and "Consumed 29.279s" in text
    assert "No entries" not in text
    assert text.splitlines()[0] == "$ journalctl -u vmbackup-*  (exit 0; 1296 routine systemd lines left out)"
    entry, short = journal.coverage("agents/x/journal.txt", 3, now)
    assert entry == {"from_utc": "2026-10-31T12:00:00Z", "to_utc": "2026-11-03T11:59:00Z", "lines": 435,
                     "routine_left_out": 1296, "cut": 0}
    assert short == []

    day = sb._Journal("journalctl")
    day.add(SimpleNamespace(returncode=0, stdout="\n".join(journal_lines(now - timedelta(days=1), 24)), stderr=""))
    _entry, short = day.coverage("manager/journal.txt", 3, now)
    assert short == ["manager/journal.txt: 3 days asked, it covers 24 h (from 2026-11-02T12:00:00Z)"]


def test_a_journal_past_its_line_limit_says_the_cut_shortened_the_window(monkeypatch):
    monkeypatch.setattr(sb, "JOURNAL_LINES", 100)
    now = datetime(2026, 11, 3, 12, tzinfo=timezone.utc)
    journal = sb._Journal("journalctl")
    journal.add(SimpleNamespace(returncode=0, stdout="\n".join(journal_lines(now - timedelta(days=3), 72)),
                                stderr=""))
    text = journal.text().splitlines()
    assert text[1] == "(the first 332 lines cut)" and len(text) == 102
    entry, short = journal.coverage("agents/x/journal.txt", 3, now)
    assert entry["cut"] == 332 and entry["lines"] == 100 and entry["from_utc"] == "2026-11-02T19:20:00Z"
    assert short == ["agents/x/journal.txt: 3 days asked, it covers 17 h (from 2026-11-02T19:20:00Z, "
                     "the first 332 lines cut at 100)"]


def test_an_agent_journal_reads_every_copy_of_the_window_a_day_at_a_time(tmp_path):
    """It took the newest 48 copies, which are a system and a user file an hour: a day."""
    import os
    import time

    copies = tmp_path / "ACME-KVM" / "a60b42c9"
    copies.mkdir(parents=True)
    now = time.time()
    for hour in range(80):  # 3 days and 8 hours of hourly copies
        for kind in ("system", "user-1000"):
            path = copies / f"{kind}@a60b-{hour:04d}.journal.zst"
            path.write_bytes(b"")
            os.utime(path, (now - hour * 3600, now - hour * 3600))
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        if argv[0] == "zstd":
            Path(argv[-1]).write_bytes(b"")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "_TRANSPORT=kernel" in argv:
            return SimpleNamespace(returncode=0, stdout="2026-11-03T06:00:00-0500 agent kernel: nfs: server "
                                   "nas not responding, still trying\n", stderr="")
        if len(calls) > 30:  # a later day: nothing of our units in it
            return SimpleNamespace(returncode=1, stdout="", stderr=sb._NO_UNITS)
        return SimpleNamespace(returncode=0, stdout="2026-11-03T06:00:00-0500 agent vmbackup-jobs[9]: ran\n",
                               stderr="")

    read = sb._agent_journal(tmp_path / "ACME-KVM", 3, run=run)
    journal, kernel = read["journal.txt"], read["kernel.txt"]
    unpacked = [c[-3] for c in calls if c[0] == "zstd"]
    assert len(unpacked) == 73 and not any("user-" in p for p in unpacked), "3 days and an hour, system files"
    reads = [c for c in calls if c[0] == "journalctl"]
    assert [sum(a.startswith("--file=") for a in c) for c in reads] == [24, 24, 24, 24, 24, 24, 1, 1]
    assert "-u" in reads[0] and "NetworkManager*" in reads[0] and "nfs-*" in reads[0], "the OS's network units"
    assert reads[1][-1] == "_TRANSPORT=kernel" and "-u" not in reads[1], "and the kernel, read on its own"
    assert kernel.lines == 4 and "not responding" in kernel.text()
    assert journal.errors == [], "no matching unit in a day's copies is not a failure"
    assert journal.text().splitlines()[0].startswith(
        "$ journalctl --file=<the 73 journal copies of the last 3 days> --since=-3d"), "no temporary paths in it"
    assert sb._agent_journal(tmp_path / "nowhere", 3, run=run) is None


def test_the_manifest_carries_each_journal_window_and_a_short_one_is_not_collected(tmp_path):
    now = datetime.now(timezone.utc)
    lines = "\n".join(journal_lines(now - timedelta(hours=2), 2)) + "\n"

    def run(argv, **kw):
        if argv[0] == "journalctl":
            return SimpleNamespace(returncode=0, stdout=lines, stderr="")
        return fake_run(argv, **kw)

    (tmp_path / "journals" / "ACME-KVM").mkdir(parents=True)
    config = a_config(tmp_path)
    files, _redactor, problems = sb.collect(
        config, FakeDatabase(), run=run, api=lambda c, p: "{}", doctor=lambda path: "ok", now=now)
    manifest = json.loads(files["manifest.json"])
    assert set(manifest["journals"]) == {"manager/journal.txt", "manager/kernel.txt"}
    assert manifest["journals"]["manager/journal.txt"]["routine_left_out"] == 36
    assert "agents/sitename-1/journal.txt: no journal copies from the last 3 days" in manifest["not_collected"]
    assert any(p.startswith("manager/journal.txt: 3 days asked, it covers 2 h") for p in manifest["not_collected"])


# --------------------------------------------------------------------------- the manager's other services


def test_the_manager_journal_takes_the_web_tier_php_the_database_and_bootfact_units():
    """Support's G3: "the manager log" had no line of httpd, php-fpm, mariadb or the
    purge of support cases, though units.txt listed them running."""
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    sb._manager_journal(3, run=run)
    units = [calls[0][i + 1] for i, a in enumerate(calls[0]) if a == "-u"]
    assert units[:5] == ["vmbackup*", "bootfact-*", "httpd*", "php-fpm*", "mariadb*"]
    assert units[5:] == list(sb.OS_UNITS) and "NetworkManager*" in units and "nfs-*" in units


def test_each_service_log_gives_its_lines_of_the_window_across_rotations(tmp_path):
    import gzip
    import os

    now = datetime(2026, 11, 3, 12, tzinfo=timezone.utc)
    since = (now - timedelta(days=3)).timestamp()
    local = lambda d: datetime.fromtimestamp((now - timedelta(days=d)).timestamp())  # noqa: E731
    httpd = tmp_path / "httpd"
    httpd.mkdir()
    old = local(10).strftime("[%a %b %d %H:%M:%S.000001 %Y]")
    (httpd / "error_log-20261025").write_text(f"{old} [core:error] long gone\n")
    os.utime(httpd / "error_log-20261025", (since - 86400, since - 86400))
    (httpd / "error_log-20261101").write_text(
        f"{local(4).strftime('[%a %b %d %H:%M:%S.000001 %Y]')} [core:notice] before the window\n"
        f"{local(2).strftime('[%a %b %d %H:%M:%S.000001 %Y]')} [core:error] AH00052: child pid 9 exit signal "
        "Segmentation fault\n  a continuation of it\n")
    (httpd / "error_log").write_text(f"{local(0.5).strftime('[%a %b %d %H:%M:%S.000001 %Y]')} [mpm:notice] restart\n")
    access = local(1).strftime("%d/%b/%Y:%H:%M:%S +0000")
    (httpd / "vmbackup-access.log").write_text(
        f'10.20.31.1 - - [{access}] "GET /index.php?r=dashboard HTTP/1.1" 200 55166 "-" "Mozilla"\n'
        f'10.20.31.1 - - [{access}] "GET /index.php?r=jobs HTTP/1.1" 502 400 "-" "Mozilla"\n')
    db = tmp_path / "mariadb"
    db.mkdir()
    with gzip.open(db / "mariadb.log-20261101.gz", "wt") as handle:
        handle.write(f"{local(1).strftime('%Y-%m-%d %H:%M:%S')} 12 [Warning] Aborted connection 12\n")
    (db / "mariadb.log").write_text("")

    paths, lines = sb._service_log(str(httpd / "error_log*"), since)
    assert [p.name for p in paths] == ["error_log-20261101", "error_log"], "a rotation older than the window: none"
    assert [line.split("] ", 2)[-1] for line in lines] == [
        "AH00052: child pid 9 exit signal Segmentation fault", "  a continuation of it", "restart"]
    _paths, lines = sb._service_log(str(httpd / "vmbackup-access.log*"), since)
    assert len(lines) == 1 and '" 502 ' in lines[0], "of an access log, only what failed on the server"
    paths, lines = sb._service_log(str(db / "mariadb.log*"), since)
    assert [p.name for p in paths] == ["mariadb.log-20261101.gz", "mariadb.log"] and "Aborted" in lines[0]
    assert sb._log_time("[03-Nov-2026 06:13:24 UTC] vmbackup-web: GET") == now.replace(hour=6, minute=13,
                                                                                         second=24).timestamp()

    config = a_config(tmp_path)
    files, _redactor, _problems = sb.collect(
        config, FakeDatabase(), run=fake_run, api=lambda c, p: "{}", doctor=lambda path: "ok", now=now,
        service_logs=(("httpd/error_log", str(httpd / "error_log*")),
                      ("php-fpm/error.log", str(tmp_path / "php-fpm" / "error.log*")),
                      ("mariadb/mariadb.log", str(db / "mariadb.log*"))))
    text = files["manager/logs/httpd/error_log.txt"]
    assert text.startswith("$ the lines of the last 3 days from ") and "Segmentation fault" in text
    manifest = json.loads(files["manifest.json"])
    assert manifest["service_logs"]["manager/logs/httpd/error_log.txt"]["lines"] == 3
    assert "manager/logs/php-fpm/error.log.txt" not in manifest["service_logs"], "not on this machine"
    assert manifest["service_logs"]["manager/logs/mariadb/mariadb.log.txt"]["lines"] == 1


def test_a_quiet_kernel_is_no_gap_in_the_window():
    """The kernel speaks when something happens: ACME-KVM's said nothing in 3 days, and
    that is not a journal that failed to cover them (2026-11-03)."""
    now = datetime(2026, 11, 3, 12, tzinfo=timezone.utc)
    kernel = sb._Journal("journalctl _TRANSPORT=kernel", sparse=True)
    kernel.add(SimpleNamespace(returncode=0, stdout="2026-11-03T11:00:00+0000 agent kernel: eth0: link up\n",
                               stderr=""))
    entry, short = kernel.coverage("agents/x/kernel.txt", 3, now)
    assert short == [] and entry["from_utc"] == "2026-11-03T11:00:00Z"
    empty = sb._Journal("journalctl _TRANSPORT=kernel", sparse=True)
    empty.add(SimpleNamespace(returncode=1, stdout="", stderr="Failed to open files"))
    assert empty.coverage("agents/x/kernel.txt", 3, now)[1] == ["agents/x/kernel.txt: journalctl exit 1: "
                                                                "Failed to open files"], "a failure still says so"


def test_the_bundle_lists_every_snapshot_and_each_nas_datasets_with_what_they_hold(tmp_path, monkeypatch):
    """Support's G4: old_snapshots gave counts; the list behind them, and what the NAS
    snapshots hold, is the evidence for "space does not come back"."""
    from vmbackup import nassnaps, snapaudit

    monkeypatch.setattr(snapaudit, "inventory", lambda config, database, now_epoch=None: {
        "threshold_days": 7, "vcenter": {"snapshots": [{"vm": "a1-test", "snapshot": "before", "ours": False}]},
        "sites": []})
    monkeypatch.setattr(nassnaps, "load", lambda database: {"hosts": {"nas": {
        "ok": True, "checked_utc": "2026-11-03T12:00:00Z", "error": "", "datasets": [
            {"dataset": "pool/vmbackup", "list": [{"name": "pool/vmbackup@auto", "used_bytes": 5}]}]}}})
    config = a_config(tmp_path)
    config.nas_snapshots = SimpleNamespace(hosts={"nas": object()})
    files, _redactor, problems = sb.collect(config, FakeDatabase(), run=fake_run, api=lambda c, p: "{}",
                                            doctor=lambda path: "ok")
    assert not [p for p in problems if "snapshots" in p]
    found = json.loads(files["manager/snapshots.json"])
    assert found["nas"]["configured"] and found["nas"]["hosts"]["nas"]["datasets"][0]["list"][0]["used_bytes"] == 5
    assert found["vcenter"]["snapshots"][0]["vm"] != "a1-test", "VM names are replaced like everywhere else"


def test_the_bundle_carries_what_the_manager_told_its_own_backups_and_vcenters_record(tmp_path, monkeypatch):
    """Support's G5: notifications and the manager's own backup were prose in the
    journal (unknown outside its window), and vCenter's side was not there at all."""
    from vmbackup import appliance

    class Database(FakeDatabase):
        def notification_stats(self):
            return {"sent": 1, "failed": 1, "pending": 0}

        def recent_notifications(self, limit=20):
            return [{"id": 2, "event": "job_failed", "vm": "a1-test", "transport": "smtp", "status": "failed",
                     "attempts": 3, "last_error": "connection refused", "body": "the whole e-mail"}]

        def recent_appliance_backups(self, limit=30):
            return [{"started_utc": "2026-11-03T08:31:00Z", "status": "success", "error": None}]

    monkeypatch.setattr(appliance, "status", lambda config, database: {"count": 2, "problems": []})
    asked = []
    config = a_config(tmp_path)
    config.vsphere = SimpleNamespace(configured=True, host="")
    files, _redactor, problems = sb.collect(
        config, Database(), run=fake_run, api=lambda c, p: "{}", doctor=lambda path: "ok", days=2,
        now=datetime(2026, 11, 3, 12, tzinfo=timezone.utc),
        vcenter_history=lambda c, since: asked.append(since) or {"tasks": [{"vm": "a1-test"}], "events": []})
    assert not [p for p in problems if "notifications" in p or "appliance" in p or "vcenter" in p], problems
    told = json.loads(files["manager/notifications.json"])
    assert told["totals"]["failed"] == 1 and told["recent"][0]["last_error"] == "connection refused"
    assert "body" not in told["recent"][0] and told["recent"][0]["vm"] != "a1-test"
    backup = json.loads(files["manager/appliance-backup.json"])
    assert backup["status"]["count"] == 2 and backup["runs"][0]["status"] == "success"
    assert asked == [datetime(2026, 11, 1, 12, tzinfo=timezone.utc)], "the bundle's own window"
    assert json.loads(files["manager/vcenter-history.json"])["tasks"][0]["vm"] != "a1-test"


def test_vcenter_events_left_out_as_unreadable_are_listed_as_not_collected(tmp_path):
    """2026-11-04: an event the library could not read lost the history whole; now
    the history comes, and the second left out is said where gaps are said."""
    config = a_config(tmp_path)
    config.vsphere = SimpleNamespace(configured=True, host="")
    gap = {"after_utc": "2026-11-04T01:17:26Z", "until_utc": "2026-11-04T01:17:27Z",
           "error": "TypeError: ContentLibraryItem"}
    files, _redactor, problems = sb.collect(
        config, FakeDatabase(), run=fake_run, api=lambda c, p: "{}", doctor=lambda path: "ok", days=2,
        now=datetime(2026, 11, 4, 12, tzinfo=timezone.utc),
        vcenter_history=lambda c, since: {"tasks": [], "events": [], "unreadable": [gap]})
    assert "manager/vcenter-history.json" in files
    assert ("manager/vcenter-history.json: an event between 2026-11-04T01:17:26Z and 2026-11-04T01:17:27Z could "
            "not be read and is left out (TypeError: ContentLibraryItem)") in problems


def test_the_manifest_carries_the_reported_problem_in_placeholders(tmp_path):
    """Support's 2026-11-06 ask: a bundle said what was collected, never what for."""
    config = a_config(tmp_path)
    files, redactor, _problems = sb.collect(
        config, FakeDatabase(), run=fake_run, api=lambda c, p: "{}", doctor=lambda path: "ok", days=2,
        now=datetime(2026, 11, 4, 12, tzinfo=timezone.utc),
        problem="  every capture at ACME-KVM fails with VM not found (a1-test, 203.0.113.36)  ")
    reported = json.loads(files["manifest.json"])["reported_problem"]
    assert reported.startswith("every capture at sitename-") and "fails with VM not found (vmname-" in reported
    assert "ACME-KVM" not in reported and "a1-test" not in reported and "192.168" not in reported
    assert not redactor.leaks(files["manifest.json"])
    _config, plain, _redactor = collected(tmp_path)
    assert json.loads(plain["manifest.json"])["reported_problem"] == ""


def test_the_manifest_says_whether_support_may_keep_it_as_learning_material(tmp_path):
    """A bundle is used for its issue alone unless the user offers it, names hidden."""
    config = a_config(tmp_path)
    kwargs = dict(run=fake_run, api=lambda c, p: "{}", doctor=lambda path: "ok", days=2,
                  now=datetime(2026, 11, 4, 12, tzinfo=timezone.utc))
    files, _redactor, _problems = sb.collect(config, FakeDatabase(), learning=True, **kwargs)
    assert json.loads(files["manifest.json"])["learning_material"] is True
    _config, plain, _redactor = collected(tmp_path)
    assert json.loads(plain["manifest.json"])["learning_material"] is False
    with pytest.raises(ValueError, match="only with its names hidden"):
        sb.collect(config, FakeDatabase(), learning=True, keep_names=True, **kwargs)


def test_no_vcenter_no_vcenter_history(tmp_path):
    _config, files, _redactor = collected(tmp_path)
    assert "manager/vcenter-history.json" not in files


def test_the_manifest_says_each_files_size_lines_source_and_time_and_what_failed_to_run(tmp_path, seal_key):
    """Support's G6: files[] was a list of names, a config change could not be dated
    against a failure, "version" said 0.1.1 of nothing in particular, and
    not_collected was empty in all 31 manifests."""
    def run(argv, **kw):
        if argv[0] == "resolvectl":
            raise FileNotFoundError("[Errno 2] No such file or directory: 'resolvectl'")
        if argv[0] == "nft":
            return SimpleNamespace(returncode=1, stdout="", stderr="Operation not permitted")
        return fake_run(argv, **kw)

    config = a_config(tmp_path)
    files, redactor, _problems = sb.collect(config, FakeDatabase(), run=run, api=lambda c, p: "{}",
                                            doctor=lambda path: "ok")
    manifest = json.loads(files["manifest.json"])
    assert manifest["format"] == sb.MANIFEST_FORMAT and set(manifest["product"]) == {"version", "commit",
                                                                                     "built_utc"}
    assert manifest["version"] == manifest["product"]["version"], "what older readers look for"
    details = {d["path"]: d for d in manifest["file_details"]}
    assert set(details) == set(manifest["files"]) | {"README.txt"} - {"manifest.json"}
    yaml = details["manager/config.yaml"]
    assert yaml["source"].endswith("config.yaml") and yaml["source_mtime_utc"].endswith("Z")
    assert yaml["bytes"] == len(files["manager/config.yaml"].encode()) and yaml["lines"] > 0
    assert details["agents/sitename-1/report.json"]["source_mtime_utc"] == "2026-10-23T00:00:00Z"
    failed = [p for p in details["manager/system.txt"]["probes"] if p["exit"] != 0]
    assert [(p["command"], p["exit"]) for p in failed] == [("resolvectl status --no-pager", None),
                                                           ("nft list ruleset", 1)]
    assert "manager/system.txt: nft list ruleset exited 1: Operation not permitted" in manifest["not_collected"]
    assert any(p.startswith("manager/system.txt: resolvectl status --no-pager could not run")
               for p in manifest["not_collected"])

    folder, _key = sb.prepare(files, redactor, tmp_path / "support")
    (folder / "manager" / "doctor.txt").write_text("cut down\n")
    (folder / "notes.txt").write_text("it began on Monday\n")
    bundle, _ = sb.package(folder, config, sealed=False)
    with tarfile.open(bundle) as tar:
        sent = json.load(tar.extractfile("support/manifest.json"))
    details = {d["path"]: d for d in sent["file_details"]}
    assert details["manager/doctor.txt"]["bytes"] == 9 and details["manager/doctor.txt"]["edited_in_review"]
    assert details["notes.txt"]["source"] == "added during review"
    assert details["manager/config.yaml"]["source_mtime_utc"] == yaml["source_mtime_utc"], "kept from step 1"


def test_each_machines_clock_is_in_the_manifest(tmp_path, monkeypatch):
    from vmbackup import hostfacts

    monkeypatch.setattr(hostfacts, "collect", lambda: {"clock": {"timezone": "America/New_York"}})
    database = FakeDatabase()
    database.sites[0]["payload"] = json.dumps({"host": {"facts": {"clock": {"timezone": "Etc/UTC"}}}})
    files, _redactor, _problems = sb.collect(a_config(tmp_path), database, run=fake_run,
                                             api=lambda c, p: "{}", doctor=lambda path: "ok")
    assert json.loads(files["manifest.json"])["clocks"] == {"manager": {"timezone": "America/New_York"},
                                                            "agents/sitename-1": {"timezone": "Etc/UTC"}}


def test_a_name_is_hidden_in_any_case_under_its_own_placeholder():
    """A real bundle of 2026-11-03 sent /root/Docker-Registry (the Compose project
    docker-registry) and Tdcoin-Core.dmg (of the VM tdcoin): names were matched only
    as written, and the leak check the same way, so nothing stopped them."""
    redactor = sb.Redactor()
    redactor.add_name("vm", "docker-registry")
    redactor.add_name("vm", "tdcoin")
    text = redactor.text('"working_dir": "/root/Docker-Registry" INFECTED: /home/x/0_18__/Tdcoin-Core.dmg, '
                         "TDCOIN and tdcoin")
    one, two = redactor.names["docker-registry"], redactor.names["tdcoin"]
    assert text == f'"working_dir": "/root/{one}" INFECTED: /home/x/0_18__/{two}-Core.dmg, {two} and {two}'
    assert redactor.leaks("cd /root/Docker-Registry") == ["the name 'Docker-Registry'"], "and packaging says so"
    assert "tdcoincore" in redactor.text("/home/tdcoincore/"), "a name still stops at a letter or digit"
    redactor.add_name("vm", "TDCoin")
    assert redactor.names["TDCoin"] == two and redactor.key_text().count(two) == 2, "one machine, one placeholder"


def test_a_domain_is_hidden_itself_and_so_is_an_account_written_domain_backslash_account():
    """The RCA agent's review of bundle 20261103T155908Z: vcenter-history.json said
    "by": "LAB.LOCAL\\\\helper" 442 times, and every resolver's search list said
    "lab", "lab.local" - only hosts *in* a domain were hidden, never the domain."""
    redactor = sb.Redactor()
    redactor.add_host("vcenter.lab.local")
    redactor.add_domain("lab")
    redactor.add_domain(".")
    text = ('"by": "LAB.LOCAL\\\\helper"\n"by": "LAB.LOCAL\\\\Administrator"\nsearch lab lab.local\n'
            "nas.lab.local and appsrv.lab; Privilege check failed for user LAB.LOCAL\\\\helper; C:\\\\Users\\\\x")
    redactor.learn_from_text(text)
    out = redactor.text(text)
    domain, short, user = redactor.names["lab.local"], redactor.names["lab"], redactor.names["helper"]
    assert domain.startswith("domainname-") and user.startswith("username-")
    assert out.splitlines()[:3] == [f'"by": "{domain}\\\\{user}"', f'"by": "{domain}\\\\Administrator"',
                                    f"search {short} {domain}"], "a well-known account says nothing of whose"
    assert "lab" not in out.lower() and "helper" not in out
    assert "C:\\\\Users\\\\x" in out, "a path is not an account of a domain we know"
    assert redactor.leaks("search lab") == ["the name 'lab'"]
    again = sb.Redactor.from_key({"lab.local": domain})
    assert again.text("LAB.LOCAL\\\\x") == f"{domain}\\\\x" and "lab.local" in again.domains


def test_the_search_domains_of_every_machine_are_hidden(tmp_path, monkeypatch):
    from vmbackup import hostfacts

    monkeypatch.setattr(hostfacts, "collect", lambda: {"dns": {"search": ["corp.example", "."]}})
    database = FakeDatabase()
    database.sites[0]["payload"] = json.dumps({"host": {"facts": {"dns": {"search": ["branch.example"]}}},
                                               "note": "joined branch.example and corp.example"})
    files, _redactor, _problems = sb.collect(a_config(tmp_path), database, run=fake_run, api=lambda c, p: "{}",
                                             doctor=lambda path: "ok")
    everything = "\n".join(files.values())
    assert "corp.example" not in everything and "branch.example" not in everything


def test_a_short_journal_says_when_it_holds_nothing_older():
    """The RCA agent's A6: the manager journal's 12 h was declared but unexplained
    (journald was made persistent on 2026-11-03; it held nothing older)."""
    now = datetime(2026, 11, 3, 16, tzinfo=timezone.utc)
    journal = sb._Journal("journalctl -u vmbackup*")
    journal.add(SimpleNamespace(returncode=0, stdout="\n".join(journal_lines(now - timedelta(hours=12), 12)),
                                stderr=""))
    journal.holds_from = now - timedelta(hours=12, minutes=1)
    entry, short = journal.coverage("manager/journal.txt", 3, now)
    assert entry["journal_holds_from_utc"] == "2026-11-03T03:59:00Z"
    assert short == ["manager/journal.txt: 3 days asked, it covers 12 h (from 2026-11-03T04:00:00Z: "
                     "the journal holds nothing older)"]
    boots = SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(
        [{"index": -1, "first_entry": 1793676520488078}, {"index": 0, "first_entry": 1793700000000000}]))
    assert sb._journal_holds_from(run=lambda argv, **kw: boots) == datetime(2026, 11, 3, 3, 28, 40, 488078,
                                                                             tzinfo=timezone.utc)
    assert sb._journal_holds_from(run=lambda argv, **kw: SimpleNamespace(returncode=1, stdout="x", stderr="")) \
        is None


def test_a_short_journal_says_whether_lines_were_removed_or_never_kept():
    """A6's rest: "holds nothing older" did not say why. journald's limits do: the
    production manager's 2.3G of 8G meant it was not kept before (made persistent
    2026-11-03), not removed for space."""
    def run_with(usage, config):
        def run(argv, **kw):
            out = usage if argv[1] == "--disk-usage" else config
            return SimpleNamespace(returncode=0, stdout=out, stderr="")
        return run

    usage = "Archived and active journals take up 2.3G in the file system.\n"
    limits = sb._journal_limits(run=run_with(usage, "[Journal]\nStorage=auto\n# x\n[Journal]\n"
                                                    "Storage=persistent\nSystemMaxUse=8G\n"))
    assert limits == {"used_bytes": int(2.3 * 2**30), "storage": "persistent", "max_use_bytes": 8 * 2**30}
    assert sb._limits_said(limits) == (" (it uses 2.3 GiB of its 8.0 GiB limit, so none were removed for space: "
                                       "it was not kept before)")
    full = sb._journal_limits(run=run_with("... take up 3.9G in the file system.", "SystemMaxUse=4G\n"))
    assert "older lines were removed for space" in sb._limits_said(full)
    assert "lost at each reboot" in sb._limits_said(sb._journal_limits(run=run_with("", "Storage=volatile\n")))
    assert "by age" in sb._limits_said(sb._journal_limits(run=run_with(usage, "MaxRetentionSec=2day\n")))
    assert sb._limits_said({}) == ""

    now = datetime(2026, 11, 3, 16, tzinfo=timezone.utc)
    journal = sb._Journal("journalctl -u vmbackup*")
    journal.add(SimpleNamespace(returncode=0, stdout="\n".join(journal_lines(now - timedelta(hours=12), 12)),
                                stderr=""))
    journal.holds_from, journal.limits = now - timedelta(hours=12, minutes=1), limits
    entry, short = journal.coverage("manager/journal.txt", 3, now)
    assert entry["journal_limits"]["max_use_bytes"] == 8 * 2**30
    assert short[0].endswith("the journal holds nothing older (it uses 2.3 GiB of its 8.0 GiB limit, so none were "
                             "removed for space: it was not kept before))")


# --------------------------------------------------------------------------- names by position


def test_names_are_learned_from_where_they_sit_with_nothing_taught():
    """2026-11-03: a domain, DOMAIN\\account, template VMs, NAS pools and shares and
    private images left in bundles because no source had taught them. Each of
    them, here, is known only by the position it sits in."""
    files = {
        "manager/vcenter-history.json": json.dumps({"tasks": [
            {"vm": "RockyLinux_9_VMTMPL-LIB (2)", "by": "LAB.LOCAL\\helper", "task": "vm.Snapshot.remove",
             "message": "Removed a snapshot of RockyLinux_9_VMTMPL-LIB (2) for LAB.LOCAL\\helper"}]}),
        "manager/host-facts.json": json.dumps({
            "dns": {"search": ["lab", "lab.local"], "nameservers": ["198.51.100.58"]},
            "mounts": [{"target": "/mnt/msshare", "source": "nas01.lab.local:/mnt/pool2/tank/vmbackup",
                        "fstype": "nfs4", "options": "rw,soft"}],
            "links": [{"name": "eth0", "mtu": 1500}]}),
        "agents/sitename-1/report.json": json.dumps({"report": {
            "projects": [{"name": "docker-registry", "working_dir": "/root/Docker-Registry",
                          "image": "registry.lab:5000/lucent-docker:1.2"}],
            "images": [{"image": "postgres:16"}, {"image": "nomad-docker-image:latest"}]}}),
        "agents/sitename-1/journal.txt": "2026-11-03T04:20:00+0000 vmbackup-agent-acme-desk python[1]: "
                                         "mounted admin@nas01.lab.local over qemu+ssh://docker01.lab/system\n",
    }
    redactor = sb.Redactor()
    sb.learn_positions(redactor, files)
    out = "\n".join(redactor.text(t) for t in files.values())
    for leak in ("RockyLinux_9_VMTMPL", "LAB.LOCAL", "lab.local", "helper", "msshare", "pool2", "tank",
                 "Docker-Registry", "docker-registry", "lucent-docker", "nomad-docker-image", "nas01", "acme-desk",
                 "docker01.lab", "registry.lab"):
        assert leak.lower() not in out.lower(), leak
    for word in ("eth0", "postgres:16", "/mnt/", "vmbackup", '"working_dir"', '"image"', "vm.Snapshot.remove",
                 "latest", "rw,soft"):
        assert word in out, f"{word}: not a name, and the bundle's own fields keep their names"
    assert sb.position_leftovers({p: redactor.text(t) for p, t in files.items()}) == []


def test_what_is_not_a_name_stays_and_a_short_word_in_a_path_is_a_word():
    """Hiding "auth" or "data" would hide them in every log message, where the
    analyser's failure classes are made of such words; hiding "com" would rename
    com.vmware.*. A short user or domain is still a name."""
    files = {"report.json": json.dumps({
        "source": "/srv/docker_auth/auth/data", "by": "com.vmware.vim.eam", "user": "{$VMWARE.USERNAME}",
        "host": "mail.example.com", "target": "/var/tmp/#335558026", "path": "D:\\Virtual Hard Disks\\w11.vhdx",
        "mount": "/run/systemd-private-58d0680e-vmbackup-intake.service-NmqZwG"}),
        "resolv.txt": "search hq lab\n"}
    found = sb.positions(files)
    assert ("share", "docker_auth") in found and ("share", "w11") in found
    for kind, value in found:
        assert value not in ("auth", "data", "com", "com.vmware.vim.eam", "{$VMWARE.USERNAME}", "#335558026", "D:",
                             "Virtual Hard Disks") and not value.startswith("systemd-private"), value
    assert ("domain", "hq") in found and ("domain", "lab") in found, "a short domain is a name"
    redactor = sb.Redactor()
    sb.learn_positions(redactor, files)
    assert "com" not in redactor.domains and "example.com" in redactor.domains


def test_a_word_that_is_a_field_of_the_bundle_is_never_a_name():
    """A share named "registry" must not rename the "registry" field of /sites; a map
    keyed by the user's names ("docker-registry", "ACME-KVM") is not a schema."""
    files = {"api-sites.json": json.dumps({"sites": [{"registry": {"ok": True}, "share": "registry"}],
                                           "projects": {"docker-registry": {"share": "x"}}}),
             "config.yaml": "sites:\n  ACME-KVM:\n    host: kvm1\n"}
    found = sb.positions(files)
    assert ("share", "registry") not in found
    redactor = sb.Redactor()
    sb.learn_positions(redactor, files)
    redactor.add_name("site", "ACME-KVM")
    assert '"registry"' in redactor.text(files["api-sites.json"])


def test_review_lists_what_sits_in_a_name_position_unhidden(tmp_path):
    config, files, redactor = collected(tmp_path)
    folder, _key = sb.prepare(files, redactor, tmp_path / "support")
    assert "What sits where a name goes and is not a placeholder" in (folder / "REVIEW.txt").read_text()


def test_a_home_directory_in_free_text_is_its_users_name():
    """A malware finding in a notification's subject named /home/<user>/Maildir
    (2026-11-03): free text, but a home directory has a position of its own."""
    text = json.dumps({"subject": "INFECTED (malware found: /home/acmeweb/Maildir/cur/1, "
                                  "C:\\Users\\jdoe\\Downloads\\a.exe, /Users/kim/x)"})
    found = sb.positions({"notifications.json": text})
    assert {("user", "acmeweb"), ("user", "jdoe"), ("user", "kim")} <= set(found)


def test_a_malware_findings_files_are_the_guests_names():
    text = json.dumps({"subject": "INFECTED (malware found: 2 file(s): /home/acme/homes/itpro/Maildir/cur/1, "
                                  "/srv/www/shopname/public_html/x.php)"})
    found = sb.positions({"notifications.json": text})
    assert {("file", "itpro"), ("file", "shopname"), ("user", "acme")} <= set(found)
    assert not [v for _k, v in found if v.lower() in ("maildir", "cur", "public_html", "www")]


def test_a_short_name_in_a_shares_own_position_is_a_name_and_a_kept_word_is_shown():
    """The NAS pool "media" went out as written: a short lower-case word counted
    as safe, and the reviewer was not shown it (2026-11-03)."""
    files = {"host-facts.json": json.dumps({"mounts": [
        {"target": "/mnt/lab", "source": "nas.example.net:/mnt/media/vmbackup", "fstype": "nfs4"},
        {"target": "/var/lib/docker/volumes/auth/_data", "source": "/dev/sda1", "fstype": "xfs"}]}),
        "report.json": json.dumps({"share": "home", "dataset": "tank/data", "path": "/srv/acme/auth/x.log"}),
        "journal.txt": "2026-11-03T04:20:00+0000 agent mount[1]: mounting nas.example.net:/mnt/media/vmbackup\n"}
    found = set(sb.positions(files))
    for name in ("media", "lab", "home", "tank", "data"):
        assert any(v == name for _k, v in found), name
    assert not any(v in ("mnt", "vmbackup", "var", "lib", "docker", "volumes", "auth") for _k, v in found)
    kept = sb.position_kept(files)
    assert "path: acme" in kept, "a short word kept from a path field is listed, called a path"
    assert "share: lab" not in kept, "a value hidden as a name elsewhere is not also kept"
    assert not [k for k in kept if k.endswith((": var", ": lib", ": mnt"))], "the filesystem's own folders are not"


def test_a_kept_word_says_which_position_it_sat_in_and_a_placeholder_is_no_word():
    """REVIEW.txt of 20261104T143134Z called path fields "share:", and listed the
    redactor's own <email> as a word kept (2026-11-04)."""
    files = {"report.json": json.dumps({"share": "repository", "working_dir": "/srv/acme/x",
                                        "path": "/var/log/journal/0123abcd/<email>"})}
    kept = sb.position_kept(files)
    assert "share: repository" in kept and "path: acme" in kept
    assert "share: acme" not in kept and not [k for k in kept if k.endswith(": email")], kept
    assert not [v for _k, v in sb.positions(files) if v == "email"]


def test_review_lists_what_was_kept_as_words(tmp_path):
    config, files, redactor = collected(tmp_path)
    folder, _key = sb.prepare(files, redactor, tmp_path / "support")
    assert "Kept as words, though they sit where a name goes" in (folder / "REVIEW.txt").read_text()
