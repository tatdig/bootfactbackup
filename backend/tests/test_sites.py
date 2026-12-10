"""Fetching a remote site's report when the site cannot push it.

This is the appliance reaching out, which is the one direction the design says it
should not need — a site pushes facts and pulls nothing. It exists because the
API listens on loopback on purpose, so a site 300 miles away cannot reach it, and
the report the site already writes is read over SSH instead.

What matters here is not that ssh runs. It is what happens when the far end is a
machine this appliance does not administer: a wrong report, a report from another
site, a site that does not answer, and a key that has never seen the host before
all have to end in a clear failure and *no stored report*, because a dashboard
that shows a fresh timestamp for a report that never arrived is the failure this
whole path could introduce.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from vmbackup.config import SiteConfig
from vmbackup.db import Database
from vmbackup.sites import (
    SiteFetchError,
    fetch_report,
    fetch_sites,
    record_report,
    report_problem,
    ssh_command,
)
from vmbackup.util import utcnow_iso


def a_site(**overrides) -> SiteConfig:
    values = {
        "name": "ACME-DESK",
        "host": "203.0.113.198",
        "user": "admin",
        "id_file": "/etc/vmbackup/site-fetch.key",
        "report_path": "/var/lib/vmbackup/report.json",
        "port": 22,
        "timeout_seconds": 30,
    }
    values.update(overrides)
    return SiteConfig(**values)


def a_report(**overrides) -> dict:
    report = {
        "site": "ACME-DESK",
        "agent_version": "0.1.1",
        "hypervisor": "hyperv",
        # Stamped now: the age of a report is a fact about it, so a fixed
        # default would rot. Tests about age pass their own stamp.
        "generated_utc": utcnow_iso(),
        "vms": 1,
        "runs": 2,
        "repository": {"stored_bytes": 2013542400, "free_bytes": 1210000000000,
                       "total_bytes": 7820000000000},
        "last_error": "",
    }
    report.update(overrides)
    return report


class Completed:
    """The part of ``subprocess.CompletedProcess`` this code reads."""

    def __init__(self, stdout: bytes = b"", stderr: bytes = b"", returncode: int = 0):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


def fake_run(stdout: bytes = b"", stderr: bytes = b"", returncode: int = 0):
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return Completed(stdout, stderr, returncode)

    run.calls = calls
    return run


def test_the_fetch_uses_the_configured_key_and_fails_closed_on_host_keys():
    """The three options that keep this from becoming a hole.

    ``IdentitiesOnly`` so the configured key is the one offered — otherwise an
    agent or a default identity goes first and the site appears to refuse a key
    that was never sent. ``BatchMode`` because a prompt under a timer is a hang.
    ``StrictHostKeyChecking=yes`` because whatever answers on that port must be
    the host that was configured, not something new that happens to be there.
    """
    argv = ssh_command(a_site())

    assert argv[0] == "ssh"
    assert ["-i", "/etc/vmbackup/site-fetch.key"] == argv[1:3]
    assert "-o" in argv
    options = [argv[i + 1] for i, part in enumerate(argv) if part == "-o"]
    assert "BatchMode=yes" in options
    assert "IdentitiesOnly=yes" in options
    assert "StrictHostKeyChecking=yes" in options
    assert "ConnectTimeout=30" in options
    # The target and the remote command are separate arguments, not one string:
    # ssh reads everything after the host as the command, and a quoted blob was
    # once passed as part of the hostname.
    assert argv[-2] == "admin@203.0.113.198"
    assert argv[-1] == "cat -- /var/lib/vmbackup/report.json"


def test_a_path_with_spaces_is_quoted_for_the_remote_shell():
    """The path comes from the config, and the remote side runs it in a shell."""
    argv = ssh_command(a_site(report_path="/var/lib/vmbackup/a report.json"))

    assert argv[-1] == "cat -- '/var/lib/vmbackup/a report.json'"


def test_a_good_report_is_parsed():
    run = fake_run(stdout=json.dumps(a_report()).encode())

    report = fetch_report(a_site(), run=run)

    assert report["site"] == "ACME-DESK"
    assert run.calls[0][1]["timeout"] == 45, (
        "the whole attempt must be bounded, or a host that accepts the "
        "connection and stops talking holds a timer for ever"
    )


def test_a_site_that_does_not_answer_is_a_clear_failure_not_a_hang():
    def run(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout", 0))

    with pytest.raises(SiteFetchError) as exc:
        fetch_report(a_site(), run=run)

    assert "did not answer within 45s" in exc.value.message


def test_ssh_failing_carries_the_reason():
    run = fake_run(stderr=b"Host key verification failed.\n", returncode=255)

    with pytest.raises(SiteFetchError) as exc:
        fetch_report(a_site(), run=run)

    assert "ssh exited 255" in exc.value.message
    assert "Host key verification failed" in exc.value.message


def test_a_site_that_returns_nothing_is_not_an_empty_report():
    with pytest.raises(SiteFetchError) as exc:
        fetch_report(a_site(), run=fake_run(stdout=b"   \n"))
    assert "empty report" in exc.value.message


def test_something_that_is_not_json_is_refused():
    with pytest.raises(SiteFetchError) as exc:
        fetch_report(a_site(), run=fake_run(stdout=b"<html>login</html>"))
    assert "not JSON" in exc.value.message


def test_a_json_list_is_not_a_report():
    with pytest.raises(SiteFetchError) as exc:
        fetch_report(a_site(), run=fake_run(stdout=b"[1, 2, 3]"))
    assert "not a report object" in exc.value.message


def test_a_report_from_another_site_is_refused_and_nothing_is_stored(config_path: Path):
    """The file is fetched by name; the report has to agree with it.

    A misconfigured path at the far end could hand back a different site's
    report, and filing it under this name would silently swap two sites'
    figures.
    """
    database = Database(str(config_path.parent / "fetch.db"))
    try:
        results = fetch_sites(
            {"ACME-DESK": a_site()},
            database,
            run=fake_run(stdout=json.dumps(a_report(site="SOMEWHERE-ELSE")).encode()),
        )
        stored = database.list_sites()
    finally:
        database.close()

    assert len(results) == 1 and not results[0].ok
    assert "expected from 'ACME-DESK'" in results[0].detail
    assert stored == [], "a report from elsewhere must not be filed under this name"


def test_the_rules_are_one_function_shared_by_all_three_paths():
    """The push endpoint, `sites --ingest` and `sites --fetch` refuse the same."""
    assert report_problem(a_report()) is None
    assert "does not say which site" in report_problem({"vms": 1, "runs": 0})
    assert "expected from" in report_problem(a_report(site="OTHER"), expected="ACME-DESK")
    assert "must be numbers" in report_problem(a_report(vms="one"))
    assert "must be an object" in report_problem(a_report(repository=[1]))


def test_no_stored_report_when_the_fetch_fails(config_path: Path):
    """A failure must leave the previous report and its age untouched."""
    database = Database(str(config_path.parent / "fetch.db"))
    try:
        record_report(database, a_report(generated_utc="2026-09-01T00:00:00Z"))

        results = fetch_sites(
            {"ACME-DESK": a_site()},
            database,
            run=fake_run(stderr=b"Connection refused\n", returncode=255),
        )

        assert len(results) == 1
        assert results[0].site == "ACME-DESK"
        assert results[0].ok is False
        assert "ssh exited 255" in results[0].detail
        after = database.list_sites()[0]
        assert after["last_report_utc"] == "2026-09-01T00:00:00Z", (
            "the age of the last report is the fact this appliance stands behind; "
            "a failed fetch must not refresh it"
        )
    finally:
        database.close()


def test_one_site_failing_does_not_stop_another(config_path: Path):
    """Independent hosts on independent links: each outcome is reported."""
    database = Database(str(config_path.parent / "fetch.db"))
    answers = {
        "203.0.113.198": json.dumps(a_report(site="ACME-DESK")).encode(),
        "10.0.0.9": b"",
    }

    def run(argv, **kwargs):
        host = argv[-2].split("@", 1)[1]
        payload = answers[host]
        if not payload:
            return Completed(b"", b"Connection refused\n", 255)
        return Completed(payload, b"", 0)

    try:
        results = fetch_sites(
            {"ACME-DESK": a_site(), "OTHER": a_site(name="OTHER", host="10.0.0.9")},
            database,
            run=run,
        )
        stored = [row["name"] for row in database.list_sites()]
    finally:
        database.close()

    by_name = {r.site: r for r in results}
    assert by_name["ACME-DESK"].ok is True
    assert by_name["OTHER"].ok is False
    assert stored == ["ACME-DESK"], "only the site that answered has a report stored"
    assert [r.site for r in results] == ["ACME-DESK", "OTHER"], (
        "sites are visited in a stable order, so a log reads the same each time"
    )


def test_fetching_a_site_that_is_not_configured_says_what_is(config_path: Path):
    database = Database(str(config_path.parent / "fetch.db"))
    try:
        with pytest.raises(SiteFetchError) as exc:
            fetch_sites({"ACME-DESK": a_site()}, database, only="NOPE")
    finally:
        database.close()

    assert "no site named 'NOPE' is configured" in exc.value.message
    assert "ACME-DESK" in exc.value.message


# ---------------------------------------------------------------------------
# The timer that runs the fetch
# ---------------------------------------------------------------------------


def unit_text(name: str) -> str:
    root = Path(__file__).resolve().parents[2] / "deploy" / "systemd"
    return (root / name).read_text(encoding="utf-8")


def test_the_fetch_service_runs_the_command_and_can_read_the_key():
    """Three things in this unit are load-bearing, and none is obvious.

    ``ReadWritePaths`` has to include the database directory or the fetch cannot
    record what it read; ``ProtectHome=read-only`` still lets ssh read the key and
    known_hosts under ``/root`` (read-only, not hidden); and the command is
    exactly the one an operator runs by hand, so a timer failure is reproducible
    without guessing at flags. ``HOME`` is set for determinism rather than
    necessity — measured 2026-09-21, the fetch works with it unset too.
    """
    text = unit_text("vmbackup-sites.service")

    assert "ExecStart=/opt/vmbackup-venv/bin/vmbackup sites --fetch" in text
    assert "Environment=HOME=/root" in text
    assert "Environment=VMBACKUP_CONFIG=/etc/vmbackup/config.yaml" in text
    assert "/var/lib/vmbackup" in text
    assert "ProtectHome=read-only" in text, "ssh still has to read /root/.ssh"
    assert "Type=oneshot" in text


def test_the_fetch_timer_matches_the_rate_a_site_writes():
    """The site's intake runs every 15 minutes, so fetching faster is dialling it
    for nothing; slower would show figures older than the site has."""
    text = unit_text("vmbackup-sites.timer")

    assert "OnUnitActiveSec=15min" in text
    assert "Persistent=true" in text
    assert "WantedBy=timers.target" in text


def test_install_sh_installs_the_units_and_generates_the_key():
    """The pieces an operator never types by hand, checked where they are written."""
    deploy = Path(__file__).resolve().parents[2] / "deploy"
    # The units are install-units.sh's, which install.sh and upgrade-manager.sh run.
    installer = (deploy / "install.sh").read_text(encoding="utf-8") + (deploy / "install-units.sh").read_text()
    assert 'bash "${SCRIPT_DIR}/install-units.sh" "${CONFIG}"' in installer

    assert "vmbackup-sites.service" in installer
    assert "vmbackup-sites.timer" in installer
    assert "site-fetch.key" in installer
    assert "ssh-keygen" in installer
    assert "known_hosts" in installer, (
        "the fetch fails closed on an unknown host key, so the installer has to "
        "say how to add one"
    )


def test_a_report_says_which_hypervisor_the_agent_actually_is():
    """The intake is shared across hypervisors now, so it must not claim one.

    The appliance stores this field and shows it to whoever reads the site next:
    an agent that says "hyperv" while running on VMware is a record that misleads,
    and it did, for the first hour of the first VMware deployment.
    """
    import importlib.util
    from pathlib import Path

    script = Path(__file__).resolve().parent.parent.parent / "deploy" / "agent" / "site-intake.py"
    spec = importlib.util.spec_from_file_location("vmbackup_site_intake", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    # The live site's behaviour is unchanged: no flag means Hyper-V.
    assert module.agent_identity("ACME-DESK", "0.1.1")["hypervisor"] == "hyperv"
    assert module.agent_capabilities()["hypervisor"] == "hyperv"

    # And an agent can say what it is.
    identity = module.agent_identity("ACME-VMWARE", "0.1.1", "vmware")
    capabilities = module.agent_capabilities("vmware")
    assert identity["hypervisor"] == "vmware"
    assert capabilities["hypervisor"] == "vmware"
    assert identity["name"] == "ACME-VMWARE"
    # The capability that decides what may be sent where: what this agent's job
    # runner implements *for this hypervisor*, because the declaration and the
    # refusal are the same fact — so it grows when the runner does, and not
    # before. `bootcheck` drives WinRM, so it is Hyper-V only: a vmware agent
    # that advertised it would promise a kind it breaks on the first delivery.
    from vmbackup.sitejobs import IMPLEMENTED_JOB_KINDS, job_kinds_for

    assert capabilities["job_kinds"] == list(job_kinds_for("vmware"))
    assert capabilities["job_kinds"] == ["verify", "storage", "verdicts", "pause", "resume", "rename"]
    assert "bootcheck" not in capabilities["job_kinds"]
    assert "verify" in capabilities["job_kinds"]
    # The build still implements it; it is the *machine* that differs.
    assert "bootcheck" in IMPLEMENTED_JOB_KINDS
    assert module.agent_capabilities("hyperv")["job_kinds"] == [
        "capture", "verify", "bootcheck", "storage", "verdicts", "pause", "resume", "rename",
        "schedules"]


def test_install_sh_does_not_require_vddk():
    """TODO P27: the manager backs up and restores nothing itself, and the owner
    removed VDDK for its licence - the installer must not demand it back."""
    script = (Path(__file__).resolve().parents[2] / "deploy" / "install.sh").read_text()
    assert "nbdkit-vddk-plugin" not in script
    assert "vmware-vix-disklib" not in script


def test_the_manager_keeps_its_journal_on_disk():
    # In /run it held 2 hours (root-exec audit records), and a 3-day bundle held 2 hours (2026-11-03).
    units = (Path(__file__).resolve().parents[2] / "deploy" / "install-units.sh").read_text()
    assert "'Storage=persistent' 'SystemMaxUse=8G'" in units
    assert units.index("bootfact-persistent.conf") < units.index("journalctl --flush")
