"""A site's repository filling up is a site problem (health.repository_problem).

Until 2026-11-19 nothing said so: the agent reported its repository's free and
total space, the Agents page showed the free figure, and only the agent machine's
own disks (hosthealth) were judged, while the repository is often an NFS share.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from vmbackup.config import load_config
from vmbackup.db import Database
from vmbackup.health import repository_problem, site_problems, sites_state, sites_summary
from vmbackup.notify import SHORT_SITE_PROBLEMS

REPO = Path(__file__).resolve().parents[2]
GIB = 1 << 30


def test_the_limits():
    assert repository_problem(400 * GIB, 1000 * GIB) == ""
    # Fuller than 90%.
    assert "50.0 GiB free of 1000.0 GiB (5% free)" in repository_problem(50 * GIB, 1000 * GIB)
    # Under 20 GiB free, however small the share.
    assert repository_problem(15 * GIB, 100 * GIB) != ""
    assert repository_problem(25 * GIB, 100 * GIB) == ""


def test_either_limit_can_be_switched_off():
    assert repository_problem(50 * GIB, 1000 * GIB, used_max_percent=0) == ""
    assert repository_problem(15 * GIB, 100 * GIB, free_min_gib=0) == ""
    assert repository_problem(15 * GIB, 100 * GIB, used_max_percent=0, free_min_gib=0) == ""


def test_not_reported_is_not_a_problem():
    # An older agent says nothing (0), one that could not read it says -1.
    assert repository_problem(0, 0) == ""
    assert repository_problem(-1, -1) == ""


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


def report(site, free, total):
    return {"site": site, "generated_utc": "2026-11-19T03:00:00Z",
            "repository": {"stored_bytes": 1, "free_bytes": free, "total_bytes": total}}


def test_a_full_repository_is_a_site_problem_and_a_monitoring_number(config, database):
    database.record_site_report("ACME-PVE", report("ACME-PVE", 30 * GIB, 1000 * GIB))
    database.record_site_report("ACME-DOCKER", report("ACME-DOCKER", 300 * GIB, 1000 * GIB))
    state = sites_state(database, configured=set(config.sites), config=config)
    by_name = {s["name"]: s for s in state["sites"]}
    assert by_name["ACME-PVE"]["repository_bad"] == 1 and "3% free" in by_name["ACME-PVE"]["repository_problem"]
    assert by_name["ACME-DOCKER"]["repository_bad"] == 0 and by_name["ACME-DOCKER"]["repository_problem"] == ""
    assert sites_summary(state)["sites_repository_bad"] == 1
    problems = {(p["site"], p["kind"]): p for p in site_problems(state, today="2026-11-19")}
    assert ("ACME-PVE", "repository") in problems and ("ACME-DOCKER", "repository") not in problems
    # Once a day while it lasts, like the agent machine's own disks.
    assert problems[("ACME-PVE", "repository")]["key"] == "2026-11-19"
    assert "repository" in SHORT_SITE_PROBLEMS


def test_the_limits_are_settings(config_path, database):
    assert "\nnotify:" not in config_path.read_text()
    config_path.write_text(config_path.read_text() + """
notify:
  site_repository_used_max_percent: 98
  site_repository_free_min_gib: 10
sites:
  ACME-PVE:
    host: 192.0.2.7
    user: admin
""")
    config = load_config(str(config_path))
    assert config.notify.site_repository_used_max_percent == 98
    assert config.notify.site_repository_free_min_gib == 10
    database.record_site_report("ACME-PVE", report("ACME-PVE", 30 * GIB, 1000 * GIB))
    state = sites_state(database, configured=set(config.sites), config=config)
    assert state["sites"][0]["repository_bad"] == 0


def test_the_defaults_without_a_notify_section_setting(config):
    assert config.notify.site_repository_used_max_percent == 90
    assert config.notify.site_repository_free_min_gib == 20


def test_zabbix_has_the_repository_items_and_trigger():
    template = (REPO / "deploy/monitoring/zabbix_template.yaml").read_text()
    assert "$.summary.sites_repository_bad" in template
    assert "vmbackup.site.repository_bad[{#SITE}])=1" in template
    assert "].repository_problem.first()" in template
