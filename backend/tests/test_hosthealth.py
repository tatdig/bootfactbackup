"""The agent machine's own health in its report (TODO P11, vmbackup.hosthealth)."""

from __future__ import annotations

from pathlib import Path

import pytest

from vmbackup import hosthealth
from vmbackup.config import load_config
from vmbackup.db import Database
from vmbackup.health import site_problems, sites_state, sites_summary

REPO = Path(__file__).resolve().parents[2]
GIB = 1 << 30


def machine(**overrides):
    block = {"version": 1,
             "filesystems": [{"path": "/", "total_bytes": 20 * GIB, "free_bytes": 12 * GIB},
                             {"path": "/boot", "total_bytes": GIB, "free_bytes": GIB // 2}],
             "memory": {"total_bytes": 4 * GIB, "available_bytes": 3 * GIB,
                        "swap_total_bytes": 0, "swap_free_bytes": 0},
             "load": [0.1, 0.1, 0.1], "cpus": 2, "uptime_seconds": 86400,
             "failed_units": [], "clock_synced": True, "reboot_required": False}
    block.update(overrides)
    return block


# --- the agent half -----------------------------------------------------------


def test_collect_reads_proc_and_never_raises(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "meminfo").write_text("MemTotal:  4000 kB\nMemAvailable:  1000 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n")
    (proc / "loadavg").write_text("0.50 0.40 0.30 1/200 12345\n")
    (proc / "uptime").write_text("1234.56 999.0\n")
    monkeypatch.setattr(hosthealth, "_failed_units", lambda: ["vmbackup-jobs.service"])
    monkeypatch.setattr(hosthealth, "_clock_synced", lambda: True)
    block = hosthealth.collect(proc=proc, reboot_flag=tmp_path / "reboot-required")
    assert block["memory"]["total_bytes"] == 4000 * 1024 and block["memory"]["available_bytes"] == 1000 * 1024
    assert block["load"] == [0.5, 0.4, 0.3] and block["uptime_seconds"] == 1234
    assert block["failed_units"] == ["vmbackup-jobs.service"] and block["reboot_required"] is False
    assert block["filesystems"][0]["path"] == "/"
    # nothing readable: still a block, never an exception
    assert hosthealth.collect(proc=tmp_path / "absent")["version"] == 1


def test_one_filesystem_is_listed_once():
    paths = [fs["path"] for fs in hosthealth._filesystems()]
    assert paths[0] == "/" and len(paths) == len(set(paths))


# --- the manager's verdict ----------------------------------------------------


def test_a_well_machine_has_no_problem_and_its_figures():
    verdict = hosthealth.assess(machine())
    assert verdict["checked"] and verdict["problem"] == ""
    assert verdict["fs_free_percent"] == 50.0 and verdict["mem_available_percent"] == 75.0


def test_an_agent_that_does_not_say_is_not_checked_rather_than_fine():
    verdict = hosthealth.assess(None)
    assert verdict == {"checked": False, "problem": "", "fs_free_percent": -1.0,
                       "mem_available_percent": -1.0, "uptime_seconds": -1, "reboot_required": False}


@pytest.mark.parametrize("overrides, words", [
    ({"filesystems": [{"path": "/", "total_bytes": 20 * GIB, "free_bytes": GIB}]}, "/ has 1.0 GiB free"),
    ({"memory": {"total_bytes": 4 * GIB, "available_bytes": GIB // 10}}, "of memory is available"),
    ({"failed_units": ["vmbackup-scrub.service", "ssh.service"]}, "failed unit(s): vmbackup-scrub.service, ssh.service"),
    ({"clock_synced": False}, "clock is not synchronised"),
])
def test_each_problem_is_named(overrides, words):
    verdict = hosthealth.assess(machine(**overrides))
    assert words in verdict["problem"]


def test_a_small_boot_half_empty_is_not_a_problem():
    verdict = hosthealth.assess(machine(filesystems=[{"path": "/boot", "total_bytes": GIB, "free_bytes": GIB // 2}]))
    assert verdict["problem"] == ""


def test_an_unsynchronised_clock_just_after_boot_is_given_time():
    assert hosthealth.assess(machine(clock_synced=False, uptime_seconds=60))["problem"] == ""
    assert hosthealth.assess(machine(clock_synced=None))["problem"] == "", "unknown is not a fault"


def test_reboot_required_is_recorded_not_an_alarm():
    verdict = hosthealth.assess(machine(reboot_required=True))
    assert verdict["reboot_required"] is True and verdict["problem"] == ""


# --- where it is wired in -----------------------------------------------------


@pytest.fixture()
def config(config_path):
    config_path.write_text(config_path.read_text() + """
sites:
  ACME-PVE:
    host: 192.0.2.7
    user: admin
  ACME-DOCKER:
    host: 192.0.2.8
    user: backupagent
""")
    return load_config(str(config_path))


@pytest.fixture()
def database(config):
    db = Database(config.api.database)
    try:
        yield db
    finally:
        db.close()


def test_a_machine_problem_is_a_site_problem_and_a_monitoring_number(config, database):
    database.record_site_report("ACME-PVE", {"site": "ACME-PVE", "generated_utc": "2026-10-21T03:00:00Z",
                                           "host": machine(failed_units=["vmbackup-jobs.service"])})
    database.record_site_report("ACME-DOCKER", {"site": "ACME-DOCKER", "generated_utc": "2026-10-21T03:00:00Z"})
    state = sites_state(database, configured=set(config.sites), config=config)
    by_name = {s["name"]: s for s in state["sites"]}
    assert by_name["ACME-PVE"]["host_bad"] == 1 and "vmbackup-jobs.service" in by_name["ACME-PVE"]["host_problem"]
    assert by_name["ACME-DOCKER"]["host_bad"] == 0 and by_name["ACME-DOCKER"]["host_checked"] is False
    assert by_name["ACME-DOCKER"]["host_fs_free_percent"] == -1.0
    assert sites_summary(state)["sites_host_bad"] == 1
    kinds = {(p["site"], p["kind"]) for p in site_problems(state, today="2026-10-21")}
    assert ("ACME-PVE", "host") in kinds and ("ACME-DOCKER", "host") not in kinds


def test_the_agent_reports_its_machine():
    intake = (REPO / "deploy/agent/site-intake.py").read_text()
    assert '"host": site_host(),' in intake and "hosthealth.collect()" in intake


def test_zabbix_has_the_machine_items_and_trigger():
    template = (REPO / "deploy/monitoring/zabbix_template.yaml").read_text()
    assert "$.summary.sites_host_bad" in template
    assert "vmbackup.site.host_bad[{#SITE}])=1" in template
    for field in ("host_problem", "host_fs_free_percent", "host_mem_available_percent"):
        assert f"].{field}.first()" in template
