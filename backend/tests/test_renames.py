"""A VM renamed on its hypervisor is recognised from the site's own report."""

import json

from vmbackup.health import site_problems, site_renames


def report(held, listed, error=""):
    return json.dumps({
        "vms_detail": [{"name": n, "vm_id": i, "folder": f or n} for n, i, f in held],
        "inventory": {"vms": [{"name": n, "id": i} for n, i in listed], "error": error},
    })


def test_a_held_vm_listed_under_a_new_name_is_renamed():
    payload = report([("w11", "vm-6005", None), ("dc-kvm.lab_", "vm-1062", None)],
                     [("w11-office", "vm-6005"), ("dc-kvm.lab_", "vm-1062")])
    assert site_renames(payload) == [{"old": "w11", "new": "w11-office", "id": "vm-6005",
                                      "folder": "w11", "new_held": False}]


def test_hyperv_and_libvirt_ids_work_the_same_way():
    hyperv = report([("linux-hv01", "8a5d0555-dfe9", None)], [("linux", "8a5d0555-dfe9")])
    libvirt = report([("a1-test", "cf2b0c3a", "a1-test")], [("a1-prod", "cf2b0c3a")])
    assert [r["new"] for r in site_renames(hyperv)] == ["linux"]
    assert [r["new"] for r in site_renames(libvirt)] == ["a1-prod"]


def test_a_deleted_vm_is_not_a_rename():
    assert site_renames(report([("w11", "vm-6005", None)], [("other", "vm-7000")])) == []


def test_a_vm_recreated_under_the_same_name_is_not_a_rename():
    # The old ID is gone, a new VM carries the name: same name present, so nothing.
    payload = report([("w11", "vm-6005", None)], [("w11", "vm-9000"), ("w11-old", "vm-6005")])
    assert site_renames(payload) == []


def test_names_used_as_ids_never_match():
    # Docker projects, Windows computers, a libvirt agent older than its UUIDs.
    docker = report([("portainer", "portainer", None)], [("portainer2", "portainer2")])
    old_libvirt = report([("a1-test", "cf2b0c3a", None)], [("a1-prod", "a1-prod")])
    assert site_renames(docker) == [] and site_renames(old_libvirt) == []


def test_a_listing_that_failed_or_is_absent_says_nothing():
    failed = report([("w11", "vm-6005", None)], [("w11-office", "vm-6005")], error="timeout")
    absent = json.dumps({"vms_detail": [{"name": "w11", "vm_id": "vm-6005"}]})
    assert site_renames(failed) == [] and site_renames(absent) == [] and site_renames("") == []


def test_a_new_name_with_backups_of_its_own_is_flagged():
    payload = report([("w11", "vm-6005", None), ("w11-office", "vm-6005", None)],
                     [("w11-office", "vm-6005")])
    assert site_renames(payload) == [{"old": "w11", "new": "w11-office", "id": "vm-6005",
                                      "folder": "w11", "new_held": True}]


def test_a_rename_is_one_site_problem_a_day_naming_both():
    site = {"name": "ACME-VMWARE", "admitted": True, "watched": True,
            "renamed": [{"old": "w11", "new": "w11-office", "id": "vm-6005",
                         "folder": "w11", "new_held": False}]}
    [problem] = site_problems({"sites": [site]}, today="2026-10-21")
    assert problem["kind"] == "renamed"
    assert "'w11' was renamed to 'w11-office'" in problem["text"]
    assert "not being captured" in problem["text"]
    assert problem["key"] == "2026-10-21:w11>w11-office"


# --- the manager's half: send the job, move the schedule only on success -------

import pytest  # noqa: E402

from test_agent_schedules import (AGENT, API, a_site, agent_client, declare,  # noqa: E402,F401
                                  delivered)
from vmbackup.dispatch import record_results  # noqa: E402
from vmbackup.protocol import RESULT, envelope  # noqa: E402
from vmbackup.util import utcnow_iso  # noqa: E402


def renamed_report(app, kinds=("capture", "rename"), new_held=False):
    """ACME-VMWARE reports 'w11' held under vm-6005, which vCenter now calls 'w11-office'."""
    declare(app, list(kinds))
    database = app.state.context.require_database()
    row = database.get_site(AGENT)
    report = json.loads(row["payload"])
    report["vms_detail"] = [{"name": "w11", "vm_id": "vm-6005", "folder": "w11"}] + (
        [{"name": "w11-office", "vm_id": "vm-6005", "folder": "w11-office"}] if new_held else [])
    report["inventory"] = {"vms": [{"name": "w11-office", "id": "vm-6005"}], "error": ""}
    database.record_site_report(AGENT, report)
    return database


def result_for(job, state="success"):
    return envelope(RESULT, {"job": job, "state": state, "evidence": "moved", "detail": "",
                             "finished_utc": utcnow_iso()}, sender=AGENT)


def test_following_sends_a_rename_and_the_schedule_moves_only_when_it_succeeds(
        agent_client, delivered):
    client, app = agent_client
    database = renamed_report(app)
    database.upsert_schedule("w11", {"time_of_day": "01:00", "agent": AGENT, "offsite": True})
    database.set_site_retention(AGENT, "w11", keep=3)

    answer = client.post(f"{API}/sites/{AGENT}/renames/follow", json={"old": "w11", "actor": "op"})

    assert answer.status_code == 202, answer.text
    job = delivered[-1]["job"]
    assert job["kind"] == "rename"
    assert job["params"] == {"vm": "w11", "new_name": "w11-office", "vm_id": "vm-6005"}
    # Sent, not done: nothing moves until the agent says the runs moved.
    assert database.get_schedule("w11") is not None

    record_results(database, a_site(), [result_for(job["id"], "failed")])
    assert database.get_schedule("w11") is not None and database.get_schedule("w11-office") is None

    second = client.post(f"{API}/sites/{AGENT}/renames/follow", json={"old": "w11", "actor": "op"})
    record_results(database, a_site(), [result_for(delivered[-1]["job"]["id"])])
    assert second.status_code == 202
    assert database.get_schedule("w11") is None
    moved = database.get_schedule("w11-office")
    assert moved["agent"] == AGENT and int(moved["offsite"]) == 1 and moved["time_of_day"] == "01:00"
    assert database.effective_retention(AGENT, "w11-office")["keep"] == 3


@pytest.mark.parametrize("setup, status, why", [
    ({"kinds": ("capture",)}, 409, "does not follow renames yet"),
    ({"new_held": True}, 409, "already has backups"),
    ({"old": "dc-kvm.lab_"}, 409, "does not show 'dc-kvm.lab_' as renamed"),
    ({"clash": True}, 409, "schedule for 'w11-office' already exists"),
])
def test_a_rename_that_cannot_be_followed_cleanly_sends_nothing(agent_client, delivered,
                                                                setup, status, why):
    client, app = agent_client
    database = renamed_report(app, kinds=setup.get("kinds", ("capture", "rename")),
                              new_held=setup.get("new_held", False))
    if setup.get("clash"):
        database.upsert_schedule("w11-office", {"time_of_day": "01:00", "agent": AGENT})
    answer = client.post(f"{API}/sites/{AGENT}/renames/follow",
                         json={"old": setup.get("old", "w11"), "actor": "op"})
    assert answer.status_code == status and why in answer.text, answer.text
    assert delivered == []


def test_a_followed_rename_is_not_offered_again_until_the_next_report(agent_client, delivered):
    """2026-10-28 (a1-test): the report written before the follow still shows the
    rename, so the page offered to follow it again. A rename job sent after the
    report, and not failed, hides it; a failed one does not."""
    from vmbackup.health import open_renames

    client, app = agent_client
    database = renamed_report(app)
    row = database.get_site(AGENT)
    assert [r["old"] for r in open_renames(database, AGENT, row["payload"], row["last_report_utc"])] == ["w11"]
    first = client.post(f"{API}/sites/{AGENT}/renames/follow", json={"old": "w11", "actor": "op"})
    assert first.status_code == 202
    assert open_renames(database, AGENT, row["payload"], row["last_report_utc"]) == [], "sent: no longer offered"
    again = client.post(f"{API}/sites/{AGENT}/renames/follow", json={"old": "w11", "actor": "op"})
    assert again.status_code == 409 and "already followed" in again.text and len(delivered) == 1
    record_results(database, a_site(), [result_for(delivered[-1]["job"]["id"], "failed")])
    assert [r["old"] for r in open_renames(database, AGENT, row["payload"], row["last_report_utc"])] == ["w11"], \
        "a failed follow is offered again"
