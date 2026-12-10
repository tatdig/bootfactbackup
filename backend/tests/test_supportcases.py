"""Support cases (vmbackup.supportcases, P32): one names key per case on the manager,
so support's answers read back in the user's own names, and a case deleted with
everything it holds."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from vmbackup import supportbundle as sb
from vmbackup import supportcases as sc

from test_supportbundle import SECRET, FakeDatabase, a_config, fake_run  # noqa: F401 - shared fixtures
from test_supportbundle import seal_key  # noqa: F401 - autouse: bundles sealed to a throwaway key


def bundle(tmp_path, store, *, seed=None, extra_vm=None, when="20261029T120000Z"):
    """A bundle prepared into the store, optionally from a case's key."""
    config = a_config(tmp_path)
    database = FakeDatabase()
    if extra_vm:
        report = json.loads(database.sites[0]["payload"])
        report["vms_detail"].append({"name": extra_vm})
        database.sites[0]["payload"] = json.dumps(report)
    files, redactor, _ = sb.collect(
        config, database, run=fake_run, api=lambda c, p: json.dumps({"path": p, "vm": "a1-test"}),
        doctor=lambda path: "doctor: ok for ACME-KVM", seed=seed)
    stamp = datetime.strptime(when, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    return sb.store_prepare(store, files, redactor, now=stamp), redactor, config


def test_a_key_seeds_a_redactor_that_keeps_every_placeholder_and_numbers_after_them():
    redactor = sb.Redactor.from_key({"a1-test": "vmname-3", "ACME-KVM": "sitename-1",
                                     "nas.corp.example": "hostname-2", "203.0.113.9": "ipaddr-4"})
    assert redactor.text("a1-test on ACME-KVM at 203.0.113.9") == "vmname-3 on sitename-1 at ipaddr-4"
    redactor.add_name("vm", "payroll")
    assert redactor.names["payroll"] == "vmname-4", "new names come after the case's"
    assert redactor.text("syslog.corp.example") == "hostname-3", "the case's domain is still hidden"
    assert redactor.text("10.0.0.7") == "ipaddr-5"


def test_a_cases_bundles_share_one_key(tmp_path):
    store = tmp_path / "support"
    first, redactor, _ = bundle(tmp_path, store)
    case = sc.open_case(store, "SB-1042", "backups late at the branch")
    sc.add_bundle(store, "SB-1042", first)
    key = sc.case_key(store, "SB-1042")
    assert key["a1-test"] == redactor.names["a1-test"]
    second, again, _ = bundle(tmp_path, store, seed=key, extra_vm="payroll", when="20261029T130000Z")
    assert again.names["a1-test"] == key["a1-test"], "vmname-N is the same machine in every bundle of the case"
    sc.add_bundle(store, "SB-1042", second)
    assert set(sc.read_case(store, "SB-1042")["bundles"]) == {first, second}
    assert "payroll" in sc.case_key(store, "SB-1042")
    assert case["closed_utc"] == ""


def test_a_bundle_prepared_on_its_own_is_refused_when_its_names_clash(tmp_path):
    store = tmp_path / "support"
    sc.open_case(store, "SB-7")
    (store / "cases" / "SB-7" / "names.txt").write_text("vmname-1     payroll\n")
    loose, _, _ = bundle(tmp_path, store)
    with pytest.raises(sc.CaseError, match="prepare it from the case"):
        sc.add_bundle(store, "SB-7", loose)


def test_a_reply_reads_back_in_real_names_whole_placeholders_only(tmp_path):
    key = {"a1-test": "vmname-1", "payroll": "vmname-12", "ACME-KVM": "sitename-1"}
    text, unknown = sc.translate("vmname-1 and vmname-12 on sitename-1; vmname-1-restored; vmname-99 too;"
                                 " not myvmname-1 or vmname-1x", key)
    assert text == ("a1-test and payroll on ACME-KVM; a1-test-restored; vmname-99 too;"
                    " not myvmname-1 or vmname-1x")
    assert unknown == ["vmname-99"], "a placeholder the key does not hold is named, never guessed"


def test_replies_are_kept_as_received_and_shown_both_ways(tmp_path):
    store = tmp_path / "support"
    first, redactor, _ = bundle(tmp_path, store)
    sc.open_case(store, "SB-9")
    sc.add_bundle(store, "SB-9", first)
    vm = redactor.names["a1-test"]
    entry = sc.add_reply(store, "SB-9", f"{vm} needs a full: <script>x</script>")
    shown = sc.read_reply(store, "SB-9", entry["id"])
    assert shown["received"].startswith(vm) and shown["translated"].startswith("a1-test needs a full")
    assert "<script>" in shown["translated"], "kept as text; escaping is the page's job"
    with pytest.raises(sc.CaseError):
        sc.add_reply(store, "SB-9", "   ")


def test_what_the_user_writes_back_is_redacted_with_the_cases_key(tmp_path):
    store = tmp_path / "support"
    first, redactor, config = bundle(tmp_path, store)
    sc.open_case(store, "SB-11")
    sc.add_bundle(store, "SB-11", first)
    out = sc.outgoing(store, "SB-11", f"a1-test still fails at 203.0.113.36, token {SECRET}, from 10.9.8.7", config)
    assert "a1-test" not in out["text"] and SECRET not in out["text"] and "10.9.8.7" not in out["text"]
    assert redactor.names["a1-test"] in out["text"]
    learned = sc.case_key(store, "SB-11")
    assert "10.9.8.7" in learned and out["new_names"] == 1, "a new address joins the key, so the answer reads back"


def test_a_cases_bundles_stay_through_the_rotation_and_go_only_with_the_case(tmp_path):
    store = tmp_path / "support"
    kept, _, _ = bundle(tmp_path, store, when="20261029T100000Z")
    sc.open_case(store, "SB-3")
    sc.add_bundle(store, "SB-3", kept)
    sc.add_reply(store, "SB-3", "noted")
    for hour in range(11, 11 + sb.STORE_KEEP + 1):
        bundle(tmp_path, store, when=f"20261029T{hour:02d}0000Z")
    listed = {b["id"]: b for b in sb.store_list(store)}
    assert kept in listed and listed[kept]["case"] == "SB-3", "a case's bundle is not rotated out"
    with pytest.raises(sb.StoreError, match="delete the case"):
        sb.store_delete(store, kept)
    gone = sc.delete_case(store, "SB-3")
    assert gone == {"number": "SB-3", "bundles": 1, "replies": 1}
    assert not (store / kept).exists() and not sb.key_file(store / kept).exists()
    assert not (store / "cases" / "SB-3").exists()
    with pytest.raises(sc.CaseError):
        sc.read_case(store, "SB-3")


def test_case_numbers_are_plain_and_unique(tmp_path):
    store = tmp_path / "support"
    sc.open_case(store, "SB-1")
    with pytest.raises(sc.CaseError, match="already exists"):
        sc.open_case(store, "SB-1")
    for bad in ("", "../etc", "a b", "x" * 41):
        with pytest.raises(sc.CaseError):
            sc.open_case(store, bad)
    closed = sc.close_case(store, "SB-1")
    assert closed["closed_utc"] and sc.close_case(store, "SB-1", reopen=True)["closed_utc"] == ""


def test_the_api_opens_a_case_prepares_from_its_key_reads_replies_and_deletes_it(config_path, token, tmp_path,
                                                                                 monkeypatch):
    from fastapi.testclient import TestClient

    import vmbackup.api as api_module

    store = tmp_path / "support"
    monkeypatch.setattr(sb, "STORE", str(store))
    seeds = []

    offered = []

    def fake_collect(config, database, *, days, seed=None, keep_names=False, problem="", learning=False):
        seeds.append(dict(seed or {}))
        offered.append(learning)
        r = sb.Redactor.from_key(seed) if seed else sb.Redactor()
        r.add_name("vm", "a1-test")
        r.add_name("vm", "payroll" if seed else "a1-test")
        files = {"manager/notes.txt": r.text("a1-test and payroll"),
                 "manifest.json": json.dumps({"created_utc": "2026-10-29T12:00:00Z", "days": days,
                                              "names": "replaced"}) + "\n"}
        return files, r, []

    monkeypatch.setattr(sb, "collect", fake_collect)
    stamps = iter(["20261029T120000Z", "20261029T120001Z"])
    monkeypatch.setattr(sb, "default_name", lambda now=None: f"bootfact-support-{next(stamps)}")
    app = api_module.create_app(str(config_path))
    with TestClient(app) as client:
        client.headers.update({"X-API-Token": token})
        assert client.post("/api/v1/support-cases", json={"number": "SB-1", "title": "late"}).status_code == 200
        assert client.post("/api/v1/support-cases", json={"number": "SB-1"}).status_code == 400
        first = client.post("/api/v1/support-cases/SB-1/bundles", json={"days": 2}).json()["id"]
        second = client.post("/api/v1/support-cases/SB-1/bundles", json={"learning": True}).json()["id"]
        assert offered == [False, True], "a case's next bundle can be offered as learning material"
        assert seeds[1] == {"a1-test": "vmname-1"}, "the second bundle starts from the case's key"
        case = client.get("/api/v1/support-cases/SB-1").json()
        assert case["bundles"] == [first, second] and case["names"] == 2
        assert [b["id"] for b in case["bundle_rows"]] == [first, second]
        reply = client.post("/api/v1/support-cases/SB-1/replies", json={"text": "vmname-2 is fine"}).json()
        shown = client.get(f"/api/v1/support-cases/SB-1/replies/{reply['id']}").json()
        assert shown["translated"] == "payroll is fine" and shown["received"] == "vmname-2 is fine"
        out = client.post("/api/v1/support-cases/SB-1/outgoing", json={"text": "payroll again"}).json()
        assert out["text"] == "vmname-2 again"
        added = client.post("/api/v1/support-cases/SB-1/keys", json={"text": "vmname-1  webshop\n"}).json()
        assert added["names"] == 1 and added["label"] == "the host bundle"
        assert client.post("/api/v1/support-cases/SB-1/keys", json={"text": "nothing"}).status_code == 400
        assert client.post(f"/api/v1/support-bundles/{first}/delete").status_code == 404, "the case's"
        assert client.post("/api/v1/support-cases/SB-1/close", json={}).json()["closed_utc"]
        assert client.get("/api/v1/support-cases/SB-404").status_code == 404
        assert client.post("/api/v1/support-cases/SB-1/delete").json()["bundles"] == 2
        assert client.get("/api/v1/support-cases").json()["cases"] == []
        assert client.get("/api/v1/support-bundles").json()["bundles"] == []


def test_the_command_line_opens_reads_writes_and_deletes_a_case(tmp_path, monkeypatch, capsys):
    from vmbackup import cli

    store = tmp_path / "support"
    monkeypatch.setattr(sb, "STORE", str(store))
    first, redactor, config = bundle(tmp_path, store)
    monkeypatch.setattr(cli, "_load", lambda args: config)  # the configuration whose secrets `write` removes
    assert cli.main(["--config", config.path, "support-case", "open", "SB-5", "--title", "late"]) == 0
    sc.add_bundle(store, "SB-5", first)
    vm = redactor.names["a1-test"]
    (tmp_path / "answer.txt").write_text(f"Please restart {vm} and vmname-77.\n")
    assert cli.main(["--config", config.path, "support-case", "reply", "SB-5", str(tmp_path / "answer.txt")]) == 0
    said = capsys.readouterr().out
    assert "Please restart a1-test and vmname-77." in said and "left as written: vmname-77" in said
    assert cli.main(["--config", config.path, "support-case", "read", "SB-5", "1", "--received"]) == 0
    assert f"restart {vm}" in capsys.readouterr().out
    (tmp_path / "mine.txt").write_text("a1-test restarted, still failing\n")
    assert cli.main(["--config", config.path, "support-case", "write", "SB-5", str(tmp_path / "mine.txt")]) == 0
    assert capsys.readouterr().out == f"{vm} restarted, still failing\n"
    assert cli.main(["--config", config.path, "support-case", "list"]) == 0
    assert "SB-5" in capsys.readouterr().out
    assert cli.main(["--config", config.path, "support-case", "delete", "SB-5", "--yes"]) == 0
    assert "1 bundle(s) and 1 reply(ies)" in capsys.readouterr().out
    assert cli.main(["--config", config.path, "support-case", "show", "SB-5"]) == 1


def test_a_host_bundles_key_is_kept_apart_and_both_names_shown_where_they_differ(tmp_path):
    """A KVM host's own bundle, made before the manager was up, numbers its names
    from 1 too - so its key is kept beside the case's, and a reply never silently
    picks one machine over the other."""
    store = tmp_path / "support"
    first, redactor, _ = bundle(tmp_path, store)
    sc.open_case(store, "SB-20")
    sc.add_bundle(store, "SB-20", first)
    vm = redactor.names["a1-test"]                       # vmname-1 in the case
    host = f"# key\n{vm}     webshop\nvmname-40    payroll\nhostname-9   kvmhost01\n"
    added = sc.add_key(store, "SB-20", host)
    assert added["names"] == 3
    text, unknown = sc.translate(f"{vm}, vmname-40 and vmname-41", sc.case_key(store, "SB-20"),
                                 sc.other_keys(store, "SB-20"))
    assert text == "a1-test [or webshop, in the host bundle], payroll [in the host bundle] and vmname-41"
    assert unknown == ["vmname-41"]
    entry = sc.add_reply(store, "SB-20", "vmname-40 is fine")
    assert sc.read_reply(store, "SB-20", entry["id"])["translated"] == "payroll [in the host bundle] is fine"
    with pytest.raises(sc.CaseError, match="not a names key"):
        sc.add_key(store, "SB-20", "hello")
    assert sc.delete_case(store, "SB-20")["bundles"] == 1
    assert not (store / "cases" / "SB-20").exists()
