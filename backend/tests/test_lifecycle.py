"""Freezing a site (vmbackup.lifecycle, decided 2026-10-17).

A frozen site keeps its setup and drops out of everything the manager does with
it: no fetch, no job, no schedule, no alarm. The properties held here:

* **a decision, recorded** - who, when and why, one row per change, the newest in
  force; a reason is required to freeze and the site must be configured;
* **one list for every round** - :func:`lifecycle.watched` is what the rounds act
  on, so a frozen site is out of all of them at once;
* **shown, never alarmed** - its row stays on the Sites page, its per-site alarm
  numbers read clear and it is kept out of every estate total;
* **its machines are not overdue** - a VM whose agent is frozen is not judged
  against its schedule, and its schedule does not fire.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from vmbackup import dispatch as dispatch_module
from vmbackup import lifecycle
from vmbackup.config import SiteConfig, load_config
from vmbackup.db import Database
from vmbackup.errors import BadRequestError, ConflictError, NotFoundError
from vmbackup.health import site_problems, sites_state, vm_health
from vmbackup.protocol import AGENT_FROZEN, agent_accepts_work
from vmbackup.scheduler import Scheduler
from vmbackup.util import utcnow_iso

API = "/api/v1"
SITE = "ACME-PVE"
OTHER = "ACME-DESK"
VM = "vm-10000"
MONDAY_0105 = datetime(2026, 9, 14, 1, 5, tzinfo=timezone.utc)


def a_site(name: str = SITE) -> SiteConfig:
    return SiteConfig(name=name, host="192.0.2.7", user="admin", id_file="/etc/vmbackup/site-fetch.key")


def a_config():
    return SimpleNamespace(sites={SITE: a_site(), OTHER: a_site(OTHER)})


@pytest.fixture
def database(tmp_path: Path) -> Database:
    db = Database(str(tmp_path / "manager.db"))
    try:
        yield db
    finally:
        db.close()


def a_report(site: str, **overrides) -> dict:
    body = {
        "site": site, "agent_version": "0.1.1", "hypervisor": "kvm",
        "generated_utc": utcnow_iso(), "vms": 1, "runs": 1, "last_error": "",
        "repository": {"stored_bytes": 1, "free_bytes": 1, "total_bytes": 2},
    }
    body.update(overrides)
    return body


# --- the decision -------------------------------------------------------------


def test_a_freeze_is_recorded_with_who_and_why_and_ended_by_an_unfreeze(database):
    config = a_config()
    row = lifecycle.freeze(config, database, SITE, by="admin", reason="retiring Proxmox", confirm=SITE)
    assert row["state"] == lifecycle.FROZEN and row["decided_by"] == "admin"
    assert row["reason"] == "retiring Proxmox" and row["decided_utc"].endswith("Z")
    assert lifecycle.current(database, SITE) == lifecycle.FROZEN
    assert lifecycle.declared(database) == {SITE: lifecycle.FROZEN}

    lifecycle.unfreeze(config, database, SITE, by="admin")
    assert lifecycle.current(database, SITE) == lifecycle.ACTIVE
    assert lifecycle.declared(database) == {}
    # The history is the audit: both decisions stay, newest first.
    assert [r["state"] for r in database.site_lifecycle_history(SITE)] == ["active", "frozen"]


def test_a_freeze_needs_a_reason_a_name_and_a_configured_site(database):
    config = a_config()
    with pytest.raises(BadRequestError):
        lifecycle.freeze(config, database, SITE, by="admin", reason="  ", confirm=SITE)
    with pytest.raises(BadRequestError):
        lifecycle.freeze(config, database, SITE, by="", reason="why", confirm=SITE)
    with pytest.raises(NotFoundError):
        lifecycle.freeze(config, database, "NOWHERE", by="admin", reason="why", confirm="NOWHERE")
    assert database.site_lifecycle_history(SITE) == []


def test_a_freeze_needs_the_name_typed_again(database):
    config = a_config()
    for typed in ("", "ACME-VMWARE", "acme-pve"):
        with pytest.raises(BadRequestError):
            lifecycle.freeze(config, database, SITE, by="admin", reason="why", confirm=typed)
    assert lifecycle.current(database, SITE) == lifecycle.ACTIVE


def test_freezing_twice_or_unfreezing_an_active_site_is_refused(database):
    config = a_config()
    with pytest.raises(ConflictError):
        lifecycle.unfreeze(config, database, SITE, by="admin")
    lifecycle.freeze(config, database, SITE, by="admin", reason="why", confirm=SITE)
    with pytest.raises(ConflictError):
        lifecycle.freeze(config, database, SITE, by="admin", reason="again", confirm=SITE)


def test_every_round_takes_its_list_from_watched(database):
    config = a_config()
    lifecycle.freeze(config, database, SITE, by="admin", reason="why", confirm=SITE)
    assert set(lifecycle.watched(config.sites, database)) == {OTHER}
    with pytest.raises(ConflictError) as refused:
        lifecycle.require_watched(database, SITE, "sending it a job")
    assert "frozen" in str(refused.value) and "admin" in str(refused.value)
    lifecycle.require_watched(database, OTHER, "sending it a job")


def test_a_frozen_agent_accepts_no_work_and_says_why():
    accepts, why = agent_accepts_work(AGENT_FROZEN)
    assert not accepts and "frozen" in why


# --- shown, never alarmed -------------------------------------------------------


def test_a_frozen_site_is_shown_but_its_alarms_read_clear(database):
    config = a_config()
    broken = {"scrub": {"bad": 3, "checked": 9, "finished_utc": utcnow_iso()},
              "last_error": "the share is gone"}
    database.record_site_report(SITE, a_report(SITE, **broken))
    database.record_site_report(OTHER, a_report(OTHER))
    before = sites_state(database, configured=set(config.sites))
    assert next(s for s in before["sites"] if s["name"] == SITE)["scrub_bad"] == 3

    lifecycle.freeze(config, database, SITE, by="admin", reason="retiring Proxmox", confirm=SITE)
    state = sites_state(database, configured=set(config.sites))
    site = next(s for s in state["sites"] if s["name"] == SITE)
    assert site["state"] == AGENT_FROZEN and not site["watched"] and not site["accepts_work"]
    assert site["lifecycle"]["state"] == "frozen" and site["lifecycle"]["reason"] == "retiring Proxmox"
    for alarm in ("scrub_bad", "scrub_stalled", "share_bad", "proxmox_bad", "logging_bad", "scan_infected"):
        assert site[alarm] == 0, alarm
    assert site["scrub_problem"] == "" and site["share_problem"] == ""
    # The facts it last reported stay on the page.
    assert site["last_error"] == "the share is gone" and site["reported"]
    # Kept out of every total an alarm reads, and counted on its own.
    assert state["errors"] == 0 and state["reporting"] == 1
    assert state["registry"]["frozen"] == 1 and state["registry"]["agents"] == 1
    assert SITE not in {p["site"] for p in site_problems(state, today="2026-10-17")}


def test_a_frozen_site_that_never_reported_is_not_counted_as_silent(database):
    config = a_config()
    lifecycle.freeze(config, database, SITE, by="admin", reason="why", confirm=SITE)
    state = sites_state(database, configured=set(config.sites))
    assert state["never_reported"] == 1  # OTHER only
    # The frozen site raises nothing. OTHER, which never reported, used to show
    # here only through its unknown (-1) counts read as "-1 VM(s) not captured"
    # (fixed 2026-10-22); a silent agent is the never_reported count above.
    assert SITE not in {p["site"] for p in site_problems(state, today="2026-10-17")}


# --- its machines and schedules --------------------------------------------------


def test_a_frozen_sites_schedule_does_not_fire(database, monkeypatch):
    sent = []
    monkeypatch.setattr(dispatch_module, "deliver",
                        lambda site, message, **kw: sent.append(message) or {"queued_utc": utcnow_iso()})
    database.upsert_schedule(VM, {"time_of_day": "01:00", "days": "mon,tue,wed,thu,fri,sat,sun",
                                  "full_on": "mon", "timezone": "UTC", "verify": True, "agent": SITE,
                                  "created_utc": "2026-09-01T00:00:00Z"})
    config = SimpleNamespace(scheduler=SimpleNamespace(grace_seconds=6 * 3600, poll_seconds=30),
                             sites={SITE: a_site()})
    lifecycle.freeze(a_config(), database, SITE, by="admin", reason="why", confirm=SITE)
    scheduler = Scheduler(config, database)
    assert scheduler.tick(MONDAY_0105) == [] and sent == []

    lifecycle.unfreeze(a_config(), database, SITE, by="admin")
    assert len(scheduler.tick(MONDAY_0105)) == 1 and len(sent) == 1


def test_a_machine_whose_site_is_frozen_is_never_overdue(config_path, workspace):
    config = load_config(str(config_path))
    database = Database(str(workspace / "health.db"))
    database.upsert_schedule(VM, {"time_of_day": "01:00", "timezone": "UTC", "agent": SITE,
                                  "created_utc": "2026-09-01T00:00:00Z"})
    late = datetime(2026, 9, 20, 12, 0, tzinfo=timezone.utc)

    def entry():
        return next(r for r in vm_health(config, database, now_epoch=late.timestamp()) if r["name"] == VM)

    assert entry()["unprotected"]
    database.record_site_lifecycle(SITE, lifecycle.FROZEN, by="admin", reason="why", utc=utcnow_iso())
    frozen = entry()
    assert frozen["site_frozen"] == SITE
    assert not frozen["overdue"] and not frozen["unprotected"] and not frozen["scheduled"]
    database.close()


# --- the API ------------------------------------------------------------------------


@pytest.fixture
def client(config_path: Path, token: str):
    import vmbackup.api as api_module

    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + "\nsites:\n"
        + f'  {SITE}:\n    host: "192.0.2.7"\n    user: "admin"\n'
        + f'  {OTHER}:\n    host: "192.0.2.8"\n    user: "admin"\n',
        encoding="utf-8",
    )
    with TestClient(api_module.create_app(str(config_path))) as test_client:
        test_client.headers.update({"X-API-Token": token})
        yield test_client


def test_the_api_freezes_shows_and_unfreezes_a_site(client):
    refused = client.post(f"{API}/sites/{SITE}/freeze", json={"actor": "admin"})
    assert refused.status_code == 400

    frozen = client.post(f"{API}/sites/{SITE}/freeze", json={"actor": "admin", "reason": "retiring", "confirm": SITE})
    assert frozen.status_code == 200 and frozen.json()["state"] == "frozen"
    assert client.post(f"{API}/sites/{SITE}/freeze",
                       json={"actor": "admin", "reason": "again", "confirm": SITE}).status_code == 409

    sites = {s["name"]: s for s in client.get(f"{API}/sites").json()["sites"]}
    assert sites[SITE]["state"] == "frozen" and sites[SITE]["lifecycle"]["by"] == "admin"
    assert sites[OTHER]["watched"]

    job = client.post(f"{API}/dispatches", json={"agent": SITE, "kind": "verify", "vm": VM})
    assert job.status_code == 409 and "frozen" in job.text

    history = client.get(f"{API}/sites/{SITE}/lifecycle").json()
    assert history["state"] == "frozen" and len(history["history"]) == 1

    back = client.post(f"{API}/sites/{SITE}/unfreeze", json={"actor": "admin"})
    assert back.status_code == 200 and back.json()["state"] == "active"
    assert client.post(f"{API}/sites/NOWHERE/freeze",
                       json={"actor": "admin", "reason": "x", "confirm": "NOWHERE"}).status_code == 404


# --- stage 2: the agent hears it (pause and resume) ------------------------------

import importlib.util  # noqa: E402

from vmbackup import agentpause  # noqa: E402

AGENT_DIR = Path(__file__).resolve().parents[2] / "deploy" / "agent"


def declaring(database, site: str = SITE, kinds=("capture", "verify", "pause", "resume")) -> None:
    database.record_site_report(site, a_report(site, identity={"name": site, "kind": "agent",
                                                               "version": "0.1.1", "protocol": 1},
                                               capabilities={"job_kinds": list(kinds)}))


@pytest.fixture
def delivered(monkeypatch):
    sent = []

    def deliver(site, message, **kwargs):
        sent.append(message)
        return {"accepted": True, "queued_utc": utcnow_iso()}

    monkeypatch.setattr(dispatch_module, "deliver", deliver)
    return sent


def test_a_freeze_pauses_an_agent_that_declares_it_and_an_unfreeze_resumes_it(database, delivered):
    declaring(database)
    frozen = lifecycle.freeze(a_config(), database, SITE, by="admin", reason="retiring Proxmox", confirm=SITE)
    assert frozen["agent"]["sent"] and [m["job"]["kind"] for m in delivered] == ["pause"]
    assert delivered[0]["job"]["params"] == {"reason": "retiring Proxmox"}
    assert lifecycle.lifecycle_job(database, SITE)["kind"] == "pause"

    back = lifecycle.unfreeze(a_config(), database, SITE, by="admin")
    assert back["agent"]["sent"] and [m["job"]["kind"] for m in delivered] == ["pause", "resume"]


def test_an_agent_older_than_pause_is_not_sent_one_and_the_page_says_its_timers_run(database, delivered):
    declaring(database, kinds=("capture", "verify"))
    frozen = lifecycle.freeze(a_config(), database, SITE, by="admin", reason="why", confirm=SITE)
    assert not frozen["agent"]["sent"] and "timers keep running" in frozen["agent"]["detail"]
    assert delivered == []
    site = next(s for s in sites_state(database, configured={SITE})["sites"] if s["name"] == SITE)
    assert site["lifecycle"]["agent_job"] is None and not site["lifecycle"]["agent_hears"]


def test_a_freeze_closes_the_jobs_it_was_never_handed(database, monkeypatch):
    declaring(database)

    def unreachable(site, message, **kwargs):
        raise dispatch_module.DispatchError("no route to host")

    monkeypatch.setattr(dispatch_module, "deliver", unreachable)
    with pytest.raises(dispatch_module.DispatchError):
        dispatch_module.dispatch(database, a_site(), kind="verify", vm=VM)
    frozen = lifecycle.freeze(a_config(), database, SITE, by="admin", reason="why", confirm=SITE)
    assert not frozen["agent"]["sent"] and "offered again" in frozen["agent"]["detail"]
    states = {row["kind"]: row["state"] for row in database.list_dispatches()}
    assert states == {"verify": "cancelled", "pause": "queued"}

    # The round services the frozen site only for that pause, and re-offers it.
    serviced, frozen_names = lifecycle.round_sites(a_config().sites, database)
    assert SITE in serviced and frozen_names == {SITE}
    sent = []
    monkeypatch.setattr(dispatch_module, "deliver",
                        lambda site, message, **kw: sent.append(message) or {"queued_utc": utcnow_iso()})
    rows = dispatch_module.retry_pending(database, serviced)
    assert [r["delivered"] for r in rows] == [True] and sent[0]["job"]["kind"] == "pause"


def test_a_frozen_site_with_nothing_open_is_not_serviced(database, delivered):
    declaring(database)
    lifecycle.freeze(a_config(), database, SITE, by="admin", reason="why", confirm=SITE)
    for row in database.list_dispatches():
        database.record_result(row["id"], status="success", evidence="paused", detail="",
                               finished_utc=utcnow_iso())
    serviced, frozen_names = lifecycle.round_sites(a_config().sites, database)
    assert set(serviced) == {OTHER} and frozen_names == set()


def test_unfreezing_drops_a_pause_never_delivered(database, monkeypatch):
    declaring(database)
    monkeypatch.setattr(dispatch_module, "deliver",
                        lambda *a, **k: (_ for _ in ()).throw(dispatch_module.DispatchError("down")))
    lifecycle.freeze(a_config(), database, SITE, by="admin", reason="why", confirm=SITE)
    lifecycle.unfreeze(a_config(), database, SITE, by="admin")
    by_kind = {row["kind"]: row for row in database.list_dispatches()}
    assert by_kind["pause"]["state"] == "cancelled" and by_kind["resume"]["state"] == "queued"


@pytest.fixture(scope="module")
def jobs_script():
    spec = importlib.util.spec_from_file_location("vmbackup_site_jobs_lifecycle", AGENT_DIR / "site-jobs.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_agent_pauses_refuses_work_and_resumes(jobs_script, tmp_path):
    args = SimpleNamespace(state=str(tmp_path), root=str(tmp_path), hypervisor="kvm",
                           site_config=str(tmp_path / "site.yaml"))
    paused = jobs_script.execute({"id": "job-pause-1", "kind": "pause",
                                  "params": {"reason": "retiring Proxmox"}}, args)
    assert paused["state"] == "success" and "retiring Proxmox" in paused["evidence"]
    held = agentpause.read(tmp_path)
    assert held["job"] == "job-pause-1" and held["reason"] == "retiring Proxmox"

    refused = jobs_script.execute({"id": "job-2", "kind": "verify", "params": {"vm": VM}}, args)
    assert refused["state"] == "failed" and "paused since" in refused["detail"]

    # A second pause keeps the first one's record.
    jobs_script.execute({"id": "job-pause-2", "kind": "pause", "params": {}}, args)
    assert agentpause.read(tmp_path)["job"] == "job-pause-1"

    resumed = jobs_script.execute({"id": "job-3", "kind": "resume", "params": {}}, args)
    assert resumed["state"] == "success" and agentpause.read(tmp_path) is None


def test_the_sweep_does_nothing_while_paused(jobs_script, tmp_path, capsys, monkeypatch):
    agentpause.pause(tmp_path, job="j", reason="", manager="m", now="2026-10-17T16:00:00Z")
    monkeypatch.setattr(jobs_script, "scrub_repository",
                        lambda args, **kw: pytest.fail("the sweep ran while paused"))
    monkeypatch.setattr(jobs_script, "use_package", lambda path: None)
    assert jobs_script.main(["scrub", "--state", str(tmp_path), "--root", str(tmp_path),
                             "--site-config", str(tmp_path / "none.yaml"), "--site-name", SITE,
                             "--hypervisor", "kvm"]) == 0


def test_an_unreadable_pause_still_pauses(tmp_path):
    (tmp_path / agentpause.PAUSE_FILE).write_text("{not json", encoding="utf-8")
    held = agentpause.read(tmp_path)
    assert held is not None and held["unreadable"] and "unreadable" in agentpause.describe(held)
    assert agentpause.resume(tmp_path) is not None and agentpause.read(tmp_path) is None


# --- stage 3: delete (setup only, history kept) -----------------------------------

from vmbackup import configedit  # noqa: E402

A_CONFIG = """\
api:
  database: "/x.db"

sites:
  ACME-DESK:
    host: "192.0.2.8"
    user: "admin"
  # The Proxmox node. Retired with it.
  ACME-PVE:
    # its own comment
    host: "192.0.2.7"
    user: "admin"

  ACME-WINPC:
    host: "192.0.2.9"
    user: "admin"

journals:
  enabled: true
  hosts:
    ACME-PVE: admin@192.0.2.7
    ACME-DESK: admin@192.0.2.8
desks:
  ACME-RESTORE:
    mounts:
      pve: ACME-PVE
"""


def loads(path):
    import yaml

    raw = yaml.safe_load(Path(path).read_text())
    return SimpleNamespace(sites=raw.get("sites") or {},
                           journals=SimpleNamespace(hosts=(raw.get("journals") or {}).get("hosts") or {}))


def test_the_config_edit_takes_out_only_the_sites_own_lines(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(A_CONFIG)
    removed = configedit.remove_site(str(path), SITE, load=loads, stamp="T")
    assert removed == ["sites", "journals.hosts"]
    text = path.read_text()
    assert "ACME-PVE:" not in text and "Retired with it" not in text and "its own comment" not in text
    # Everything else, comments and the desk's mount included, is as it was.
    assert text == A_CONFIG.replace("""  # The Proxmox node. Retired with it.
  ACME-PVE:
    # its own comment
    host: "192.0.2.7"
    user: "admin"
""", "").replace("    ACME-PVE: admin@192.0.2.7\n", "")
    assert "pve: ACME-PVE" in text
    assert (tmp_path / "config.yaml.before-delete-ACME-PVE-T").read_text() == A_CONFIG


def test_a_config_edit_that_does_not_prove_itself_is_undone(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(A_CONFIG)

    def broken(_):
        raise ValueError("does not load")

    with pytest.raises(configedit.ConfigEditError):
        configedit.remove_site(str(path), SITE, load=broken, stamp="T")
    assert path.read_text() == A_CONFIG


def test_a_one_line_section_naming_the_site_is_left_to_a_person(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("sites:\n  ACME-PVE:\n    host: x\njournals:\n  hosts: {ACME-PVE: admin@x}\n")
    with pytest.raises(configedit.ConfigEditError):
        configedit.remove_site(str(path), SITE, load=loads, stamp="T")
    assert "ACME-PVE:\n    host: x" in path.read_text()


def test_only_a_frozen_site_is_deleted_and_the_name_must_be_typed(database, tmp_path):
    config = a_config()
    with pytest.raises(ConflictError):
        lifecycle.delete(config, database, SITE, by="admin", reason="gone", confirm=SITE, config_path=None)
    lifecycle.freeze(config, database, SITE, by="admin", reason="retiring", confirm=SITE)
    with pytest.raises(BadRequestError):
        lifecycle.delete(config, database, SITE, by="admin", reason="gone", confirm="ACME-PV", config_path=None)
    with pytest.raises(BadRequestError):
        lifecycle.delete(config, database, SITE, by="admin", reason="", confirm=SITE, config_path=None)
    assert lifecycle.current(database, SITE) == lifecycle.FROZEN


def test_a_delete_removes_the_setup_and_keeps_the_history(database, tmp_path, delivered):
    path = tmp_path / "config.yaml"
    path.write_text(A_CONFIG)
    sealed = tmp_path / "breakglass"
    sealed.mkdir()
    (sealed / f"{SITE}.cms").write_text("sealed")
    declaring(database)
    database.upsert_schedule(VM, {"time_of_day": "01:00", "timezone": "UTC", "agent": SITE})
    database.upsert_schedule("other-vm", {"time_of_day": "01:00", "timezone": "UTC", "agent": OTHER})
    config = a_config()
    lifecycle.freeze(config, database, SITE, by="admin", reason="retiring", confirm=SITE)
    pause = lifecycle.lifecycle_job(database, SITE)

    row = lifecycle.delete(config, database, SITE, by="admin", reason="Proxmox retired", confirm=SITE,
                           config_path=str(path), breakglass_dir=sealed, load=loads)
    assert row["state"] == lifecycle.RETIRED
    assert row["removed_from_config"] == ["sites", "journals.hosts"] and "ACME-PVE:" not in path.read_text()
    assert row["schedules_removed"] == [VM] and [s["vm"] for s in database.list_schedules()] == ["other-vm"]
    assert row["jobs_lost"] == 1  # the pause it held
    assert database.get_dispatch(pause["id"])["state"] == "lost"
    assert database.get_site(SITE) is None
    assert not (sealed / f"{SITE}.cms").exists() and Path(row["breakglass"]).read_text() == "sealed"
    # History stays: the decisions and the jobs.
    assert [r["state"] for r in database.site_lifecycle_history(SITE)] == ["retired", "frozen"]
    assert database.get_dispatch(pause["id"]) is not None

    # Retired everywhere, even while a stale copy of the config still names it.
    assert SITE not in lifecycle.round_sites(config.sites, database)[0]
    assert set(lifecycle.watched(config.sites, database)) == {OTHER}
    state = sites_state(database, configured=set(config.sites))
    site = next(s for s in state["sites"] if s["name"] == SITE)
    assert site["state"] == "retired" and state["registry"]["retired"] == 1
    with pytest.raises(ConflictError):
        lifecycle.unfreeze(config, database, SITE, by="admin")
    with pytest.raises(ConflictError):
        lifecycle.freeze(config, database, SITE, by="admin", reason="again", confirm=SITE)


def test_a_deleted_sites_report_is_not_taken_for_a_stranger(database):
    config = a_config()
    lifecycle.freeze(config, database, SITE, by="admin", reason="retiring", confirm=SITE)
    lifecycle.delete(config, database, SITE, by="admin", reason="gone", confirm=SITE, config_path=None)
    database.record_site_report(SITE, a_report(SITE))  # its agent, still running somewhere
    state = sites_state(database, configured={OTHER})
    site = next(s for s in state["sites"] if s["name"] == SITE)
    assert site["state"] == "retired" and state["pending"] == 0


def test_the_api_deletes_a_frozen_site_from_the_file_it_was_loaded_from(client, config_path):
    assert client.post(f"{API}/sites/{SITE}/delete",
                       json={"actor": "admin", "reason": "gone", "confirm": SITE}).status_code == 409
    client.post(f"{API}/sites/{SITE}/freeze", json={"actor": "admin", "reason": "retiring", "confirm": SITE})
    answer = client.post(f"{API}/sites/{SITE}/delete", json={"actor": "admin", "reason": "gone", "confirm": SITE})
    assert answer.status_code == 200 and answer.json()["decision"]["removed_from_config"] == ["sites"]
    assert SITE not in load_config(str(config_path)).sites and OTHER in load_config(str(config_path)).sites
    sites = {s["name"]: s for s in client.get(f"{API}/sites").json()["sites"]}
    assert sites[SITE]["state"] == "retired"
