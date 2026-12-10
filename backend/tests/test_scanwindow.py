"""When a restore desk may scan (vmbackup.scanwindow; the project's design notes, decision 5).

A site's window is the time outside its production hours. Its desk scans once the
night's captures and boot checks are done there - an hour into the window at the
earliest, halfway through it at the latest - and stops when production starts.
The site below is busy 08:00-24:00 in New York: its window is 05:00-13:00 UTC in
November.
"""

import json
from datetime import datetime, timezone

from test_registry import database  # noqa: F401 - the fixture
from vmbackup import scanwindow
from vmbackup.config import DeskConfig
from vmbackup.desks import UNSAID, allowlist_payload

BUSY = {day: "08:00-24:00" for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")}
STORED = {"timezone": "America/New_York", "production": BUSY}


def at(clock):
    return datetime.strptime(f"2026-11-29T{clock}:00Z", "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def payload(*vms):
    """A report whose VMs are (name, newest backup's clock, verdict on it or None)."""
    detail = []
    for name, clock, proved in vms:
        detail.append({"name": name, "newest_utc": f"2026-11-29T{clock}:00Z",
                       "bootcheck": {"status": "passed", "proves_held_image": bool(proved)}})
    return json.dumps({"vms_detail": detail})


def window(clock, *, report="{}", captures=0):
    return scanwindow.site_window("ACME-VMWARE", STORED, payload=report, open_captures=captures, now=at(clock))


def test_the_window_is_the_time_outside_production():
    found = window("06:30")
    assert found["start_utc"] == "2026-11-29T05:00:00Z" and found["end_utc"] == "2026-11-29T13:00:00Z"


def test_ready_once_captures_and_boot_checks_are_done_an_hour_in():
    assert not window("05:40")["ready"], "under an hour into the window"
    assert not window("06:10", captures=2)["ready"]
    waiting = window("06:10", report=payload(("web1", "05:05", False), ("db1", "05:09", True)))
    assert not waiting["ready"] and "web1" in waiting["why"] and "db1" not in waiting["why"]
    done = window("06:40", report=payload(("web1", "05:05", True), ("db1", "05:09", True)))
    assert done["ready"] and "done" in done["why"]


def test_a_vm_not_captured_tonight_or_unprovable_does_not_hold_it_back():
    # A backup from before the window: nothing new tonight for its check to judge.
    report = json.dumps({"vms_detail": [
        {"name": "weekly", "newest_utc": "2026-11-28T05:00:00Z", "bootcheck": {"proves_held_image": False}},
        {"name": "noagent", "newest_utc": "2026-11-29T05:03:00Z",
         "bootcheck": {"status": "unprovable", "proves_held_image": False}}]})
    assert window("06:10", report=report)["ready"]


def test_halfway_through_the_window_it_is_ready_whatever_still_runs():
    late = window("09:00", report=payload(("web1", "05:05", False)), captures=1)
    assert late["ready"] and "halfway" in late["why"]


def test_in_production_it_waits_for_the_next_window():
    found = window("14:00")
    assert not found["ready"] and found["start_utc"] == "2026-11-30T05:00:00Z" and "production until" in found["why"]


def test_no_production_hours_no_window():
    assert scanwindow.site_window("X", None, payload="{}", open_captures=0, now=at("06:00")) is None
    assert scanwindow.desk_window(["X"], {"X": None}) is None


def test_a_desk_of_two_sites_waits_for_both_and_stops_at_the_first_production():
    a = dict(window("06:40"), site="ACME-VMWARE")
    b = {"site": "ACME-DOCKER", "start_utc": "2026-11-29T05:00:00Z", "end_utc": "2026-11-29T12:00:00Z",
         "ready": False, "why": "ACME-DOCKER: 1 capture(s) still queued or running"}
    told = scanwindow.desk_window(["ACME-VMWARE", "ACME-DOCKER"], {"ACME-VMWARE": a, "ACME-DOCKER": b})
    assert told["ready"] is False and told["until_utc"] == "2026-11-29T12:00:00Z" and "ACME-DOCKER" in told["why"]
    told = scanwindow.desk_window(["ACME-VMWARE", "ACME-DOCKER"], {"ACME-VMWARE": a, "ACME-DOCKER": dict(b, ready=True)})
    assert told["ready"] is True and told["sites"] == ["ACME-DOCKER", "ACME-VMWARE"]


def test_for_desks_reads_the_windows_reports_and_open_captures(database):  # noqa: F811
    database.set_site_window("ACME-VMWARE", timezone_name="America/New_York", production=BUSY)
    database.record_dispatch(job_id="j1", agent="ACME-VMWARE", kind="capture", vm="web1",
                             created_utc="2026-11-29T05:00:10Z", payload="{}")
    database.record_dispatch(job_id="j0", agent="ACME-VMWARE", kind="capture", vm="web1",
                             created_utc="2026-11-28T05:00:10Z", payload="{}")
    desks = {"ACME-RESTORE-VMW": DeskConfig(name="ACME-RESTORE-VMW", host="h", user="u", mounts={"vmware": "ACME-VMWARE"}),
             "ACME-RESTORE": DeskConfig(name="ACME-RESTORE", host="h", user="u", mounts={"hyperv": "ACME-HYV"})}
    told = scanwindow.for_desks(desks, database, now=at("06:30"))
    assert told["ACME-RESTORE"] is None, "a site with no production hours sets no window"
    vmw = told["ACME-RESTORE-VMW"]
    assert vmw["ready"] is False and "1 capture(s)" in vmw["why"], "only tonight's open capture counts"
    assert database.open_captures("ACME-VMWARE", "2026-11-29T05:00:00Z") == 1


def test_the_payload_says_a_window_null_or_nothing():
    assert json.loads(allowlist_payload([]))["allowed"] == []
    assert "scan" not in json.loads(allowlist_payload([], UNSAID)), "not worked out: the desk keeps its window"
    assert json.loads(allowlist_payload([], None))["scan"] is None, "no window: the desk's fixed time"
    assert json.loads(allowlist_payload([], {"ready": True}))["scan"] == {"ready": True}


def test_a_scan_cut_off_three_nights_counts_as_incomplete(tmp_path):
    from vmbackup.desks import verdicts_by_site

    record = {"desk": "ACME-RESTORE", "mounts": {"baremetal": "ACME-WINPC"},
              "summary": {"verdicts": [], "unfinished": [
                  {"vm": "big", "run": "/mnt/repo/baremetal/repository/big/r9", "chunks_done": 4, "chunks": 9,
                   "nights": 3},
                  {"vm": "new", "run": "/mnt/repo/baremetal/repository/new/r1", "chunks_done": 1, "chunks": 2,
                   "nights": 1}]}}
    (tmp_path / "ACME-RESTORE.json").write_text(json.dumps(record))
    site = verdicts_by_site(tmp_path)["ACME-WINPC"]
    assert site["incomplete"] == 1 and "big" in site["cut_off"][0] and "4 of 9" in site["cut_off"][0]
    assert all("new" not in line for line in site["cut_off"]), "one night stopped is the window working"
