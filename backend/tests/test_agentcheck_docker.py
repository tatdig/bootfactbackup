"""A Docker site's restore checks on the agent's own timer (vmbackup.agentcheck_docker).

Found 2026-11-29: a Docker project was checked only when the manager sent a check by
hand or renewed an existing proof, so ACME-DOCKER's projects whose proved runs had aged
out were never checked again. Each tick now checks every project whose newest run has
no verdict, and leaves alone one with nothing to judge.
"""

from __future__ import annotations

import json
import types
from pathlib import Path

from tests.test_dockerrestore import a_run
from vmbackup import agentcheck_docker, dockerrestore, sitekinds

EXIT = {"passed": 0, "failed": 1, "inconclusive": 2, "not_run": 3}


class Core:
    EXIT = EXIT
    DEFAULT_ROOT = "/nonexistent"

    def __init__(self):
        self.said, self.locked = [], 0

    def log(self, message):
        self.said.append(message)

    def use_package(self, _path):
        pass

    def acquire_lock(self, root, wait):
        self.locked += 1
        return types.SimpleNamespace(close=lambda: None)

    def report_if_due(self, lock, root, wait):
        return lock

    def report_settled(self, settled):
        codes = [code for _vm, code in settled]
        for worst in (EXIT["failed"], EXIT["not_run"], EXIT["inconclusive"]):
            if worst in codes:
                return worst
        return EXIT["passed"]


def checkable(root: Path, project: str, health: str = "healthy") -> Path:
    run_dir = a_run(root, project=project)
    manifest = json.loads((run_dir / "manifest.json").read_text())
    manifest["containers"] = [{"name": f"{project}-db-1", "service": "db", "state": "running", "health": health}]
    (run_dir / "manifest.json").write_text(json.dumps(manifest))
    return run_dir


def tick(tmp_path, monkeypatch, outcome="passed"):
    core = Core()
    agentcheck_docker.bind(core)
    checked = []

    def check(project, params, **kw):
        checked.append((project, params, kw.get("checks")))
        return {"state": "success" if outcome == "passed" else "failed", "detail": f"boot check {outcome}",
                "metrics": {"status": outcome}}

    monkeypatch.setattr(dockerrestore, "check_docker", check)
    args = types.SimpleNamespace(package_path="", root=str(tmp_path), vm="", if_needed=True, wait_lock=0, timeout=None)
    site = {"hypervisor": "docker", "docker": {"projects": {"web": {"check": {"db": "pg_isready"}}}}}
    return agentcheck_docker.run_docker(args, site), checked, core


def test_each_unproved_project_with_a_health_check_is_checked(tmp_path, monkeypatch):
    checkable(tmp_path, "portainer")
    checkable(tmp_path, "nohealth", health="")
    proved = checkable(tmp_path, "gitlab")
    (proved / "bootcheck.json").write_text(json.dumps({"status": "passed", "state": "done",
                                                       "finished_utc": "2026-11-29T05:00:00Z"}))
    code, checked, core = tick(tmp_path, monkeypatch)
    assert code == EXIT["passed"]
    assert [c[0] for c in checked] == ["portainer"], "proved and uncheckable projects are left alone"
    assert core.locked == 1


def test_a_site_check_counts_as_a_health_check_and_is_passed_on(tmp_path, monkeypatch):
    checkable(tmp_path, "web", health="")
    _code, checked, _core = tick(tmp_path, monkeypatch)
    assert checked == [("web", {"vm": "web"}, {"db": "pg_isready"})]


def test_a_project_that_did_not_come_up_fails_the_unit_and_a_refusal_is_not_run(tmp_path, monkeypatch):
    checkable(tmp_path, "portainer")
    assert tick(tmp_path, monkeypatch, outcome="failed")[0] == EXIT["failed"]
    assert tick(tmp_path, monkeypatch, outcome="refused")[0] == EXIT["not_run"]
    code, checked, _core = tick(tmp_path, monkeypatch, outcome="skipped")
    assert code == EXIT["passed"] and checked


def test_nothing_to_check_takes_no_lock(tmp_path, monkeypatch):
    checkable(tmp_path, "nohealth", health="")
    code, checked, core = tick(tmp_path, monkeypatch)
    assert code == EXIT["passed"] and not checked and core.locked == 0 and "nothing to check" in core.said


def test_the_docker_kind_has_its_timer_and_the_agent_installs_it():
    assert sitekinds.BY_NAME["docker"].check == "vmbackup.agentcheck_docker"
    repo = Path(__file__).resolve().parents[2]
    install = (repo / "deploy/docker/install-agent.sh").read_text()
    assert "site-bootcheck.py /usr/local/bin/vmbackup-site-bootcheck.py" in install
    assert "vmbackup-bootcheck.timer" in install and "vmbackup-bootcheck.service" in install
    assert "deploy/agent/site-bootcheck.py" in (repo / "deploy/docker/build-bundle.sh").read_text()
    unit = (repo / "deploy/docker/vmbackup-bootcheck.service").read_text()
    assert "--all --if-needed" in unit and "RestrictSUIDSGID" not in unit.replace("No RestrictSUIDSGID", "")
    removal = (repo / "deploy/docker/remove-agent.sh").read_text()
    assert removal.count("vmbackup-bootcheck") >= 3
