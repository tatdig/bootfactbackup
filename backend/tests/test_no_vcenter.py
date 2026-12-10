"""A manager with no vCenter (the KVM release, 2026-10-22).

Its config has no ``vsphere`` section: it manages other sites only. It must load,
start, refuse anything that would reach vSphere with a sentence, and never say
"could not check" about a vCenter it doesn't have.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from vmbackup.config import load_config
from vmbackup.db import Database
from vmbackup.errors import VmbackupError


@pytest.fixture
def no_vcenter_config(config_path: Path) -> Path:
    text = config_path.read_text(encoding="utf-8")
    without = re.sub(r"\nvsphere:\n(?:  .*\n)+", "\n", text)
    assert "vsphere:" not in without
    path = config_path.with_name("no-vcenter.yaml")
    path.write_text(without, encoding="utf-8")
    return path


def test_a_config_without_vsphere_loads_as_not_configured(no_vcenter_config):
    config = load_config(str(no_vcenter_config))
    assert config.vsphere.configured is False and config.vsphere.host == ""


def test_a_config_with_vsphere_is_still_configured(config_path):
    assert load_config(str(config_path)).vsphere.configured is True


def test_a_vsphere_session_is_refused_in_words(no_vcenter_config):
    VmwareSession = pytest.importorskip("vmbackup.vsphere").VmwareSession

    with pytest.raises(VmbackupError, match="no vCenter or ESXi host is configured"):
        VmwareSession(load_config(str(no_vcenter_config))).connect()


def test_no_vcenter_is_not_could_not_check(no_vcenter_config, workspace):
    from vmbackup.notify import render_digest
    from vmbackup.snapaudit import old_snapshot_state

    config = load_config(str(no_vcenter_config))
    database = Database(str(workspace / "vmbackup.db"))
    state = old_snapshot_state(config, database)
    assert state["checked"] is True and state["vcenter_configured"] is False
    subject, body, worrying = render_digest(config, database)
    assert "vCenter" not in body, body


def test_the_manager_starts_without_reaching_for_vsphere(no_vcenter_config, token, monkeypatch):
    import vmbackup.api as api_module
    from vmbackup.snapaudit import SnapshotAuditor

    started = []
    monkeypatch.setattr(SnapshotAuditor, "start", lambda self: started.append(True))
    app = api_module.create_app(str(no_vcenter_config))
    with TestClient(app) as client:
        client.headers.update({"X-API-Token": token})
        health = client.get("/api/v1/health")
        assert health.status_code == 200 and health.json()["vsphere_configured"] is False
        assert client.get("/api/v1/sites").status_code == 200
    assert started == [], "no vCenter: the hourly snapshot scan is not started"
