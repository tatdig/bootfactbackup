"""An agent whose hypervisor shows it no machines while it holds backups
(vmbackup.health.inventory_problem; 2026-11-04: an inventory rebuilt by hand
dropped the vSphere agent's role on the datacenter, and six captures failed one
by one with "VM not found" while every name was right)."""

from __future__ import annotations

from pathlib import Path

import pytest

from vmbackup.config import load_config
from vmbackup.db import Database
from vmbackup.health import inventory_problem, site_problems, sites_state, sites_summary

REPO = Path(__file__).resolve().parents[2]


def listing(*names, error=""):
    return {"vms": [{"name": n, "id": f"vm-{i}", "power_state": "poweredOn"} for i, n in enumerate(names)],
            "error": error, "listed_utc": "2026-11-04T07:10:00Z"}


def test_an_empty_listing_with_backups_held_names_the_likely_cause():
    text = inventory_problem(listing(), 7, "vmware")
    assert "no machines at all" in text and "backups of 7" in text and "role on the datacenter" in text
    assert "datacenter" not in inventory_problem(listing(), 3, "libvirt")
    assert "no machines at all" in inventory_problem(listing(), 3, "libvirt")


def test_a_failed_listing_is_said_with_its_error():
    text = inventory_problem(listing(error="NotFoundError: No datacenter is visible to this account"), 2, "vmware")
    assert text.startswith("could not list its hypervisor's machines:") and "No datacenter" in text


@pytest.mark.parametrize("inventory, held", [
    (listing("w11"), 7),           # some listed: a held one missing is normal (a Windows site's computers)
    (listing(), 0),                # nothing held, nothing to fail
    (None, 7),                     # an agent older than the listing: not checked
])
def test_what_is_not_judged(inventory, held):
    assert inventory_problem(inventory, held, "vmware") == ""


# --- where it is wired in -----------------------------------------------------


@pytest.fixture()
def config(config_path):
    config_path.write_text(config_path.read_text() + """
sites:
  ACME-VMWARE:
    host: 192.0.2.7
    user: admin
  ACME-KVM:
    host: 192.0.2.8
    user: operator
""")
    return load_config(str(config_path))


@pytest.fixture()
def database(config):
    db = Database(config.api.database)
    try:
        yield db
    finally:
        db.close()


def report(site, hypervisor, inventory):
    return {"site": site, "hypervisor": hypervisor, "generated_utc": "2026-11-04T07:10:00Z",
            "vms_detail": [{"name": "w11"}, {"name": "app01"}], "inventory": inventory}


def test_an_empty_listing_is_a_site_problem_and_a_monitoring_number(config, database):
    database.record_site_report("ACME-VMWARE", report("ACME-VMWARE", "vmware", listing()))
    database.record_site_report("ACME-KVM", report("ACME-KVM", "libvirt", listing("w11", "app01")))
    state = sites_state(database, configured=set(config.sites), config=config)
    by_name = {s["name"]: s for s in state["sites"]}
    assert by_name["ACME-VMWARE"]["inventory_bad"] == 1
    assert "backups of 2" in by_name["ACME-VMWARE"]["inventory_problem"]
    assert by_name["ACME-KVM"]["inventory_bad"] == 0 and by_name["ACME-KVM"]["inventory_problem"] == ""
    assert sites_summary(state)["sites_inventory_bad"] == 1
    kinds = {(p["site"], p["kind"]) for p in site_problems(state, today="2026-11-04")}
    assert ("ACME-VMWARE", "inventory") in kinds and ("ACME-KVM", "inventory") not in kinds


def test_a_frozen_site_does_not_alarm(config, database):
    database.record_site_report("ACME-VMWARE", report("ACME-VMWARE", "vmware", listing()))
    database.record_site_lifecycle("ACME-VMWARE", "frozen", by="test", reason="test", utc="2026-11-04T07:00:00Z")
    state = sites_state(database, configured=set(config.sites), config=config)
    site = {s["name"]: s for s in state["sites"]}["ACME-VMWARE"]
    assert site["inventory_bad"] == 0 and site["inventory_problem"] == ""


def test_zabbix_has_the_listing_items_and_trigger():
    template = (REPO / "deploy/monitoring/zabbix_template.yaml").read_text()
    assert "$.summary.sites_inventory_bad" in template
    assert "vmbackup.site.inventory_bad[{#SITE}])=1" in template
    assert "].inventory_problem.first()" in template
