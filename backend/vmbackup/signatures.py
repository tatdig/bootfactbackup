"""ClamAV's signatures, fetched here and handed to the restore desks and the agents.

Without this, each desk's freshclam fetches them itself from ClamAV's CDN, so a
desk needs open HTTPS to the internet. Here the manager runs freshclam - ClamAV's
own updater (EPEL's clamav-update) - into a folder of its own, with incremental
updates off, so it keeps the files whole: ``main.cvd``, ``daily.cvd`` and
``bytecode.cvd``, each signed by ClamAV. Each desk reports the version it has of
each (``databases`` in its summary); a newer one is sent over the desk's scan key,
the same key and forced command that fetches its verdicts (``vmbackup-scan
exchange``, asked for ``signatures NAME``).

Each KVM agent with a system scan (vmbackup.syscan) gets them the same way, over
its job key (``vmbackup-agent-signatures NAME``), from the versions its report
gives; this manager's own scan reads them where they are.

The desk trusts ClamAV, not this manager: it installs a file only when ClamAV's
signature on it verifies, it names the database it is sent as, and it is newer
than what the desk has. The worst a manager can do is send nothing, which the
desks' signature age shows (``desks.freshclam_problem``). A desk installs its first
delivery and then stops its own freshclam; one from before this keeps its own.

ClamAV 1.5 loads a .cvd only beside its detached signature, ``NAME-VERSION.cvd.sign``
(PKCS#7, SHA-256; the .cvd's own MD5-based one is refused with FIPS hash limits on,
1.5's default): clamd then says "Can't verify database integrity" and exits. EPEL's
freshclam (1.4) does not fetch them, so after each round this manager fetches the
one for each file it holds from ClamAV's servers (:func:`fetch_signs`), and a desk
that reports which it has (``signed`` in its summary) is sent the one it lacks
(``signatures NAME-VERSION.cvd.sign``). Found 2026-11-28: a desk's every scan since 11-03 had
been incomplete, its clamd refusing a manager-sent daily.cvd with no .sign.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import DeskConfig
from .errors import VmbackupError

#: EPEL's own signature folder, unused otherwise here (the system freshclam is
#: masked): freshclam drops to its own user, which may not enter /var/lib/vmbackup
#: on the KVM manager (0750; "Database directory does not exist", 2026-11-02), and
#: the folder has ClamAV's SELinux type already. Re-fetchable, so never backed up.
MIRROR = Path("/var/lib/clamav")
#: freshclam's settings, beside the folder rather than in it (the folder is its user's).
FRESHCLAM_CONF = Path("/var/lib/vmbackup/clamav-freshclam.conf")
STATUS = Path("/var/lib/vmbackup/clamav-status.json")
NAMES = ("main", "daily", "bytecode")
#: The user freshclam drops to: EPEL's clamav-update makes it.
OWNER = "clamupdate"
#: Where ClamAV publishes each file's detached signature (what 1.5's freshclam fetches).
SIGN_URL = "https://database.clamav.net/{file}"
SIGN_MAX_BYTES = 64 * 1024
SIGN_TIMEOUT = 60
#: A whole main.cvd takes a while over a slow line.
FRESHCLAM_TIMEOUT = 1800
SEND_TIMEOUT = 1800

CONF_TEXT = """\
# Written by vmbackup (vmbackup.signatures): the restore desks' signatures.
DatabaseDirectory {mirror}
DatabaseOwner {owner}
DatabaseMirror database.clamav.net
# Whole files, never patched in place: a patched daily.cld carries no signature,
# and the desks install only what ClamAV signed.
ScriptedUpdates no
Bytecode yes
Foreground yes
LogTime yes
"""


def header_version(path: Path) -> Optional[int]:
    """The version in a .cvd/.cld header ('ClamAV-VDB:time:VERSION:...'), or None."""
    try:
        with open(path, "rb") as handle:
            head = handle.read(512)
    except OSError:
        return None
    fields = head.decode("ascii", "replace").split(":")
    if len(fields) < 3 or fields[0] != "ClamAV-VDB":
        return None
    try:
        return int(fields[2])
    except ValueError:
        return None


def mirrored(mirror: Path = MIRROR) -> Dict[str, int]:
    """The whole, signed files kept here: name -> version."""
    found = {}
    for name in NAMES:
        version = header_version(Path(mirror) / f"{name}.cvd")
        if version is not None:
            found[name] = version
    return found


def refresh(mirror: Path = MIRROR, conf: Path = FRESHCLAM_CONF, run=None, fetch=None) -> Dict[str, Any]:
    """Run freshclam once into ``mirror``; return {ok, detail}. Nothing raised."""
    runner = run or subprocess.run
    freshclam = shutil.which("freshclam")
    if not freshclam:
        return {"ok": False, "detail": "freshclam is not installed here (dnf install epel-release clamav-update)"}
    mirror = Path(mirror)
    mirror.mkdir(parents=True, exist_ok=True)
    try:
        shutil.chown(mirror, OWNER, OWNER)
    except (LookupError, PermissionError) as exc:
        return {"ok": False, "detail": f"cannot give {mirror} to {OWNER}: {exc}"}
    conf = Path(conf)
    text = CONF_TEXT.format(mirror=mirror, owner=OWNER)
    if not conf.exists() or conf.read_text() != text:
        conf.write_text(text)
    # Under SELinux freshclam runs confined (antivirus_t) and may neither read its
    # settings nor write the folder as var_lib_t - every round failed on the KVM
    # manager (2026-11-02). ClamAV's own type, again each round (a relabel resets it).
    if shutil.which("selinuxenabled") and runner(["selinuxenabled"], capture_output=True).returncode == 0:
        runner(["chcon", "-R", "-t", "antivirus_db_t", str(mirror), str(conf)], capture_output=True)
    try:
        done = runner([freshclam, f"--config-file={conf}", "--stdout"], capture_output=True, text=True,
                      timeout=FRESHCLAM_TIMEOUT)
    except subprocess.TimeoutExpired:
        return {"ok": False, "detail": f"freshclam took over {FRESHCLAM_TIMEOUT}s"}
    # 0: updated; 1: already up to date.
    if done.returncode not in (0, 1):
        lines = [line for line in (done.stdout + done.stderr).splitlines() if line.strip()]
        return {"ok": False, "detail": f"freshclam exited {done.returncode}: " + " / ".join(lines[-3:])[-400:]}
    have = mirrored(mirror)
    if set(have) != set(NAMES):
        return {"ok": False, "detail": f"freshclam left no whole {', '.join(sorted(set(NAMES) - set(have)))}.cvd"}
    # ClamAV 1.5 desks load a file only beside its detached signature.
    missing = fetch_signs(mirror, fetch=fetch)
    if missing:
        return {"ok": False, "detail": "; ".join(missing)[-400:]}
    return {"ok": True, "detail": ", ".join(f"{name} {have[name]}" for name in NAMES)}


def sign_name(name: str, version: int) -> str:
    return f"{name}-{int(version)}.cvd.sign"


def sign_problem(data: bytes) -> str:
    """Why ``data`` is not a ClamAV detached signature file, or "" (ClamAV checks the
    signature itself when it loads the database)."""
    if not data or len(data) > SIGN_MAX_BYTES:
        return f"{len(data)} bytes"
    if not data.startswith(b"#clamsign-"):
        return "not a ClamAV signature file"
    try:
        data.decode("ascii")
    except UnicodeDecodeError:
        return "not text"
    return ""


def _download(url: str) -> bytes:
    import urllib.request  # noqa: PLC0415

    if not url.startswith("https://"):
        raise ValueError(f"not an https URL: {url}")
    request = urllib.request.Request(url, headers={"User-Agent": "ClamAV/1.4 (vmbackup signatures)"})  # noqa: S310
    with urllib.request.urlopen(request, timeout=SIGN_TIMEOUT) as answer:  # noqa: S310 - a fixed https URL
        return answer.read(SIGN_MAX_BYTES + 1)


def fetch_signs(mirror: Path = MIRROR, fetch=None) -> List[str]:
    """Each held .cvd's detached signature, fetched when missing; older ones of the
    same database removed. The problems, as sentences (none: every file has its own)."""
    fetch = fetch or _download
    mirror = Path(mirror)
    problems = []
    for name, version in mirrored(mirror).items():
        target = mirror / sign_name(name, version)
        if not target.is_file():
            try:
                data = fetch(SIGN_URL.format(file=target.name))
            except Exception as exc:  # noqa: BLE001 - one missing signature must not stop the round
                problems.append(f"no {target.name}: {exc}")
                continue
            bad = sign_problem(data)
            if bad:
                problems.append(f"{target.name} refused: {bad}")
                continue
            temporary = target.with_name(target.name + ".partial")
            temporary.write_bytes(data)
            os.chmod(temporary, 0o644)
            temporary.replace(target)
            try:
                shutil.chown(target, OWNER, OWNER)
            except (LookupError, PermissionError):
                pass
        for old in mirror.glob(f"{name}-*.cvd.sign"):
            if old.name != target.name:
                old.unlink(missing_ok=True)
    return problems


def signed(mirror: Path = MIRROR) -> Dict[str, int]:
    """The held files whose own detached signature is here too: name -> version."""
    return {name: version for name, version in mirrored(mirror).items()
            if (Path(mirror) / sign_name(name, version)).is_file()}


def desk_signed(summary: Dict[str, Any]) -> Optional[Dict[str, int]]:
    """Which signature files a desk reports having; None from a desk older than that
    (it is sent none: its command does not take them)."""
    found = summary.get("signed")
    if not isinstance(found, dict):
        return None
    return {name: value for name, value in found.items()
            if name in NAMES and isinstance(value, int) and not isinstance(value, bool)}


def desk_versions(summary: Dict[str, Any]) -> Optional[Dict[str, int]]:
    """What a desk reports having; None from a desk that takes no signatures (older)."""
    databases = summary.get("databases")
    if not isinstance(databases, dict):
        return None
    return {name: value for name, value in databases.items()
            if name in NAMES and isinstance(value, int) and not isinstance(value, bool)}


def send(desk: DeskConfig, name: str, path: Path, run=None, argv: Optional[List[str]] = None) -> Dict[str, Any]:
    """One file to one desk over its scan key (or along ``argv``: an agent's job
    key); the far end's answer (JSON), or raise."""
    from .desks import _as_site  # noqa: PLC0415
    from .sites import ssh_command  # noqa: PLC0415

    runner = run or subprocess.run
    # The forced command ignores the command asked for, but hands it over in
    # SSH_ORIGINAL_COMMAND: that is how the desk tells a delivery from a fetch.
    argv = argv or ssh_command(_as_site(desk))[:-1] + [f"signatures {name}"]
    try:
        with open(path, "rb") as data:
            done = runner(argv, stdin=data, capture_output=True, timeout=SEND_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise VmbackupError(f"{desk.name}: sending {name} took over {SEND_TIMEOUT}s") from None
    except OSError as exc:
        raise VmbackupError(f"{desk.name}: cannot send {name}: {exc}") from None
    text = done.stdout.decode("utf-8", "replace").strip()
    try:
        answer = json.loads(text.splitlines()[-1]) if text else {}
    except ValueError:
        answer = {}
    if done.returncode != 0 or not answer.get("installed"):
        error = answer.get("detail") or done.stderr.decode("utf-8", "replace").strip()[-300:] or text[-300:]
        raise VmbackupError(f"{desk.name}: {name} not installed: {error or f'exit {done.returncode}'}")
    return answer


def deliver(desks: Dict[str, DeskConfig], *, mirror: Path = MIRROR, desks_dir: Optional[Path] = None,
            run=None) -> List[Dict[str, Any]]:
    """Send each desk what it lacks, from its last fetched summary. One desk's failure stops none other."""
    from .desks import DESKS_DIR  # noqa: PLC0415

    have = mirrored(mirror)
    outcomes = []
    for desk_name in sorted(desks):
        try:
            record = json.loads((Path(desks_dir or DESKS_DIR) / f"{desk_name}.json").read_text())
        except (OSError, ValueError):
            # A desk not heard from yet (a new install) gets its signatures at the
            # next round: nothing failed, so the unit is not left failed.
            outcomes.append({"desk": desk_name, "ok": True, "detail": "not fetched yet: the next round"})
            continue
        versions = desk_versions(record.get("summary") or {})
        if versions is None:
            outcomes.append({"desk": desk_name, "ok": True, "detail": "takes no signatures (its own freshclam)"})
            continue
        # None: a desk that takes no signature files (older; ClamAV before 1.5 needs none).
        desk_has = desk_signed(record.get("summary") or {})
        sent, failed = [], []
        for name in NAMES:
            newer = name in have and have[name] > versions.get(name, -1)
            if newer:
                try:
                    send(desks[desk_name], name, Path(mirror) / f"{name}.cvd", run=run)
                    sent.append(f"{name} {have[name]}")
                except VmbackupError as exc:
                    failed.append(exc.message)
                    continue
            # Its signature file, once the desk holds this version and lacks it.
            sign = Path(mirror) / sign_name(name, have.get(name, 0))
            holds = newer or versions.get(name) == have.get(name)
            if desk_has is None or not sign.is_file() or not holds or desk_has.get(name) == have.get(name):
                continue
            try:
                send(desks[desk_name], sign.name, sign, run=run)
                sent.append(sign.name)
            except VmbackupError as exc:
                failed.append(exc.message)
        detail = "; ".join(([f"sent {', '.join(sent)}"] if sent else []) + failed) or "up to date"
        outcomes.append({"desk": desk_name, "ok": not failed, "detail": detail})
    return outcomes


def deliver_agents(sites: Dict[str, Any], reports: Dict[str, Any], *, mirror: Path = MIRROR,
                   run=None) -> List[Dict[str, Any]]:
    """Send each agent with a system scan what it lacks, over its job key, from the
    versions its last report gave (``system_scan.databases``). An agent without one
    (older, or not a KVM appliance), or with no job key, is left alone."""
    from .dispatch import ssh_argv  # noqa: PLC0415

    have = mirrored(mirror)
    outcomes = []
    for name in sorted(sites):
        section = (reports.get(name) or {}).get("system_scan")
        if not isinstance(section, dict) or not sites[name].dispatch_id_file:
            continue
        versions = desk_versions(section) or {}
        # None: an agent that takes no signature files (older; ClamAV before 1.5 needs none).
        agent_has = desk_signed(section)
        sent, failed = [], []
        for database in NAMES:
            newer = database in have and have[database] > versions.get(database, -1)
            if newer:
                argv = ssh_argv(sites[name], f"vmbackup-agent-signatures {database}")
                try:
                    send(sites[name], database, Path(mirror) / f"{database}.cvd", run=run, argv=argv)
                    sent.append(f"{database} {have[database]}")
                except VmbackupError as exc:
                    failed.append(exc.message)
                    continue
            sign = Path(mirror) / sign_name(database, have.get(database, 0))
            holds = newer or versions.get(database) == have.get(database)
            if agent_has is None or not sign.is_file() or not holds or agent_has.get(database) == have.get(database):
                continue
            try:
                send(sites[name], sign.name, sign, run=run,
                     argv=ssh_argv(sites[name], f"vmbackup-agent-signatures {sign.name}"))
                sent.append(sign.name)
            except VmbackupError as exc:
                failed.append(exc.message)
        detail = "; ".join(([f"sent {', '.join(sent)}"] if sent else []) + failed) or "up to date"
        outcomes.append({"agent": name, "ok": not failed, "detail": detail})
    return outcomes


def run_round(desks: Dict[str, DeskConfig], *, mirror: Path = MIRROR, status: Path = STATUS,
              conf: Path = FRESHCLAM_CONF, run=None, desks_dir: Optional[Path] = None,
              sites: Optional[Dict[str, Any]] = None, reports: Optional[Dict[str, Any]] = None,
              fetch=None) -> Dict[str, Any]:
    """freshclam, then the deliveries; the outcome is kept for the machines' alarm."""
    fetched = refresh(mirror, conf, run=run, fetch=fetch)
    outcomes = deliver(desks, mirror=mirror, desks_dir=desks_dir, run=run) if mirrored(mirror) else []
    agents = deliver_agents(sites or {}, reports or {}, mirror=mirror, run=run) if mirrored(mirror) else []
    state = {"checked_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
             "ok": fetched["ok"], "detail": fetched["detail"], "mirrored": mirrored(mirror),
             "desks": outcomes, "agents": agents}
    if fetched["ok"]:
        state["updated_utc"] = state["checked_utc"]
        # freshclam succeeded, so this daily is the newest ClamAV publishes: its build
        # time is what "old" is measured against (vmbackup.syscan, the desks).
        from .syscan import signatures_utc  # noqa: PLC0415

        state["newest_utc"] = signatures_utc(mirror)
    else:
        previous = last_status(status)
        if previous.get("updated_utc"):
            state["updated_utc"] = previous["updated_utc"]
    temporary = Path(status).with_suffix(".partial")
    temporary.write_text(json.dumps(state, indent=1) + "\n")
    os.replace(temporary, status)
    return state


def last_status(status: Path = STATUS) -> Dict[str, Any]:
    try:
        return json.loads(Path(status).read_text())
    except (OSError, ValueError):
        return {}


#: How recent the manager's own successful round must be for its "newest" to stand:
#: a round every two hours, and one missed.
CONFIRMED_WITHIN = 5 * 3600


def confirmed_newest(status: Dict[str, Any], now: float) -> str:
    """The build time (UTC) of the newest daily database ClamAV publishes, as the
    manager's last successful round confirmed it, or "" when that round is not
    recent (then nothing is known about ClamAV, only about the machine)."""
    if not status or not status.get("ok") or not status.get("newest_utc"):
        return ""
    try:
        checked = datetime.strptime(str(status.get("checked_utc")), "%Y-%m-%dT%H:%M:%SZ") \
            .replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return ""
    return str(status["newest_utc"]) if now - checked <= CONFIRMED_WITHIN else ""


def mirror_problem(status: Dict[str, Any]) -> str:
    """Why the manager's own fetch is failing, for a desk whose signatures are old; or ""."""
    if not status:
        return "the manager has not fetched signatures yet (vmbackup signatures)"
    if status.get("ok"):
        return ""
    return f"the manager's freshclam fails: {status.get('detail')}"


__all__ = ["MIRROR", "NAMES", "STATUS", "deliver", "deliver_agents", "desk_versions", "header_version", "last_status",
           "confirmed_newest", "desk_signed", "fetch_signs", "mirror_problem", "mirrored", "refresh", "run_round",
           "send", "sign_name", "sign_problem", "signed"]
