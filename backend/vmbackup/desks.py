"""Restore desks' malware-scan verdicts, fetched and attached to their sites.

Each site's restore desk scans backups with ClamAV (``vmbackup-scan``) and keeps
the verdicts itself: it sees the repository read-only and writes nothing there.
It also writes a summary, ``/var/lib/vmbackup-scan/summary.json``, which this
manager fetches over SSH the way it fetches an agent's report — a key the desk
pins to one command, ``vmbackup-scan exchange``, accepted only from this manager
— and keeps as ``<state>/desks/<desk>.json``. The same connection carries the
scan allow-list the other way, on stdin (files an administrator allowed after a
desk's check showed them genuine Microsoft files); the desk checks every entry.

A verdict names the repository mount it came from (``/mnt/repo/<mount>``), and
the desk's configuration says whose repository that is, so each verdict is
attached to its site. What counts is a machine's **newest scanned backup**: an
infected newest backup is the alarm; an older one is history.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import DeskConfig, SiteConfig
from .errors import VmbackupError

DESKS_DIR = Path("/var/lib/vmbackup/desks")
#: A desk's summary older than this is stale: its nightly scan stopped, or its fetch did.
DESK_STALE_SECONDS = 26 * 3600


def _as_site(desk: DeskConfig) -> SiteConfig:
    return SiteConfig(name=desk.name, host=desk.host, user=desk.user, id_file=desk.id_file,
                      report_path=desk.report_path, port=desk.port, timeout_seconds=desk.timeout_seconds)


#: Not worked out this time: the desk keeps the scan window it has.
UNSAID: Any = object()


def allowlist_payload(entries: List[Dict[str, Any]], scan: Any = UNSAID) -> bytes:
    """What a desk is sent: the active allowances, hash, size and a name only; and
    when it may scan (vmbackup.scanwindow): a window, or null when its sites have
    none (the desk's fixed time), or nothing when it was not worked out (the desk
    keeps what it has). A desk older than windows reads only ``allowed``."""
    message: Dict[str, Any] = {"allowed": [{"sha256": e["sha256"], "bytes": int(e["bytes"]),
                                            "name": Path(str(e.get("name") or "allowed")).name}
                                           for e in entries]}
    if scan is not UNSAID:
        message["scan"] = scan
    return json.dumps(message).encode()


def fetch_desks(desks: Dict[str, DeskConfig], *, out_dir: Path = DESKS_DIR, run=None,
                allowed: Optional[List[Dict[str, Any]]] = None,
                scans: Optional[Dict[str, Optional[Dict[str, Any]]]] = None) -> List[Dict[str, Any]]:
    """Fetch every desk's summary; keep it with the time it was fetched. One desk's failure stops none other.

    ``allowed`` (the active scan allow-list) is sent to each desk on the same
    connection: its fetch command applies it before printing the summary. A desk
    whose command only prints the summary ignores it. None sends nothing, so a
    desk's list is left as it is. ``scans`` (vmbackup.scanwindow.for_desks) rides
    with it: each desk's scan window, when its sites have one."""
    from .sites import fetch_report  # noqa: PLC0415

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    results = []
    for name in sorted(desks):
        desk = desks[name]
        try:
            summary = fetch_report(_as_site(desk), run=run,
                                   send=allowlist_payload(allowed, scans.get(name) if scans is not None
                                                          else UNSAID)
                                   if allowed is not None else None)
        except VmbackupError as exc:
            results.append({"desk": name, "ok": False, "detail": exc.message})
            continue
        record = {"desk": name, "fetched_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                  "mounts": desk.mounts, "summary": summary}
        target = out_dir / f"{name}.json"
        temporary = target.with_suffix(".partial")
        temporary.write_text(json.dumps(record))
        temporary.replace(target)
        results.append({"desk": name, "ok": True,
                        "detail": f"{len(summary.get('verdicts') or [])} verdict(s)"})
    return results


def verified_file(sha256: str, size: int, out_dir: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """A file some desk's check showed to be a genuine Microsoft file, unchanged since
    signing, by exact hash and size - the only kind that may be allowed - with where
    it was found. None when no desk has checked such a file."""
    sha = str(sha256).lower()
    for record in _loaded(out_dir or DESKS_DIR):
        mounts = record.get("mounts") or {}
        for verdict in (record.get("summary") or {}).get("verdicts") or []:
            for found in verdict.get("files") or []:
                if (str(found.get("sha256") or "").lower() == sha and int(found.get("bytes") or 0) == int(size)
                        and found.get("check") == "microsoft"):
                    return {"sha256": sha, "bytes": int(size), "name": Path(str(found.get("path") or "")).name,
                            "signature": found.get("signature"), "signer": found.get("signer"),
                            "site": mounts.get(str(verdict.get("mount") or ""), ""), "vm": verdict.get("vm"),
                            "path": found.get("path"), "desk": record.get("desk")}
    return None


def flagged_file(sha256: str, size: int, out_dir: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """A file some desk flagged, by exact hash and size, whatever its check said:
    what an administrator may confirm as the site's own. None when no desk has
    flagged such a file - nothing can be allowed that nobody has seen."""
    sha = str(sha256).lower()
    for record in _loaded(out_dir or DESKS_DIR):
        mounts = record.get("mounts") or {}
        for verdict in (record.get("summary") or {}).get("verdicts") or []:
            for found in verdict.get("files") or []:
                if str(found.get("sha256") or "").lower() == sha and int(found.get("bytes") or 0) == int(size):
                    return {"sha256": sha, "bytes": int(size), "name": Path(str(found.get("path") or "")).name,
                            "signature": found.get("signature"), "signer": found.get("signer") or None,
                            "site": mounts.get(str(verdict.get("mount") or ""), ""), "vm": verdict.get("vm"),
                            "path": found.get("path"), "desk": record.get("desk"), "check": found.get("check")}
    return None


def findings(out_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Every infected verdict the desks report, with its files and their checks: what
    the web interface lists, and where an administrator allows a verified file."""
    rows = []
    for record in _loaded(out_dir or DESKS_DIR):
        mounts = record.get("mounts") or {}
        for verdict in (record.get("summary") or {}).get("verdicts") or []:
            if verdict.get("verdict") != "infected":
                continue
            rows.append({"desk": record.get("desk"), "site": mounts.get(str(verdict.get("mount") or ""), ""),
                         "vm": verdict.get("vm"), "run": verdict.get("run"), "version": verdict.get("version"),
                         "backup_utc": verdict.get("backup_utc"), "scanned_utc": verdict.get("scanned_utc"),
                         "check": verdict.get("check") or "", "files": verdict.get("files") or []})
    return sorted(rows, key=lambda r: (str(r["site"]), str(r["vm"]), str(r["backup_utc"] or "")))


def _loaded(out_dir: Path) -> List[Dict[str, Any]]:
    found = []
    for path in sorted(Path(out_dir).glob("*.json")) if Path(out_dir).is_dir() else []:
        try:
            found.append(json.loads(path.read_text()))
        except (OSError, ValueError):
            continue
    return found


def _age(stamp: str, now: float) -> Optional[int]:
    try:
        return int(now - datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())
    except (TypeError, ValueError):
        return None


#: A verdict whose last full scan (every file, with that day's signatures) is older
#: than this is counted ``full_outdated``: the desk scans in full weekly.
FULL_SCAN_MAX_AGE = 8 * 86400


def _stamp(value: Any) -> float:
    try:
        return datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return 0.0


#: A machine whose scan has been stopped part-way this many nights running (the
#: desk's window ended first) counts as incomplete: it goes on each night, but a
#: machine too big for its window must not wait in silence.
CUT_OFF_NIGHTS = 3


def _mount_of(run: str) -> str:
    """The repository mount a desk's run path is under: /mnt/repo/<mount>/..."""
    parts = Path(str(run or "")).parts
    return parts[3] if len(parts) > 3 and parts[1:3] == ("mnt", "repo") else ""


def verdicts_by_site(out_dir: Path = DESKS_DIR, now: Optional[float] = None) -> Dict[str, Dict[str, Any]]:
    """Per site: each machine's newest scanned backup and its verdict, and the counts."""
    now = time.time() if now is None else now
    newest: Dict[tuple, Dict[str, Any]] = {}
    for record in _loaded(out_dir):
        mounts = record.get("mounts") or {}
        for verdict in (record.get("summary") or {}).get("verdicts") or []:
            site = mounts.get(str(verdict.get("mount") or ""))
            if not site:
                continue
            key = (site, str(verdict.get("vm") or ""))
            if (verdict.get("backup_utc") or "") >= (newest.get(key, {}).get("backup_utc") or ""):
                newest[key] = dict(verdict, desk=record.get("desk"))
    sites: Dict[str, Dict[str, Any]] = {}
    for (site, vm), verdict in sorted(newest.items()):
        entry = sites.setdefault(site, {"scanned": 0, "infected": 0, "incomplete": 0, "infected_vms": [],
                                        "incomplete_vms": [], "full_outdated": 0, "vms": {}})
        entry["scanned"] += 1
        entry["vms"][vm] = {k: verdict.get(k) for k in ("verdict", "backup_utc", "scanned_utc", "run", "signatures",
                                                         "found", "names", "desk", "scan_kind",
                                                         "full_scan_utc", "changed_files", "files",
                                                         "check", "likely_false_positive")}
        # Why a scan could not read everything, as the desk says it (a desk older than
        # 0.2.2's e48ce28 says nothing); bounded, as anything a desk sends.
        entry["vms"][vm]["detail"] = str(verdict.get("detail") or "")[:400]
        missing = verdict.get("not_mounted")
        entry["vms"][vm]["not_mounted"] = [str(x)[:200] for x in missing[:10]] if isinstance(missing, list) else []
        # A desk from before changes-only scans sent only full scans.
        full = verdict.get("full_scan_utc") or verdict.get("scanned_utc")
        if now - _stamp(full) > FULL_SCAN_MAX_AGE:
            entry["full_outdated"] += 1
        if verdict.get("verdict") == "infected":
            entry["infected"] += 1
            entry["infected_vms"].append(vm)
        elif verdict.get("verdict") in ("incomplete", "unscannable"):
            entry["incomplete"] += 1
            entry["incomplete_vms"].append(vm)
    for record in _loaded(out_dir):
        mounts = record.get("mounts") or {}
        for left in (record.get("summary") or {}).get("unfinished") or []:
            site = mounts.get(_mount_of(str(left.get("run") or "")))
            if not site or int(left.get("nights") or 0) < CUT_OFF_NIGHTS:
                continue
            entry = sites.setdefault(site, {"scanned": 0, "infected": 0, "incomplete": 0, "infected_vms": [],
                                            "full_outdated": 0, "vms": {}})
            entry["incomplete"] += 1
            entry.setdefault("cut_off", []).append(
                f"{left.get('vm')}: its scan stopped at production start {left.get('nights')} nights running "
                f"({left.get('chunks_done')} of {left.get('chunks')} parts done; it goes on each night)")
    return sites


#: Which verdict wins when one run has several (a computer's versions): the worst.
_VERDICT_RANK = {"clean": 0, "unscannable": 1, "incomplete": 2, "infected": 3}


def scan_lists(out_dir: Path = DESKS_DIR) -> Dict[str, Dict[str, Dict[str, str]]]:
    """G3 phase 2: per site that a desk really scans, every run's verdict
    ({machine: {run: verdict}}) - what that agent's retention needs.

    A site counts as scanned only when a desk says its share is mounted there
    (the summary's ``mounts``; a desk older than that field says nothing, so
    nothing is sent): Docker's verdicts from before its share was unmounted on
    ACME-RESTORE-VMW must not become a policy."""
    from .protocol import SCAN_VERDICTS, verdicts_problem  # noqa: PLC0415

    lists: Dict[str, Dict[str, Dict[str, str]]] = {}
    for record in _loaded(out_dir):
        mapping = record.get("mounts") or {}
        summary = record.get("summary") or {}
        mounted = summary.get("mounts")
        if not isinstance(mounted, dict):
            continue
        scanned = {mount: site for mount, site in mapping.items() if mounted.get(mount) is True}
        for site in scanned.values():
            lists.setdefault(str(site), {})
        for verdict in summary.get("verdicts") or []:
            site = scanned.get(str(verdict.get("mount") or ""))
            status = str(verdict.get("verdict") or "")
            vm, run = str(verdict.get("vm") or ""), str(verdict.get("run") or "")
            if not site or status not in SCAN_VERDICTS:
                continue
            # Each name is checked as the agent will check it; one odd name must
            # not cost the site its whole list.
            if verdicts_problem({"runs": {vm: {run: status}}, "boot_checked": True}):
                continue
            runs = lists[str(site)].setdefault(vm, {})
            if _VERDICT_RANK[status] >= _VERDICT_RANK.get(runs.get(run, "clean"), 0):
                runs[run] = status
    return lists


def send_scan_lists(sites: Dict[str, Any], database, *, out_dir: Path = DESKS_DIR,
                    send=None) -> List[Dict[str, Any]]:
    """Send each scanned site's list to its agent when it changed (G3 phase 2).

    Only to an agent that declares the ``verdicts`` kind (an older one keeps phase
    1's rule) and that this manager is configured to reach. Known-good there is
    booted and clean where its images are boot-checked, clean alone elsewhere.
    What was last sent is remembered by digest, so an unchanged list costs no job.
    """
    import hashlib  # noqa: PLC0415

    from .protocol import VERDICTS, supports  # noqa: PLC0415
    from .siteboot import BOOT_CHECKED_KINDS  # noqa: PLC0415

    if send is None:
        from .dispatch import dispatch as send  # noqa: PLC0415
    sent_path = Path(out_dir) / "verdicts-sent.json"
    try:
        sent = json.loads(sent_path.read_text(encoding="utf-8"))
        sent = sent if isinstance(sent, dict) else {}
    except (OSError, ValueError):
        sent = {}
    outcomes = []
    for name, runs in sorted(scan_lists(out_dir).items()):
        site = sites.get(name)
        row = database.get_site(name) or {}
        try:
            capabilities = json.loads(row.get("capabilities") or "null")
        except (TypeError, ValueError):
            capabilities = None
        if site is None or supports(capabilities, VERDICTS) is not True:
            outcomes.append({"site": name, "sent": False, "detail": "the agent does not take verdicts yet"})
            continue
        params = {"runs": runs, "boot_checked": str(row.get("hypervisor") or "") in BOOT_CHECKED_KINDS}
        digest = hashlib.sha256(json.dumps(params, sort_keys=True).encode()).hexdigest()
        if sent.get(name) == digest:
            continue
        try:
            send(database, site, kind=VERDICTS, vm="", params=params)
        except Exception as exc:  # noqa: BLE001 - one agent must not stop the others
            outcomes.append({"site": name, "sent": False, "detail": str(getattr(exc, "message", exc))})
            continue
        sent[name] = digest
        outcomes.append({"site": name, "sent": True,
                         "detail": f"{sum(len(v) for v in runs.values())} verdict(s), "
                                   f"{'booted and clean' if params['boot_checked'] else 'clean'}"})
    sent_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = sent_path.with_suffix(".tmp")
    temporary.write_text(json.dumps(sent, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(sent_path)
    return outcomes


#: ClamAV publishes new signatures several times a day: a desk whose loaded
#: signatures are older than this is not being updated.
SIGNATURES_MAX_AGE = 48 * 3600


def freshclam_problem(summary: Dict[str, Any], now: float, mirror: Optional[Dict[str, Any]] = None) -> str:
    """Why a desk's signatures are not kept up to date, or "". ``mirror``: the
    manager's own signature fetch (vmbackup.signatures), for a desk it supplies."""
    state = summary.get("freshclam")
    if not isinstance(state, dict):
        return "the desk does not report freshclam's state (update its vmbackup-scan)"
    problems = []
    # Its last batch could not scan at all - clamd and clamscan both refused (a
    # database without its .cvd.sign, 2026-11-28): every verdict would be missing.
    if str(summary.get("engine_problem") or "").strip():
        problems.append(f"its scans cannot run: {str(summary['engine_problem'])[:300]}")
    # A desk the manager supplies has stopped its own freshclam: only the age counts.
    from_manager = state.get("source") == "manager"
    if not from_manager and state.get("active") != "active":
        problems.append(f"freshclam is {state.get('active') or 'unknown'}")
    if not from_manager and state.get("enabled") != "enabled":
        problems.append(f"freshclam is {state.get('enabled') or 'unknown'} at boot")
    age = _age(state.get("signatures_utc"), now)
    if age is None:
        problems.append("signature date unknown")
    else:
        from .signatures import confirmed_newest  # noqa: PLC0415
        from .syscan import signatures_age_problem  # noqa: PLC0415

        old = signatures_age_problem(state.get("signatures_utc"), now,
                                     confirmed_newest(mirror or {}, now), str(state.get("signatures") or ""))
        if old:
            problems.append(old)
    if problems and from_manager:
        from .signatures import mirror_problem  # noqa: PLC0415

        because = mirror_problem(mirror or {})
        if because:
            problems.append(because)
    return "; ".join(problems)


#: How long a desk may run another release than the manager's before it is a
#: problem: a day for update-agents.sh after an upgrade (vmbackup.build).
RELEASE_GRACE_SECONDS = 24 * 3600


def release_problem(summary: Dict[str, Any], now: float, manager: Optional[Dict[str, str]] = None,
                    how: str = "update-agents.sh updates it") -> str:
    """Why a desk's code is behind the manager's, or "". ``manager``: the manager's
    own build (vmbackup.build.code_version); unknown there, nothing is claimed."""
    from .build import code_version, short  # noqa: PLC0415

    manager = manager if manager is not None else code_version()
    mine = str(manager.get("commit") or "")
    age = _age(manager.get("built_utc"), now)
    if not mine or age is None or age < RELEASE_GRACE_SECONDS:
        return ""
    reported = summary.get("release")
    if not isinstance(reported, dict):
        return f"it does not report its release (older than the manager's {short(mine)}): {how}"
    theirs = str(reported.get("commit") or "")
    if theirs == mine:
        return ""
    return (f"it runs {short(theirs) or 'an unknown release'}, the manager {short(mine)} for over "
            f"{age // 86400 or 1} day(s): {how}")


def _for(seconds: int) -> str:
    return f"{seconds // 3600} hours" if seconds < 2 * 86400 else f"{seconds // 86400} days"


def stale_problem(fetched_age: Optional[int], summary_age: Optional[int]) -> str:
    """Why a desk's scan verdicts stopped reaching the manager, or "". Found live:
    ACME-RESTORE lost its address on 2026-11-12, every fetch failed for nine days, and
    the only sign was a monitoring trigger nobody was sent."""
    if fetched_age is None:
        return "the manager has never fetched its malware-scan verdicts"
    if fetched_age > DESK_STALE_SECONDS:
        return (f"the manager has not reached it for {_for(fetched_age)}: "
                "an infected backup there would raise no alarm")
    if summary_age is None or summary_age > DESK_STALE_SECONDS:
        return ("its malware-scan summary is "
                + (f"{_for(summary_age)} old" if summary_age is not None else "missing")
                + ": its nightly scan has stopped")
    return ""


def mount_problem(summary: Dict[str, Any], mounts: Dict[str, str]) -> str:
    """Which of the desk's configured repositories (``mounts``: folder -> site) its
    summary says it does not really mount, or "". Found live: a desk configured for
    ACME-DOCKER had no share for it, said ``docker: False``, and nothing alarmed while
    those backups went unscanned. A summary from before ``mounts`` was reported says
    nothing either way."""
    reported = summary.get("mounts")
    if not isinstance(reported, dict):
        return ""
    return "; ".join(f"it does not mount {site}'s repository (/mnt/repo/{mount}): its backups are not scanned"
                     for mount, site in sorted(mounts.items()) if reported.get(mount) is not True)


def update_how(desk: DeskConfig) -> str:
    """How a desk is brought to the manager's release: a desk VM or a remote Docker
    desk by update-agents.sh; a desk beside a Docker manager comes with its image."""
    if desk.update_user or desk.update_site:
        return "update-agents.sh updates it"
    return ("a desk VM: enable-desk-updates.sh once, then update-agents.sh updates it; "
            "a desk beside a Docker manager: that manager's upgrade.sh rebuilds it")


def desks_state(desks: Dict[str, DeskConfig], *, out_dir: Path = DESKS_DIR, now: Optional[float] = None,
                signatures_status: Optional[Path] = None, manager_build: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Each configured desk: when its verdicts were last fetched, and whether that is stale."""
    from .signatures import last_status  # noqa: PLC0415

    now = time.time() if now is None else now
    loaded = {r.get("desk"): r for r in _loaded(out_dir)}
    mirror = last_status(signatures_status) if signatures_status else last_status()
    rows = []
    for name in sorted(desks):
        record = loaded.get(name) or {}
        fetched_age = _age(record.get("fetched_utc"), now)
        summary_age = _age((record.get("summary") or {}).get("generated_utc"), now)
        stale = stale_problem(fetched_age, summary_age)
        summary = record.get("summary") or {}
        freshclam = summary.get("freshclam") if isinstance(summary.get("freshclam"), dict) else {}
        # A desk never fetched is already stale; its freshclam is not judged from nothing.
        problem = freshclam_problem(summary, now, mirror) if summary else ""
        rows.append({"name": name, "fetched_utc": record.get("fetched_utc") or "",
                     "signatures": freshclam.get("signatures") or summary.get("signatures") or "",
                     "signatures_utc": freshclam.get("signatures_utc") or "",
                     "freshclam": freshclam.get("active") or "", "freshclam_problem": problem,
                     "summary_utc": (record.get("summary") or {}).get("generated_utc") or "",
                     "verdicts": len((record.get("summary") or {}).get("verdicts") or []),
                     "release": ((summary.get("release") or {}).get("commit") or "")
                     if isinstance(summary.get("release"), dict) else "",
                     "release_problem": release_problem(summary, now, manager_build, update_how(desks[name]))
                     if summary else "",
                     "mount_problem": mount_problem(summary, desks[name].mounts),
                     "stale_problem": stale, "stale": int(bool(stale))})
    return {"desks": rows, "configured": len(rows), "stale": sum(r["stale"] for r in rows),
            "freshclam_problem": sum(1 for r in rows if r["freshclam_problem"]),
            "freshclam_detail": "; ".join(f"{r['name']}: {r['freshclam_problem']}"
                                          for r in rows if r["freshclam_problem"]),
            "outdated": sum(1 for r in rows if r["release_problem"]),
            "outdated_detail": "; ".join(f"{r['name']}: {r['release_problem']}"
                                         for r in rows if r["release_problem"]),
            "unmounted": sum(1 for r in rows if r["mount_problem"]),
            "unmounted_detail": "; ".join(f"{r['name']}: {r['mount_problem']}"
                                          for r in rows if r["mount_problem"])}


__all__ = ["RELEASE_GRACE_SECONDS", "mount_problem", "release_problem", "allowlist_payload", "findings", "flagged_file", "verified_file", "DESKS_DIR", "DESK_STALE_SECONDS", "SIGNATURES_MAX_AGE", "desks_state", "freshclam_problem", "fetch_desks", "verdicts_by_site"]
