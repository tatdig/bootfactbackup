"""The registry: who an agent is, what it will do, and what state it is in.

Phase 1 of the manager/agent split (`docs/MANAGER-AGENT.md`) adds no new message
and no new channel. A site's report already travels on a schedule the manager can
hold it to, so the report *is* the heartbeat and the inventory; what the registry
adds is a name to be addressed by, a statement of what the agent accepts, and a
state derived from evidence rather than stored. The properties every test here is
one of:

* **the allow-list is configuration, never a row** — an agent is this manager's
  because a name is in its config, so a stranger that reports is `pending` and
  gets no work;
* **expected and heard-from are compared, not confused** — a configured site that
  has never reported is `enrolled`, and that is only visible because the two lists
  are held apart;
* **unknown is not unable** — an agent that declares no capabilities is not an
  agent that can do nothing, and `supports` says so with a third answer;
* **a heartbeat is evidence, not a delivery precondition** — staleness is shown,
  and dispatch is not gated on it, because delivering a job proves the agent is
  there better than a timestamp does.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from vmbackup.db import Database
from vmbackup.health import sites_state, sites_summary
from vmbackup.protocol import (
    AGENT_ACTIVE,
    AGENT_DEGRADED,
    AGENT_DRAINING,
    AGENT_ENROLLED,
    AGENT_PENDING,
    AGENT_RETIRED,
    AGENT_STALE,
    AGENT_STATES,
    CAPTURE,
    VERIFY,
    agent_accepts_work,
    agent_state,
    capabilities_problem,
    declared_kinds,
    identity_problem,
    supports,
    uninterpretable_kinds,
)
from vmbackup.sites import report_problem

SITE = "ACME-DESK"
OTHER = "OTHER-SITE"

#: The epoch of the default report stamp (2026-09-22T10:00:00Z), and a moment a
#: minute later. Tests that care about freshness measure from the report they
#: wrote rather than from the clock, so they cannot start failing with age.
STAMPED_AT = 1790071200
A_MINUTE_LATER = STAMPED_AT + 60


@pytest.fixture()
def database(tmp_path: Path) -> Database:
    db = Database(str(tmp_path / "vmbackup.db"))
    try:
        yield db
    finally:
        db.close()


def report(*, site: str = SITE, generated_utc: str = "2026-09-22T10:00:00Z",
           identity=None, capabilities=None, **overrides) -> dict:
    """A report, the shape `site-intake.py` writes."""
    body = {
        "site": site,
        "agent_version": "0.1.1",
        "hypervisor": "hyperv",
        "generated_utc": generated_utc,
        "vms": 2,
        "runs": 3,
        "repository": {"stored_bytes": 100, "free_bytes": 200, "total_bytes": 300},
        "last_error": "",
    }
    if identity is not None:
        body["identity"] = identity
    if capabilities is not None:
        body["capabilities"] = capabilities
    body.update(overrides)
    return body


def identity(site: str = SITE, *, kind: str = "agent", version: str = "0.1.1",
             protocol: int = 1) -> dict:
    return {"name": site, "kind": kind, "version": version, "protocol": protocol}


# --- the vocabulary ---------------------------------------------------------


def test_pending_is_a_state_because_a_stranger_reporting_is_not_a_smaller_agent():
    """The one state the design did not have, and the reason it needs one.

    Without it, an agent this manager never configured is either silently stored
    — how a rogue agent becomes invisible — or dropped, which is how an operator
    never learns one is trying.
    """
    assert AGENT_PENDING in AGENT_STATES
    assert len(AGENT_STATES) == len(set(AGENT_STATES))


def test_an_identity_that_names_another_site_is_refused():
    problem = identity_problem(identity(OTHER), expected=SITE)
    assert problem and OTHER in problem and SITE in problem


def test_an_identity_that_names_nobody_is_refused():
    assert identity_problem({"kind": "agent"})
    assert identity_problem("ACME-DESK")
    assert identity_problem(None)


def test_an_identity_with_an_unusable_name_is_refused():
    assert identity_problem({"name": "-not a name"})


def test_an_identity_that_is_not_a_known_kind_of_agent_is_refused():
    problem = identity_problem(identity(kind="daemon"))
    assert problem and "daemon" in problem


def test_an_identity_naming_this_site_is_accepted():
    assert identity_problem(identity(), expected=SITE) is None


def test_capabilities_must_hold_a_list_of_job_kinds():
    assert capabilities_problem({"job_kinds": VERIFY})
    assert capabilities_problem({"job_kinds": [1, 2]})
    assert capabilities_problem("verify")
    assert capabilities_problem({"job_kinds": [VERIFY]}) is None


def test_capabilities_are_lenient_about_keys_this_manager_does_not_know():
    """A newer agent must not be called wrong for saying more than we understand.

    This is the reporting direction: what is not understood is stored and
    ignored, not refused.
    """
    assert capabilities_problem({"job_kinds": [VERIFY], "gpu": "none"}) is None


def test_declared_kinds_keeps_only_what_this_manager_has_vocabulary_for():
    block = {"job_kinds": [VERIFY, "teleport", CAPTURE]}
    assert declared_kinds(block) == (CAPTURE, VERIFY)
    # Kept, not discarded: the kinds we cannot name are the evidence for "this
    # agent is newer than me".
    assert uninterpretable_kinds(block) == ("teleport",)


def test_supports_answers_unknown_rather_than_unable():
    """The tri-state is the whole point of the method."""
    assert supports({"job_kinds": [VERIFY]}, VERIFY) is True
    assert supports({"job_kinds": [VERIFY]}, CAPTURE) is False
    # Declared nothing: unknown. Reading this as False would refuse work to every
    # agent older than the capability block; as True it would send work an agent
    # has no idea how to run.
    assert supports({}, VERIFY) is None
    assert supports(None, VERIFY) is None


def test_an_explicit_operator_state_outranks_the_evidence():
    """Draining is a decision; the rest are observations."""
    for declared in (AGENT_DRAINING, AGENT_RETIRED):
        assert agent_state(
            admitted=True, reported=True, stale=False, degraded=False,
            declared=declared,
        ) == declared


def test_a_stranger_is_pending_however_healthy_it_looks():
    assert agent_state(admitted=False, reported=True, stale=False) == AGENT_PENDING


def test_configured_and_silent_is_enrolled():
    assert agent_state(admitted=True, reported=False) == AGENT_ENROLLED


def test_stale_outranks_degraded():
    """'We have not heard from it' is a larger unknown than 'something is wrong'."""
    assert agent_state(admitted=True, reported=True, stale=True, degraded=True) == AGENT_STALE
    assert agent_state(admitted=True, reported=True, degraded=True) == AGENT_DEGRADED
    assert agent_state(admitted=True, reported=True) == AGENT_ACTIVE


def test_every_refusal_has_a_sentence():
    for state in AGENT_STATES:
        accepts, reason = agent_accepts_work(state)
        if accepts:
            assert state in (AGENT_ACTIVE, AGENT_DEGRADED)
            assert reason == ""
        else:
            assert reason, f"{state} refuses work without saying why"


def test_a_degraded_agent_still_accepts_work():
    """One VM's problem must not stop every other VM's backup at that site."""
    assert agent_accepts_work(AGENT_DEGRADED)[0] is True


# --- what the report validator accepts --------------------------------------


def test_a_report_whose_identity_claims_another_site_is_refused():
    problem = report_problem(report(identity=identity(OTHER)), expected=SITE)
    assert problem and OTHER in problem


def test_a_report_with_a_malformed_capability_block_is_refused():
    assert report_problem(report(capabilities={"job_kinds": "verify"}))
    assert report_problem(report(capabilities=[VERIFY]))


def test_a_report_without_an_identity_is_still_accepted():
    """Every report sent before the registry existed has no identity block, and
    refusing those would turn a field addition into an outage."""
    assert report_problem(report()) is None


# --- what the record keeps --------------------------------------------------


def test_the_first_report_stamp_survives_later_reports(database):
    """`first_seen_utc` is exactly the fact that latest-wins would overwrite."""
    database.record_site_report(SITE, report(generated_utc="2026-09-01T00:00:00Z"))
    database.record_site_report(SITE, report(generated_utc="2026-09-22T10:00:00Z"))
    row = database.get_site(SITE)
    assert row["first_seen_utc"] == "2026-09-01T00:00:00Z"
    assert row["last_report_utc"] == "2026-09-22T10:00:00Z"


def test_an_agent_that_stops_declaring_does_not_erase_what_it_declared(database):
    """Silence is not a retraction. Clearing the record would turn an agent that
    said nothing this time into one that declared nothing at all."""
    database.record_site_report(SITE, report(identity=identity(),
                                             capabilities={"job_kinds": [VERIFY]}))
    database.record_site_report(SITE, report())
    row = database.get_site(SITE)
    assert json.loads(row["identity"])["name"] == SITE
    assert json.loads(row["capabilities"])["job_kinds"] == [VERIFY]
    assert row["protocol_version"] == 1


def test_the_protocol_version_is_recorded_as_the_agent_stated_it(database):
    database.record_site_report(SITE, report(identity=identity(protocol=2)))
    assert database.get_site(SITE)["protocol_version"] == 2


def test_a_database_from_before_the_registry_gains_the_columns(tmp_path: Path):
    """An upgrade in place, which is the only kind this appliance can do.

    The old table is built by hand, with the columns the previous release wrote,
    because that is what an existing appliance's file actually looks like.
    """
    path = tmp_path / "old.db"
    # Built by creating this release's file and then putting the `sites` table
    # back the way the previous release had it, which is exactly the state an
    # appliance being upgraded is in. A hand-written stub would not be: the
    # schema's indexes are created over a full `jobs` table, so a stub fails
    # before the migration is ever reached.
    current = Database(str(path))
    current.record_site_report(SITE, report(identity=identity()))
    current.close()

    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE sites_before (
            name            TEXT PRIMARY KEY,
            last_report_utc TEXT NOT NULL,
            agent_version   TEXT,
            hypervisor      TEXT,
            vms             INTEGER NOT NULL DEFAULT 0,
            runs            INTEGER NOT NULL DEFAULT 0,
            stored_bytes    INTEGER NOT NULL DEFAULT 0,
            free_bytes      INTEGER NOT NULL DEFAULT 0,
            total_bytes     INTEGER NOT NULL DEFAULT 0,
            last_error      TEXT,
            payload         TEXT
        );
        INSERT INTO sites_before
            SELECT name, last_report_utc, agent_version, hypervisor, vms, runs,
                   stored_bytes, free_bytes, total_bytes, last_error, payload
            FROM sites;
        DROP TABLE sites;
        ALTER TABLE sites_before RENAME TO sites;
        """
    )
    conn.commit()
    conn.close()

    database = Database(str(path))
    try:
        columns = {
            row["name"]
            for row in database._conn.execute("PRAGMA table_info(sites)").fetchall()
        }
        assert {"first_seen_utc", "protocol_version", "identity", "capabilities"} <= columns
        # The row that was there before the upgrade keeps its report, and answers
        # honestly about what nobody recorded: NULL is not a stamp, and not a
        # declaration either.
        row = database.get_site(SITE)
        assert row["last_report_utc"] == "2026-09-22T10:00:00Z"
        assert row["first_seen_utc"] is None
        assert row["identity"] is None
        assert row["protocol_version"] is None
        # And it is usable immediately: the columns exist, so the next report
        # records normally.
        database.record_site_report(SITE, report(generated_utc="2026-09-22T11:00:00Z"))
        assert database.get_site(SITE)["first_seen_utc"] == "2026-09-22T11:00:00Z"
    finally:
        database.close()


# --- the registry as the manager reads it -----------------------------------


def test_a_configured_site_that_has_never_reported_is_enrolled(database):
    """Expected and silent, and only visible because the two lists are compared."""
    state = sites_state(database, configured={SITE})
    assert state["sites"][0]["state"] == AGENT_ENROLLED
    assert state["sites"][0]["reported"] is False
    assert state["registry"]["never_reported"] == 1
    assert state["registry"]["reporting"] == 0
    # Its figures are zero and its age unknown — not a small agent, a silent one.
    assert state["sites"][0]["last_report_age_seconds"] == -1
    assert state["sites"][0]["accepts_work"] is False


def test_an_agent_that_reported_without_being_configured_is_pending(database):
    """The admission decision: recorded, visible, and given no work."""
    database.record_site_report(OTHER, report(site=OTHER))
    state = sites_state(database, configured={SITE})
    stranger = next(s for s in state["sites"] if s["name"] == OTHER)
    assert stranger["state"] == AGENT_PENDING
    assert stranger["accepts_work"] is False
    assert "not one of this manager's configured sites" in stranger["refusal"]
    assert state["registry"]["pending"] == 1


def test_a_configured_agent_that_reported_is_active_and_accepts_work(database):
    database.record_site_report(SITE, report(identity=identity()))
    state = sites_state(database, configured={SITE}, now_epoch=A_MINUTE_LATER)
    site = state["sites"][0]
    assert site["state"] == AGENT_ACTIVE
    assert site["accepts_work"] is True
    assert site["refusal"] == ""
    assert site["identity_matches"] is True


def test_an_agent_that_went_quiet_is_stale_and_takes_no_work(database):
    database.record_site_report(SITE, report(generated_utc="2026-09-01T00:00:00Z"))
    # Well past the stale threshold after that stamp.
    state = sites_state(
        database, configured={SITE}, now_epoch=STAMPED_AT + 40 * 3600
    )
    site = state["sites"][0]
    assert site["state"] == AGENT_STALE
    assert site["accepts_work"] is False
    assert "not reported recently enough" in site["refusal"]


def test_an_agent_that_reported_a_fault_is_degraded_and_still_takes_work(database):
    database.record_site_report(SITE, report(last_error="capture failed", identity=identity()))
    state = sites_state(database, configured={SITE}, now_epoch=A_MINUTE_LATER)
    assert state["sites"][0]["state"] == AGENT_DEGRADED
    assert state["sites"][0]["accepts_work"] is True
    assert state["registry"]["degraded"] == 1


def test_an_agent_speaking_a_newer_protocol_is_stored_and_flagged(database):
    """Stored but not interpreted, and never called wrong for it."""
    database.record_site_report(
        SITE, report(identity=identity(protocol=99),
                     capabilities={"job_kinds": [VERIFY, "teleport"]})
    )
    site = sites_state(database, configured={SITE}, now_epoch=A_MINUTE_LATER)["sites"][0]
    assert site["protocol_version"] == 99
    assert site["protocol_skewed"] is True
    assert "recorded but not interpreted" in site["protocol_note"]
    assert site["unknown_job_kinds"] == ["teleport"]
    # Its known declaration is still read: refusing to use what we do understand
    # would be the manager being unable to work with a newer agent at all.
    assert site["supports"][VERIFY] is True
    assert site["supports"][CAPTURE] is False


def test_an_agent_that_declares_nothing_is_unknown_not_empty(database):
    database.record_site_report(SITE, report(identity=identity()))
    site = sites_state(database, configured={SITE}, now_epoch=A_MINUTE_LATER)["sites"][0]
    assert site["capabilities_declared"] is False
    assert site["job_kinds"] == []
    assert set(site["supports"].values()) == {None}
    assert sites_state(database, configured={SITE})["registry"]["capabilities_undeclared"] == 1


def test_the_registry_counts_what_an_operator_would_have_to_look_for(database):
    database.record_site_report(SITE, report(identity=identity(),
                                             capabilities={"job_kinds": [VERIFY]}))
    database.record_site_report(OTHER, report(site=OTHER))
    state = sites_state(database, configured={SITE, "NEVER-SEEN"},
                        now_epoch=A_MINUTE_LATER)
    registry = state["registry"]
    assert registry["agents"] == 2          # ours: the one that reported, the one that never has
    assert registry["reporting"] == 1
    assert registry["never_reported"] == 1
    assert registry["active"] == 1
    assert registry["pending"] == 1         # and the stranger, counted apart
    assert registry["accepting_work"] == 1
    assert registry["capabilities_undeclared"] == 0


def test_the_reporting_item_keeps_its_meaning_as_the_list_grows(database):
    """A monitoring key that quietly changes meaning is worse than a missing one.

    `sites_reporting` counted the rows before the registry existed. The list now
    also carries configured agents that have never reported, so the item has to
    read the reporting count or an operator's existing alarm silently starts
    measuring something else.
    """
    database.record_site_report(SITE, report(identity=identity()))
    state = sites_state(database, configured={SITE, "NEVER-SEEN"})
    assert state["count"] == 2
    assert state["reporting"] == 1
    assert sites_summary(state)["sites_reporting"] == 1


def test_a_stranger_cannot_move_this_estate_s_numbers(database):
    """A pending agent's report must not reach the figures an operator alarms on.

    Summed in, a stranger could inflate a total; and because a report with no
    schedule block reads as *unknown* rather than zero, it could also turn a
    whole estate's figure into "unknown" simply by talking to this appliance.
    """
    database.record_site_report(SITE, report(identity=identity()))
    database.record_site_report(OTHER, report(site=OTHER, vms=99, runs=99))
    state = sites_state(database, configured={SITE}, now_epoch=A_MINUTE_LATER)
    assert state["count"] == 2          # known: ours and the stranger
    assert state["reporting"] == 1      # ours, reporting
    assert state["pending"] == 1
    assert state["vms_overdue"] == -1   # the stranger brought no schedule, and
    #                                     that is the only site that could not
    #                                     answer — so the estate's total is
    #                                     already all-unknowns, not a false zero
    # And our own site reports its own figures, untouched by the stranger.
    mine = next(s for s in state["sites"] if s["name"] == SITE)
    assert mine["vms"] == 2 and mine["runs"] == 3


def test_a_stranger_is_not_in_the_roll_call_it_would_have_to_be_admitted_to(database):
    """`agents == reporting + never_reported`, with strangers counted apart."""
    database.record_site_report(SITE, report(identity=identity()))
    database.record_site_report(OTHER, report(site=OTHER))
    state = sites_state(database, configured={SITE, "NEVER-SEEN"})
    registry = state["registry"]
    assert registry["agents"] == registry["reporting"] + registry["never_reported"]
    assert registry["pending"] == 1
    assert state["count"] == registry["agents"] + registry["pending"]


def test_the_sites_boot_verdicts_reach_the_manager_per_vm(database):
    """The tally says something is unproved; only the VMs say *which*.

    That is the question an operator asks twice over: about an image that was
    checked and failed, and about one that is stored and has never been checked at
    all. The site's report carries both per VM, so the manager can answer it
    without reaching across the link.
    """
    body = report(identity=identity())
    body["bootchecks"] = {"never": 1, "passed": 1, "failed": 0, "inconclusive": 0,
                          "checked": 1, "unproved_newest": 1}
    body["vms_detail"] = [
        {"name": "proved-vm", "bootcheck": {
            "status": "passed", "checked_utc": "2026-09-22T19:13:00Z", "age_seconds": 60,
            "evidence": "the guest answered: integration services heartbeat OK",
            "proves_held_image": True, "is_newest_run": True, "run": "20260922T185408Z-x"}},
        {"name": "unproved-vm", "bootcheck": {
            "status": "never", "checked_utc": "", "age_seconds": -1, "evidence": "",
            "proves_held_image": False, "is_newest_run": True, "run": "20260922T223000Z-y"}},
    ]
    database.record_site_report(SITE, body)

    site = sites_state(database, configured={SITE}, now_epoch=A_MINUTE_LATER)["sites"][0]
    verdicts = site["bootchecks"]["vms"]
    assert [v["name"] for v in verdicts] == ["proved-vm", "unproved-vm"]
    assert verdicts[0]["status"] == "passed"
    assert verdicts[0]["proves_held_image"] is True
    assert verdicts[0]["evidence"].startswith("the guest answered")
    assert verdicts[1]["status"] == "never"
    # -1 rather than null: a missing field leaves a monitoring item on its last
    # value, which reads as current.
    assert verdicts[1]["age_seconds"] == -1
    assert verdicts[1]["proves_held_image"] is False
    # And the tally still sums as it did.
    assert site["bootchecks"]["passed"] == 1
    assert site["bootchecks"]["unproved_newest"] == 1


def test_a_site_that_reports_no_boot_block_has_no_verdicts(database):
    """Unknown, not zero — the distinction the tally already makes, per VM."""
    database.record_site_report(SITE, report(identity=identity()))
    site = sites_state(database, configured={SITE})["sites"][0]
    assert site["bootchecks"]["passed"] == -1
    assert site["bootchecks"]["vms"] == []


def test_the_sites_vm_list_is_the_vms_it_holds_not_this_inventory(database):
    """The form that asks a site to check a VM needs *that site's* VMs.

    This appliance cannot see a site's repository, and its own vSphere inventory
    says nothing about what a site holds. The report's `vms_detail` is the only
    honest source, and it lists every VM the site holds rather than only the ones
    with something wrong.
    """
    body = report(identity=identity())
    body["vms_detail"] = [
        {"name": "held-one", "bootcheck": {"status": "passed", "proves_held_image": True}},
        {"name": "held-two", "bootcheck": {"status": "never", "proves_held_image": False}},
        {"name": "held-one", "bootcheck": {}},          # a duplicate is not listed twice
        "not-an-object",                                 # nor is rubbish
    ]
    database.record_site_report(SITE, body)
    site = sites_state(database, configured={SITE})["sites"][0]
    assert site["vms_held"] == ["held-one", "held-two"]
    # And the count it reports stays its own number, not the length of this list.
    assert site["vms"] == 2


def test_a_site_that_says_nothing_about_its_vms_has_an_empty_list(database):
    database.record_site_report(SITE, report(identity=identity()))
    site = sites_state(database, configured={SITE})["sites"][0]
    assert site["vms_held"] == []
    assert site["reported"] is True


def test_a_sites_vm_records_are_the_backups_it_reports(database):
    """What the Repository page groups behind a site.

    The appliance holds no runs for a site — everything it knows arrives in the
    report — so the page can only show what the site said, and must not imply a
    per-run history that was never sent.
    """
    body = report(identity=identity())
    body["vms_detail"] = [
        {"name": "held", "runs": 3, "stored_bytes": 2048, "newest_utc": "2026-09-22T06:00:00Z",
         "newest_digest": "abc123", "checkpoint_type": "full",
         "bootcheck": {"status": "passed", "proves_held_image": True},
         "schedule": {"overdue": False, "never": False}},
        {"name": "late", "runs": 1, "stored_bytes": 1024, "newest_utc": "2026-09-01T06:00:00Z",
         "newest_digest": "def456", "checkpoint_type": "full",
         "bootcheck": {"status": "never", "proves_held_image": False},
         "schedule": {"overdue": True, "never": True}},
    ]
    database.record_site_report(SITE, body)
    records = sites_state(database, configured={SITE})["sites"][0]["vm_records"]
    assert [r["name"] for r in records] == ["held", "late"]
    assert records[0]["runs"] == 3 and records[0]["stored_bytes"] == 2048
    assert records[0]["newest_digest"] == "abc123"
    assert records[0]["boot_status"] == "passed" and records[0]["proves_held_image"] is True
    assert records[1]["overdue"] is True and records[1]["never_captured"] is True
    # Nothing in the record claims a per-run list the report never carried.
    assert "runs_detail" not in records[0]


def test_a_site_that_reports_nothing_has_no_vm_records(database):
    database.record_site_report(SITE, report(identity=identity()))
    assert sites_state(database, configured={SITE})["sites"][0]["vm_records"] == []


# ---------------------------------------------------------------------------
# One number per alarm for Zabbix: a site's sweep and share (2026-10-07)
# ---------------------------------------------------------------------------


def _site_now(database, **overrides):
    """Record a fresh report for SITE and read the state a minute later."""
    from datetime import datetime, timezone

    database.record_site_report(SITE, report(generated_utc="2026-10-07T12:00:00Z", **overrides))
    now = datetime(2026, 10, 7, 12, 1, tzinfo=timezone.utc).timestamp()
    state = sites_state(database, configured={SITE}, now_epoch=now)
    return state, next(site for site in state["sites"] if site["name"] == SITE)


def test_a_sweep_that_found_damage_is_bad_not_stalled(database):
    state, site = _site_now(database, scrub={
        "state": "done", "finished_utc": "2026-10-07T11:00:00Z", "runs": 3, "ok": 2, "bad": 1,
        "problems": [{"vm": "w11", "run": "r1", "detail": "corrupt"}]})

    assert (site["scrub_bad"], site["scrub_stalled"]) == (1, 0)
    assert (state["scrub_bad"], state["scrub_stalled"]) == (1, 0)


def test_a_failed_or_old_sweep_is_stalled(database):
    state, site = _site_now(database, scrub={
        "state": "done", "finished_utc": "2026-10-04T11:00:00Z", "runs": 3, "ok": 3, "bad": 0})

    assert (site["scrub_bad"], site["scrub_stalled"]) == (0, 1)
    assert sites_summary(state)["sites_scrub_stalled"] == 1


def test_a_recent_clean_sweep_is_neither(database):
    state, site = _site_now(database, scrub={
        "state": "done", "finished_utc": "2026-10-07T11:00:00Z", "runs": 3, "ok": 3, "bad": 0})

    assert (site["scrub_bad"], site["scrub_stalled"]) == (0, 0)


def test_a_share_that_misbehaves_is_counted(database):
    state, site = _site_now(database, share_health={"canary_ok": False, "canary_seconds": 30})

    assert site["share_bad"] == 1
    assert sites_summary(state)["sites_share_bad"] == 1


def test_a_healthy_or_unprobed_share_is_not_counted(database):
    _, healthy = _site_now(database, share_health={"canary_ok": True, "nfs_retrans": 0})
    assert healthy["share_bad"] == 0


def test_the_summary_names_strangers_and_silent_agents(database):
    database.record_site_report(OTHER, report(site=OTHER))

    summary = sites_summary(sites_state(database, configured={SITE, "ACME-NEW"}))

    assert summary["sites_pending"] == 1, "OTHER reported and is not configured"
    assert summary["sites_never_reported"] == 2, "SITE and ACME-NEW are configured and silent"


def test_a_site_quiet_for_three_hours_is_stale_and_one_quiet_for_two_is_not(database):
    from datetime import datetime

    from vmbackup.health import SITE_STALE_SECONDS

    assert SITE_STALE_SECONDS == 3 * 3600, "agents report every 15 minutes now"
    database.record_site_report(SITE, report())
    received = database.list_sites()[0]["last_report_utc"]
    at = datetime.fromisoformat(received.replace("Z", "+00:00")).timestamp()

    two_hours = sites_state(database, configured={SITE}, now_epoch=at + 2 * 3600)
    four_hours = sites_state(database, configured={SITE}, now_epoch=at + 4 * 3600)

    assert (two_hours["stale"], four_hours["stale"]) == (0, 1)


def test_a_proxmox_problem_is_counted_and_a_quiet_node_is_not(database):
    state, site = _site_now(database, proxmox={"provider_storage": "bootfact-backup",
                                               "problem": "storage 'bootfact-backup' is not active on the node"})
    assert site["proxmox_bad"] == 1 and "not active" in site["proxmox_problem"]
    assert sites_summary(state)["sites_proxmox_bad"] == 1

    _, quiet = _site_now(database, proxmox={"provider_storage": "bootfact-backup", "problem": ""})
    assert quiet["proxmox_bad"] == 0
    _, other = _site_now(database)
    assert other["proxmox_bad"] == 0 and other["proxmox"] is None
