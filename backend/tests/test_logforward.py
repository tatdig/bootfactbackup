"""The agents' audit trail and log forwarding (vmbackup.agentlogging, vmbackup.logforward).

The agent half is tested against a throwaway /etc under tmp_path with every
command it would run recorded instead; the manager half against a real database
and a real ssh-keygen signature, so the bundle is the one an agent would check.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tarfile
import time
from pathlib import Path

import pytest

from vmbackup import agentlogging, logforward
from vmbackup.config import load_config
from vmbackup.db import Database
from vmbackup.errors import BadRequestError, ConfigError
from vmbackup.health import site_problems, sites_state, sites_summary

REPO = Path(__file__).resolve().parents[2]
LAB = {"host": "syslog.lab", "port": 514, "protocol": "tcp"}


# --- the agent half -----------------------------------------------------------


@pytest.mark.parametrize("host", ['syslog.lab" port="1', "a b", "", "-x", "x;rm", "a" * 300, "host/1"])
def test_a_target_that_could_carry_rsyslog_syntax_is_refused(host):
    with pytest.raises(agentlogging.LoggingError):
        agentlogging.check_target(host, 514, "tcp")


def test_a_target_is_a_name_or_an_address_a_port_and_tcp_or_udp():
    assert agentlogging.check_target("198.51.100.6", "514", "udp") == {
        "host": "198.51.100.6", "port": 514, "protocol": "udp"}
    assert agentlogging.check_target("fd00::6", 6514, "tcp")["host"] == "fd00::6"
    for port, protocol in ((0, "tcp"), (65536, "tcp"), ("x", "tcp"), (514, "relp")):
        with pytest.raises(agentlogging.LoggingError):
            agentlogging.check_target("syslog.lab", port, protocol)


def test_the_forwarding_file_says_what_it_forwards_to_and_queues_on_disk():
    text = agentlogging.forward_text(LAB)
    assert agentlogging.parse_forward(text) == LAB
    assert 'target="syslog.lab" port="514" protocol="tcp"' in text
    assert 'queue.saveOnShutdown="on"' in text and 'action.resumeRetryCount="-1"' in text
    # the audit trail is forwarded first, then kept out of /var/log/messages
    assert text.index("omfwd") < text.index("local6.* stop")


@pytest.fixture()
def agent(tmp_path, monkeypatch):
    """A throwaway agent: its /etc, /var and /root under tmp_path; commands recorded."""
    paths = {
        "AUDIT_RULES": tmp_path / "etc/audit/rules.d/90-forensics.rules",
        "AUDIT_PLUGIN": tmp_path / "etc/audit/plugins.d/syslog.conf",
        "JOURNALD_DROPIN": tmp_path / "etc/systemd/journald.conf.d/bootfact-offsite.conf",
        "RSYSLOG_DIR": tmp_path / "etc/rsyslog.d",
        "FORWARD_CONF": tmp_path / "etc/rsyslog.d/90-bootfact-forward.conf",
        "STATE_FILE": tmp_path / "var/lib/vmbackup/logging.json",
        "QUEUE_DIRS": (tmp_path / "var/lib/rsyslog",),
    }
    for name, value in paths.items():
        monkeypatch.setattr(agentlogging, name, value)
    paths["RSYSLOG_DIR"].mkdir(parents=True)
    audisp = tmp_path / "sbin/audisp-syslog"
    audisp.parent.mkdir()
    audisp.write_text("#!/bin/sh\n")
    audisp.chmod(0o755)
    monkeypatch.setattr(agentlogging, "AUDISP_SYSLOG", (str(audisp),))
    (tmp_path / "var/log").mkdir(parents=True)
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(agentlogging, "JOURNAL_DIR", tmp_path / "var/log/journal")
    monkeypatch.setattr(agentlogging, "SET_ASIDE_ROOT", root)
    monkeypatch.setattr(agentlogging, "docker_host", lambda: False)
    calls = []
    units = {"auditd": "active", "rsyslog": "active"}
    loaded = {"root-exec", "mnt-delete"}

    def run(argv, timeout=30):
        calls.append(argv)
        if argv[:2] == ["systemctl", "is-active"]:
            return subprocess.CompletedProcess(argv, 0, units.get(argv[2], "inactive") + "\n", "")
        if argv[:2] == ["auditctl", "-l"]:
            return subprocess.CompletedProcess(argv, 0, "".join(f"-a always,exit -S execve -F key={k}\n"
                                                                 for k in sorted(loaded)), "")
        if argv[0] == "ss":
            return subprocess.CompletedProcess(argv, 0, "0 0 10.0.0.2:41000 192.0.2.6:514\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(agentlogging, "_run", run)
    monkeypatch.setattr(agentlogging.shutil, "which", lambda tool: f"/usr/bin/{tool}" if tool != "restorecon" else None)
    monkeypatch.setattr(agentlogging.socket, "getaddrinfo",
                        lambda *a, **k: [(None, None, None, None, ("192.0.2.6", 514))])
    return {"tmp": tmp_path, "calls": calls, "units": units, "root": root, "loaded": loaded, **paths}


def test_the_baseline_writes_the_audit_rules_the_plugin_and_an_hourly_journal(agent):
    changed = agentlogging.baseline(log=lambda m: None)
    rules = agent["AUDIT_RULES"].read_text()
    assert "-k root-exec" in rules and "-k mnt-delete" in rules and "-F dir=/mnt" in rules
    assert oct(agent["AUDIT_RULES"].stat().st_mode & 0o777) == "0o600"
    assert "args = LOG_INFO LOG_LOCAL6" in agent["AUDIT_PLUGIN"].read_text()
    assert "MaxFileSec=1h" in agent["JOURNALD_DROPIN"].read_text()
    assert len(changed) == 3
    assert ["systemctl", "restart", "systemd-journald"] in agent["calls"]
    # auditd refuses systemctl restart; service(8) is its way
    assert ["service", "auditd", "restart"] in agent["calls"]
    agent["calls"].clear()
    assert agentlogging.baseline(log=lambda m: None) == []
    assert ["service", "auditd", "restart"] not in agent["calls"], "nothing changed, nothing restarted"


def test_a_docker_host_records_root_from_login_sessions_only(agent, monkeypatch):
    monkeypatch.setattr(agentlogging, "docker_host", lambda: True)
    agentlogging.baseline(log=lambda m: None)
    rules = agent["AUDIT_RULES"].read_text()
    assert rules.count("-F euid=0 -F auid!=4294967295 -k root-exec") == 2
    assert "-k mnt-delete" in rules and agentlogging.status()["audit"]["scope"] == "sessions"


def test_the_same_rules_under_another_name_are_set_aside(agent):
    other = agent["AUDIT_RULES"].parent / "50-hand.rules"
    other.parent.mkdir(parents=True)
    other.write_text("-a always,exit -F arch=b64 -S execve -F euid=0 -k root-exec\n")
    keep = agent["AUDIT_RULES"].parent / "audit.rules"
    keep.write_text("-D\n-b 8192\n")
    agentlogging.baseline(log=lambda m: None)
    assert not other.exists() and keep.exists()
    assert [p.name for p in agent["root"].glob("before-bootfact-logging-*/*")] == ["50-hand.rules"]


def test_rules_written_but_not_loaded_fail_the_baseline_and_show_in_the_status(agent):
    agent["loaded"].clear()
    with pytest.raises(agentlogging.LoggingError, match="written but not loaded"):
        agentlogging.baseline(log=lambda m: None)
    assert ["augenrules", "--load"] in agent["calls"], "it tried to load them"
    assert agentlogging.status()["audit"]["loaded"] is False
    verdict = logforward.assess("ACME-WINPC", UNMANAGED, reported(audit={"rules": True, "loaded": False,
                                                                      "plugin": True, "auditd": "active"}), FRESH)
    assert "written but not loaded" in verdict["problem"]


def test_rocky_10_gets_audit_rules_when_auditctl_is_missing(agent, monkeypatch):
    present = {"dnf", "rsyslogd", "augenrules", "logger", "ss"}
    monkeypatch.setattr(agentlogging.shutil, "which",
                        lambda tool: f"/usr/bin/{tool}" if tool in present else None)
    real = agentlogging._run

    def run(argv, timeout=30):
        if argv[:4] == ["dnf", "-q", "-y", "install"] and "audit-rules" in argv:
            present.add("auditctl")
        return real(argv, timeout)
    monkeypatch.setattr(agentlogging, "_run", run)
    agentlogging.baseline(log=lambda m: None)
    assert ["dnf", "-q", "-y", "install", "audit-rules"] in agent["calls"]
    assert ["systemctl", "enable", "audit-rules"] in agent["calls"]


def test_no_auditctl_at_all_is_refused(agent, monkeypatch):
    monkeypatch.setattr(agentlogging.shutil, "which", lambda tool: None if tool == "auditctl" else f"/usr/bin/{tool}")
    with pytest.raises(agentlogging.LoggingError, match="never be loaded"):
        agentlogging.baseline(log=lambda m: None)


def test_the_baseline_fails_out_loud_when_auditd_does_not_run(agent):
    agent["units"]["auditd"] = "failed"
    with pytest.raises(agentlogging.LoggingError, match="auditd is not running"):
        agentlogging.baseline(log=lambda m: None)


def test_forwarding_sets_a_hand_made_forward_aside_and_sends_a_test_line(agent):
    hand = agent["RSYSLOG_DIR"] / "90-forward-syslog-lab.conf"
    hand.write_text('*.* action(type="omfwd" target="syslog.lab" port="514" protocol="tcp")\n')
    legacy = agent["RSYSLOG_DIR"] / "60-old.conf"
    legacy.write_text("*.* @@10.0.0.9:514\n")
    unrelated = agent["RSYSLOG_DIR"] / "20-ufw.conf"
    unrelated.write_text(":msg,contains,\"[UFW \" /var/log/ufw.log\n")
    assert len(agentlogging.other_forwarding(agent["RSYSLOG_DIR"])) == 2
    agentlogging.forward("syslog.lab", 514, "tcp", log=lambda m: None)
    assert agentlogging.parse_forward(agent["FORWARD_CONF"].read_text()) == LAB
    assert not hand.exists() and not legacy.exists() and unrelated.exists()
    kept = list(agent["root"].glob("before-bootfact-logging-*/*"))
    assert sorted(p.name for p in kept) == ["60-old.conf", "90-forward-syslog-lab.conf"]
    calls = agent["calls"]
    assert ["rsyslogd", "-N1"] in calls and ["systemctl", "restart", "rsyslog"] in calls
    assert calls.index(["rsyslogd", "-N1"]) < calls.index(["systemctl", "restart", "rsyslog"])
    assert any(c[:4] == ["logger", "-p", "local6.info", "-t"] for c in calls)
    state = json.loads(agent["STATE_FILE"].read_text())
    assert state["forward"] == LAB and len(state["set_aside"]) == 2


def test_a_configuration_rsyslog_refuses_is_put_back(agent, monkeypatch):
    agent["FORWARD_CONF"].write_text(agentlogging.forward_text(LAB))
    before = agent["FORWARD_CONF"].read_text()
    real = agentlogging._run

    def run(argv, timeout=30):
        if argv == ["rsyslogd", "-N1"]:
            return subprocess.CompletedProcess(argv, 1, "", "error during parsing")
        return real(argv, timeout)
    monkeypatch.setattr(agentlogging, "_run", run)
    with pytest.raises(agentlogging.LoggingError, match="put back"):
        agentlogging.forward("10.0.0.5", 1514, "udp", log=lambda m: None)
    assert agent["FORWARD_CONF"].read_text() == before


def test_off_removes_ours_and_any_other(agent):
    agent["FORWARD_CONF"].write_text(agentlogging.forward_text(LAB))
    (agent["RSYSLOG_DIR"] / "50-hand.conf").write_text('*.* action(type="omfwd" target="x")\n')
    agentlogging.off(log=lambda m: None)
    assert not agent["FORWARD_CONF"].exists() and not (agent["RSYSLOG_DIR"] / "50-hand.conf").exists()
    assert json.loads(agent["STATE_FILE"].read_text())["forward"] is None


def test_the_status_says_what_is_in_force(agent):
    agentlogging.baseline(log=lambda m: None)
    agent["FORWARD_CONF"].write_text(agentlogging.forward_text({"host": "syslog.lab", "port": 514, "protocol": "tcp"}))
    queue = agent["QUEUE_DIRS"][0]
    queue.mkdir(parents=True)
    (queue / "bootfact_fwd.00000001").write_bytes(b"x" * 2048)
    state = agentlogging.status()
    assert state["forward"] == LAB and state["rsyslog"] == "active" and state["connected"] is True
    assert state["queue_bytes"] == 2048 and state["other_forwarding"] == []
    assert state["audit"] == {"rules": True, "scope": "all", "loaded": True, "plugin": True, "auditd": "active"}
    assert state["journal"] == {"persistent": True, "hourly": True}


def test_the_status_never_raises(monkeypatch):
    monkeypatch.setattr(agentlogging, "_read", lambda path: (_ for _ in ()).throw(RuntimeError("boom")))
    assert "boom" in agentlogging.status()["problem"]


def test_the_agent_script_needs_nothing_but_the_standard_library():
    source = Path(agentlogging.__file__).read_text()
    assert source.startswith("#!/usr/bin/python3\n")
    imported = {line.split()[1].split(".")[0] for line in source.splitlines()
                if line.startswith(("import ", "from ")) and not line.startswith("from __future__")}
    assert imported <= {"json", "os", "re", "shutil", "socket", "subprocess", "sys", "time", "pathlib", "typing"}


# --- the setting -------------------------------------------------------------


SITES = """
sites:
  ACME-PVE:
    host: 192.0.2.7
    user: admin
  ACME-DOCKER:
    host: 192.0.2.8
    user: backupagent
"""


@pytest.fixture()
def config(config_path, tmp_path):
    config_path.write_text(config_path.read_text() + SITES + f"""
journals:
  enabled: true
  dir: {tmp_path / 'journals'}
  hosts:
    ACME-PVE: admin@192.0.2.7
log_forwarding:
  host: syslog.lab
  sites:
    ACME-DOCKER: {{host: ""}}
""")
    return load_config(str(config_path))


@pytest.fixture()
def database(config):
    db = Database(config.api.database)
    try:
        yield db
    finally:
        db.close()


def test_a_log_forwarding_section_means_managed_with_sites_of_their_own(config):
    settings = config.log_forwarding
    assert settings.managed and settings.default.host == "syslog.lab" and settings.default.port == 514
    assert settings.sites["ACME-DOCKER"].host == ""
    assert logforward.desired(settings, "ACME-PVE") == {"managed": True, "forward": LAB, "source": "default"}
    assert logforward.desired(settings, "ACME-DOCKER") == {"managed": True, "forward": None, "source": "site"}


def test_no_section_is_unmanaged_and_a_bad_host_is_a_config_error(config_path):
    text = config_path.read_text()
    assert not load_config(str(config_path)).log_forwarding.managed
    config_path.write_text(text + "\nlog_forwarding:\n  host: 'syslog.lab\" x=\"1'\n")
    with pytest.raises(ConfigError, match="log_forwarding"):
        load_config(str(config_path))


def test_the_page_overrides_the_file_and_is_validated_first(config, database):
    with pytest.raises(BadRequestError):
        logforward.update_settings(config, database, {"managed": True, "default": {"host": "a b"}})
    with pytest.raises(BadRequestError, match="not a site"):
        logforward.update_settings(config, database, {"managed": True, "default": {}, "sites": {"NOPE": {}}})
    assert database.get_setting(logforward.SETTINGS_KEY) is None, "nothing half-checked is stored"
    result = logforward.update_settings(config, database, {
        "managed": True, "default": {"host": "10.0.0.5", "port": 1514, "protocol": "udp"},
        "sites": {"ACME-PVE": {"host": ""}}})
    assert result["source"] == "database" and result["default"] == {"host": "10.0.0.5", "port": 1514, "protocol": "udp"}
    settings = logforward.effective(config, database)
    assert logforward.desired(settings, "ACME-PVE")["forward"] is None
    assert logforward.desired(settings, "ACME-DOCKER")["forward"]["host"] == "10.0.0.5"
    logforward.update_settings(config, database, {}, reset=True)
    assert logforward.effective(config, database) == config.log_forwarding


def test_a_corrupt_stored_value_lets_the_file_decide(config, database):
    database.set_setting(logforward.SETTINGS_KEY, json.dumps({"managed": "yes", "default": {"host": "a b"}}))
    assert logforward.effective(config, database).default.host == "syslog.lab"
    assert logforward.effective(config, database).managed is True


# --- judging an agent -------------------------------------------------------------


def reported(**overrides):
    body = {"version": 1, "forward": LAB, "rsyslog": "active", "connected": True, "queue_bytes": 0,
            "other_forwarding": [], "audit": {"rules": True, "plugin": True, "auditd": "active"},
            "journal": {"persistent": True, "hourly": True}}
    body.update(overrides)
    return body


MANAGED = {"managed": True, "forward": LAB, "source": "default"}
UNMANAGED = {"managed": False, "forward": None, "source": "unmanaged"}
FRESH = {"listed": True, "newest_utc": "x", "age_seconds": 600}
UNLISTED = {"listed": False, "newest_utc": "", "age_seconds": -1}


def test_an_agent_that_forwards_as_set_is_in_order_and_off_the_machine():
    verdict = logforward.assess("ACME-PVE", MANAGED, reported(), UNLISTED)
    assert verdict == {"problem": "", "offsite": True, "forwarding_ok": True}
    assert logforward.in_order(MANAGED, reported())


def test_a_disconnected_forward_does_not_count_but_a_fresh_journal_does():
    verdict = logforward.assess("ACME-PVE", MANAGED, reported(connected=False, queue_bytes=3 * 2**20), FRESH)
    assert "not connected to syslog.lab:514 (3.0 MiB waiting" in verdict["problem"]
    assert verdict["offsite"] is True and not verdict["forwarding_ok"]
    verdict = logforward.assess("ACME-PVE", MANAGED, reported(connected=False), UNLISTED)
    assert verdict["offsite"] is False and "not in journals.hosts" in verdict["problem"]


def test_a_wrong_forward_says_what_it_should_be_and_where_the_push_stands():
    push = {"desired": json.dumps(LAB, sort_keys=True), "utc": "2026-10-16T14:00:00Z", "ok": False,
            "output": "refused: the signature does not verify"}
    verdict = logforward.assess("ACME-PVE", MANAGED, reported(forward=None), FRESH, push)
    assert "does not forward (should be syslog.lab:514 (tcp)); the push failed: refused" in verdict["problem"]


def test_unaudited_root_is_a_problem_whatever_the_forwarding():
    verdict = logforward.assess("ACME-PVE", UNMANAGED, reported(audit={"rules": False, "plugin": True, "auditd": "inactive"}), FRESH)
    assert "commands run as root are not recorded" in verdict["problem"] and "auditd is inactive" in verdict["problem"]


def test_an_agent_too_old_to_say_is_asked_to_update_and_judged_by_its_journal_only():
    verdict = logforward.assess("ACME-PVE", UNMANAGED, None, UNLISTED)
    assert verdict["offsite"] is None and "update it" in verdict["problem"]
    assert "nothing copies" not in verdict["problem"], "silence is not evidence of no forwarding"
    assert logforward.assess("ACME-PVE", UNMANAGED, None, FRESH)["offsite"] is True


def test_a_hand_made_forward_counts_only_where_the_manager_does_not_set_it():
    hand = reported(forward=None, other_forwarding=["90-forward-syslog-lab.conf: *.* action(...)"])
    assert logforward.assess("ACME-PVE", UNMANAGED, hand, UNLISTED) == {"problem": "", "offsite": True, "forwarding_ok": True}
    managed = logforward.assess("ACME-PVE", MANAGED, hand, UNLISTED)
    assert "not set by the manager" in managed["problem"] and managed["offsite"] is False


def test_a_stale_journal_copy_is_not_off_the_machine():
    old = {"listed": True, "newest_utc": "x", "age_seconds": 5 * 3600}
    verdict = logforward.assess("ACME-PVE", MANAGED, reported(rsyslog="failed"), old)
    assert verdict["offsite"] is False and "last copied here 5 h ago" in verdict["problem"]
    assert "rsyslog is failed" in verdict["problem"]


# --- the push ------------------------------------------------------------------


def test_a_push_is_due_once_and_then_waits_for_the_agent_to_say_so():
    now = time.time()
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 60))
    later = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    want = json.dumps(LAB, sort_keys=True)
    wrong = reported(forward=None)
    assert logforward.push_due(MANAGED, wrong, None, later, now)
    assert not logforward.push_due(UNMANAGED, wrong, None, later, now)
    assert not logforward.push_due(MANAGED, reported(), None, later, now)
    ok = {"desired": want, "utc": stamp, "ok": True}
    assert not logforward.push_due(MANAGED, wrong, ok, stamp, now), "no report since the push yet"
    assert not logforward.push_due(MANAGED, None, ok, later, now), "an old agent cannot say: trust the push"
    assert not logforward.push_due(MANAGED, wrong, ok, later, now), "still differs, but retried only hourly"
    assert logforward.push_due(MANAGED, wrong, ok, later, now + logforward.RETRY_SECONDS + 1)
    failed = {"desired": want, "utc": stamp, "ok": False}
    assert not logforward.push_due(MANAGED, wrong, failed, later, now)
    assert logforward.push_due(MANAGED, wrong, failed, later, now + logforward.RETRY_SECONDS + 1)
    other = {"desired": json.dumps(None), "utc": stamp, "ok": True}
    assert logforward.push_due(MANAGED, wrong, other, stamp, now), "a new setting is pushed at once"


@pytest.fixture()
def signing_key(tmp_path):
    key = tmp_path / "update-signing.key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    return key


def test_the_bundle_is_one_an_agent_accepts(tmp_path, signing_key):
    bundle = logforward.build_bundle(LAB, tmp_path / "logging.tgz", signing_key=str(signing_key))
    with tarfile.open(bundle) as tar:
        names = sorted(m.name for m in tar.getmembers() if m.isfile())
        tar.extractall(tmp_path / "x")
    assert names == ["agent-update/SHA256SUMS", "agent-update/SHA256SUMS.sig", "agent-update/forward.args",
                     "agent-update/install.sh", "agent-update/vmbackup-logging"]
    top = tmp_path / "x/agent-update"
    assert (top / "forward.args").read_text() == "forward syslog.lab 514 tcp\n"
    assert os.access(top / "install.sh", os.X_OK)
    # vmbackup-agent-update-apply's own checks: every file listed and matching ...
    sums = (top / "SHA256SUMS").read_text().splitlines()
    listed = sorted(line.split(" ", 2)[2].removeprefix("./") for line in sums)
    assert listed == ["forward.args", "install.sh", "vmbackup-logging"]
    for line in sums:
        digest, _, name = line.partition("  ")
        assert hashlib.sha256((top / name).read_bytes()).hexdigest() == digest
    # ... and signed by the pinned key, in the namespace it verifies
    signers = tmp_path / "allowed"
    signers.write_text("bootfact-update " + (signing_key.with_suffix(".key.pub")).read_text())
    verified = subprocess.run(["ssh-keygen", "-Y", "verify", "-f", str(signers), "-I", "bootfact-update",
                               "-n", "bootfact-update", "-s", str(top / "SHA256SUMS.sig")],
                              stdin=open(top / "SHA256SUMS", "rb"), capture_output=True)
    assert verified.returncode == 0, verified.stderr
    install = (top / "install.sh").read_text()
    assert "sha256sum --quiet -c SHA256SUMS" in install and "vmbackup-logging baseline" in install
    assert install.index("baseline") < install.index('"${ARGS[@]}"')
    assert logforward.forward_args(None) == ["off"]


def test_no_signing_key_no_bundle(tmp_path):
    with pytest.raises(RuntimeError, match="unsigned"):
        logforward.build_bundle(LAB, tmp_path / "x.tgz", signing_key=str(tmp_path / "none"))


def test_reconcile_pushes_where_it_differs_records_it_and_waits(config, database):
    database.record_site_report("ACME-PVE", {"site": "ACME-PVE", "generated_utc": "2026-10-16T10:00:00Z",
                                           "logging": reported(forward=None)})
    database.record_site_report("ACME-DOCKER", {"site": "ACME-DOCKER", "generated_utc": "2026-10-16T10:00:00Z",
                                              "logging": reported(forward=None)})
    sent = []

    def build(forward, out):
        out.write_text(json.dumps(forward))
        return out

    def send(site, bundle):
        sent.append((site.name, json.loads(Path(bundle).read_text())))
        return {"ok": site.name == "ACME-PVE", "output": "logging applied" if site.name == "ACME-PVE" else "Permission denied"}
    outcomes = logforward.reconcile(config, database, build=build, send=send, log=lambda m: None)
    assert sent == [("ACME-PVE", LAB)], "ACME-DOCKER is set to none and has none: nothing to push"
    assert outcomes[0]["ok"] and logforward.pushes(database)["ACME-PVE"]["ok"]
    assert logforward.reconcile(config, database, build=build, send=send, log=lambda m: None) == []
    database.record_site_report("ACME-DOCKER", {"site": "ACME-DOCKER", "generated_utc": "2026-10-16T10:00:00Z",
                                              "logging": reported()})
    outcomes = logforward.reconcile(config, database, build=build, send=send, log=lambda m: None)
    assert [o["site"] for o in outcomes] == ["ACME-DOCKER"] and not outcomes[0]["ok"]
    assert "Permission denied" in logforward.pushes(database)["ACME-DOCKER"]["output"]


def test_an_unmanaged_estate_is_never_pushed_to(config, database):
    logforward.update_settings(config, database, {"managed": False, "default": {}})
    database.record_site_report("ACME-PVE", {"site": "ACME-PVE", "generated_utc": "2026-10-16T10:00:00Z"})
    assert logforward.reconcile(config, database, build=None, send=None, log=lambda m: None) == []


# --- the site's problems and /monitor -----------------------------------------------


def test_a_logging_problem_is_a_site_problem_and_a_monitoring_number(config, database, tmp_path):
    database.record_site_report("ACME-PVE", {"site": "ACME-PVE", "generated_utc": "2026-10-16T10:00:00Z",
                                           "logging": reported(audit={"rules": False, "plugin": True, "auditd": "active"})})
    database.record_site_report("ACME-DOCKER", {"site": "ACME-DOCKER", "generated_utc": "2026-10-16T10:00:00Z",
                                              "logging": reported(forward=None)})
    pulled = tmp_path / "journals/ACME-DOCKER/m/system@1.journal.zst"
    state = sites_state(database, configured=set(config.sites), config=config)
    by_name = {s["name"]: s for s in state["sites"]}
    assert by_name["ACME-PVE"]["logging_bad"] == 1 and "not recorded" in by_name["ACME-PVE"]["logging_problem"]
    assert by_name["ACME-DOCKER"]["logs_offsite"] == 0, "no forwarding, not in journals.hosts"
    assert not pulled.exists()
    assert sites_summary(state)["sites_logging_bad"] == 2
    kinds = {(p["site"], p["kind"]) for p in site_problems(state, today="2026-10-16")}
    assert ("ACME-PVE", "logging") in kinds and ("ACME-DOCKER", "logging") in kinds
    without = sites_state(database, configured=set(config.sites))
    assert {s["name"]: s["logs_offsite"] for s in without["sites"]}["ACME-DOCKER"] == -1, \
        "no configuration: no journal evidence either way"


def test_the_journal_copy_is_read_from_what_the_manager_kept(config, tmp_path):
    kept = tmp_path / "journals/ACME-PVE/0123/system@x.journal.zst"
    kept.parent.mkdir(parents=True)
    kept.write_bytes(b"x")
    stamp = time.time() - 1800
    os.utime(kept, (stamp, stamp))
    copy = logforward.journal_copy(config, "ACME-PVE")
    assert copy["listed"] and 1700 < copy["age_seconds"] < 1900
    assert logforward.journal_copy(config, "ACME-DOCKER") == {"listed": False, "newest_utc": "", "age_seconds": -1}


# --- where it is wired in -------------------------------------------------------------


def test_the_agent_reports_its_logging():
    intake = (REPO / "deploy/agent/site-intake.py").read_text()
    assert '"logging": site_logging(),' in intake and "agentlogging.status()" in intake


def test_every_way_onto_an_agent_installs_the_baseline():
    for path in ("deploy/agent/agent-update-install.sh", "deploy/docker/install-agent.sh"):
        text = (REPO / path).read_text()
        assert "vmbackup/agentlogging.py /usr/local/sbin/vmbackup-logging" in text, path
        assert "/usr/local/sbin/vmbackup-logging baseline" in text, path
    init = (REPO / "deploy/agent/vmbackup-agent-init").read_text()
    assert "/usr/local/sbin/vmbackup-logging baseline" in init
    ubuntu = (REPO / "deploy/ubuntu/prepare-agent-guest.sh").read_text()
    assert "auditd audispd-plugins rsyslog" in ubuntu and "vmbackup-logging baseline" in ubuntu


def test_the_template_keeps_rsyslog_off_drops_the_source_forwarding_and_needs_the_trail():
    build = (REPO / "deploy/agent/build-agent-template.sh").read_text()
    remove = build[build.index("dnf -q -y remove"):build.index(">/dev/null 2>&1 || log \"  (some packages")]
    assert "rsyslog" not in remove
    assert "dnf -q -y install rsyslog audit audispd-plugins" in build
    assert "systemctl disable rsyslog" in build
    assert "dnf -q -y install audit-rules" in build and "command -v auditctl >/dev/null 2>&1 || audit_ok=0" in build
    assert 'rm -f "$MOUNT/etc/rsyslog.d/90-bootfact-forward.conf"' in build
    assert '--exclude=\'/var/lib/rsyslog/*\'' in build
    assert 'sealed+=" log-forwarding"' in build and "the audit trail is incomplete" in build
    assert build.index("LOGBASE") < build.index("<<'INNER'")


@pytest.mark.skipif(not (REPO / "deploy/admins").exists(), reason="sealing by hand is not in the release")
def test_the_seal_sets_logging_while_the_build_account_still_has_sudo():
    seal = (REPO / "deploy/admins/seal-machine.sh").read_text()
    step = seal.index("== 1c. audit trail and log forwarding")
    assert seal.index("vmbackup-journal-share") < step < seal.index("vmbackup-drop-account-sudo $ACCOUNT")
    assert "vmbackup logging --args-for \"$NAME\"" in seal
    assert "^(unmanaged|off|forward" in seal, "the setting is checked before it reaches a remote shell"


def test_the_manager_pulls_journals_hourly_and_pushes_logging_on_a_timer():
    timer = (REPO / "deploy/systemd/vmbackup-journals.timer").read_text()
    assert "OnCalendar=*-*-* *:20" in timer
    service = (REPO / "deploy/systemd/vmbackup-logging.service").read_text()
    assert "ExecStart=/opt/vmbackup-venv/bin/vmbackup logging --apply" in service
    assert "vmbackup-logging.timer" in (REPO / "deploy/install-units.sh").read_text()


def test_zabbix_has_the_logging_item_and_trigger():
    template = (REPO / "deploy/monitoring/zabbix_template.yaml").read_text()
    assert "$.summary.sites_logging_bad" in template
    assert "vmbackup.site.logging_bad[{#SITE}])=1" in template
    assert "].logging_problem.first()" in template


def test_the_docker_agent_carries_and_pins_the_journal_key():
    build = (REPO / "deploy/docker/build-bundle.sh").read_text()
    assert "deploy/journals/vmbackup-journal-share" in build and 'cp "$JOURNALS_KEY" "$B/journals.key.pub"' in build
    install = (REPO / "deploy/docker/install-agent.sh").read_text()
    assert 'restrict,from="%s",command="/usr/local/bin/vmbackup-journal-share" %s vmbackup-journals-key' in install
    assert "usermod --append --groups systemd-journal" in install
    # replaced, never added twice, and written before authorized_keys is installed
    assert install.index("vmbackup-journals-key$") < install.index('install -m 0600 -o "$ACCOUNT" -g "$ACCOUNT" "$keys.new" "$keys"')


def test_the_template_leaves_every_guest_agent_on_since_each_starts_on_its_own_hypervisor_only():
    build = (REPO / "deploy/agent/build-agent-template.sh").read_text()
    assert "systemctl enable qemu-guest-agent vmtoolsd" in build
    assert "systemctl disable qemu-guest-agent vmtoolsd" not in build
    assert "would not report its address to its hypervisor" in build
