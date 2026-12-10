"""HTTP contract tests.

A fake vSphere session is injected so the API layer can be exercised without a
hypervisor. Everything else — auth, validation, serialisation, error envelopes —
is the real implementation.
"""

from __future__ import annotations

from pathlib import Path
import re
import json
from typing import Optional

import pytest
from fastapi.testclient import TestClient

from vmbackup.errors import NotFoundError
from vmbackup.models import DiskInfo, VmInfo
from vmbackup.util import utcnow_iso

API = "/api/v1"


class FakeDatastore:
    def __init__(self, name: str) -> None:
        self.name = name


class FakeFolder:
    def __init__(self, name: str, children=None) -> None:
        self.name = name
        self.childEntity = list(children or [])


class FakeDatacenter:
    """Enough inventory for destination validation to have something to check."""

    def __init__(self) -> None:
        self.name = "Datacenter"
        self.datastore = [FakeDatastore("lab_storage"), FakeDatastore("lab_storage2")]
        # No subfolders, which is what the real datacenter looks like.
        self.vmFolder = FakeFolder("vm")


class FakeSession:
    """Stands in for VmwareSession; records nothing, answers deterministically."""

    def __init__(self, config, log=None) -> None:
        self.config = config
        # The API records this on the app context for /health to report.
        self.endpoint = None

    def datacenter_object(self, name=None):
        return FakeDatacenter()

    def __enter__(self) -> "FakeSession":
        return self

    def __exit__(self, *exc_info: object) -> bool:
        return False

    def list_vms(self):
        return [self.get_vm_info("w11")]

    def get_vm_info(self, name: str, *, moid: Optional[str] = None) -> VmInfo:
        if name != "w11":
            raise NotFoundError(f"VM not found: {name}")
        # Mirrors the real implementation: a MoRef selects unambiguously, and an
        # unknown one is a 404 rather than a silent fallback to the name.
        if moid is not None and moid not in ("29", "vm-29"):
            raise NotFoundError(f"No VM with MoRef '{moid}' is visible")
        return VmInfo(
            name="w11",
            moid="vm-29",
            power_state="poweredOn",
            guest_os="Microsoft Windows 11 (64-bit)",
            disks=[
                DiskInfo(key="2000", label="Hard disk 1", capacity_bytes=1024, thin=True),
                DiskInfo(key="2001", label="Hard disk 2", capacity_bytes=2048, thin=False),
            ],
        )


@pytest.fixture
def app_client(config_path: Path, token: str, monkeypatch):
    import vmbackup.api as api_module

    monkeypatch.setattr("vmbackup.vcenter.session", FakeSession)

    app = api_module.create_app(str(config_path))
    with TestClient(app) as client:
        client.headers.update({"X-API-Token": token})
        yield client, app


def test_health_is_public(app_client):
    client, _ = app_client
    response = client.get(f"{API}/health", headers={"X-API-Token": ""})

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["config_ok"] is True
    assert body["worker_busy"] is False
    assert body["queue_depth"] == 0


def test_health_reports_degraded_on_broken_config(tmp_path: Path):
    import vmbackup.api as api_module

    app = api_module.create_app(str(tmp_path / "missing.yaml"))
    with TestClient(app) as client:
        response = client.get(f"{API}/health")

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "degraded"
        assert body["config_ok"] is False
        assert body["config_error"]


def test_authenticated_endpoint_requires_a_token(app_client):
    client, _ = app_client
    response = client.get(f"{API}/config", headers={"X-API-Token": "wrong"})

    assert response.status_code == 401
    assert response.json() == {
        "error": {
            "code": "unauthorized",
            "message": "Missing or invalid API token",
            "detail": None,
        }
    }


def test_missing_token_header_is_rejected(app_client):
    client, _ = app_client
    response = client.get(f"{API}/config", headers={"X-API-Token": ""})
    assert response.status_code == 401


def test_authenticated_endpoint_unavailable_when_config_broken(tmp_path: Path):
    import vmbackup.api as api_module

    app = api_module.create_app(str(tmp_path / "missing.yaml"))
    with TestClient(app) as client:
        response = client.get(f"{API}/config", headers={"X-API-Token": "anything"})
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "unavailable"


def test_config_endpoint_hides_secrets(app_client):
    client, _ = app_client
    body = client.get(f"{API}/config").json()

    assert body["endpoint_user"] == "root"
    assert "token" not in repr(body).lower()
    assert "thumbprint" not in repr(body).lower()
    assert "hunter2" not in repr(body)


# ---------------------------------------------------------------------------
# the API document
# ---------------------------------------------------------------------------


def test_openapi_document_is_available(app_client):
    client, _ = app_client
    response = client.get(f"{API}/openapi.json")
    assert response.status_code == 200
    paths = response.json()["paths"]
    for expected in ("/api/v1/health", "/api/v1/dispatches", "/api/v1/sites", "/api/v1/config"):
        assert expected in paths
    # The manager's own job and VM routes are gone.
    for gone in ("/api/v1/vms", "/api/v1/jobs", "/api/v1/restore", "/api/v1/repository"):
        assert gone not in paths


# ---------------------------------------------------------------------------
# a recorded backup, for the storage and growth tests
# ---------------------------------------------------------------------------


def seed_backup(
    app,
    job_id: str,
    *,
    when: str,
    vm: str = "w11",
    backup_type: str = "full",
    image: str = "",
    parent: str = "",
    size: int = 4096,
    changed: int = 0,
) -> str:
    """One recorded backup of one VM, with the timestamp it is judged by.

    ``create_job`` stamps "now", which cannot express an order, so the time is
    written afterwards — the same thing ``db.update_job`` exists for.
    """
    database = app.state.context.require_database()
    path = image or f"/repo/{vm}/{job_id}.raw"
    database.create_job(
        job_id=job_id, vm=vm, moid="vm-29", status="success", verify=True,
        backup_type=backup_type,
    )
    database.update_job(job_id, created_utc=when)
    database.upsert_disk(
        job_id, disk_key="2000", label="Hard disk 1", status="success",
        image=path, size_bytes=size, backup_type=backup_type,
        parent_image=parent or None, changed_bytes=changed or None,
    )
    return path


# ---------------------------------------------------------------------------
# how fast the repository is filling
# ---------------------------------------------------------------------------


def seed_recent_runs(app, count: int = 3):
    """Backups dated the last few days, with real images to measure.

    Dated relative to now because the endpoint averages over a window ending
    today — fixed dates would drift out of the window and start asserting
    nothing.
    """
    from datetime import datetime, timedelta, timezone

    repo = Path(app.state.context.require_config().storage.repository)
    repo.mkdir(parents=True, exist_ok=True)
    today = datetime.now(timezone.utc).date()
    for index in range(count):
        image = repo / f"growth{index}.raw"
        image.write_bytes(b"g" * 16384)
        day = today - timedelta(days=count - index - 1)
        seed_backup(
            app, f"growth{index}", when=f"{day.isoformat()}T06:00:00Z",
            image=str(image), size=16384,
        )
    return repo


def test_the_monitor_payload_carries_the_growth_block(monitor_client):
    client, app = monitor_client
    seed_recent_runs(app)

    monitor = client.get(
        f"{API}/monitor", headers={"X-Monitor-Token": MONITOR_TOKEN}
    ).json()

    assert "growth" in monitor
    block = monitor["growth"]
    # Every field a template item reads has to be present and a number: a
    # JSONPath that finds nothing leaves the item on its previous value.
    for key in (
        "window_days", "days_observed", "added_bytes", "freed_bytes", "net_bytes",
        "bytes_per_day", "free_bytes", "readable", "sufficient", "days_to_full",
    ):
        assert isinstance(block[key], int), f"growth.{key} is not a number"
        assert not isinstance(block[key], bool), f"growth.{key} is a boolean"
    assert isinstance(block["full_by_utc"], str)


# ---------------------------------------------------------------------------
# schedules
# ---------------------------------------------------------------------------


def test_schedules_start_empty(app_client):
    client, _ = app_client

    body = client.get(f"{API}/schedules").json()

    assert body == {"schedules": [], "count": 0}


def test_get_unknown_schedule_is_404(app_client):
    client, _ = app_client
    assert client.get(f"{API}/schedules/w11").status_code == 404


def test_schedule_rejects_an_empty_day_set(app_client):
    client, _ = app_client

    response = client.post(f"{API}/schedules/w11", json={"days": []})

    assert response.status_code == 400


def test_schedule_rejects_an_unknown_weekday(app_client):
    client, _ = app_client

    response = client.post(f"{API}/schedules/w11", json={"days": ["mon", "funday"]})

    assert response.status_code == 400


def test_schedule_rejects_an_unknown_timezone(app_client):
    client, _ = app_client

    response = client.post(f"{API}/schedules/w11", json={"timezone": "Mars/Olympus"})

    assert response.status_code == 400


# ---------------------------------------------------------------------------
# On-disk (allocated) sizes: sparse images store far less than they declare
# ---------------------------------------------------------------------------


def test_allocated_bytes_reports_blocks_not_apparent_size(tmp_path: Path):
    """A sparse image declares its whole capacity but occupies almost nothing."""
    from vmbackup.api import allocated_bytes

    image = tmp_path / "sparse.raw"
    with open(image, "wb") as handle:
        handle.truncate(8 * 1024 ** 3)  # 8 GiB apparent
        handle.seek(1024 * 1024)
        handle.write(b"x" * 4096)

    assert image.stat().st_size == 8 * 1024 ** 3

    measured = allocated_bytes(str(image))

    assert measured is not None
    assert measured < 8 * 1024 ** 2, "should be the allocation, not the capacity"


def test_allocated_bytes_is_none_for_missing_or_unknown_paths(tmp_path: Path):
    from vmbackup.api import allocated_bytes

    assert allocated_bytes(None) is None
    assert allocated_bytes("") is None
    assert allocated_bytes(str(tmp_path / "gone.raw")) is None


# ---------------------------------------------------------------------------
# monitoring
# ---------------------------------------------------------------------------


MONITOR_TOKEN = "monitor-token-abcdef0123456789"


@pytest.fixture
def monitor_client(config_path: Path, token: str, monkeypatch):
    """An app with monitoring switched on, plus a scheduled, backed-up VM."""
    import vmbackup.api as api_module

    # conftest already points monitor_token_file inside the workspace; the
    # endpoint is off until the file exists, which is what this creates.
    monitor_file = config_path.parent / "monitor.token"
    monitor_file.write_text(MONITOR_TOKEN + "\n", encoding="utf-8")

    monkeypatch.setattr("vmbackup.vcenter.session", FakeSession)
    app = api_module.create_app(str(config_path))
    with TestClient(app) as client:
        client.headers.update({"X-API-Token": token})
        yield client, app


SITE_TOKEN = "site-token-0123456789abcdef"


def site_token(name: str) -> str:
    """The token site NAME reports with: its own, derived from the manager's."""
    from vmbackup.sites import site_report_token

    return site_report_token(SITE_TOKEN, name)


@pytest.fixture
def site_client(config_path: Path, token: str, monkeypatch):
    """An app with site reporting switched on (monitor off).

    ``ACME-DESK`` is in the configuration, not merely in the database, because the
    registry's allow-list *is* the configuration: a report from a name this
    appliance does not carry is recorded and shown as pending, with no figures to
    read, which is a different test's subject. ``OLD-SITE`` is configured too, so
    that a test with two sites is a test about two of this manager's agents rather
    than about one agent and one stranger.
    """
    import vmbackup.api as api_module

    (config_path.parent / "sites.token").write_text(SITE_TOKEN + "\n", encoding="utf-8")
    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + (
            "sites:\n"
            '  ACME-DESK:\n    host: "203.0.113.198"\n    user: "admin"\n'
            '  OLD-SITE:\n    host: "203.0.113.199"\n    user: "admin"\n'
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr("vmbackup.vcenter.session", FakeSession)
    app = api_module.create_app(str(config_path))
    with TestClient(app) as client:
        client.headers.update({"X-API-Token": token})
        yield client, app


def a_site_report(**overrides) -> dict:
    report = {
        "site": "ACME-DESK",
        "agent_version": "0.1.1",
        "hypervisor": "hyperv",
        # Stamped now, not a fixed date: a report's age is what decides
        # `active` versus `stale`, so a frozen default turns every test that
        # records one into a time bomb. Tests about staleness pass their own
        # old stamp explicitly.
        "generated_utc": utcnow_iso(),
        "vms": 1,
        "runs": 2,
        "repository": {"stored_bytes": 2007482880, "free_bytes": 1200000000000,
                       "total_bytes": 7900000000000},
        "last_error": "",
    }
    report.update(overrides)
    return report


def test_a_site_report_is_recorded_and_visible(site_client):
    """The site's figures, as the site reported them, with the age of the report.

    This appliance cannot see that repository — it is 300 miles away and not
    mounted here — so the numbers must stay the site's claims and never look
    locally measured.
    """
    client, _ = site_client
    response = client.post(
        f"{API}/sites/ACME-DESK/report",
        json=a_site_report(),
        headers={"X-Site-Token": site_token("ACME-DESK")},
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "recorded"

    listed = client.get(f"{API}/sites").json()
    # Two agents are declared in this fixture's configuration and only one has
    # reported, so the list carries both: the one with figures, and the one that
    # is expected and silent. `reporting` is the count of the ones heard from.
    assert listed["count"] == 2
    assert listed["reporting"] == 1
    site = next(s for s in listed["sites"] if s["name"] == "ACME-DESK")
    assert site["state"] == "active"
    assert site["hypervisor"] == "hyperv"
    assert site["stored_bytes"] == 2007482880
    assert site["free_bytes"] == 1200000000000
    assert site["last_report_age_seconds"] >= 0


def test_the_sites_block_is_in_the_monitoring_payload(monitor_client):
    client, app = monitor_client
    seed_monitor_data(app)
    body = client.get(f"{API}/monitor", headers={"X-Monitor-Token": MONITOR_TOKEN}).json()
    assert "sites" in body
    assert body["sites"]["count"] == 0  # nothing has reported to this app
    assert body["summary"]["sites_reporting"] == 0
    assert body["summary"]["sites_stale"] == 0
    assert body["summary"]["sites_errors"] == 0


def test_a_site_report_needs_the_site_token(site_client):
    """Three tokens, three scopes, and none of them interchangeable."""
    client, app = site_client
    body = a_site_report()

    assert client.post(f"{API}/sites/ACME-DESK/report", json=body).status_code == 401
    # The admin token can do everything else, but not impersonate a site...
    assert client.post(f"{API}/sites/ACME-DESK/report", json=body,
                       headers={"X-API-Token": client.headers["X-API-Token"]}).status_code == 401
    # ...and the site token cannot touch the dispatches. The fixture sets the
    # admin token as a *default* header, so blank it explicitly — otherwise this
    # assertion passes on the admin token and tests nothing.
    assert client.get(
        f"{API}/dispatches", headers={"X-API-Token": "", "X-Site-Token": SITE_TOKEN}
    ).status_code == 401


def test_a_sites_token_reports_for_that_site_only(site_client):
    """Local review of 0.2.2: one token for every site let a site that leaked it
    report for all the others - a dead site shown as backed up."""
    client, _ = site_client
    other = a_site_report(site="OTHER-SITE")
    assert client.post(f"{API}/sites/OTHER-SITE/report", json=other,
                       headers={"X-Site-Token": site_token("ACME-DESK")}).status_code == 401
    assert client.post(f"{API}/sites/OTHER-SITE/report", json=other,
                       headers={"X-Site-Token": SITE_TOKEN}).status_code == 401, "the manager's own is no site's"
    assert client.post(f"{API}/sites/OTHER-SITE/report", json=other,
                       headers={"X-Site-Token": site_token("OTHER-SITE")}).status_code == 200


def test_the_cli_prints_a_sites_report_token(tmp_path, capsys):
    from vmbackup import cli

    (tmp_path / "sites.token").write_text(SITE_TOKEN + "\n", encoding="utf-8")
    config = tmp_path / "config.yaml"
    config.write_text(f'api:\n  site_token_file: "{tmp_path / "sites.token"}"\n'
                      'storage:\n  staging: "/srv/s"\n  repository: "/srv/r"\n', encoding="utf-8")
    assert cli.main(["--config", str(config), "sites", "--report-token", "ACME-DESK"]) == 0
    assert capsys.readouterr().out.strip() == site_token("ACME-DESK")


def test_a_report_naming_another_site_is_refused(site_client):
    client, _ = site_client
    response = client.post(
        f"{API}/sites/ACME-DESK/report",
        json=a_site_report(site="SOMEWHERE-ELSE"),
        headers={"X-Site-Token": site_token("ACME-DESK")},
    )
    assert response.status_code == 400
    assert "SOMEWHERE-ELSE" in response.text


def test_a_silent_site_is_reported_as_stale(site_client):
    """The failure a central view can actually detect: a site that stopped talking."""
    client, app = site_client
    client.post(
        f"{API}/sites/ACME-DESK/report",
        json=a_site_report(generated_utc="2026-09-01T00:00:00Z"),
        headers={"X-Site-Token": site_token("ACME-DESK")},
    )
    site = client.get(f"{API}/sites").json()["sites"][0]
    assert site["stale"] is True
    assert site["last_report_age_seconds"] > 36 * 3600


def test_a_site_reports_whether_its_images_boot(site_client):
    """Storing the bytes and proving they boot are different claims.

    The site makes both; only the second one can be made by the machine holding
    the images. So the tally travels in the report and is shown beside the
    figures, rather than being inferred here from a digest.
    """
    client, _ = site_client
    client.post(
        f"{API}/sites/ACME-DESK/report",
        json=a_site_report(
            bootchecks={"never": 0, "passed": 1, "failed": 1, "inconclusive": 0,
                        "checked": 2, "unproved_newest": 1},
        ),
        headers={"X-Site-Token": site_token("ACME-DESK")},
    )

    listed = client.get(f"{API}/sites").json()
    site = listed["sites"][0]
    assert site["bootchecks"]["passed"] == 1
    assert site["bootchecks"]["failed"] == 1
    assert site["bootchecks"]["unproved_newest"] == 1
    # One number per alarm, so no trigger has to iterate the sites.
    assert listed["bootcheck_failed"] == 1
    assert listed["bootcheck_unproved"] == 1

    from vmbackup.health import sites_summary

    assert sites_summary(listed)["sites_bootcheck_failed"] == 1


def test_a_site_that_never_reports_boot_checks_is_not_shown_as_passing(site_client):
    """An agent older than the feature must read as *unknown*, not as zero.

    Zero would say "every image on that site was checked and all of them boot",
    which is the silent lie: the appliance would be reporting a guarantee on the
    strength of a site that never mentioned it. -1 is the sentinel, and the
    trigger compares > 0, so it cannot fire on it either.
    """
    client, _ = site_client
    client.post(
        f"{API}/sites/ACME-DESK/report",
        json=a_site_report(),
        headers={"X-Site-Token": site_token("ACME-DESK")},
    )

    listed = client.get(f"{API}/sites").json()
    site = listed["sites"][0]
    # Every tally is the sentinel, and there are no verdicts to show — which is
    # the same statement per VM as the tally makes in aggregate.
    assert {k: v for k, v in site["bootchecks"].items() if k != "vms"} == {
        "never": -1, "passed": -1, "failed": -1, "inconclusive": -1,
        "unprovable": -1, "checked": -1, "unproved_newest": -1, "no_known_good": -1,
    }
    assert site["bootchecks"]["vms"] == []
    assert site["bootcheck_failed"] == -1
    assert listed["bootcheck_failed"] == -1, "an unknown must not be summed into a zero"
    assert listed["bootcheck_unproved"] == -1

    from vmbackup.health import sites_summary

    assert sites_summary(listed)["sites_bootcheck_failed"] == -1


def test_a_site_counts_its_machines_with_no_backup_proved_to_boot(site_client):
    """A boot-checking agent says how many of its machines hold no run proved
    to boot - there its retention has nothing to protect. An agent of that kind
    older than the count is unknown, not zero; a kind with no boot checks has
    nothing to lose and counts zero without saying so."""
    from vmbackup.health import sites_summary

    client, _ = site_client
    old = {"never": 0, "passed": 1, "failed": 0, "inconclusive": 0, "checked": 1, "unproved_newest": 0}
    vm = {"name": "linux-hv01", "bootcheck": {"status": "passed"}, "last_known_good": {"run": "r1"}}
    client.post(f"{API}/sites/ACME-DESK/report", json=a_site_report(bootchecks=old, vms_detail=[vm]),
                headers={"X-Site-Token": site_token("ACME-DESK")})
    listed = client.get(f"{API}/sites").json()
    assert listed["sites"][0]["bootcheck_no_known_good"] == -1, "an older boot-checking agent: unknown"
    assert sites_summary(listed)["sites_bootcheck_no_known_good"] == -1
    assert listed["sites"][0]["bootchecks"]["vms"][0]["last_known_good"] == "r1"

    client.post(f"{API}/sites/ACME-DESK/report", json=a_site_report(bootchecks=dict(old, no_known_good=2)),
                headers={"X-Site-Token": site_token("ACME-DESK")})
    listed = client.get(f"{API}/sites").json()
    assert sites_summary(listed)["sites_bootcheck_no_known_good"] == 2

    client.post(f"{API}/sites/ACME-DESK/report", json=a_site_report(hypervisor="docker", bootchecks=old),
                headers={"X-Site-Token": site_token("ACME-DESK")})
    listed = client.get(f"{API}/sites").json()
    assert listed["sites"][0]["bootcheck_no_known_good"] == 0, "no boot checks there: nothing to lose"


def test_one_site_not_reporting_boot_checks_does_not_hide_behind_another(site_client):
    """Two sites, one of them silent about boot checks: the total is unknown."""
    client, _ = site_client
    client.post(
        f"{API}/sites/ACME-DESK/report",
        json=a_site_report(
            bootchecks={"never": 0, "passed": 1, "failed": 0, "inconclusive": 0,
                        "checked": 1, "unproved_newest": 0},
        ),
        headers={"X-Site-Token": site_token("ACME-DESK")},
    )
    client.post(
        f"{API}/sites/OLD-SITE/report",
        json=a_site_report(site="OLD-SITE"),
        headers={"X-Site-Token": site_token("OLD-SITE")},
    )

    listed = client.get(f"{API}/sites").json()
    assert listed["bootcheck_failed"] == -1, (
        "summing one site's clean tally with another's unknown would report a "
        "guarantee the appliance does not have"
    )
    clean = next(site for site in listed["sites"] if site["name"] == "ACME-DESK")
    assert clean["bootcheck_failed"] == 0, "each site still reports its own facts"


def test_a_site_report_with_an_unreadable_tally_is_unknown_not_a_crash(site_client):
    """The report comes from a machine this appliance does not administer.

    A boot-check block it cannot read must be *unknown*: a 500 from /monitor
    would take the whole dashboard down over one site's malformed field, and
    reading it as zero would invent a clean bill of health.
    """
    client, _ = site_client
    client.post(
        f"{API}/sites/ACME-DESK/report",
        json=a_site_report(bootchecks={"passed": "lots", "failed": None}),
        headers={"X-Site-Token": site_token("ACME-DESK")},
    )

    listed = client.get(f"{API}/sites").json()
    assert listed["sites"][0]["bootcheck_failed"] == -1
    assert listed["bootcheck_unproved"] == -1


def test_site_reporting_is_off_without_a_token(config_path, token, monkeypatch):
    """No token file, no endpoint — and it says so rather than 401-ing."""
    import vmbackup.api as api_module

    monkeypatch.setattr("vmbackup.vcenter.session", FakeSession)
    app = api_module.create_app(str(config_path))
    with TestClient(app) as client:
        response = client.post(
            f"{API}/sites/ACME-DESK/report",
            json=a_site_report(),
            headers={"X-Site-Token": site_token("ACME-DESK")},
        )
    assert response.status_code == 503
    assert "not enabled" in response.text


def seed_monitor_data(app):
    database = app.state.context.require_database()
    # The repository blocks of /monitor are sampled off the request path, so a
    # test that changes the store has to say "look again" the way the background
    # thread would.
    app.state.context.repository_sampler.refresh()
    database.create_job(
        job_id="b1", vm="w11", moid="vm-29", status="success",
        verify=True, backup_type="full",
    )
    database.upsert_disk(
        "b1", disk_key="2000", status="success", image="/repo/w11-disk2000.raw",
        size_bytes=1024, backup_type="full", change_id="cid/1",
    )
    database.update_job("b1", finished_utc="2026-09-13T02:00:00Z",
                        vm_config_status="success")
    database.upsert_schedule("w11", {
        "enabled": True, "time_of_day": "02:00",
        "days": "mon,tue,wed,thu,fri,sat,sun", "full_on": "sun",
        "full_every_days": 0, "timezone": "", "disks": "", "verify": True,
    })


def test_monitoring_refuses_the_admin_token(monitor_client):
    """The two tokens must not be interchangeable.

    The API token can start and cancel jobs and begin restores. A monitoring
    system holding it would be able to overwrite VMs.
    """
    client, app = monitor_client
    response = client.get(
        f"{API}/monitor", headers={"X-Monitor-Token": client.headers["X-API-Token"]}
    )
    assert response.status_code == 401


def test_the_admin_endpoints_still_refuse_the_monitor_token(monitor_client):
    client, _ = monitor_client
    response = client.get(
        f"{API}/dispatches", headers={"X-API-Token": MONITOR_TOKEN}
    )
    assert response.status_code == 401
    assert client.post(
        f"{API}/dispatches",
        json={"agent": "ACME-DESK", "kind": "capture"},
        headers={"X-API-Token": MONITOR_TOKEN},
    ).status_code == 401


def test_monitoring_requires_a_token(monitor_client):
    client, _ = monitor_client
    assert client.get(f"{API}/monitor").status_code == 401


def test_monitoring_reports_the_age_of_the_last_endpoint_contact(
    monitor_client, monkeypatch
):
    """`last_contact_age_seconds` must be a number, not always null.

    `note_endpoint` stored a `datetime` in an attribute annotated `Optional[str]`.
    `_age_seconds` calls `stamp.replace("Z", "+00:00")`, which on a datetime
    raises TypeError for a string argument -- and that was swallowed by the same
    `except` that is meant to handle an unparseable timestamp. The rendered
    timestamp looked right, so nothing noticed that the age was always null and
    any alert built on it could never fire.
    """
    from types import SimpleNamespace

    # A session that reached a vCenter, so note_endpoint does real work (the
    # manager's own vSphere session, which only the full build carries).
    endpoint = SimpleNamespace(kind="vcenter", api_type="VirtualCenter", full_name="VMware vCenter Server",
                               version="7.0.3", host="198.51.100.77")
    client, _ = monitor_client
    client.app.state.context.note_endpoint(endpoint)

    body = client.get(
        f"{API}/monitor", headers={"X-Monitor-Token": MONITOR_TOKEN}
    ).json()

    contact = body["endpoint"]
    assert contact["last_contact_utc"], "the contact time should have been recorded"
    assert contact["last_contact_age_seconds"] is not None, (
        "endpoint contact age is null; an alert on it can never fire"
    )
    assert isinstance(contact["last_contact_age_seconds"], int)
    assert contact["last_contact_age_seconds"] >= 0

    # docs/API.md: timestamps are RFC 3339 UTC at second precision, e.g.
    # 2025-09-12T15:14:07Z. A datetime object serialises with microseconds, so
    # these must be strings produced by utcnow_iso(), not datetimes.
    stamp_pattern = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$"
    assert re.match(stamp_pattern, contact["last_contact_utc"]), contact["last_contact_utc"]
    assert re.match(stamp_pattern, body["generated_utc"]), body["generated_utc"]


def test_the_repository_sampler_answers_from_the_warm_sample():
    """A request must not read the share; the thread does that.

    The failure this prevents is not slowness, it is silence: a poll that waits
    on a share a backup is saturating exceeds the monitoring agent's item
    timeout, the *master* item goes unsupported, every dependent item inherits
    that, and an alarm that was open keeps its last value instead of clearing.
    Measured 2026-09-21, a poll that read the share itself took 9.8 s during a
    backup window against a 3 s timeout.
    """
    from vmbackup.api import _RepositorySampler

    builds = []

    def build():
        builds.append(1)
        return {"n": len(builds)}

    sampler = _RepositorySampler(build, ttl_seconds=300, refresh_seconds=240)
    sampler.refresh()                      # what the background thread does

    first, first_age = sampler.snapshot()
    second, second_age = sampler.snapshot()

    assert builds == [1], "a request rebuilt a sample the thread had taken"
    assert first == second == {"n": 1}
    assert first_age >= 0 and second_age >= first_age

    # A cache that has expired with no thread (a stopped thread, or a bad build)
    # is rebuilt on the request path rather than served stale for ever.
    expired = _RepositorySampler(build, ttl_seconds=0, refresh_seconds=240)
    expired.snapshot()
    expired.snapshot()
    assert len(builds) == 3, "an expired sample was never replaced"


def test_monitoring_reports_how_old_its_repository_numbers_are(monitor_client):
    """The sampled blocks say their age, because a cached number is not current."""
    client, app = monitor_client
    seed_monitor_data(app)

    body = client.get(
        f"{API}/monitor", headers={"X-Monitor-Token": MONITOR_TOKEN}
    ).json()

    assert isinstance(body["repository_sample_age_seconds"], int)
    assert body["repository_sample_age_seconds"] >= 0
    # The sampled blocks are still present and shaped as the template expects.
    assert "free_bytes" in body["repository"]
    assert "days_to_full" in body["growth"]
    assert body["reading"]["images"] >= 0
    assert body["held"]["duplicates"]["extra_images"] >= 0
    assert body["summary"]["reading_mapped"] == body["reading"]["mapped"]


def test_monitoring_reports_what_a_backup_alert_needs(monitor_client):
    client, app = monitor_client
    seed_monitor_data(app)

    response = client.get(
        f"{API}/monitor", headers={"X-Monitor-Token": MONITOR_TOKEN}
    )
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["version"]
    assert body["service"]["status"] in ("ok", "degraded")
    assert body["service"]["worker_running"] is True
    assert body["repository"]["path"].endswith("repository")
    assert body["repository"]["free_bytes"] > 0

    w11 = next(vm for vm in body["vms"] if vm["name"] == "w11")
    assert w11["last_status"] == "success"
    assert w11["last_success_utc"] == "2026-09-13T02:00:00Z"
    assert w11["vm_config_status"] == "success"
    assert w11["schedule_enabled"] is True
    assert w11["never_backed_up"] is False
    # A daily schedule may legitimately be silent for 24 hours.
    assert w11["max_gap_seconds"] == 86400


def test_monitoring_sees_a_scheduled_vm_that_was_never_backed_up(monitor_client):
    """The most dangerous state is monitored, expected, and never protected."""
    client, app = monitor_client
    database = app.state.context.require_database()
    database.upsert_schedule("forgotten", {
        "enabled": True, "time_of_day": "02:00", "days": "mon",
        "full_on": "mon", "full_every_days": 0, "timezone": "",
        "disks": "", "verify": True,
    })

    body = client.get(
        f"{API}/monitor", headers={"X-Monitor-Token": MONITOR_TOKEN}
    ).json()

    entry = next(vm for vm in body["vms"] if vm["name"] == "forgotten")
    assert entry["never_backed_up"] is True
    assert entry["last_success_age_seconds"] is None
    assert entry["max_gap_seconds"] == 7 * 86400


def test_monitoring_reports_a_failure_with_its_reason(monitor_client):
    client, app = monitor_client
    database = app.state.context.require_database()
    database.create_job(
        job_id="bad", vm="w12", moid="vm-30", status="failed", verify=True,
    )
    database.update_job("bad", error="Could not reach the datastore")

    body = client.get(
        f"{API}/monitor", headers={"X-Monitor-Token": MONITOR_TOKEN}
    ).json()

    entry = next(vm for vm in body["vms"] if vm["name"] == "w12")
    assert entry["last_status"] == "failed"
    assert "datastore" in entry["last_error"]


def test_monitoring_is_off_when_no_token_file_exists(app_client):
    """Off by default, and it says so rather than pretending to be healthy."""
    client, _ = app_client
    response = client.get(
        f"{API}/monitor", headers={"X-Monitor-Token": MONITOR_TOKEN}
    )
    assert response.status_code == 503
    assert "not enabled" in response.text


def test_an_overdue_vm_is_reported_as_a_number(monitor_client):
    """Triggers must not have to interpret a missing value.

    JSONPath over null leaves a Zabbix item unsupported, which reads as a
    monitoring fault rather than "this VM has no backup". `overdue` is 0 or 1.
    """
    client, app = monitor_client
    database = app.state.context.require_database()
    # A schedule that began a fortnight ago, on a Monday 02:00 slot: its first
    # run is long past, so a VM with no successful backup is genuinely late.
    database.upsert_schedule("w11", {
        "enabled": True, "time_of_day": "02:00", "days": "mon",
        "full_on": "mon", "full_every_days": 0, "timezone": "UTC",
        "disks": "", "verify": True,
        "created_utc": "2026-08-31T02:00:00Z",
    })

    body = client.get(
        f"{API}/monitor", headers={"X-Monitor-Token": MONITOR_TOKEN}
    ).json()
    w11 = next(vm for vm in body["vms"] if vm["name"] == "w11")

    # Scheduled, never successfully backed up, and its chance has long passed.
    assert w11["never_backed_up"] is True
    assert w11["awaiting_first_run"] is False
    assert w11["overdue"] is True
    assert w11["deadline_seconds"] == 7 * 86400 + 6 * 3600
    assert body["summary"]["vms_overdue"] == 1
    assert body["summary"]["vms_never_backed_up"] == 1

    # /protection carries the same verdict, for the dashboard's per-VM badge.
    protection = client.get(f"{API}/protection").json()
    assert next(vm for vm in protection["vms"] if vm["name"] == "w11")["overdue"] is True


def test_a_new_schedule_is_not_overdue_before_its_first_run(monitor_client):
    """A schedule whose next slot has not arrived is not late.

    Alarming immediately teaches the operator that the monitoring cries wolf, and
    the first thing they learn about a brand-new VM is a false alarm.

    The time of day is chosen relative to now rather than hard-coded, and that is
    not tidiness. A daily 02:00 schedule created at 02:19 is *due*: the 02:00 slot
    is 19 minutes old and inside the scheduler's six-hour catch-up window, so the
    scheduler will still fire it — and monitoring agreeing with the scheduler is
    the point. Hard-coding 02:00 made this test pass for eighteen hours a day and
    fail between 02:00 and 08:00 UTC.
    """
    from datetime import datetime, timedelta, timezone

    client, app = monitor_client
    database = app.state.context.require_database()

    # A slot more than the grace window in the past, so the first expected run is
    # genuinely the next one rather than a slot that is still being caught up.
    behind = datetime.now(timezone.utc) - timedelta(hours=8)
    database.upsert_schedule("w11", {
        "enabled": True, "time_of_day": behind.strftime("%H:%M"),
        "days": "mon,tue,wed,thu,fri,sat,sun",
        "full_on": "sun", "full_every_days": 0, "timezone": "UTC",
        "disks": "", "verify": True,
    })

    body = client.get(
        f"{API}/monitor", headers={"X-Monitor-Token": MONITOR_TOKEN}
    ).json()
    w11 = next(vm for vm in body["vms"] if vm["name"] == "w11")

    # The fact is still reported ...
    assert w11["never_backed_up"] is True
    assert w11["scheduled"] is True
    # ... but nothing is alarmed about, because nothing is owed yet.
    assert w11["awaiting_first_run"] is True
    assert w11["overdue"] is False
    assert w11["first_expected_run_utc"] is not None
    assert body["summary"]["vms_overdue"] == 0
    assert body["summary"]["vms_awaiting_first_run"] == 1
    # And the fact is still counted, so it stays visible.
    assert body["summary"]["vms_never_backed_up"] == 1


def test_a_disabled_schedule_is_never_overdue(monitor_client):
    """Silence is expected from a schedule nobody enabled.

    A VM with a *disabled* schedule and no history is not reported at all:
    nothing expects anything of it, so there is nothing to alarm about. That is
    `backup_health`'s existing rule, restated here so a change to it is noticed.
    """
    client, app = monitor_client
    database = app.state.context.require_database()
    database.upsert_schedule("w11", {
        "enabled": False, "time_of_day": "02:00", "days": "mon",
        "full_on": "mon", "full_every_days": 0, "timezone": "UTC",
        "disks": "", "verify": True,
        "created_utc": "2026-08-01T02:00:00Z",
    })

    body = client.get(
        f"{API}/monitor", headers={"X-Monitor-Token": MONITOR_TOKEN}
    ).json()

    assert body["vms"] == []
    assert body["summary"]["vms_overdue"] == 0
    assert body["summary"]["vms_awaiting_first_run"] == 0


def test_a_recent_success_is_not_overdue(monitor_client):
    client, app = monitor_client
    database = app.state.context.require_database()
    database.upsert_schedule("w11", {
        "enabled": True, "time_of_day": "02:00",
        "days": "mon,tue,wed,thu,fri,sat,sun", "full_on": "sun",
        "full_every_days": 0, "timezone": "", "disks": "", "verify": True,
    })
    database.create_job(
        job_id="fresh", vm="w11", moid="vm-29", status="success", verify=True,
    )
    database.upsert_disk(
        "fresh", disk_key="2000", status="success", image="/repo/x.raw",
        size_bytes=1, backup_type="full", change_id="c",
    )
    from vmbackup.util import utcnow_iso
    database.update_job("fresh", finished_utc=utcnow_iso())

    body = client.get(
        f"{API}/monitor", headers={"X-Monitor-Token": MONITOR_TOKEN}
    ).json()
    w11 = next(vm for vm in body["vms"] if vm["name"] == "w11")

    assert w11["last_success_age_seconds"] < 60
    assert w11["overdue"] is False
    assert body["summary"]["vms_overdue"] == 0


def test_an_unscheduled_vm_is_never_overdue(monitor_client):
    """A VM with no schedule is not expected to be backed up, so silence is
    not a fault — only its absence from a schedule is."""
    client, app = monitor_client
    database = app.state.context.require_database()
    database.create_job(
        job_id="old", vm="w13", moid="vm-31", status="success", verify=True,
    )
    database.upsert_disk(
        "old", disk_key="2000", status="success", image="/repo/y.raw",
        size_bytes=1, backup_type="full", change_id="c",
    )
    database.update_job("old", finished_utc="2020-01-01T00:00:00Z")

    body = client.get(
        f"{API}/monitor", headers={"X-Monitor-Token": MONITOR_TOKEN}
    ).json()
    w13 = next(vm for vm in body["vms"] if vm["name"] == "w13")

    assert w13["overdue"] is False
    assert w13["deadline_seconds"] == 0


def test_removals_endpoint_reports_what_was_removed(app_client, tmp_path: Path):
    """A separate path: /repository/{vm} already means the backups of a VM, so
    a name underneath it could belong to a VM."""
    client, _ = app_client
    database = client.app.state.context.require_database()

    image = tmp_path / "gone.raw"
    image.write_bytes(b"payload" * 100)
    database.create_job(job_id="job1", vm="w11", moid="vm-29", status="success",
                        verify=True, backup_type="full")
    database.upsert_disk("job1", disk_key="2000", status="success", image=str(image),
                         size_bytes=image.stat().st_size, backup_type="full")
    database.mark_images_removed(images=[str(image)], reason="retention",
                                 actor="retention")

    body = client.get(f"{API}/removals").json()

    assert body["count"] == 1
    entry = body["removals"][0]
    assert entry["vm"] == "w11"
    assert entry["name"] == "gone.raw"
    assert entry["removed_reason"] == "retention"
    assert entry["removed_utc"]


def test_removals_endpoint_is_empty_by_default(app_client):
    client, _ = app_client
    body = client.get(f"{API}/removals").json()
    assert body == {"removals": [], "count": 0}


# ---------------------------------------------------------------------------
# The integrity scrub on /monitor
# ---------------------------------------------------------------------------


def seed_scrub(app, *, status="ok", problems=0, problem_images=None, started="2026-09-13T03:00:00Z"):
    """Write a finished scrub row straight into the history database."""
    database = app.state.context.require_database()
    scrub_id = database.start_scrub(when=started, actor="schedule")
    counts = {"ok": 3} if not problems else {"ok": 1, "missing": problems}
    database.finish_scrub(
        scrub_id,
        status=status,
        checked=3,
        problems=problems,
        counts=counts,
        problem_images=problem_images or [],
        seconds=12.0,
        when="2026-09-13T03:04:00Z",
    )
    return scrub_id


def test_monitoring_publishes_the_scrub_state(monitor_client):
    client, app = monitor_client
    seed_monitor_data(app)
    seed_scrub(app, status="ok")

    body = client.get(
        f"{API}/monitor", headers={"X-Monitor-Token": MONITOR_TOKEN}
    ).json()

    scrub = body["scrub"]
    assert scrub["status"] == "ok"
    assert scrub["checked"] == 3
    assert scrub["counts"] == {"ok": 3}
    assert scrub["last_finished_utc"] == "2026-09-13T03:04:00Z"
    assert scrub["seconds"] == 12.0
    assert scrub["actor"] == "schedule"


def test_monitoring_reports_the_scrub_counters_as_numbers(monitor_client):
    """Zabbix triggers depend on these; a null would make an item unsupported."""
    client, app = monitor_client
    seed_monitor_data(app)
    seed_scrub(app, status="ok")

    summary = client.get(
        f"{API}/monitor", headers={"X-Monitor-Token": MONITOR_TOKEN}
    ).json()["summary"]

    for key in ("scrub_enabled", "scrub_problems", "scrub_overdue", "scrub_failed"):
        assert key in summary, key
        assert isinstance(summary[key], int), f"{key} is {type(summary[key]).__name__}"


def test_a_scrub_problem_is_counted_and_attributed_to_its_vm(monitor_client):
    client, app = monitor_client
    seed_monitor_data(app)
    seed_scrub(
        app,
        status="problems",
        problems=2,
        problem_images=[
            {"vm": "w11", "disk_key": "2000", "job_id": "b1", "status": "missing",
             "detail": "the image file is not on disk"},
            {"vm": "w11", "disk_key": "2001", "job_id": "b1", "status": "mismatch",
             "detail": "the bytes on disk do not match"},
        ],
    )

    body = client.get(
        f"{API}/monitor", headers={"X-Monitor-Token": MONITOR_TOKEN}
    ).json()

    assert body["summary"]["scrub_problems"] == 2
    assert body["summary"]["vms_scrub_problems"] == 1
    w11 = next(vm for vm in body["vms"] if vm["name"] == "w11")
    assert w11["scrub_problem_images"] == 2


def test_a_clean_scrub_clears_the_per_vm_signal(monitor_client):
    client, app = monitor_client
    seed_monitor_data(app)
    seed_scrub(app, status="ok")

    body = client.get(
        f"{API}/monitor", headers={"X-Monitor-Token": MONITOR_TOKEN}
    ).json()

    w11 = next(vm for vm in body["vms"] if vm["name"] == "w11")
    assert w11["scrub_problem_images"] == 0
    assert body["summary"]["scrub_problems"] == 0


def test_a_failed_scrub_is_not_reported_as_clean(monitor_client):
    """It found no problems because it never looked."""
    client, app = monitor_client
    seed_monitor_data(app)
    database = app.state.context.require_database()
    scrub_id = database.start_scrub(when="2026-09-13T03:00:00Z")
    database.finish_scrub(
        scrub_id,
        status="failed",
        error="OSError: the repository is not mounted",
        when="2026-09-13T03:00:01Z",
    )

    body = client.get(
        f"{API}/monitor", headers={"X-Monitor-Token": MONITOR_TOKEN}
    ).json()

    assert body["scrub"]["status"] == "failed"
    assert body["summary"]["scrub_failed"] == 1
    assert body["summary"]["scrub_problems"] == 0
    # No VM is implicated by a scrub that never ran.
    assert body["summary"]["vms_scrub_problems"] == 0


def test_an_unscheduled_scrub_is_reported_as_never(monitor_client):
    client, app = monitor_client
    seed_monitor_data(app)

    body = client.get(
        f"{API}/monitor", headers={"X-Monitor-Token": MONITOR_TOKEN}
    ).json()

    assert body["scrub"]["status"] == "never"
    assert body["scrub"]["last_started_utc"] is None
    assert body["summary"]["scrub_failed"] == 0


# ---------------------------------------------------------------------------
# Notifications on /monitor
# ---------------------------------------------------------------------------


def seed_notification(app, *, status="sent", transport="webhook", error=None):
    database = app.state.context.require_database()
    identifier = database.enqueue_notification(
        event="job_failed",
        subject_id=f"job-{status}-{transport}",
        transport=transport,
        subject="[Bootfact Backup] backup of w11 FAILED",
        body="it broke",
    )
    if status == "sent":
        database.mark_notification_sent(identifier)
    elif status == "failed":
        database.mark_notification_failed(
            identifier, error=error or "connection refused",
            next_attempt_utc=None, final=True,
        )
    return identifier


def test_monitoring_publishes_the_notification_state(monitor_client):
    client, app = monitor_client
    seed_monitor_data(app)
    seed_notification(app)

    body = client.get(
        f"{API}/monitor", headers={"X-Monitor-Token": MONITOR_TOKEN}
    ).json()

    notifications = body["notifications"]
    assert "enabled" in notifications
    assert isinstance(notifications["transports"], list)
    assert notifications["sent"] == 1
    assert notifications["pending"] == 0
    assert notifications["failed"] == 0
    assert notifications["last_sent_utc"] is not None


def test_monitoring_never_exposes_the_webhook_url(monitor_client):
    """It is as sensitive as the API token when it carries a hook token."""
    client, app = monitor_client
    seed_monitor_data(app)

    body = client.get(
        f"{API}/monitor", headers={"X-Monitor-Token": MONITOR_TOKEN}
    ).json()

    assert "hooks.example.invalid" not in json.dumps(body["notifications"])


def test_monitoring_reports_undeliverable_notifications(monitor_client):
    """The state that must never be silent, because it hides every other alarm."""
    client, app = monitor_client
    seed_monitor_data(app)
    seed_notification(app, status="failed")

    body = client.get(
        f"{API}/monitor", headers={"X-Monitor-Token": MONITOR_TOKEN}
    ).json()

    assert body["notifications"]["failed"] == 1
    assert body["summary"]["notify_failed"] == 1


def test_monitoring_does_not_expose_the_webhook_url_field(monitor_client):
    client, app = monitor_client
    seed_monitor_data(app)

    notifications = client.get(
        f"{API}/monitor", headers={"X-Monitor-Token": MONITOR_TOKEN}
    ).json()["notifications"]

    assert "url" not in notifications


# ---------------------------------------------------------------------------
# storage targets
# ---------------------------------------------------------------------------


def test_storage_reports_the_configured_repository_by_default(app_client):
    client, _ = app_client

    body = client.get(f"{API}/storage").json()

    assert body["target"] is None
    assert body["mode"] is None
    assert body["repository"] == body["default_repository"]
    assert body["problems"] == []


def test_config_reports_both_the_configured_and_the_effective_repository(app_client):
    client, _ = app_client

    body = client.get(f"{API}/config").json()

    assert body["repository"] == body["repository_configured"]


def test_a_path_target_that_is_not_a_mount_point_is_refused(app_client):
    """It would be a directory on the appliance's own disk."""
    client, _ = app_client

    response = client.post(
        f"{API}/storage/target", json={"mode": "path", "path": "/tmp"}
    )

    assert response.status_code == 400
    assert "mount point" in response.text


def test_an_nfs_target_is_recorded_and_becomes_the_repository(app_client, monkeypatch):
    from vmbackup import storage

    client, _ = app_client
    proven = {}
    monkeypatch.setattr(
        storage,
        "apply_target",
        lambda config, target, **kwargs: proven.update(target.as_dict()) or {},
    )

    response = client.post(
        f"{API}/storage/target", json={"mode": "nfs", "uri": "10.0.0.5:/backups"}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["mode"] == "nfs"
    assert body["target"]["server"] == "10.0.0.5"
    assert body["target"]["export"] == "/backups"
    assert body["appliance_mounted"] is True
    assert proven["repository"] == body["repository"]

    configured = client.get(f"{API}/config").json()
    assert configured["repository"] == body["repository"]
    assert configured["repository_configured"] != body["repository"]


def test_clearing_the_target_returns_to_the_configured_repository(app_client, monkeypatch):
    from vmbackup import storage

    client, _ = app_client
    monkeypatch.setattr(storage, "apply_target", lambda config, target, **k: {})

    client.post(f"{API}/storage/target", json={"mode": "nfs", "uri": "10.0.0.5:/b"})
    response = client.post(f"{API}/storage/target/delete")

    assert response.status_code == 200
    body = response.json()
    assert body["target"] is None
    assert body["repository"] == body["default_repository"]
    assert client.get(f"{API}/config").json()["repository"] == body["default_repository"]


def test_an_unknown_storage_field_is_refused(app_client):
    client, _ = app_client

    response = client.post(
        f"{API}/storage/target", json={"mode": "nfs", "uri": "h:/b", "force": True}
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "bad_request"


# ---------------------------------------------------------------------------
# adopting a repository that has been copied to the chosen storage
# ---------------------------------------------------------------------------


def seed_recorded_backup(database, repository: str, old_root: str) -> str:
    """A recorded backup sitting on ``old_root``, copied into ``repository``."""
    label = "20250101T000000Z-aaaa"
    run = Path(old_root) / "w11" / label
    run.mkdir(parents=True, exist_ok=True)
    image = run / f"w11-{label}-disk2000.raw"
    image.write_bytes(b"x" * 4096)

    copied = Path(repository) / "w11" / label
    copied.mkdir(parents=True, exist_ok=True)
    (copied / image.name).write_bytes(b"x" * 4096)

    database.create_job(
        job_id="j-adopt", vm="w11", moid="vm-29", status="success", verify=True
    )
    database.upsert_disk(
        "j-adopt", disk_key="2000", status="success",
        image=str(image), size_bytes=4096,
    )
    return str(image)


def test_adopt_repoints_a_copied_backup(app_client, tmp_path):
    from vmbackup.config import load_config

    client, app = app_client
    config = load_config(str(app.state.context.config.path))
    database = app.state.context.require_database()
    old = seed_recorded_backup(database, config.storage.repository, str(tmp_path / "old"))

    dry = client.post(f"{API}/storage/adopt", json={"dry_run": True}).json()
    assert dry["pending"] == 1
    assert dry["adopted"] == 0
    assert database.get_job("j-adopt")["disks"][0]["image"] == old

    result = client.post(f"{API}/storage/adopt", json={}).json()

    assert result["adopted"] == 1
    assert database.get_job("j-adopt")["disks"][0]["image"].startswith(config.storage.repository)
    assert client.post(f"{API}/storage/adopt", json={}).json()["entries"] == []


def test_adopt_refuses_when_the_copy_is_incomplete(app_client, tmp_path):
    from vmbackup.config import load_config

    client, app = app_client
    config = load_config(str(app.state.context.config.path))
    database = app.state.context.require_database()
    old = seed_recorded_backup(database, config.storage.repository, str(tmp_path / "old"))
    # The file is still on the old storage only.
    for path in Path(config.storage.repository).rglob("*.raw"):
        path.unlink()

    response = client.post(f"{API}/storage/adopt", json={})

    assert response.status_code == 503
    assert "Copy the repository across first" in response.text
    assert database.get_job("j-adopt")["disks"][0]["image"] == old


def test_adopt_waits_for_a_running_job(app_client, tmp_path):
    from vmbackup.config import load_config

    client, app = app_client
    config = load_config(str(app.state.context.config.path))
    database = app.state.context.require_database()
    seed_recorded_backup(database, config.storage.repository, str(tmp_path / "old"))
    database.create_job(job_id="j-busy", vm="w12", moid="vm-30", status="running", verify=True)

    response = client.post(f"{API}/storage/adopt", json={})

    assert response.status_code == 409
    assert "queued or running" in response.text


# ---------------------------------------------------------------------------
# orphan folders on datastores
# ---------------------------------------------------------------------------


# The Cleanup API is the vmware agent's work now: tests/test_vmwarecleanup.py.


# ---------------------------------------------------------------------------
# the appliance's own backup
# ---------------------------------------------------------------------------


def test_the_appliance_endpoint_reports_what_the_card_shows(app_client):
    client, app = app_client

    response = client.get(f"{API}/appliance")

    assert response.status_code == 200
    body = response.json()
    for key in ("enabled", "schedule", "keep", "include_secrets", "destination",
                "count", "newest", "bundles", "last_run", "verdict", "folder",
                "settings_source", "schedule_from_config", "problems"):
        assert key in body, f"{key} is missing from the card payload"
    assert body["count"] == 0 and body["newest"] is None
    assert body["verdict"] == "create", "an empty destination needs no consent"


def test_settings_can_be_changed_and_reset_through_the_api(app_client):
    client, app = app_client

    changed = client.post(
        f"{API}/appliance/settings",
        json={"enabled": True, "time_of_day": "05:15", "keep": 3, "actor": "alice"},
    )
    assert changed.status_code == 200
    assert changed.json()["schedule"] == "05:15 on daily"
    assert changed.json()["source"] == "database"

    # every reader resolves the same settings, so the card and monitoring agree
    status = client.get(f"{API}/appliance").json()
    assert status["schedule"] == "05:15 on daily"
    assert status["keep"] == 3
    assert status["settings_source"] == "database"
    assert status["schedule_from_config"] == "disabled", "the file still says what it says"

    reset = client.post(f"{API}/appliance/settings", json={"reset": True, "actor": "alice"})
    assert reset.status_code == 200
    assert reset.json()["source"] == "config"
    assert client.get(f"{API}/appliance").json()["schedule_from_config"] == "disabled"


def test_an_unusable_time_is_refused_before_it_is_stored(app_client):
    client, app = app_client

    response = client.post(f"{API}/appliance/settings", json={"time_of_day": "25:99"})

    assert response.status_code == 400
    assert "not a time of day" in response.json()["error"]["message"]
    assert app.state.context.require_database().get_setting("appliance.settings") is None


def test_a_manual_backup_is_recorded_like_a_scheduled_one(app_client, monkeypatch):
    client, app = app_client
    import vmbackup.appliance as appliance_module

    monkeypatch.setattr(
        appliance_module,
        "build_bundle",
        lambda config, database, **kw: appliance_module.BuildResult(
            path="/tmp/bundle", bytes=4321, files=9, identity="i",
            appliance="a", manifest={}, pruned=["old"], warnings=[],
        ),
    )

    response = client.post(f"{API}/appliance/backup", json={"actor": "alice"})

    assert response.status_code == 200
    assert response.json()["path"] == "/tmp/bundle" and response.json()["pruned"] == ["old"]
    last = app.state.context.require_database().latest_appliance_backup()
    assert last["status"] == "success" and last["actor"] == "alice"


def test_a_manual_backup_needs_confirmation_when_the_folder_is_not_ours(app_client, monkeypatch):
    """The consent question, end to end: what is in there, and did you mean it."""
    client, app = app_client
    import vmbackup.appliance as appliance_module

    config = app.state.context.require_config()
    root = Path(config.storage.repository) / appliance_module.BUNDLE_DIRNAME
    root.mkdir(parents=True, exist_ok=True)
    (root / "someone-elses-file.txt").write_text("keep me", encoding="utf-8")

    monkeypatch.setattr(appliance_module, "snapshot_web_database",
                        lambda *a, **k: {"dumped": False, "reason": "not in this test"})

    refused = client.post(f"{API}/appliance/backup", json={"confirm": False})
    assert refused.status_code == 409
    assert (root / "someone-elses-file.txt").read_text() == "keep me", "nothing was touched"

    allowed = client.post(f"{API}/appliance/backup", json={"confirm": True, "actor": "alice"})
    assert allowed.status_code == 200
    assert (root / "someone-elses-file.txt").exists(), "foreign content is kept, never cleaned"


# ---------------------------------------------------------------------------
# boot verification
# ---------------------------------------------------------------------------


def test_the_monitor_payload_carries_boot_check_state(monitor_client):
    client, app = monitor_client
    seed_monitor_data(app)
    database = app.state.context.require_database()
    check = database.start_bootcheck(
        vm="w11", at_job="b1", datastore="bkp_Vol", actor="cli"
    )
    database.finish_bootcheck(check, status="failed", evidence="nothing came up")

    monitor = client.get(
        f"{API}/monitor", headers={"X-Monitor-Token": MONITOR_TOKEN}
    ).json()

    block = monitor["bootchecks"]
    # `enabled` is 0 here because this fixture has no bootcheck.datastore, which
    # is itself the honest report: the feature is configured off, so nobody
    # should read the zero counts as "every VM boots".
    assert block["enabled"] == 0
    assert block["datastore"] == ""
    assert block["checked"] == 1
    assert block["failed"] == 1
    assert isinstance(block["last_check_age_seconds"], int)
    # Every count is also a flat number in `summary`, so a trigger never has to
    # iterate and no JSONPath can miss.
    assert monitor["summary"]["bootchecks_checked"] == 1
    assert monitor["summary"]["bootchecks_failed"] == 1
    assert monitor["summary"]["bootchecks_inconclusive"] == 0
    # And the per-VM list carries the newest verdict for the VM.
    assert monitor["bootchecks"]["vms"][0]["name"] == "w11"


def test_the_monitor_payload_carries_the_read_cost(monitor_client, tmp_path):
    """How much of the repository still costs its apparent size.

    On this share the kernel cannot report holes, so an unmapped image is read
    whole. `reading_unmapped` is the number that should fall to zero and the one
    an operator can act on; `reading_data_bytes` is what the reads become once
    every image has a map.
    """
    client, app = monitor_client
    database = app.state.context.require_database()

    image = tmp_path / "repository" / "w11" / "job-x" / "w11-disk2000.raw"
    image.parent.mkdir(parents=True)
    with image.open("wb") as handle:
        handle.truncate(4 * 1024 * 1024)
        handle.write(b"payload" * 100)

    database.create_job(job_id="job-x", vm="w11", moid="vm-29", status="success",
                        verify=True, backup_type="full")
    database.upsert_disk("job-x", disk_key="2000", status="success", image=str(image),
                         size_bytes=4 * 1024 * 1024, backup_type="full")
    from vmbackup import holes

    holes.write_map(image, holes.scan_runs(image))
    # The repository blocks are sampled off the request path; say "look again".
    app.state.context.repository_sampler.refresh()

    monitor = client.get(
        f"{API}/monitor", headers={"X-Monitor-Token": MONITOR_TOKEN}
    ).json()

    reading = monitor["reading"]
    assert reading["images"] == 1
    assert reading["mapped"] == 1
    assert reading["unmapped"] == 0
    assert reading["sources"] == {"recorded": 1}
    assert reading["apparent_bytes"] == 4 * 1024 * 1024
    assert reading["data_bytes"] < reading["apparent_bytes"]
    assert monitor["summary"]["reading_mapped"] == 1
    assert monitor["summary"]["reading_unmapped"] == 0


def test_the_monitor_payload_carries_leftover_restores(monitor_client):
    """A local read, because only a vSphere lookup can settle it.

    `suspects` counts interrupted restores that asked for a new VM and that
    nobody has looked at since — a scan that finds nothing clears them, so it
    cannot become a permanent alarm about a restore that cleaned up after itself.
    """
    client, app = monitor_client
    database = app.state.context.require_database()
    database.create_job(job_id="job-l", vm="ad.lab_test", moid="vm-1", status="running",
                        verify=True, backup_type="full", kind="restore")
    database.save_restore_request(
        "job-l",
        {
            "output_dir": "/tmp/out", "at": None, "disks": None, "verify": True,
            "with_config": True, "datastore": "bkp_Vol", "datastore_dir": None,
            "attach": False, "upload": False, "no_native": False,
            "new_vm": "ad.lab_test", "new_vm_folder": None,
            "new_vm_resource_pool": None, "power_on": False,
        },
    )
    database.update_job("job-l", status="failed", finished_utc="2026-09-21T00:00:00Z")

    monitor = client.get(
        f"{API}/monitor", headers={"X-Monitor-Token": MONITOR_TOKEN}
    ).json()

    block = monitor["leftovers"]
    assert block["suspects"] == 1
    assert block["jobs"][0]["target"] == "ad.lab_test"
    assert block["jobs"][0]["directory"] == "ad.lab_test"
    assert monitor["summary"]["leftovers_suspects"] == 1

    # A scan that finds nothing settles it, and the count goes back to zero.
    database.mark_leftovers_cleared("job-l")
    monitor = client.get(
        f"{API}/monitor", headers={"X-Monitor-Token": MONITOR_TOKEN}
    ).json()
    assert monitor["summary"]["leftovers_suspects"] == 0


def test_the_monitor_payload_carries_what_the_repository_is_holding(monitor_client, tmp_path):
    """E18/E22: a failed run's images, and the same content stored twice.

    Reported from local state, so a poll costs a query and a stat per image and a
    vSphere that is down changes nothing about it.
    """
    client, app = monitor_client
    database = app.state.context.require_database()

    def seed(job, digest, *, status="success"):
        image = tmp_path / "repository" / "w11" / job / "disk2000.raw"
        image.parent.mkdir(parents=True, exist_ok=True)
        with image.open("wb") as handle:
            handle.truncate(8 * 1024 * 1024)
            handle.write(b"payload" * 512)
        database.create_job(job_id=job, vm="w11", moid="vm-29", status="running",
                            verify=True, backup_type="full")
        database.upsert_disk(job, disk_key="2000", status="success", image=str(image),
                             size_bytes=8 * 1024 * 1024, sha256=digest,
                             backup_type="full")
        database.update_job(job, status=status, finished_utc="2026-09-21T00:00:00Z")

    seed("job-a", "same-digest")
    seed("job-b", "same-digest")
    seed("job-failed", "other-digest", status="failed")
    # The repository blocks are sampled off the request path; say "look again".
    app.state.context.repository_sampler.refresh()

    monitor = client.get(
        f"{API}/monitor", headers={"X-Monitor-Token": MONITOR_TOKEN}
    ).json()

    held = monitor["held"]
    assert held["duplicates"]["extra_images"] == 1
    assert held["duplicates"]["wasted_bytes"] > 0
    assert held["failed_runs"]["images"] == 1
    assert held["failed_runs"]["removable_jobs"] == 1
    summary = monitor["summary"]
    assert summary["held_duplicate_groups"] == 1
    assert summary["held_duplicate_bytes"] > 0
    assert summary["held_failed_jobs"] == 1
    assert summary["held_failed_removable_bytes"] > 0


def test_a_site_reports_whether_its_vms_are_kept_on_schedule(site_client):
    """The schedule is the promise; overdue is whether it is being kept.

    A site that holds images but reports no schedule can only be watched for
    silence. With the schedule, the appliance can say a VM is late — which is the
    difference between a directory of images and protection.
    """
    client, _ = site_client
    client.post(
        f"{API}/sites/ACME-DESK/report",
        json=a_site_report(
            schedules={"scheduled": 2, "overdue": 1, "never": 1, "unscheduled": 3,
                       "failed_attempts": 1, "running": 0},
            vms_detail=[
                {"name": "linux-hv01", "schedule": {
                    "scheduled": True, "overdue": True, "never": False,
                    "overdue_seconds": 7200, "last_success_utc": "2026-09-20T01:00:00Z",
                    "next_due_utc": "2026-09-22T23:00:00Z", "time_of_day": "23:00",
                    "days": "mon,tue,wed,thu,fri,sat,sun",
                    "last_attempt_utc": "2026-09-22T11:00:00Z", "last_attempt_ok": 0,
                    "last_attempt_detail": "the host did not confirm the push",
                }},
                {"name": "other", "schedule": {
                    "scheduled": True, "overdue": False, "never": True,
                    "overdue_seconds": -1, "last_success_utc": "",
                    "next_due_utc": "2026-09-22T23:00:00Z", "time_of_day": "23:00",
                    "days": "mon,tue,wed,thu,fri,sat,sun",
                    "last_attempt_utc": "", "last_attempt_ok": -1,
                    "last_attempt_detail": "",
                }},
            ],
        ),
        headers={"X-Site-Token": site_token("ACME-DESK")},
    )

    listed = client.get(f"{API}/sites").json()
    site = listed["sites"][0]
    assert site["schedules"]["overdue"] == 1
    assert site["vms_overdue"] == 1
    assert site["vms_never"] == 1
    assert listed["vms_overdue"] == 1
    assert listed["vms_never"] == 1
    # Only the VMs that are late, named: a count sends an operator to the site's
    # own logs to find out which one.
    assert [v["name"] for v in site["schedules"]["vms"]] == ["linux-hv01", "other"]
    assert site["schedules"]["vms"][0]["overdue_seconds"] == 7200
    assert "did not confirm" in site["schedules"]["vms"][0]["last_attempt_detail"]

    from vmbackup.health import sites_summary

    summary = sites_summary(listed)
    assert summary["sites_vms_overdue"] == 1
    assert summary["sites_vms_never"] == 1


def test_a_site_that_reports_no_schedule_is_unknown_not_up_to_date(site_client):
    """Zero would say "every scheduled VM there is captured on time" — a
    guarantee invented on a site's behalf."""
    client, _ = site_client
    client.post(
        f"{API}/sites/ACME-DESK/report",
        json=a_site_report(),
        headers={"X-Site-Token": site_token("ACME-DESK")},
    )

    listed = client.get(f"{API}/sites").json()
    site = listed["sites"][0]
    assert site["schedules"]["overdue"] == -1
    assert site["vms_overdue"] == -1
    assert listed["vms_overdue"] == -1
    assert site["schedules"]["vms"] == []


# ---------------------------------------------------------------------------
# the job channel, as the UI drives it
# ---------------------------------------------------------------------------


def test_dispatching_from_the_ui_hands_one_job_to_one_agent(site_client, monkeypatch):
    """A 202 means the agent accepted it, not that a document was written."""
    from vmbackup import dispatch as dispatch_module

    client, _ = site_client
    seen = {}

    def fake_deliver(site, message, **kwargs):
        seen["agent"] = site.name
        seen["message"] = message
        return {"accepted": True, "queued_utc": "2026-09-22T23:00:00Z"}

    monkeypatch.setattr(dispatch_module, "deliver", fake_deliver)

    response = client.post(
        f"{API}/dispatches",
        json={"agent": "ACME-DESK", "kind": "verify", "vm": "linux-hv01"},
    )
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["agent"] == "ACME-DESK" and body["state"] == "queued"
    assert seen["agent"] == "ACME-DESK"
    assert seen["message"]["job"]["kind"] == "verify"
    assert seen["message"]["job"]["params"]["vm"] == "linux-hv01"

    listed = client.get(f"{API}/dispatches").json()
    assert listed["count"] == 1
    row = listed["dispatches"][0]
    assert row["state"] == "offered"       # accepted, and recorded as such
    assert row["attempts"] == 1


def test_a_command_shaped_parameter_is_refused_by_name(site_client, monkeypatch):
    """The rule the whole design rests on, reachable through the UI's own door.

    Nothing may turn a typed intent back into a command, and the refusal names the
    field rather than saying "unknown parameter" — because an operator who typed
    `command` needs to be told that jobs are not shells, not that they misspelled
    something.
    """
    from vmbackup import dispatch as dispatch_module

    client, _ = site_client
    called = []
    monkeypatch.setattr(
        dispatch_module, "deliver",
        lambda *a, **k: called.append(a) or {"accepted": True},
    )

    response = client.post(
        f"{API}/dispatches",
        json={"agent": "ACME-DESK", "kind": "verify", "vm": "linux-hv01",
              "params": {"command": "rm -rf /"}},
    )
    assert response.status_code == 400, response.text
    assert "command" in response.text
    assert "never commands" in response.text
    # And nothing reached the network.
    assert called == []
    assert client.get(f"{API}/dispatches").json()["count"] == 0


def test_a_job_for_an_agent_that_is_not_configured_is_refused(site_client):
    client, _ = site_client
    response = client.post(
        f"{API}/dispatches",
        json={"agent": "SOMEWHERE-ELSE", "kind": "verify", "vm": "linux-hv01"},
    )
    assert response.status_code == 400
    assert "no site named" in response.text
    # The message names what *is* configured, so the typo is visible.
    assert "ACME-DESK" in response.text


def test_a_refusal_from_the_agent_is_reported_in_its_own_words(site_client, monkeypatch):
    """ "It did not arrive" and "it arrived and was refused" are different facts."""
    from vmbackup import dispatch as dispatch_module
    from vmbackup.dispatch import DispatchError

    client, _ = site_client
    monkeypatch.setattr(
        dispatch_module, "deliver",
        lambda *a, **k: (_ for _ in ()).throw(
            DispatchError("'ACME-DESK' refused the job: this key may only receive a job")
        ),
    )

    response = client.post(
        f"{API}/dispatches",
        json={"agent": "ACME-DESK", "kind": "verify", "vm": "linux-hv01"},
    )
    assert response.status_code == 400
    assert "refused the job" in response.text
    # It was still recorded — a job that may exist is the safe direction to be
    # wrong in — and it is *queued* with the error, not failed.
    row = client.get(f"{API}/dispatches").json()["dispatches"][0]
    assert row["state"] == "queued"
    assert "refused the job" in row["error"]


def test_collecting_results_folds_them_in_and_names_the_ones_that_failed(
    site_client, monkeypatch
):
    from vmbackup import dispatch as dispatch_module
    from vmbackup.dispatch import DispatchError

    client, _ = site_client

    # A job this appliance really asked for: a result for anything else is
    # counted as unmatched rather than credited, so the test needs a real one.
    monkeypatch.setattr(
        dispatch_module, "deliver",
        lambda *a, **k: {"accepted": True, "queued_utc": "2026-09-22T23:00:00Z"},
    )
    sent = client.post(
        f"{API}/dispatches",
        json={"agent": "ACME-DESK", "kind": "verify", "vm": "linux-hv01"},
    ).json()
    job_id = sent["job"]

    def fake_collect(site, **kwargs):
        if site.name == "OLD-SITE":
            raise DispatchError("'OLD-SITE' did not answer within 45s")
        return [{
            "protocol": 1, "kind": "result", "from": "ACME-DESK",
            "result": {"job": job_id, "state": "success", "evidence": "digest matches"},
        }]

    monkeypatch.setattr(dispatch_module, "collect_results", fake_collect)
    response = client.post(f"{API}/dispatches/collect")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["collected"]["ACME-DESK"]["stored"] == 1
    assert "OLD-SITE" in body["errors"]
    assert "did not answer" in body["errors"]["OLD-SITE"]


# ---------------------------------------------------------------------------
# storage: declared by the operator, in effect at the site
# ---------------------------------------------------------------------------


def a_storage_intent(**overrides) -> dict:
    values = {"nas": "10.0.0.5:/backups", "mount": "/mnt/backup",
              "root": "/mnt/backup/agents/desk", "actor": "operator"}
    values.update(overrides)
    return values


def test_declaring_storage_is_recorded_and_sent_as_a_storage_job(site_client, monkeypatch):
    """The operator's half and the manager's half, in one call.

    The declaration is recorded here and the *site* is asked to make it true: the
    manager cannot see a site's share, so it cannot do the move itself.
    """
    from vmbackup import dispatch as dispatch_module

    client, _ = site_client
    seen = {}

    def fake_deliver(site, message, **kwargs):
        seen["message"] = message
        return {"accepted": True, "queued_utc": "2026-09-23T00:00:00Z"}

    monkeypatch.setattr(dispatch_module, "deliver", fake_deliver)

    response = client.post(f"{API}/sites/ACME-DESK/storage", json=a_storage_intent())
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["declaration"]["state"] == "declared"
    assert body["declaration"]["declared_by"] == "operator"

    job = seen["message"]["job"]
    assert job["kind"] == "storage"
    assert job["params"] == {"nas": "10.0.0.5:/backups", "mount": "/mnt/backup",
                             "root": "/mnt/backup/agents/desk"}
    assert "vm" not in job["params"], "storage is the one kind with no VM"

    view = client.get(f"{API}/sites/ACME-DESK/storage").json()
    assert view["declared"]["mount"] == "/mnt/backup"
    assert view["state"] == "declared"
    # Nothing has reported storage, so the declaration is unconfirmed — which is
    # deliberately not the same answer as "it matches".
    assert view["in_effect"] is None
    assert view["match"] is None
    assert "unconfirmed" in view["note"]


def test_a_declaration_is_compared_with_what_the_site_reports(site_client, monkeypatch):
    """Declared versus in effect, and disagreement is what the screen is for."""
    from vmbackup import dispatch as dispatch_module

    client, _ = site_client
    monkeypatch.setattr(
        dispatch_module, "deliver",
        lambda site, message, **kwargs: {"accepted": True,
                                         "queued_utc": "2026-09-23T00:00:00Z"},
    )
    client.post(
        f"{API}/sites/ACME-DESK/report",
        json=a_site_report(storage={"nas": "10.0.0.5:/backups",
                                    "mount": "/mnt/backup",
                                    "root": "/mnt/backup/agents/desk"}),
        headers={"X-Site-Token": site_token("ACME-DESK")},
    )

    before = client.get(f"{API}/sites/ACME-DESK/storage").json()
    assert before["in_effect"]["root"] == "/mnt/backup/agents/desk"
    assert before["declared"] is None and before["match"] is None

    client.post(f"{API}/sites/ACME-DESK/storage", json=a_storage_intent())
    matched = client.get(f"{API}/sites/ACME-DESK/storage").json()
    assert matched["match"] is True and matched["differs"] == []

    client.post(f"{API}/sites/ACME-DESK/storage",
                json=a_storage_intent(mount="/mnt/other", root="/mnt/other/desk"))
    differs = client.get(f"{API}/sites/ACME-DESK/storage").json()
    assert differs["match"] is False
    assert set(differs["differs"]) == {"mount", "root"}
    assert "somewhere else" in differs["note"]
    # The newest declaration is what is compared; the older one is the history.
    assert [row["mount"] for row in differs["history"]][0] == "/mnt/other"
    assert len(differs["history"]) == 2


def test_a_storage_declaration_that_could_escape_its_mount_is_refused(site_client, monkeypatch):
    """A typed intent stays typed: the manager names a share, never a path."""
    from vmbackup import dispatch as dispatch_module

    client, _ = site_client
    called = []
    monkeypatch.setattr(dispatch_module, "deliver",
                        lambda *args, **kwargs: called.append(args))

    response = client.post(f"{API}/sites/ACME-DESK/storage",
                           json=a_storage_intent(root="/etc"))

    assert response.status_code == 400
    assert "not inside" in response.text
    assert called == [], "nothing is sent for an intent that is not usable"


def test_storage_for_an_unknown_site_is_refused(site_client):
    client, _ = site_client
    response = client.post(f"{API}/sites/NOWHERE/storage", json=a_storage_intent())
    assert response.status_code == 400
    assert "no site named 'NOWHERE'" in response.text


def test_a_storage_job_that_cannot_be_delivered_settles_the_declaration(site_client, monkeypatch):
    """A declaration is never left looking pending because the link was down."""
    from vmbackup import dispatch as dispatch_module

    client, _ = site_client

    def refuse(site, message, **kwargs):
        raise dispatch_module.DispatchError("'ACME-DESK' refused the job: no room")

    monkeypatch.setattr(dispatch_module, "deliver", refuse)

    response = client.post(f"{API}/sites/ACME-DESK/storage", json=a_storage_intent())
    assert response.status_code == 400
    assert "no room" in response.text

    view = client.get(f"{API}/sites/ACME-DESK/storage").json()
    assert view["state"] == "failed"
    assert "no room" in view["detail"]
    assert view["finished_utc"]


def test_the_sites_listing_carries_declared_versus_in_effect(site_client, monkeypatch):
    """One call for the estate: a listing must not issue a request per row."""
    from vmbackup import dispatch as dispatch_module

    client, _ = site_client
    monkeypatch.setattr(
        dispatch_module, "deliver",
        lambda *args, **kwargs: {"accepted": True,
                                 "queued_utc": "2026-09-23T00:00:00Z"},
    )
    client.post(
        f"{API}/sites/ACME-DESK/report",
        json=a_site_report(storage={"nas": "10.0.0.5:/backups",
                                    "mount": "/mnt/backup",
                                    "root": "/mnt/backup/agents/desk"}),
        headers={"X-Site-Token": site_token("ACME-DESK")},
    )
    client.post(f"{API}/sites/ACME-DESK/storage", json=a_storage_intent())

    listed = client.get(f"{API}/sites").json()
    site = next(row for row in listed["sites"] if row["name"] == "ACME-DESK")
    assert site["storage"] == {"nas": "10.0.0.5:/backups", "mount": "/mnt/backup",
                               "root": "/mnt/backup/agents/desk"}
    assert site["storage_status"]["match"] is True

    # A site with nothing declared carries the block too, and it says so rather
    # than looking like agreement.
    other = next(row for row in listed["sites"] if row["name"] == "OLD-SITE")
    assert other["storage_status"]["match"] is None
    assert other["storage_status"]["declared"] is None


def test_protection_answers_the_dashboard_in_one_call(site_client):
    """Per-VM restorability and per-site problems, behind the API token."""
    client, _app = site_client
    response = client.get(f"{API}/protection")
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) >= {"summary", "problems", "vms", "sites", "generated_utc"}
    assert "vms_unrestorable" in body["summary"]
    assert "unrestorable" in body["problems"]
    assert set(body["sites"]) == {"count", "stale", "problems"}
    for vm in body["vms"]:
        assert set(vm) >= {"name", "agent", "restorable", "restore_problem", "restorable_point_utc",
                           "no_restorable_backup", "never_backed_up", "overdue", "awaiting_first_run"}
    # The summary's count has names behind it (support's review, 2026-10-31).
    assert body["summary"]["vms_never_backed_up"] == sum(vm["never_backed_up"] for vm in body["vms"])
    # And so has the overdue count the alarm reads: the dashboard's badge shows these.
    assert body["summary"]["vms_overdue"] == sum(vm["overdue"] for vm in body["vms"])


def test_old_snapshots_are_in_monitor_and_protection(monitor_client):
    """snapshots anybody left, from the last inventory walk."""
    from vmbackup import snapaudit

    client, app = monitor_client
    snapaudit.record_scan(
        app.state.context.database,
        snapshots=[
            {"vm": "solr", "moid": "vm-41", "snapshot": "before-upgrade",
             "created_utc": "2020-01-01T00:00:00Z", "depth": 0},
            {"vm": "tmpl-1", "moid": "vm-101", "snapshot": "vm-template-snapshot",
             "created_utc": "2020-01-01T00:00:00Z", "depth": 0},
        ],
        unreadable=[], scanned=2,
    )
    body = client.get(f"{API}/monitor", headers={"X-Monitor-Token": MONITOR_TOKEN}).json()
    block = body["old_snapshots"]
    assert block["checked"] is True and block["count"] == 1
    assert block["snapshots"][0]["vm"] == "solr"
    assert body["summary"]["old_snapshots"] == 1
    assert body["summary"]["old_snapshots_unchecked"] == 0

    protection = client.get(f"{API}/protection").json()
    assert [s["snapshot"] for s in protection["old_snapshots"]["snapshots"]] == ["before-upgrade"]


def test_protection_needs_the_api_token(app_client):
    client, _app = app_client
    response = client.get(f"{API}/protection", headers={"X-API-Token": "wrong"})
    assert response.status_code == 401


SHA_EDGE = "01d704f26702ff87800736fc9e4e112cf95bb7e68fc63d9406fad6cf384c2313"


def _desk_with_finding(tmp_path, check="microsoft"):
    import json as _json

    out = tmp_path / "desks"
    out.mkdir()
    (out / "ACME-RESTORE.json").write_text(_json.dumps({
        "desk": "ACME-RESTORE", "fetched_utc": "2026-10-09T18:30:00Z", "mounts": {"baremetal": "ACME-WINPC"},
        "summary": {"generated_utc": "2026-10-09T18:30:00Z", "verdicts": [{
            "mount": "baremetal", "vm": "PC-TEST01", "run": "r1", "verdict": "infected", "found": 1,
            "check": "all 1 file(s) signed by Microsoft and unchanged: likely a false positive",
            "files": [{"path": "/C/Windows/System32/Microsoft-Edge-WebView/msedge.dll",
                       "signature": "Win.Packed.Mikey-9859574-0", "check": check, "sha256": SHA_EDGE,
                       "bytes": 299954744, "signer": "Microsoft Corporation"}]}]}}))
    return out


def test_an_administrator_can_allow_only_a_file_a_desk_verified(app_client, tmp_path, monkeypatch):
    import vmbackup.desks as desks_module

    client, _ = app_client
    monkeypatch.setattr(desks_module, "DESKS_DIR", _desk_with_finding(tmp_path))
    found = client.get(f"{API}/scans/findings").json()
    assert found["findings"][0]["site"] == "ACME-WINPC" and found["allowed"] == []

    wrong_size = client.post(f"{API}/scans/allowlist", json={"sha256": SHA_EDGE, "bytes": 1, "actor": "admin"})
    assert wrong_size.status_code == 409, "not the file the desk checked"
    unknown = client.post(f"{API}/scans/allowlist", json={"sha256": "a" * 64, "bytes": 299954744, "actor": "admin"})
    assert unknown.status_code == 409
    nobody = client.post(f"{API}/scans/allowlist", json={"sha256": SHA_EDGE, "bytes": 299954744, "actor": " "})
    assert nobody.status_code == 400

    allowed = client.post(f"{API}/scans/allowlist", json={"sha256": SHA_EDGE.upper(), "bytes": 299954744,
                                                          "actor": "admin", "reason": "Edge WebView, ClamAV FP"})
    assert allowed.status_code == 200, allowed.text
    row = allowed.json()
    assert (row["sha256"], row["site"], row["vm"], row["allowed_by"], row["name"]) == \
        (SHA_EDGE, "ACME-WINPC", "PC-TEST01", "admin", "msedge.dll")
    assert [r["sha256"] for r in client.get(f"{API}/scans/findings").json()["allowed"]] == [SHA_EDGE]

    removed = client.post(f"{API}/scans/allowlist/{SHA_EDGE}/delete", json={"actor": "admin2"})
    assert removed.status_code == 200 and removed.json()["removed_by"] == "admin2"
    assert client.get(f"{API}/scans/findings").json()["allowed"] == []
    assert client.post(f"{API}/scans/allowlist/{SHA_EDGE}/delete", json={"actor": "admin2"}).status_code == 404


def test_a_file_the_check_did_not_clear_cannot_be_allowed(app_client, tmp_path, monkeypatch):
    import vmbackup.desks as desks_module

    client, _ = app_client
    monkeypatch.setattr(desks_module, "DESKS_DIR", _desk_with_finding(tmp_path, check="unsigned"))
    response = client.post(f"{API}/scans/allowlist", json={"sha256": SHA_EDGE, "bytes": 299954744, "actor": "admin"})
    assert response.status_code == 409


def test_desk_access_endpoints_answer_and_refuse_an_unknown_desk(app_client):
    client, _ = app_client
    assert client.get(f"{API}/desks/access").json()["desks"] == []
    missing = client.post(f"{API}/desks/NOPE/access/keys", json={"operator": "anna", "actor": "admin"})
    assert missing.status_code == 404
    assert client.post(f"{API}/desks/NOPE/access/keys", json={"operator": "anna", "actor": "admin",
                                                              "extra": 1}).status_code == 400
    assert client.post(f"{API}/desks/NOPE/access/keys/x/revoke", json={"actor": "admin"}).status_code == 404


def test_log_forwarding_is_read_saved_and_reset_through_the_api(site_client, monkeypatch):
    client, app = site_client
    import vmbackup.api as api_module

    started = []
    monkeypatch.setattr(api_module.shutil, "which", lambda tool: "/usr/bin/systemctl" if tool == "systemctl" else None)
    import subprocess as subprocess_module

    monkeypatch.setattr(subprocess_module, "run", lambda argv, **kw: started.append(argv))

    body = client.get(f"{API}/logging").json()
    assert body["managed"] is False and body["source"] == "config"
    assert [a["name"] for a in body["agents"]] == ["ACME-DESK", "OLD-SITE"]

    refused = client.post(f"{API}/logging/settings",
                          json={"managed": True, "default": {"host": 'x" y', "port": 514, "protocol": "tcp"}})
    assert refused.status_code == 400
    assert app.state.context.require_database().get_setting("log_forwarding") is None

    saved = client.post(f"{API}/logging/settings", json={
        "managed": True, "default": {"host": "syslog.lab", "port": 514, "protocol": "tcp"},
        "sites": {"OLD-SITE": {"host": ""}}, "actor": "alice"})
    assert saved.status_code == 200
    assert saved.json()["default"] == {"host": "syslog.lab", "port": 514, "protocol": "tcp"}
    assert saved.json()["sites"] == {"OLD-SITE": None} and saved.json()["push_started"] is True
    assert started == [["systemctl", "start", "--no-block", "vmbackup-logging.service"]]
    wants = {a["name"]: a["desired"]["forward"] for a in client.get(f"{API}/logging").json()["agents"]}
    assert wants == {"ACME-DESK": {"host": "syslog.lab", "port": 514, "protocol": "tcp"}, "OLD-SITE": None}

    reset = client.post(f"{API}/logging/settings", json={"reset": True})
    assert reset.status_code == 200 and reset.json()["source"] == "config" and reset.json()["managed"] is False




SHA_TOOL = "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"


def test_an_administrator_can_confirm_a_flagged_file_as_the_sites_own(app_client, tmp_path, monkeypatch):
    """A file a desk flagged that is the site's own on purpose (an admin tool antivirus
    dislikes) can be confirmed by exact hash and size, with a reason, and is recorded
    as 'confirmed', not as a Microsoft-verified one."""
    import json as _json

    import vmbackup.desks as desks_module

    client, _ = app_client
    out = tmp_path / "desks"
    out.mkdir()
    (out / "DESK-1.json").write_text(_json.dumps({
        "desk": "DESK-1", "fetched_utc": "2026-10-23T15:00:00Z", "mounts": {"vmware": "SITE-1"},
        "summary": {"verdicts": [{"mount": "vmware", "vm": "build-host", "run": "r1", "verdict": "infected",
                                  "files": [{"path": "/opt/tools/netscan", "signature": "Unix.Tool.Generic-1",
                                             "check": "unverified", "sha256": SHA_TOOL, "bytes": 2429168,
                                             "signer": ""}]}]}}))
    monkeypatch.setattr(desks_module, "DESKS_DIR", out)
    plain = client.post(f"{API}/scans/allowlist", json={"sha256": SHA_TOOL, "bytes": 2429168, "actor": "admin"})
    assert plain.status_code == 409 and "confirm it" in plain.text, "without confirming, the Microsoft rule stands"
    terse = client.post(f"{API}/scans/allowlist", json={"sha256": SHA_TOOL, "bytes": 2429168, "actor": "admin",
                                                        "confirmed": True, "reason": "ours"})
    assert terse.status_code == 400 and "reason" in terse.text
    other = client.post(f"{API}/scans/allowlist", json={"sha256": SHA_TOOL, "bytes": 1, "actor": "admin",
                                                        "confirmed": True, "reason": "our own network scanner"})
    assert other.status_code == 409, "only a file a scan found, by its exact size too"
    unseen = client.post(f"{API}/scans/allowlist", json={"sha256": "b" * 64, "bytes": 2429168, "actor": "admin",
                                                         "confirmed": True, "reason": "our own network scanner"})
    assert unseen.status_code == 409
    ok = client.post(f"{API}/scans/allowlist", json={"sha256": SHA_TOOL, "bytes": 2429168, "actor": "admin",
                                                     "confirmed": True, "reason": "our own network scanner"})
    assert ok.status_code == 200, ok.text
    row = ok.json()
    assert (row["kind"], row["site"], row["vm"], row["name"], row["signer"]) == \
        ("confirmed", "SITE-1", "build-host", "netscan", None)
    allowed = client.get(f"{API}/scans/findings").json()["allowed"]
    assert [(r["sha256"], r["kind"]) for r in allowed] == [(SHA_TOOL, "confirmed")]


def test_a_microsoft_verified_allowance_says_so(app_client, tmp_path, monkeypatch):
    import vmbackup.desks as desks_module

    client, _ = app_client
    monkeypatch.setattr(desks_module, "DESKS_DIR", _desk_with_finding(tmp_path))
    row = client.post(f"{API}/scans/allowlist", json={"sha256": SHA_EDGE, "bytes": 299954744, "actor": "admin",
                                                      "confirmed": True, "reason": "x"}).json()
    assert row["kind"] == "microsoft", "a verified file stays Microsoft's whatever the form said"


def test_start_empty_reaches_the_job_only_when_chosen(site_client, monkeypatch):
    """Review 2026-10-27: starting a site empty on a new share, when its current one
    cannot be read, is a choice - sent with the job only when asked for."""
    from vmbackup import dispatch as dispatch_module

    client, _ = site_client
    seen = {}

    def fake_deliver(site, message, **kwargs):
        seen["message"] = message
        return {"accepted": True, "queued_utc": "2026-09-23T00:00:00Z"}

    monkeypatch.setattr(dispatch_module, "deliver", fake_deliver)
    response = client.post(f"{API}/sites/ACME-DESK/storage", json={**a_storage_intent(), "start_empty": True})
    assert response.status_code == 202, response.text
    assert seen["message"]["job"]["params"]["start_empty"] is True
    assert "start empty" in response.json()["declaration"]["detail"]


def test_the_release_needs_the_token_unlike_health(app_client):
    client, _ = app_client
    assert client.get(f"{API}/release", headers={"X-API-Token": ""}).status_code == 401
    body = client.get(f"{API}/release").json()
    assert set(body) == {"commit", "built_utc", "install", "signed"}
    assert body["install"] in ("kvm", "container", "manager")


def test_each_site_says_whether_it_copies_offsite(config_path: Path, token: str, monkeypatch):
    """The schedule form offers Copy offsite only at a site in offsite.sites (2026-11-12)."""
    import vmbackup.api as api_module

    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + "sites:\n"
          '  ACME-DESK:\n    host: "203.0.113.198"\n    user: "admin"\n'
          '  OLD-SITE:\n    host: "203.0.113.199"\n    user: "admin"\n'
          "offsite:\n  bucket: b\n  sites: [ACME-DESK]\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("vmbackup.vcenter.session", FakeSession)
    with TestClient(api_module.create_app(str(config_path))) as client:
        listed = client.get(f"{API}/sites", headers={"X-API-Token": token}).json()["sites"]
    assert {s["name"]: s["copies_offsite"] for s in listed} == {"ACME-DESK": True, "OLD-SITE": False}
