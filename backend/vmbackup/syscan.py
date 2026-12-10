"""The weekly malware scans of the appliances' own systems, as the manager judges them.

Each Bootfact machine - this manager, a KVM site's agent, an Operator Desktop -
scans its own system once a week with ClamAV (``deploy/clamav/vmbackup-syscan``),
with the signatures this manager fetches (vmbackup.signatures). The agent's report
carries its state (``system_scan``), the desk's summary too, and the manager's own
is a file here. A machine has a problem when its last scan found malware or could
not finish, when it has not scanned for over a week, or when its signatures are old.

An agent without a scan says why, so "never set up", "removed on request" and
"refused: too little memory" are told apart (support could not, 2026-11-03): the
record ``OFF_FILE`` is kept in the agent's own state, not the scan's, so it outlives
the scan's removal. ``vmbackup-site-jobs.py syscan-off`` writes it, install-syscan.sh
deletes it when a scan is set up, and the report carries it as ``system_scan_off``.
It is a decision, not a problem: it raises no alarm.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

#: A scan a week, tried daily: a day's slack before it is late.
SCAN_MAX_AGE = 8 * 86400
#: As a desk's (vmbackup.desks.SIGNATURES_MAX_AGE): new ones come several times a day.
SIGNATURES_MAX_AGE = 48 * 3600
#: Signatures as new as ClamAV has published are not "old", however long ClamAV
#: pauses (2026-11-25 to 27: two days with no new daily, and every machine alerted).
#: A pause this long is still said, as ClamAV's.
UPSTREAM_PAUSE_MAX = 7 * 86400
#: How long a new install waits for its first signatures before that is a problem:
#: one round of the manager's (every two hours) and the agent's next report.
SIGNATURES_FIRST_WAIT = 3 * 3600
DEFAULTS = Path("/etc/default/vmbackup-syscan")
STATE = Path("/var/lib/vmbackup-syscan/state.json")
#: On an agent: why it has no system scan (above).
OFF_FILE = Path("/var/lib/vmbackup/syscan-off.json")
#: removed: taken off by an administrator; refused: enable-agent-syscan.sh would not
#: (too little memory); not_set_up: vmbackup-agent-init could not (no ClamAV, no key...).
OFF_STATES = ("removed", "refused", "not_set_up")


def _age(stamp: Any, now: float) -> Optional[int]:
    try:
        return int(now - datetime.strptime(str(stamp), "%Y-%m-%dT%H:%M:%SZ")
                   .replace(tzinfo=timezone.utc).timestamp())
    except ValueError:
        return None


def _days(seconds: int) -> str:
    return f"{seconds // 86400} day(s)"


def signatures_age_problem(signatures_utc: Any, now: float, newest_utc: str = "", detail: str = "") -> str:
    """Why signatures built at ``signatures_utc`` are too old, or "". ``newest_utc``:
    the newest build ClamAV publishes, as the manager just confirmed it
    (vmbackup.signatures.confirmed_newest) - signatures that new are ClamAV's age,
    not this machine's lag, and only a pause past UPSTREAM_PAUSE_MAX is said."""
    age = _age(signatures_utc, now)
    if age is None or age <= SIGNATURES_MAX_AGE:
        return ""
    shown = f" ({detail})" if detail else ""
    if newest_utc and str(signatures_utc) >= newest_utc:
        if age <= UPSTREAM_PAUSE_MAX:
            return ""
        return (f"signatures {age // 3600} h old{shown}, but they are ClamAV's newest: "
                f"ClamAV has published nothing since {newest_utc}")
    return f"signatures {age // 3600} h old{shown}"


def assess(state: Any, now: float, *, signatures: bool = True, newest_utc: str = "") -> str:
    """Why this machine's system scan needs attention, or "". None (no scan
    installed there, an older machine) claims nothing. ``signatures``: judge their
    age too (a desk's are judged with its freshclam state already). ``newest_utc``:
    see signatures_age_problem."""
    if not isinstance(state, dict):
        return ""
    problems: List[str] = []
    last = state.get("last") if isinstance(state.get("last"), dict) else None
    if last and last.get("verdict") == "infected":
        found = [f for f in last.get("found") or [] if isinstance(f, dict)]
        count = int(last.get("found_count") or len(found))
        shown = ", ".join(f"{f.get('path')} ({f.get('signature')})" for f in found[:3])
        problems.append(f"MALWARE found on its own system ({last.get('finished_utc')}): {count} file(s)"
                        + (f": {shown}" if shown else "") + (f" (+{count - 3} more)" if count > 3 else ""))
    elif last and last.get("verdict") == "error":
        problems.append(f"its system scan did not finish: {last.get('detail') or 'no verdict'}")
    finished = _age((last or {}).get("finished_utc"), now) if last and last.get("verdict") != "error" else None
    if last and last.get("verdict") != "error" and (finished is None or finished > SCAN_MAX_AGE):
        problems.append(f"no system scan for {_days(finished)}" if finished is not None
                        else "its last system scan has no date")
    elif not last:
        since = _age(state.get("installed_utc"), now)
        if since is not None and since > SCAN_MAX_AGE:
            problems.append(f"no system scan yet, {_days(since)} after it was set up")
    if problems and state.get("postponed_by"):
        problems.append(f"put off while busy ({', '.join(str(u) for u in state['postponed_by'])})")
    if signatures:
        age = _age(state.get("signatures_utc"), now)
        if age is None:
            since = _age(state.get("installed_utc"), now)
            # No date installed: the scan's hourly timer has not run once yet.
            if since is not None and since > SIGNATURES_FIRST_WAIT:
                problems.append("no ClamAV signatures yet (the manager sends them)")
        else:
            old = signatures_age_problem(state.get("signatures_utc"), now, newest_utc)
            if old:
                problems.append(old)
    return "; ".join(problems)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_off(off: str, reason: str, *, by: str = "", memory_mib: Optional[int] = None,
              floor_mib: Optional[int] = None, path: Optional[Path] = None,
              scan_state: Optional[Path] = None, now: str = "") -> Dict[str, Any]:
    """Record why this agent has no system scan, with the last verdict its scan
    left (read before the scan's state is removed). An earlier record's last verdict
    is kept when the scan's state is already gone."""
    if off not in OFF_STATES:
        raise ValueError(f"not one of {', '.join(OFF_STATES)}: {off}")
    if not str(reason).strip():
        raise ValueError("a reason is needed")
    path = OFF_FILE if path is None else path
    try:
        last = json.loads((STATE if scan_state is None else scan_state).read_text()).get("last")
    except (OSError, ValueError, AttributeError):
        last = None
    if not isinstance(last, dict):
        last = (read_off(path) or {}).get("last")
    record = {"state": off, "reason": " ".join(str(reason).split())[:500], "by": str(by)[:100],
              "utc": now or _utc_now(), "memory_mib": memory_mib, "floor_mib": floor_mib,
              "last": ({k: last.get(k) for k in ("verdict", "finished_utc", "found_count", "detail")
                        if k in last} if isinstance(last, dict) else None)}
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".partial")
    partial.write_text(json.dumps(record, indent=1, sort_keys=True) + "\n")
    partial.replace(path)
    return record


def read_off(path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """The record of why this agent has no system scan, or None."""
    try:
        data = json.loads((OFF_FILE if path is None else path).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("state") in OFF_STATES else None


def off_text(off: Any) -> str:
    """One line for a person: why this agent is not scanned, or "" with no record."""
    if not isinstance(off, dict) or off.get("state") not in OFF_STATES:
        return ""
    how = {"removed": "removed", "refused": "refused", "not_set_up": "not set up"}[off["state"]]
    when = str(off.get("utc") or "")[:10]
    text = f"no system scan: {how}" + (f" {when}" if when else "") \
        + (f" by {off['by']}" if off.get("by") else "") + f" - {off.get('reason') or 'no reason given'}"
    if off.get("memory_mib") is not None:
        text += f" ({off['memory_mib']} MiB" + (f", {off['floor_mib']} needed" if off.get("floor_mib") else "") + ")"
    last = off.get("last") if isinstance(off.get("last"), dict) else None
    if last:
        text += f"; its last scan: {last.get('verdict') or 'no verdict'} {str(last.get('finished_utc') or '')[:10]}".rstrip()
    return text


def manager_state(defaults: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """This manager's own scan state, as vmbackup-syscan's ``state`` gives it; None
    where it is not installed."""
    from .signatures import MIRROR, mirrored  # noqa: PLC0415

    defaults = DEFAULTS if defaults is None else defaults
    if not defaults.exists():
        return None
    values: Dict[str, str] = {}
    for line in defaults.read_text().splitlines():
        key, sep, value = line.strip().partition("=")
        if sep:
            values[key] = value.strip().strip('"')
    state_file = Path(values["SYSCAN_STATE"]) / "state.json" if values.get("SYSCAN_STATE") else STATE
    try:
        state = json.loads(state_file.read_text())
    except (OSError, ValueError):
        state = {}
    database = Path(values.get("SYSCAN_DATABASE") or MIRROR)
    return {"installed_utc": state.get("installed_utc", ""), "last": state.get("last"),
            "postponed_by": state.get("postponed_by") or [], "databases": mirrored(database),
            "signatures_utc": signatures_utc(database)}


def signatures_utc(folder: Path) -> str:
    """When the daily database in ``folder`` was built, as UTC (as vmbackup-syscan says)."""
    for kind in ("cld", "cvd"):
        try:
            with open(Path(folder) / f"daily.{kind}", "rb") as handle:
                fields = handle.read(512).decode("ascii", "replace").split(":")
        except OSError:
            continue
        if len(fields) >= 3 and fields[0] == "ClamAV-VDB":
            try:
                return datetime.strptime(fields[1], "%d %b %Y %H-%M %z").astimezone(timezone.utc) \
                    .strftime("%Y-%m-%dT%H:%M:%SZ")
            except ValueError:
                return ""
    return ""


def machines(config: Any, database: Any, *, now: float, desks_dir: Optional[Path] = None,
             manager: Optional[Dict[str, Any]] = None,
             mirror: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """The manager's and each desk's scan, with its problem. An agent's is its
    site's (health.sites_state, ``syscan_problem``), shown and alerted there."""
    from .desks import DESKS_DIR, _loaded  # noqa: PLC0415
    from .signatures import confirmed_newest, last_status, mirror_problem  # noqa: PLC0415

    rows = []
    status = last_status() if mirror is None else mirror
    own = manager if manager is not None else manager_state()
    if own is not None:
        problem = assess(own, now, newest_utc=confirmed_newest(status, now))
        # Its signatures are its own freshclam's: say why they are missing or old.
        why = mirror_problem(status) if problem else ""
        rows.append({"machine": "manager", "kind": "manager", "state": own,
                     "problem": "; ".join(p for p in (problem, why) if p)})
    loaded = {r.get("desk"): r for r in _loaded(desks_dir or DESKS_DIR)}
    for name in sorted(getattr(config, "desks", None) or {}):
        state = ((loaded.get(name) or {}).get("summary") or {}).get("system_scan")
        if isinstance(state, dict):
            rows.append({"machine": f"desk {name}", "kind": "desk", "state": state,
                         "problem": assess(state, now, signatures=False)})
    return rows


def summary(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """One number and one sentence for the monitoring endpoint."""
    bad = [r for r in rows if r["problem"]]
    return {"system_scans": len(rows), "system_scan_problem": len(bad),
            "system_scan_infected": sum(1 for r in rows if ((r["state"].get("last") or {}).get("verdict")
                                                            == "infected")),
            "system_scan_detail": "; ".join(f"{r['machine']}: {r['problem']}" for r in bad)}


__all__ = ["OFF_FILE", "OFF_STATES", "SCAN_MAX_AGE", "SIGNATURES_MAX_AGE", "assess", "machines", "manager_state",
           "off_text", "read_off", "signatures_utc", "summary", "write_off"]
