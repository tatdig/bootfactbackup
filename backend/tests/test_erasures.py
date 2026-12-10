"""The erasure register (TODO 4b, 2026-10-22): a request is recorded without
personal data, says when the data is gone from each layer of copies, and a
restore that could bring it back says so."""

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_api import API, site_client  # noqa: F401 - site_client is a fixture
from vmbackup import erasures
from vmbackup.db import Database
from vmbackup.errors import BadRequestError

NOW = datetime(2026, 10, 22, 12, 0, tzinfo=timezone.utc)


def a_config(tmp_path: Path, extra: str = ""):
    path = tmp_path / "config.yaml"
    path.write_text("offsite:\n  bucket: b\n  sites: [ACME-VMWARE]\n" + extra)
    return SimpleNamespace(path=str(path), sites={"ACME-VMWARE": object(), "ACME-DOCKER": object()})


def a_report(db: Database, site: str, vms: dict) -> None:
    db.record_site_report(site, {"site": site, "generated_utc": "2026-10-22T11:00:00Z", "vms": len(vms),
                                 "runs": len(vms), "last_error": "",
                                 "vms_detail": [{"name": n, "runs": 3, "oldest_utc": o,
                                                 "newest_utc": "2026-10-22T04:00:00Z"} for n, o in vms.items()]})


@pytest.fixture
def db(tmp_path):
    return Database(str(tmp_path / "m.db"))


GOOD = {"reference": "DSR-2026-014", "erased": "2026-10-15",
        "machines": [{"site": "ACME-VMWARE", "vm": "mail01.lab_"}]}


@pytest.mark.parametrize("change, said", [
    ({"reference": ""}, "reference"),
    ({"reference": "x" * 81}, "reference"),
    ({"erased": "15/10/2026"}, "look like"),
    ({"erased": "2026-11-30"}, "future"),
    ({"machines": []}, "machines"),
    ({"machines": [{"site": "NOWHERE", "vm": "a"}]}, "not a site"),
    ({"machines": [{"site": "ACME-VMWARE", "vm": ""}]}, "its name"),
    ({"note": "n" * 501}, "note"),
])
def test_a_bad_request_is_refused_in_words(change, said):
    with pytest.raises(BadRequestError, match=said):
        erasures.check(dict(GOOD, **change), known_sites=["ACME-VMWARE"], today=NOW)


def test_a_machine_named_twice_is_kept_once():
    twice = dict(GOOD, machines=GOOD["machines"] * 2)
    assert len(erasures.check(twice, known_sites=["ACME-VMWARE"], today=NOW)["machines"]) == 1


def test_while_older_backups_are_held_the_date_is_an_estimate_and_restores_warn(db, tmp_path):
    a_report(db, "ACME-VMWARE", {"mail01.lab_": "2026-10-08T04:00:00Z"})
    erasures.add(db, GOOD, known_sites=["ACME-VMWARE"], actor="alice", now=NOW)
    (request,) = erasures.register(a_config(tmp_path), db, now=NOW)["requests"]
    (machine,) = request["machines"]
    onsite = machine["layers"]["onsite"]
    # Reaches back 14 days today, so backups from before 10-15 go by about 10-29.
    assert onsite["state"] == "held" and onsite["clear_by"] == "2026-10-29" and onsite["estimate"]
    assert machine["layers"]["nas_snapshots"]["clear_by"] == "2026-11-12"
    assert machine["layers"]["offsite"]["clear_by"] == "2026-11-20", "erased + the bucket's 36 days"
    assert "archive" not in machine["layers"]
    assert request["gone_by"] == "2026-11-20" and request["estimate"]
    assert erasures.restore_warnings(a_config(tmp_path), db, "ACME-VMWARE", "mail01.lab_", now=NOW) == [
        {"id": request["id"], "reference": "DSR-2026-014", "erased_utc": "2026-10-15"}]
    assert erasures.restore_warnings(a_config(tmp_path), db, "ACME-VMWARE", "w11", now=NOW) == []


def test_once_every_held_backup_is_newer_the_site_is_clear_and_restores_do_not_warn(db, tmp_path):
    a_report(db, "ACME-VMWARE", {"mail01.lab_": "2026-10-16T04:00:00Z"})
    erasures.add(db, GOOD, known_sites=["ACME-VMWARE"], now=NOW)
    (machine,) = erasures.register(a_config(tmp_path), db, now=NOW)["requests"][0]["machines"]
    assert machine["layers"]["onsite"]["state"] == "clear" and not machine["layers"]["onsite"]["estimate"]
    assert not machine["restore_warning"]


def test_the_archive_counts_where_the_site_has_one(db, tmp_path):
    a_report(db, "ACME-VMWARE", {"mail01.lab_": "2026-10-16T04:00:00Z"})
    erasures.add(db, GOOD, known_sites=["ACME-VMWARE"], now=NOW)
    config = a_config(tmp_path, "  archive:\n    bucket: archive\n")
    (machine,) = erasures.register(config, db, now=NOW)["requests"][0]["machines"]
    assert machine["layers"]["archive"]["clear_by"] == "2027-11-25", "erased + 400 days locked + 6"
    assert machine["gone_by"] == "2027-11-25"


def test_a_site_without_offsite_has_no_offsite_layer(db, tmp_path):
    a_report(db, "ACME-DOCKER", {"gitlab": "2026-10-20T04:00:00Z"})
    erasures.add(db, dict(GOOD, machines=[{"site": "ACME-DOCKER", "vm": "gitlab"}]),
                 known_sites=["ACME-DOCKER"], now=NOW)
    (machine,) = erasures.register(a_config(tmp_path), db, now=NOW)["requests"][0]["machines"]
    assert set(machine["layers"]) == {"onsite", "nas_snapshots"}


def test_the_api_records_lists_warns_and_deletes(site_client):
    client, _ = site_client
    made = client.post(f"{API}/erasures", json=dict(GOOD, machines=[{"site": "ACME-DESK", "vm": "vm1"}],
                                                    actor="alice"))
    assert made.status_code == 200, made.text
    listed = client.get(f"{API}/erasures").json()
    assert [r["reference"] for r in listed["requests"]] == ["DSR-2026-014"]
    assert listed["requests"][0]["created_by"] == "alice"
    assert listed["requests"][0]["machines"][0]["layers"]["onsite"]["state"] == "none held"
    assert client.get(f"{API}/erasures/warnings", params={"site": "ACME-DESK", "vm": "vm1"}).json() == {"warnings": []}
    refused = client.post(f"{API}/erasures", json=dict(GOOD, machines=[{"site": "NOWHERE", "vm": "a"}]))
    assert refused.status_code == 400 and "not a site" in refused.text
    assert client.post(f"{API}/erasures/{made.json()['id']}/delete").status_code == 200
    assert client.post(f"{API}/erasures/999/delete").status_code == 404
    assert client.get(f"{API}/erasures").json()["requests"] == []
