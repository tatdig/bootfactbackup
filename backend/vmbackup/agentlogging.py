#!/usr/bin/python3
"""An agent's audit trail, and where its logs go (Hardening 8 and 10).

Installed on every agent as ``/usr/local/sbin/vmbackup-logging`` (the template,
the update bundle, the manager's logging bundle and seal-machine.sh all put it
there); the agent's report reads :func:`status` from the package copy. Standard
library only: the manager's logging bundle runs it with the system's python3, on
agents whose vmbackup install may be older than this file.

  vmbackup-logging baseline                   the audit rules, audisp-syslog, journald
  vmbackup-logging forward HOST PORT tcp|udp  every log line to the site's syslog server
  vmbackup-logging off                        no forwarding
  vmbackup-logging status                     what is in effect, as JSON

*Baseline* is what every agent has, syslog server or not: auditd records every
command run as root (``root-exec``; on a Docker host only those from a login
session, since every container runs as root) and every delete or rename under
/mnt (``mnt-delete``), and sets aside another rules file carrying the same rules; audisp-syslog writes those records to the journal (facility
local6); journald keeps its journal on disk and closes its file every hour, and
the manager pulls each closed file (vmbackup.journals, ``journals.hosts``) - so
the trail is off the machine within the hour without a syslog server.

*Forwarding* is the site's choice, made on the manager (Settings, Log
forwarding; vmbackup.logforward): rsyslog sends every line as it is written,
through a disk-assisted queue so a server that is down loses nothing. Any other
forwarding file in /etc/rsyslog.d (one written by hand before this existed) is
set aside to /root/before-bootfact-logging-<UTC>/, so the manager's setting is
the only one in force and no line is sent twice.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

AUDIT_RULES = Path("/etc/audit/rules.d/90-forensics.rules")
AUDIT_PLUGIN = Path("/etc/audit/plugins.d/syslog.conf")
AUDISP_SYSLOG = ("/sbin/audisp-syslog", "/usr/sbin/audisp-syslog")
JOURNALD_DROPIN = Path("/etc/systemd/journald.conf.d/bootfact-offsite.conf")
RSYSLOG_DIR = Path("/etc/rsyslog.d")
FORWARD_CONF = RSYSLOG_DIR / "90-bootfact-forward.conf"
#: rsyslog's work directory: /var/lib/rsyslog on Rocky, /var/spool/rsyslog on Ubuntu.
QUEUE_DIRS = (Path("/var/lib/rsyslog"), Path("/var/spool/rsyslog"))
QUEUE_NAME = "bootfact_fwd"
STATE_FILE = Path("/var/lib/vmbackup/logging.json")
JOURNAL_DIR = Path("/var/log/journal")
#: Where a forwarding file not set by the manager is kept when it is set aside.
SET_ASIDE_ROOT = Path("/root")

RULES_TEXT = """\
## Bootfact (vmbackup-logging baseline): what was run as root, and what was
## removed or renamed under /mnt, where the backup shares are mounted.
## audisp-syslog writes each record to the journal (local6); the manager pulls the
## journal (journals.hosts), and rsyslog forwards it where the site has a server.
-a always,exit -F arch=b64 -S execve -F euid=0 -k root-exec
-a always,exit -F arch=b32 -S execve -F euid=0 -k root-exec
-a always,exit -F arch=b64 -S unlink,unlinkat,rmdir,rename,renameat,renameat2 -F dir=/mnt -k mnt-delete
-a always,exit -F arch=b32 -S unlink,unlinkat,rmdir,rename,renameat,renameat2 -F dir=/mnt -k mnt-delete
"""

#: On a Docker host every container process runs as root without a login: the
#: full rule would record each of them. There only commands from a login session
#: (ssh, then sudo or not) are recorded - the person or session Hardening 10 is
#: about - and the daemons' and containers' own are not.
RULES_SESSIONS_TEXT = RULES_TEXT.replace(
    "-F euid=0 -k root-exec", "-F euid=0 -F auid!=4294967295 -k root-exec").replace(
    "## Bootfact (vmbackup-logging baseline): what was run as root,",
    "## Bootfact (vmbackup-logging baseline), a Docker host: what was run as root from a login session,")

JOURNALD_TEXT = """\
# Bootfact (vmbackup-logging baseline): the journal on disk, closed every hour so
# the manager's hourly pull (journals.hosts) has the last hour off this machine.
[Journal]
Storage=persistent
MaxFileSec=1h
"""

_HOST = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$")
_HEADER = re.compile(r"^# bootfact-forward host=(\S+) port=(\d+) protocol=(tcp|udp)$", re.M)
_OTHER_FORWARD = re.compile(r"omfwd|^\s*[^#\s]\S*\s+@{1,2}\S", re.M)


class LoggingError(Exception):
    pass


def valid_host(host: str) -> bool:
    """A host name or an IP address: nothing that could carry rsyslog syntax."""
    if not isinstance(host, str) or not host:
        return False
    try:
        socket.inet_pton(socket.AF_INET6, host)
        return True
    except OSError:
        pass
    return bool(_HOST.match(host))


def check_target(host: str, port: Any, protocol: str) -> Dict[str, Any]:
    """The forwarding target, validated; raises LoggingError."""
    if not valid_host(host):
        raise LoggingError(f"not a host name or address: {host!r}")
    try:
        number = int(port)
    except (TypeError, ValueError):
        raise LoggingError(f"not a port: {port!r}") from None
    if not 1 <= number <= 65535:
        raise LoggingError(f"port out of range: {number}")
    if protocol not in ("tcp", "udp"):
        raise LoggingError(f"protocol must be tcp or udp, not {protocol!r}")
    return {"host": host, "port": number, "protocol": protocol}


def plugin_text(audisp: str) -> str:
    """audisp-syslog's plugin file: every audit record to syslog, so to the journal."""
    return ("# Bootfact (vmbackup-logging baseline): audit records to the journal, facility local6.\n"
            f"active = yes\ndirection = out\npath = {audisp}\ntype = always\n"
            "args = LOG_INFO LOG_LOCAL6\nformat = string\n")


def forward_text(target: Dict[str, Any]) -> str:
    host, port, protocol = target["host"], target["port"], target["protocol"]
    return (
        "# Written by vmbackup-logging (Bootfact): every log line, the audit trail (local6)\n"
        "# included, to the site's syslog server. Set on the manager: Settings, Log forwarding.\n"
        f"# bootfact-forward host={host} port={port} protocol={protocol}\n"
        f'*.* action(type="omfwd" target="{host}" port="{port}" protocol="{protocol}"\n'
        '           action.resumeRetryCount="-1"\n'
        f'           queue.type="LinkedList" queue.filename="{QUEUE_NAME}"\n'
        '           queue.maxDiskSpace="1g" queue.saveOnShutdown="on")\n'
        "# The audit trail is in the journal already: not in /var/log/messages too.\n"
        "local6.* stop\n"
    )


def parse_forward(text: str) -> Optional[Dict[str, Any]]:
    found = _HEADER.search(text or "")
    if not found:
        return None
    return {"host": found.group(1), "port": int(found.group(2)), "protocol": found.group(3)}


# ---------------------------------------------------------------------------
# what is in effect (the agent's report)
# ---------------------------------------------------------------------------


def _run(argv: List[str], timeout: int = 30) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(argv, 127, "", str(exc))


def _unit_state(unit: str) -> str:
    done = _run(["systemctl", "is-active", unit], timeout=10)
    state = (done.stdout or "").strip()
    if state in ("active", "inactive", "failed", "activating", "deactivating"):
        return state
    return "absent"


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def other_forwarding(directory: Optional[Path] = None) -> List[str]:
    """rsyslog files that forward and are not ours: name, and the line that does it."""
    directory = RSYSLOG_DIR if directory is None else directory
    found = []
    for path in sorted(directory.glob("*.conf")) if directory.is_dir() else []:
        if path.name == FORWARD_CONF.name:
            continue
        text = _read(path)
        match = _OTHER_FORWARD.search(text)
        if match:
            line = text[text.rfind("\n", 0, match.start()) + 1:].split("\n", 1)[0].strip()
            found.append(f"{path.name}: {line[:120]}")
    return found


def _connected(target: Dict[str, Any]) -> Optional[bool]:
    """Whether rsyslog holds a TCP connection to the server; None for UDP or unknown."""
    if target.get("protocol") != "tcp":
        return None
    done = _run(["ss", "-Htn", "state", "established", f"( dport = :{target['port']} )"], timeout=10)
    if done.returncode != 0:
        return None
    if not (done.stdout or "").strip():
        return False
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(target["host"], target["port"],
                                                                proto=socket.IPPROTO_TCP)}
    except OSError:
        addresses = set()
    for line in done.stdout.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        peer = parts[3].rsplit(":", 1)[0].strip("[]")
        if not addresses or peer in addresses:
            return True
    return False


def _queue_bytes() -> int:
    total = 0
    for directory in QUEUE_DIRS:
        for path in directory.glob(f"{QUEUE_NAME}*") if directory.is_dir() else []:
            try:
                total += path.stat().st_size
            except OSError:
                pass
    return total


def status() -> Dict[str, Any]:
    """What this agent logs, and where to: the report's ``logging`` block.

    Never raises: a report must not fail over it. ``forward`` is None when no
    forwarding of ours is in force; ``connected`` is None when it cannot be told
    (UDP, or ``ss`` missing).
    """
    try:
        target = parse_forward(_read(FORWARD_CONF)) if FORWARD_CONF.is_file() else None
        rules = _read(AUDIT_RULES)
        plugin = _read(AUDIT_PLUGIN)
        journald = _read(JOURNALD_DROPIN)
        rsyslog = _unit_state("rsyslog") if shutil.which("rsyslogd") else "absent"
        return {
            "version": 1,
            "forward": target,
            "rsyslog": rsyslog,
            "connected": _connected(target) if target and rsyslog == "active" else None,
            "queue_bytes": _queue_bytes(),
            "other_forwarding": other_forwarding(),
            "audit": {
                "rules": "-k root-exec" in rules and "-k mnt-delete" in rules,
                # "sessions" on a Docker host: root's commands from a login session only.
                "scope": "sessions" if "auid!=4294967295" in rules else "all",
                # In the kernel, not only in rules.d (auditctl -l): None when this
                # is not root or there is no auditctl to ask.
                "loaded": ((loaded_rules() >= AUDIT_KEYS)
                           if os.geteuid() == 0 and shutil.which("auditctl") else None),
                "plugin": bool(re.search(r"^\s*active\s*=\s*yes\s*$", plugin, re.M)),
                "auditd": _unit_state("auditd"),
            },
            "journal": {
                "persistent": "Storage=persistent" in journald,
                "hourly": "MaxFileSec=1h" in journald,
            },
        }
    except Exception as exc:  # noqa: BLE001 - a report must not die of this
        return {"version": 1, "problem": f"could not read the logging state: {exc}"}


# ---------------------------------------------------------------------------
# changing it (as root)
# ---------------------------------------------------------------------------


def _write(path: Path, text: str, mode: int = 0o644) -> bool:
    """Write ``text`` if it differs; True when it changed."""
    if _read(path) == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.new")
    temporary.write_text(text, encoding="utf-8")
    os.chmod(temporary, mode)
    os.replace(temporary, path)
    if shutil.which("restorecon"):
        _run(["restorecon", str(path)])
    return True


def _install_packages(*names: str) -> None:
    if shutil.which("dnf"):
        _run(["dnf", "-q", "-y", "install", *names], timeout=600)
    elif shutil.which("apt-get"):
        # Ubuntu (the operator desktops): never a prompt, and once more after a
        # refresh when the package list is too old to find them.
        apt = ["env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "-q", "-y"]
        if _run([*apt, "install", *names], timeout=600).returncode != 0:
            _run([*apt, "update"], timeout=600)
            _run([*apt, "install", *names], timeout=600)


def _audisp() -> Optional[str]:
    for candidate in AUDISP_SYSLOG:
        if os.access(candidate, os.X_OK):
            return candidate
    return None


#: The keys our rules carry; both must be in the kernel, not only in rules.d.
AUDIT_KEYS = frozenset({"root-exec", "mnt-delete"})


def loaded_rules() -> frozenset:
    """The keys of the audit rules the kernel has now (root only; empty when unknown)."""
    done = _run(["auditctl", "-l"], timeout=30)
    if done.returncode != 0:
        return frozenset()
    return frozenset(re.findall(r"(?:-k |key=)(\S+)", done.stdout or ""))


def docker_host() -> bool:
    return bool(shutil.which("dockerd")) or Path("/var/lib/docker/containers").is_dir()


def _other_audit_rules() -> List[Path]:
    """rules.d files that carry our keys and are not ours: loading both fails on the duplicate."""
    directory = AUDIT_RULES.parent
    if not directory.is_dir():
        return []
    return [p for p in sorted(directory.glob("*.rules")) if p.name != AUDIT_RULES.name
            and re.search(r"-k (root-exec|mnt-delete)\b", _read(p))]


def baseline(log=print) -> List[str]:
    """The audit rules, audisp-syslog and journald, made so; returns what changed."""
    changed = []
    if not shutil.which("auditctl") or _audisp() is None:
        # The daemon's package is "audit" on Rocky, "auditd" on Ubuntu.
        _install_packages("audit" if shutil.which("dnf") else "auditd", "audispd-plugins")
    if not shutil.which("auditctl") and shutil.which("dnf"):
        # Rocky 10 (audit 4) ships auditctl, augenrules and the unit that loads
        # rules.d at boot apart, as audit-rules: without it the rules file is
        # written and never loaded (found on agent-test-02, 2026-10-16).
        _install_packages("audit-rules")
    if not shutil.which("auditctl"):
        raise LoggingError("auditctl is not installed (audit-rules on Rocky 10) and could not be: "
                           "the rules would never be loaded")
    audisp = _audisp()
    if audisp is None:
        raise LoggingError("audisp-syslog is not installed (audispd-plugins) and could not be")
    duplicates = _other_audit_rules()
    if duplicates:
        keep = _aside_dir()
        for path in duplicates:
            shutil.move(str(path), str(keep / path.name))
            log(f"set aside {path} to {keep}/ (it carried the same rules)")
            changed.append(str(path))
    if _write(AUDIT_RULES, RULES_SESSIONS_TEXT if docker_host() else RULES_TEXT, 0o600):
        changed.append(str(AUDIT_RULES))
    if _write(AUDIT_PLUGIN, plugin_text(audisp), 0o640):
        changed.append(str(AUDIT_PLUGIN))
    if _write(JOURNALD_DROPIN, JOURNALD_TEXT):
        changed.append(str(JOURNALD_DROPIN))
    JOURNAL_DIR.mkdir(mode=0o2755, exist_ok=True)
    if str(JOURNALD_DROPIN) in changed:
        _run(["systemctl", "restart", "systemd-journald"])
    _run(["systemctl", "enable", "auditd"])
    # Rocky 10's loader of rules.d at boot; no such unit elsewhere, which is harmless.
    _run(["systemctl", "enable", "audit-rules"])
    if ({str(AUDIT_RULES), str(AUDIT_PLUGIN)} & set(changed) or duplicates
            or _unit_state("auditd") != "active" or not loaded_rules() >= AUDIT_KEYS):
        # auditd refuses a plain systemctl restart (RefuseManualStop); service(8) is its way.
        if shutil.which("augenrules"):
            _run(["augenrules", "--load"])
        restarted = _run(["service", "auditd", "restart"], timeout=60)
        if restarted.returncode != 0:
            _run(["systemctl", "start", "auditd"], timeout=60)
    for item in changed:
        log(f"baseline: wrote {item}")
    if _unit_state("auditd") != "active":
        raise LoggingError("auditd is not running after the baseline")
    missing = AUDIT_KEYS - loaded_rules()
    if missing:
        raise LoggingError(f"the audit rules are written but not loaded ({', '.join(sorted(missing))} "
                           "missing from auditctl -l)")
    return changed


def _aside_dir() -> Path:
    keep = SET_ASIDE_ROOT / time.strftime("before-bootfact-logging-%Y%m%dT%H%M%SZ", time.gmtime())
    keep.mkdir(mode=0o700, parents=True, exist_ok=True)
    return keep


def _set_aside(log=print) -> List[str]:
    others = [p for p in sorted(RSYSLOG_DIR.glob("*.conf")) if p.name != FORWARD_CONF.name
              and _OTHER_FORWARD.search(_read(p))] if RSYSLOG_DIR.is_dir() else []
    if not others:
        return []
    keep = _aside_dir()
    moved = []
    for path in others:
        shutil.move(str(path), str(keep / path.name))
        moved.append(path.name)
        log(f"set aside {path} to {keep}/ (it forwarded too)")
    return moved


def _restart_rsyslog(previous: Optional[str]) -> None:
    check = _run(["rsyslogd", "-N1"], timeout=60)
    if check.returncode != 0:
        if previous is None:
            FORWARD_CONF.unlink(missing_ok=True)
        else:
            FORWARD_CONF.write_text(previous, encoding="utf-8")
        raise LoggingError("rsyslog refused the configuration, put back as it was: "
                           + (check.stderr or check.stdout).strip()[-300:])
    _run(["systemctl", "enable", "rsyslog"])
    done = _run(["systemctl", "restart", "rsyslog"], timeout=60)
    if done.returncode != 0:
        raise LoggingError("rsyslog did not restart: " + (done.stderr or done.stdout).strip()[-300:])


def _record(state: Dict[str, Any]) -> None:
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(state, sort_keys=True) + "\n", encoding="utf-8")
    except OSError:
        pass


def forward(host: str, port: Any, protocol: str, log=print) -> Dict[str, Any]:
    """Forward every line to the site's syslog server; then send a test line."""
    target = check_target(host, port, protocol)
    if not shutil.which("rsyslogd"):
        _install_packages("rsyslog")
    if not shutil.which("rsyslogd"):
        raise LoggingError("rsyslog is not installed and could not be")
    previous = _read(FORWARD_CONF) if FORWARD_CONF.is_file() else None
    moved = _set_aside(log)
    _write(FORWARD_CONF, forward_text(target))
    _restart_rsyslog(previous)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    _run(["logger", "-p", "local6.info", "-t", "bootfact-logging",
          f"forwarding test from {socket.gethostname()} to {target['host']}:{target['port']} "
          f"({target['protocol']}) at {stamp}"])
    _record({"forward": target, "set_utc": stamp, "set_aside": moved})
    log(f"forwarding to {target['host']}:{target['port']} ({target['protocol']}); "
        f"test line sent, tagged bootfact-logging, at {stamp}")
    return target


def off(log=print) -> None:
    """No forwarding: ours removed, any other set aside."""
    moved = _set_aside(log)
    had = FORWARD_CONF.is_file()
    FORWARD_CONF.unlink(missing_ok=True)
    if (had or moved) and _unit_state("rsyslog") == "active":
        _run(["systemctl", "restart", "rsyslog"], timeout=60)
    _record({"forward": None, "set_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
             "set_aside": moved})
    log("no forwarding" + (" (removed it)" if had else ""))


def main(argv: List[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__.split("\n\n")[1])
        return 0 if argv else 2
    verb, rest = argv[0], argv[1:]
    if verb == "status" and not rest:
        print(json.dumps(status(), indent=2, sort_keys=True))
        return 0
    if os.geteuid() != 0:
        print("run as root", file=sys.stderr)
        return 1
    try:
        if verb == "baseline" and not rest:
            baseline()
        elif verb == "forward" and len(rest) == 3:
            forward(rest[0], rest[1], rest[2])
        elif verb == "off" and not rest:
            off()
        else:
            print(__doc__.split("\n\n")[1], file=sys.stderr)
            return 2
    except LoggingError as exc:
        print(f"vmbackup-logging: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
