"""Where each agent's logs go, set on the manager (Hardening 8 and 10).

An agent's audit trail - every command run as root, every delete under /mnt - is
only worth something once it is off the machine: whoever has root there can
erase what is still on it. Two ways get it off, and this module watches both:

* the manager's own journal pull (vmbackup.journals): each agent's journald
  closes its file hourly (vmbackup-logging baseline) and the manager pulls the
  closed files hourly, so the trail is here within about two hours, syslog
  server or not;
* forwarding to the site's syslog server, line by line (rsyslog, disk-assisted
  queue), where the site has one. Not every site does, so it is a setting:
  ``log_forwarding:`` in config.yaml, overridden from the Settings page
  (stored in the database, like the appliance backup's settings).

The manager holds no root on an agent. A change reaches an agent the way code
does: a bundle signed with ``update-signing.key``, delivered with the update key
(Hardening 4b) - here a logging-only bundle whose install.sh installs
``vmbackup-logging`` (vmbackup.agentlogging) and runs it. :func:`reconcile` (the
``vmbackup logging --apply`` timer) sends one to each agent whose report differs
from its setting, so an agent that was down, one newly sealed and one changed by
hand are all brought back without anybody pressing anything; a failed push is
retried hourly, and every push is recorded. The agent's report (``logging``)
says what is in effect; the site's problems say what is wrong.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import tarfile
import tempfile
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import agentlogging
from .config import LogForwardingConfig, LogTarget
from .errors import BadRequestError

SETTINGS_KEY = "log_forwarding"
PUSHES_KEY = "log_forwarding_pushes"
UPDATE_KEY = "/etc/vmbackup/docker-update.key"
SIGNING_KEY = "/etc/vmbackup/update-signing.key"
#: A failed push, or one whose agent still reports otherwise, is tried again after this.
RETRY_SECONDS = 3600
#: The journal copy counts as off the machine while its newest file is younger than
#: this: an hourly file, pulled hourly, plus a pull that ran late.
JOURNAL_FRESH_SECONDS = 3 * 3600

INSTALL_SH = """\
#!/bin/bash
# A logging-only bundle (vmbackup.logforward): installs vmbackup-logging, makes the
# audit baseline so, and sets this agent's forwarding as the manager's setting says.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }
cd "$(dirname "$0")"
sha256sum --quiet -c SHA256SUMS
install -m 0755 -o root -g root vmbackup-logging /usr/local/sbin/vmbackup-logging
if command -v restorecon >/dev/null; then restorecon /usr/local/sbin/vmbackup-logging; fi
/usr/local/sbin/vmbackup-logging baseline
read -r -a ARGS < forward.args
/usr/local/sbin/vmbackup-logging "${ARGS[@]}"
# The report says so at its next pass; start one now where there is an intake.
systemctl start --no-block vmbackup-intake.service 2>/dev/null || true
echo "logging applied: ${ARGS[*]}"
"""


# ---------------------------------------------------------------------------
# the setting in force
# ---------------------------------------------------------------------------


def _target(entry: Any) -> Optional[LogTarget]:
    """A stored target, validated; None when it does not hold."""
    if not isinstance(entry, dict):
        return None
    host = str(entry.get("host") or "").strip()
    protocol = str(entry.get("protocol") or "tcp").strip().lower()
    port = entry.get("port", 514)
    if not host:
        return LogTarget(host="", port=514, protocol="tcp")
    try:
        checked = agentlogging.check_target(host, port, protocol)
    except agentlogging.LoggingError:
        return None
    return LogTarget(**checked)


def stored_settings(database) -> Dict[str, Any]:
    if database is None:
        return {}
    raw = database.get_setting(SETTINGS_KEY)
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def effective(config, database) -> LogForwardingConfig:
    """The file's ``log_forwarding:`` with what the Settings page saved over it.

    A stored value that does not validate is ignored, field by field, and the
    file decides: a corrupt row must not be what points every agent's logs at
    nothing.
    """
    base: LogForwardingConfig = getattr(config, "log_forwarding", None) or LogForwardingConfig()
    stored = stored_settings(database)
    if not stored:
        return base
    managed = stored["managed"] if isinstance(stored.get("managed"), bool) else base.managed
    default = _target(stored["default"]) if "default" in stored else None
    sites = dict(base.sites)
    if isinstance(stored.get("sites"), dict):
        sites = {}
        for name, entry in stored["sites"].items():
            target = _target(entry)
            if target is not None:
                sites[str(name)] = target
    return replace(base, managed=managed, default=default or base.default, sites=sites)


def target_dict(target: Optional[LogTarget]) -> Optional[Dict[str, Any]]:
    if target is None or not target.host:
        return None
    return {"host": target.host, "port": target.port, "protocol": target.protocol}


def desired(settings: LogForwardingConfig, name: str) -> Dict[str, Any]:
    """What ``name`` should forward: ``managed`` false means leave it as it is."""
    if not settings.managed:
        return {"managed": False, "forward": None, "source": "unmanaged"}
    own = settings.sites.get(name)
    return {"managed": True,
            "forward": target_dict(own if own is not None else settings.default),
            "source": "site" if own is not None else "default"}


def forward_args(forward: Optional[Dict[str, Any]]) -> List[str]:
    """The vmbackup-logging arguments for a target (the bundle's forward.args)."""
    if not forward:
        return ["off"]
    return ["forward", forward["host"], str(forward["port"]), forward["protocol"]]


def describe(forward: Optional[Dict[str, Any]]) -> str:
    if not forward:
        return "no forwarding"
    return f"{forward['host']}:{forward['port']} ({forward['protocol']})"


def update_settings(config, database, payload: Dict[str, Any], *, reset: bool = False,
                    actor: Optional[str] = None, log=None) -> Dict[str, Any]:
    """Save the Settings page's choice; validated first, so nothing half-checked is stored.

    ``payload``: ``managed`` (bool), ``default`` ({host, port, protocol}; host ""
    for none) and ``sites`` ({name: {host, port, protocol}}: the sites that differ
    from the default; host "" turns forwarding off for that site).
    """
    if reset:
        database.delete_setting(SETTINGS_KEY)
        if log:
            log.warning(f"Log forwarding settings reset to config.yaml{f' by {actor}' if actor else ''}")
        return status_payload(config, database)
    stored: Dict[str, Any] = {}
    if not isinstance(payload.get("managed"), bool):
        raise BadRequestError("managed must be true or false")
    stored["managed"] = payload["managed"]

    def checked(entry: Any, where: str) -> Dict[str, Any]:
        if not isinstance(entry, dict):
            raise BadRequestError(f"{where} must be host, port and protocol")
        host = str(entry.get("host") or "").strip()
        if not host:
            return {"host": ""}
        try:
            return agentlogging.check_target(host, entry.get("port", 514),
                                             str(entry.get("protocol") or "tcp").strip().lower())
        except agentlogging.LoggingError as exc:
            raise BadRequestError(f"{where}: {exc}") from None

    stored["default"] = checked(payload.get("default") or {}, "the default server")
    sites = payload.get("sites") or {}
    if not isinstance(sites, dict):
        raise BadRequestError("sites must map site names to a server")
    known = set(getattr(config, "sites", {}) or {})
    stored["sites"] = {}
    for name, entry in sites.items():
        if name not in known:
            raise BadRequestError(f"{name} is not a site in config.yaml")
        stored["sites"][name] = checked(entry, name)
    database.set_setting(SETTINGS_KEY, json.dumps(stored, sort_keys=True))
    if log:
        log.warning(f"Log forwarding settings changed{f' by {actor}' if actor else ''}: "
                    f"managed={stored['managed']}, default {describe(stored['default'] if stored['default'].get('host') else None)}, "
                    f"{len(stored['sites'])} site(s) of their own")
    return status_payload(config, database)


# ---------------------------------------------------------------------------
# what an agent says, and what is wrong with it
# ---------------------------------------------------------------------------


def site_logging(payload: Any) -> Optional[Dict[str, Any]]:
    """The report's ``logging`` block; None from an agent older than it."""
    if isinstance(payload, str):
        try:
            payload = json.loads(payload) if payload else None
        except ValueError:
            return None
    block = payload.get("logging") if isinstance(payload, dict) else None
    return block if isinstance(block, dict) else None


def journal_copy(config, name: str, now: Optional[float] = None) -> Dict[str, Any]:
    """Whether the manager keeps this machine's journal, and how fresh its newest file is."""
    settings = getattr(config, "journals", None)
    listed = bool(settings and settings.enabled and name in (settings.hosts or {}))
    newest = 0.0
    if settings is not None:
        for path in Path(settings.dir).glob(f"{name}/*/*.journal.zst"):
            try:
                newest = max(newest, path.stat().st_mtime)
            except OSError:
                pass
    moment = time.time() if now is None else now
    return {
        "listed": listed,
        "newest_utc": (datetime.fromtimestamp(newest, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                       if newest else ""),
        "age_seconds": int(moment - newest) if newest else -1,
    }


def baseline_problems(reported: Dict[str, Any]) -> List[str]:
    audit = reported.get("audit") or {}
    found = []
    if not audit.get("rules"):
        found.append("no audit rules: commands run as root are not recorded")
    elif audit.get("loaded") is False:
        found.append("the audit rules are written but not loaded: commands run as root are not recorded "
                     "(auditctl missing? audit-rules on Rocky 10; vmbackup-logging baseline)")
    if not audit.get("plugin"):
        found.append("audit records do not reach the journal (audisp-syslog is off)")
    state = str(audit.get("auditd") or "absent")
    if state != "active":
        found.append(f"auditd is {state}")
    return found


def in_order(want: Dict[str, Any], reported: Optional[Dict[str, Any]]) -> bool:
    """The agent already does what its setting says (nothing to push)."""
    if not want.get("managed"):
        return True
    if reported is None or reported.get("problem"):
        return False
    return (reported.get("forward") == want.get("forward")
            and not reported.get("other_forwarding")
            and not baseline_problems(reported)
            and bool((reported.get("journal") or {}).get("hourly")))


def assess(name: str, want: Dict[str, Any], reported: Optional[Dict[str, Any]],
           journal: Optional[Dict[str, Any]], push: Optional[Dict[str, Any]] = None,
           *, has_reported: bool = True) -> Dict[str, Any]:
    """What is wrong with one agent's logging, as one sentence (empty when nothing).

    ``offsite`` is the Hardening 10 question - is the audit trail off this
    machine? - True through a forwarding that is connected (or one written by
    hand, on an unmanaged site, which cannot be checked), or a journal copy here
    younger than JOURNAL_FRESH_SECONDS; None when there is no evidence either way.
    """
    problems: List[str] = []
    forwarding_ok = False
    if not has_reported:
        return {"problem": "", "offsite": None, "forwarding_ok": False}
    if reported is None:
        problems.append("the agent does not report its logging (older than this manager: update it)")
    elif reported.get("problem"):
        problems.append(str(reported["problem"]))
    else:
        problems.extend(baseline_problems(reported))
        have = reported.get("forward")
        rsyslog = str(reported.get("rsyslog") or "absent")
        if want.get("managed"):
            should = want.get("forward")
            if have != should:
                text = (f"forwards to {describe(have)}" if have else "does not forward") \
                    + f" (should be {describe(should)})"
                if push and push.get("desired") == json.dumps(should, sort_keys=True):
                    text += ("; pushed " + str(push.get("utc") or "")) if push.get("ok") else \
                        f"; the push failed: {str(push.get('output') or '').strip()[-160:]}"
                else:
                    text += "; a push is due"
                problems.append(text)
            if reported.get("other_forwarding"):
                problems.append("also forwards through a file not set by the manager: "
                                + ", ".join(reported["other_forwarding"]))
        if have:
            if rsyslog != "active":
                problems.append(f"rsyslog is {rsyslog}: nothing is forwarded")
            elif reported.get("connected") is False:
                queued = int(reported.get("queue_bytes") or 0)
                problems.append(f"not connected to {have['host']}:{have['port']}"
                                + (f" ({queued / 2**20:.1f} MiB waiting in its queue)" if queued else ""))
            else:
                forwarding_ok = True
        elif reported.get("other_forwarding") and not want.get("managed"):
            forwarding_ok = True    # by hand, not checked; the manager does not set this site
        if not (reported.get("journal") or {}).get("hourly") and not forwarding_ok:
            problems.append("journald does not close its file hourly (vmbackup-logging baseline)")
    offsite: Optional[bool] = None
    if forwarding_ok:
        offsite = True
    elif reported is None or reported.get("problem"):
        # Nothing said about forwarding (a hand-made one may well work): only a
        # fresh journal copy is evidence, and its absence is not evidence of none.
        if journal is not None and journal["listed"] and 0 <= journal["age_seconds"] <= JOURNAL_FRESH_SECONDS:
            offsite = True
    elif journal is not None:
        fresh = journal["listed"] and 0 <= journal["age_seconds"] <= JOURNAL_FRESH_SECONDS
        offsite = bool(fresh)
        if not fresh:
            why = ("it is not in journals.hosts" if not journal["listed"] else
                   "its journal was never copied here" if journal["age_seconds"] < 0 else
                   f"its journal was last copied here {journal['age_seconds'] // 3600} h ago")
            problems.append(f"nothing copies its logs off the machine: no working forwarding, and {why}")
    return {"problem": "; ".join(problems), "offsite": offsite, "forwarding_ok": forwarding_ok}


# ---------------------------------------------------------------------------
# the push
# ---------------------------------------------------------------------------


def build_bundle(forward: Optional[Dict[str, Any]], out: Path, *,
                 signing_key: str = SIGNING_KEY, run=subprocess.run) -> Path:
    """A signed ``agent-update`` bundle that only sets logging (see INSTALL_SH)."""
    script = Path(agentlogging.__file__).read_text(encoding="utf-8")
    files = {
        "install.sh": (INSTALL_SH, 0o755),
        "vmbackup-logging": (script, 0o755),
        "forward.args": (" ".join(forward_args(forward)) + "\n", 0o644),
    }
    with tempfile.TemporaryDirectory() as work:
        top = Path(work) / "agent-update"
        top.mkdir()
        for name, (text, mode) in files.items():
            (top / name).write_text(text, encoding="utf-8")
            os.chmod(top / name, mode)
        sums = "".join(f"{hashlib.sha256((top / n).read_bytes()).hexdigest()}  ./{n}\n"
                       for n in sorted(files))
        (top / "SHA256SUMS").write_text(sums, encoding="utf-8")
        if not Path(signing_key).is_file():
            raise RuntimeError(f"no {signing_key}: an agent refuses an unsigned bundle")
        signed = run(["ssh-keygen", "-q", "-Y", "sign", "-f", signing_key, "-n", "bootfact-update",
                      str(top / "SHA256SUMS")], capture_output=True, text=True, timeout=60)
        if signed.returncode != 0:
            raise RuntimeError("could not sign the bundle: " + (signed.stderr or "").strip()[-200:])
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
            tar.add(str(top), arcname="agent-update")
        out.write_bytes(buffer.getvalue())
    return out


def push(site, bundle: Path, *, key: str = UPDATE_KEY, run=subprocess.run) -> Dict[str, Any]:
    """Hand the bundle to the agent's update key; its output, and whether it applied."""
    argv = ["ssh", "-i", key, "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
            "-o", "ConnectTimeout=15", f"{site.user}@{site.host}"]
    try:
        with open(bundle, "rb") as data:
            done = run(argv, stdin=data, capture_output=True, text=True, timeout=900)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "output": str(exc)}
    output = ((done.stdout or "") + (done.stderr or "")).strip()
    return {"ok": done.returncode == 0 and "logging applied" in output, "output": output[-2000:]}


def pushes(database) -> Dict[str, Any]:
    raw = database.get_setting(PUSHES_KEY) if database is not None else None
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _iso_epoch(value: Any) -> float:
    try:
        return datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return 0.0


def push_due(want: Dict[str, Any], reported: Optional[Dict[str, Any]], last: Optional[Dict[str, Any]],
             report_utc: str, now: float) -> bool:
    """Whether to send this agent a logging bundle now."""
    if not want.get("managed") or in_order(want, reported):
        return False
    if last and last.get("desired") == json.dumps(want.get("forward"), sort_keys=True):
        pushed = _iso_epoch(last.get("utc"))
        if last.get("ok"):
            if reported is None:
                return False            # applied; this agent is too old to say so
            if _iso_epoch(report_utc) <= pushed:
                return False            # wait for a report written after the push
        if now - pushed < RETRY_SECONDS:
            return False
    return True


def reconcile(config, database, *, only: Optional[List[str]] = None, force: bool = False,
              now: Optional[float] = None, build=build_bundle, send=push, log=print) -> List[Dict[str, Any]]:
    """Push a logging bundle to every agent whose report differs from its setting."""
    settings = effective(config, database)
    moment = time.time() if now is None else now
    rows = {str(r.get("name") or ""): r for r in database.list_sites()}
    record = pushes(database)
    outcomes = []
    from . import lifecycle  # noqa: PLC0415

    # A frozen site gets no push; its forwarding stays as it was left.
    for name, site in sorted(lifecycle.watched(getattr(config, "sites", {}) or {}, database).items()):
        if only and name not in only:
            continue
        want = desired(settings, name)
        row = rows.get(name) or {}
        reported = site_logging(row.get("payload"))
        if not want["managed"]:
            continue
        if not force and not push_due(want, reported, record.get(name), str(row.get("last_report_utc") or ""), moment):
            continue
        with tempfile.TemporaryDirectory() as work:
            try:
                bundle = build(want["forward"], Path(work) / "logging.tgz")
                result = send(site, bundle)
            except Exception as exc:  # noqa: BLE001 - one agent must not stop the others
                result = {"ok": False, "output": str(exc)}
        entry = {"desired": json.dumps(want["forward"], sort_keys=True),
                 "utc": datetime.fromtimestamp(moment, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                 "ok": bool(result["ok"]), "output": result["output"][-600:]}
        record[name] = entry
        database.set_setting(PUSHES_KEY, json.dumps(record, sort_keys=True))
        log(f"logging {name}: {describe(want['forward'])} "
            + ("applied" if entry["ok"] else f"FAILED: {entry['output'][-200:]}"))
        outcomes.append({"site": name, **entry})
    return outcomes


# ---------------------------------------------------------------------------
# the Settings page
# ---------------------------------------------------------------------------


def status_payload(config, database, now: Optional[float] = None) -> Dict[str, Any]:
    """The setting, where it comes from, and each agent's state, in one read."""
    settings = effective(config, database)
    rows = {str(r.get("name") or ""): r for r in database.list_sites()} if database is not None else {}
    record = pushes(database)
    agents = []
    for name in sorted(getattr(config, "sites", {}) or {}):
        row = rows.get(name)
        want = desired(settings, name)
        reported = site_logging(row.get("payload")) if row else None
        journal = journal_copy(config, name, now)
        verdict = assess(name, want, reported, journal, record.get(name), has_reported=row is not None)
        agents.append({
            "name": name,
            "desired": want,
            "reported": reported,
            "reported_utc": str((row or {}).get("last_report_utc") or ""),
            "journal": journal,
            "push": record.get(name),
            **verdict,
        })
    return {
        "managed": settings.managed,
        "default": target_dict(settings.default),
        "sites": {name: target_dict(t) for name, t in sorted(settings.sites.items())},
        "source": "database" if stored_settings(database) else "config",
        "agents": agents,
    }


__all__ = ["assess", "build_bundle", "desired", "effective", "journal_copy", "push", "push_due",
           "reconcile", "site_logging", "status_payload", "update_settings"]
