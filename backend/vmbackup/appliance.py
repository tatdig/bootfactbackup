"""The appliance's own configuration and history, kept where the images are.

Images surviving a dead appliance is only half a backup: with
no history, no schedules and no audit trail nobody can say what those images are
or what was supposed to happen next. This module writes a small bundle — the
SQLite history, the configuration, the secrets that make it usable and a dump of
the web tier's database — into the repository beside the images, then rotates it.

Two traps shape the code, both of them real failures rather than theory:

* **The history database runs in WAL mode.** A plain file copy produces a
  database that is *valid and stale*: it opens cleanly and is missing the newest
  commits. The snapshot therefore goes through ``sqlite3.Connection.backup()``,
  which is also why this is Python and not a shell script — the ``sqlite3`` CLI
  is not installed on this appliance at all.
* **A rotation that deletes before it publishes can leave nothing behind.** A
  bundle is written into a hidden temporary directory inside the destination,
  re-read and hash-verified, published under its timestamp, and only *then* is the
  oldest of our own bundles removed. Another appliance's bundle is never touched,
  and the series never drops below one good entry.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import threading
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .errors import BadRequestError, ConflictError, UnavailableError
from .logging_setup import LoggerLike, NullLogger
from .scheduler import (
    _parse_iso as parse_iso,
    latest_slot,
    next_instant,
    parse_days,
)
from .util import to_iso, utcnow, utcnow_iso

#: The folder the operator asked for, at the root of the destination.
BUNDLE_DIRNAME = "backup-appliance"
#: Identifies the folder as ours, and refuses to adopt one that is not.
MARKER_NAME = ".vmbackup-appliance.json"
MANIFEST_NAME = "manifest.json"
SCHEME_VERSION = 1
#: Bundles are built here first. Inside the destination, so publishing is a
#: rename on one filesystem and never a copy.
INCOMPLETE_PREFIX = ".incomplete-"
#: The settings key holding this appliance's identity. It travels inside a
#: restored bundle, which is what makes "these bundles are mine" survive a
#: rebuild — see :func:`classify`.
IDENTITY_SETTING = "appliance.identity"
#: Settings the page has changed, as one JSON document. The storage target uses
#: the same trick for the same reason: a schedule an operator can change from the
#: interface must not need a file edit and a restart, and the config file stays
#: the fallback for a fresh appliance.
SETTINGS_KEY = "appliance.settings"
#: A bundle older than this is reported as stale by :func:`status`.
STALE_AFTER_SECONDS = 3 * 24 * 3600

#: Files a rebuild needs that the config does not name. ``web-db.pass`` and
#: ``web-config.php`` belong to the web tier, ``rootpw`` to the recovery path,
#: and the monitor token lives in its *own* directory on purpose — which makes it
#: the easiest one to forget when assembling this by hand.
WELL_KNOWN_FILES: Tuple[Tuple[str, str], ...] = (
    ("/etc/vmbackup/web-db.pass", "web-db.pass"),
    ("/etc/vmbackup/web-config.php", "web-config.php"),
)

#: Files a rebuilt manager needs when it has them, and that not every manager has:
#: missing, they are recorded and not warned about (a KVM install's manager never had
#: a vSphere root password; a manager with no agent on the update channel has no
#: update key). The ones that matter to an agent that survived are here: the update
#: channel's keys, the agents' pinned host keys, the release keys the manager pinned.
OPTIONAL_FILES: Tuple[Tuple[str, str], ...] = (
    ("/etc/vmbackup/rootpw", "rootpw"),
    ("/etc/vmbackup/esxi-root.pass", "esxi-root.pass"),
    ("/etc/vmbackup/docker-update.key", "docker-update.key"),
    ("/etc/vmbackup/docker-update.key.pub", "docker-update.key.pub"),
    ("/etc/vmbackup/update-signing.key", "update-signing.key"),
    ("/etc/vmbackup/update-signing.key.pub", "update-signing.key.pub"),
    ("/etc/vmbackup/update-from", "update-from"),
    ("/etc/vmbackup/desk-access.key.pub", "desk-access.key.pub"),
    ("/etc/vmbackup/release-signers", "release-signers"),
    ("/root/.ssh/known_hosts", "ssh/known_hosts"),
)

#: The organisation's CAs the fleet trusts (deploy/trust-ca.sh), each file.
TRUSTED_CA_DIR = "/etc/vmbackup/trusted-ca"

#: Sub-directory of a bundle holding the credentials.
SECRETS_DIRNAME = "secrets"

#: Each machine's break-glass root password, already sealed to the recipient
#: certificate by deploy/breakglass/set-breakglass.sh (Hardening 4, step 4d). The
#: bundle carries them so that losing the manager does not lose them.
BREAKGLASS_DIR = "/etc/vmbackup/breakglass"


# ---------------------------------------------------------------------------
# identity and destination
# ---------------------------------------------------------------------------


def appliance_name() -> str:
    """What this appliance calls itself. Its hostname, which is also the name the
    repository uses for it in logs and on the monitoring endpoint."""
    return os.uname().nodename


def identity(database) -> str:
    """This appliance's identity, created on first use.

    Written into every manifest. A rebuilt appliance gets an empty database, so
    the identity changes even though the hostname does not — which is exactly the
    case where rotating silently would be wrong, because those bundles may be the
    only copy of the catalogue the rebuild is trying to recover.
    """
    existing = database.get_setting(IDENTITY_SETTING)
    if existing:
        return existing
    value = str(uuid.uuid4())
    database.set_setting(IDENTITY_SETTING, value)
    return value


def destination_root(config, database, *, mount: bool = False):
    """``<repository>/backup-appliance``.

    ``mount=True`` resolves the active storage target and mounts it, which is
    what a caller about to *write* must ask for — writing to the appliance's own
    disk because a share was not mounted is the failure the storage feature
    exists to prevent. Reads pass ``mount=False``: looking at the state must not
    be what mounts anything.
    """
    from . import storage

    if mount:
        effective = storage.effective_config(config, database)
        repository = effective.storage.repository
    else:
        repository = storage.repository_root(config, database)
    return Path(repository) / BUNDLE_DIRNAME


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# the parts of a bundle
# ---------------------------------------------------------------------------


def snapshot_sqlite(source: Path, dest: Path) -> Dict[str, Any]:
    """Copy the history database through SQLite's own online backup API.

    Not ``cp``: see the module docstring. The copy is read back and checked, so a
    snapshot that is quietly broken fails here rather than at restore time.
    """
    if not Path(source).is_file():
        raise UnavailableError(f"history database {source} does not exist")

    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    except sqlite3.Error as exc:  # pragma: no cover - depends on the filesystem
        raise UnavailableError(f"cannot open {source}: {exc}") from exc

    try:
        out = sqlite3.connect(str(dest))
        try:
            src.backup(out)
        finally:
            out.close()
    except sqlite3.Error as exc:
        raise UnavailableError(f"could not snapshot {source}: {exc}") from exc
    finally:
        src.close()

    check = sqlite3.connect(str(dest))
    try:
        integrity = check.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise UnavailableError(f"the snapshot of {source} is not valid: {integrity}")
        jobs = check.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        schedules = check.execute("SELECT COUNT(*) FROM schedules").fetchone()[0]
    except sqlite3.Error as exc:
        raise UnavailableError(f"the snapshot of {source} is unusable: {exc}") from exc
    finally:
        check.close()

    # The backup API copies the source's header, so the copy inherits WAL mode and
    # can grow -wal/-shm sidecars beside it — which a bundle must never ship, and
    # which its manifest does not describe. Switching the copy to a rollback
    # journal checkpoints and removes them; anything left over goes by hand.
    # Observed on a real bundle: a vmbackup.db-wal that was not in its manifest,
    # appearing only sometimes, which is how a race looks.
    settle = sqlite3.connect(str(dest))
    try:
        settle.execute("PRAGMA journal_mode=DELETE")
        settle.commit()
    finally:
        settle.close()
    for suffix in ("-wal", "-shm"):
        Path(f"{dest}{suffix}").unlink(missing_ok=True)

    return {
        "source": str(source),
        "bytes": dest.stat().st_size,
        "integrity": integrity,
        "jobs": jobs,
        "schedules": schedules,
    }


def snapshot_web_database(
    mariadb,
    dest: Path,
    *,
    run: Callable[..., Any] = subprocess.run,
) -> Dict[str, Any]:
    """Dump the web tier's database, which is where the audit trail lives.

    A missing password file, a missing dump tool or a non-zero exit are all
    reported rather than raised: the SQLite history and the configuration are
    still worth having, and a bundle that refuses to be written because an
    optional database was unreachable protects nothing. What is *not* acceptable
    is silence — the result lands in the manifest, and :func:`status` surfaces it.
    """
    if not mariadb.enabled:
        return {"dumped": False, "reason": "disabled in the configuration"}

    tool = shutil.which("mariadb-dump") or shutil.which("mysqldump")
    if tool is None:
        return {"dumped": False, "reason": "no mariadb-dump or mysqldump on this host"}

    password_file = Path(mariadb.password_file)
    if not password_file.is_file():
        return {
            "dumped": False,
            "reason": f"password file {mariadb.password_file} is missing",
        }

    try:
        secret = password_file.read_text(encoding="utf-8").strip()
    except OSError as exc:
        return {"dumped": False, "reason": f"cannot read {mariadb.password_file}: {exc}"}

    args: List[str] = [
        tool,
        f"--host={mariadb.host}",
        f"--port={mariadb.port}",
        f"--user={mariadb.user}",
        # A consistent snapshot without locking the web tier out; and no dump
        # timestamp, so two dumps of an unchanged database are byte-identical.
        "--single-transaction",
        "--skip-dump-date",
        "--no-tablespaces",
    ]
    for table in mariadb.exclude_tables:
        args += ["--ignore-table", f"{mariadb.name}.{table}"]
    args.append(mariadb.name)

    # The password goes in the environment, never in argv: argv is world-readable
    # through /proc, and this password opens the audit trail.
    env = dict(os.environ)
    env["MYSQL_PWD"] = secret

    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        # A plain file, opened normally: ``subprocess`` writes to the descriptor,
        # not through Python's file object, so handing it a GzipFile produced a
        # file called ``.gz`` that was not compressed. Measured, then fixed.
        with dest.open("wb") as handle:
            proc = run(args, stdout=handle, stderr=subprocess.PIPE, env=env)
    except OSError as exc:
        return {"dumped": False, "reason": f"could not run {Path(tool).name}: {exc}"}

    if proc.returncode != 0:
        dest.unlink(missing_ok=True)
        detail = (proc.stderr or b"").decode("utf-8", "replace").strip()[:200]
        return {
            "dumped": False,
            "reason": f"{Path(tool).name} exited {proc.returncode}: {detail}",
        }

    return {
        "dumped": True,
        "tool": Path(tool).name,
        "bytes": dest.stat().st_size,
        "excluded_tables": list(mariadb.exclude_tables),
    }


def secret_files(config) -> List[Dict[str, Any]]:
    """Every credential a rebuild needs, as ordered ``{source, arcname}`` records.

    Four sources, deliberately: what the config itself points at (so an operator
    who moved a password file still gets it backed up, and every key the manager
    reaches its agents, desks and NASes with: without them a rebuilt manager cannot
    talk to an agent that survived), the well-known appliance files the config
    never names, the optional ones (``optional``: absent is not a warning), and the
    sealed break-glass passwords (``breakglass/<machine>.cms``, and any
    ``.cms.unconfirmed`` beside one).
    """
    candidates: List[Tuple[str, str]] = []
    vsphere = getattr(config.vsphere, "password_file", "") or ""
    if vsphere:
        candidates.append((vsphere, "vcenter.pass"))
    token_file = getattr(config.api, "token_file", "") or ""
    if token_file:
        candidates.append((token_file, "api.token"))
    monitor_file = getattr(config.api, "monitor_token_file", "") or ""
    if monitor_file:
        candidates.append((monitor_file, "monitor.token"))
    site_token = getattr(config.api, "site_token_file", "") or ""
    if site_token:
        candidates.append((site_token, "site.token"))
    candidates.extend(_named_key_files(config))
    candidates.extend(WELL_KNOWN_FILES)
    optional = list(OPTIONAL_FILES)
    trusted = Path(TRUSTED_CA_DIR)
    if trusted.is_dir():
        optional.extend((str(path), f"trusted-ca/{path.name}")
                        for path in sorted(trusted.iterdir()) if path.is_file())
    breakglass = Path(BREAKGLASS_DIR)
    if breakglass.is_dir():
        candidates.extend((str(path), f"breakglass/{path.name}")
                          for path in sorted(breakglass.glob("*.cms*")) if path.is_file())
        # A deleted site's, moved aside (vmbackup.lifecycle.delete): still a way in
        # to a machine that may only be switched off.
        candidates.extend((str(path), f"breakglass/retired/{path.name}")
                          for path in sorted((breakglass / "retired").glob("*.cms*")) if path.is_file())

    seen: set = set()
    records: List[Dict[str, Any]] = []
    for (source, arcname), is_optional in ([(c, False) for c in candidates]
                                            + [(c, True) for c in optional]):
        if arcname in seen or str(Path(source)) in seen:
            continue
        seen.update((arcname, str(Path(source))))
        path = Path(source)
        record = {
            "source": str(path),
            "arcname": arcname,
            "present": path.is_file(),
            "bytes": path.stat().st_size if path.is_file() else 0,
        }
        if is_optional:
            record["optional"] = True
        records.append(record)
    return records


def _named_key_files(config) -> List[Tuple[str, str]]:
    """The key and password files the configuration names, under ``keys/``.

    One entry per file, however many sites share it (a desk's report key is
    usually the sites' own). The arcname is ``keys/`` and the file's own absolute
    path, so two files of one name never collide and a restore reads where each
    goes back from the name itself.
    """
    named: List[str] = []
    for site in (getattr(config, "sites", None) or {}).values():
        named += [getattr(site, "id_file", "") or "", getattr(site, "dispatch_id_file", "") or ""]
    for desk in (getattr(config, "desks", None) or {}).values():
        named += [getattr(desk, "id_file", "") or "", getattr(desk, "access_id_file", "") or ""]
    journals = getattr(config, "journals", None)
    if journals is not None and getattr(journals, "enabled", False):
        named.append(getattr(journals, "key", "") or "")
    nas = getattr(config, "nas_snapshots", None)
    for host in (getattr(nas, "hosts", None) or {}).values():
        named += [getattr(host, "key_file", "") or "", getattr(host, "ca_file", "") or ""]
    notify = getattr(config, "notify", None)
    if notify is not None:
        named += [getattr(getattr(notify, "smtp", None), "password_file", "") or "",
                  getattr(getattr(notify, "webhook", None), "url_file", "") or ""]
    out: List[Tuple[str, str]] = []
    for source in named:
        if source and source not in [s for s, _ in out]:
            out.append((source, "keys/" + str(Path(source)).lstrip("/")))
    return out


#: The one encrypted file holding everything sensitive.
SEALED_NAME = "secrets.tar.cms"
SEALED_CIPHER = "cms-aes256"


def recipient_info(path: str) -> Optional[Dict[str, str]]:
    """Subject and SHA-256 fingerprint of the recipient certificate, or None."""
    if not path or not Path(path).is_file():
        return None
    result = subprocess.run(
        ["openssl", "x509", "-in", path, "-noout", "-subject", "-fingerprint", "-sha256",
         "-enddate"], capture_output=True, text=True)
    if result.returncode != 0:
        return None
    info: Dict[str, str] = {"path": path}
    for line in result.stdout.splitlines():
        key, _, value = line.partition("=")
        key = key.strip().lower()
        if key == "subject":
            info["subject"] = value.strip()
        elif "fingerprint" in key:
            info["sha256"] = value.strip()
        elif key == "notafter":
            info["not_after"] = value.strip()
    return info if info.get("sha256") else None


def seal(members: List[Tuple[str, bytes]], certificate: str, dest: Path) -> int:
    """Encrypt ``(arcname, bytes)`` members, as one tar, to ``certificate``.

    The tar is built in memory and streamed into ``openssl cms``, so nothing
    sensitive is ever written in the clear — the bundle is built on a share
    other machines can read. Returns the encrypted file's size.
    """
    import io  # noqa: PLC0415
    import tarfile  # noqa: PLC0415

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for arcname, data in members:
            info = tarfile.TarInfo(arcname)
            info.size = len(data)
            info.mode = 0o600
            archive.addfile(info, io.BytesIO(data))
    result = subprocess.run(
        ["openssl", "cms", "-encrypt", "-binary", "-aes256", "-outform", "DER",
         "-out", str(dest), certificate],
        input=buffer.getvalue(), capture_output=True)
    if result.returncode != 0:
        try:
            dest.unlink()
        except OSError:
            pass
        raise UnavailableError(
            "the secrets could not be encrypted: "
            + result.stderr.decode("utf-8", "replace").strip()[-300:])
    os.chmod(dest, 0o600)
    return dest.stat().st_size


def _restore_readme(config, manifest: Dict[str, Any]) -> str:
    """The instruction sheet that makes the bundle usable by somebody who has
    never seen this appliance. Without it the images and the catalogue are just
    files, which is the situation E3 exists to end."""
    lines = [
        "# Rebuilding the vmbackup appliance from this bundle",
        "",
        f"Appliance   : {manifest['appliance']}",
        f"Created     : {manifest['created_utc']}",
        f"vmbackup    : {manifest.get('vmbackup_version', 'unknown')}",
        f"Kernel      : {manifest.get('host', {}).get('kernel', 'unknown')}",
        f"Repository  : {manifest.get('repository', 'unknown')}",
        "",
        "## What is in here",
        "",
        "* `vmbackup.db`   — the history: jobs, chains, schedules, retention overrides.",
        "* `config.yaml`   — the configuration as it was.",
        f"* `{SEALED_NAME}` — encrypted: the credentials (`secrets/`) and the web",
        "  tier's accounts and audit trail (`web.sql`), when present.",
        "",
        "## Opening the encrypted part",
        "",
        "It is encrypted to a certificate whose private key is kept off the",
        "appliance and off the NAS (`manifest.json`, `secrets.recipient`, names",
        "it by SHA-256 fingerprint). With that key (from a `.pfx`, first",
        "`openssl pkcs12 -in vmbackup-secrets.pfx -nocerts -nodes -out",
        "vmbackup-secrets.key`, and delete that file afterwards):",
        "",
        f"    openssl cms -decrypt -binary -inform DER -in {SEALED_NAME} \\",
        "        -inkey vmbackup-secrets.key -out secrets.tar",
        "    tar -xf secrets.tar        # secrets/… and web.sql",
        "",
        "On Windows, with the key as a `.pfx` (PowerShell, no OpenSSL needed):",
        "",
        "    Add-Type -AssemblyName System.Security",
        '    $pw = Read-Host -AsSecureString "Passphrase of vmbackup-secrets.pfx"',
        "    $key = New-Object System.Security.Cryptography.X509Certificates.X509Certificate2((Resolve-Path .\\vmbackup-secrets.pfx).Path, $pw)",
        "    $keys = New-Object System.Security.Cryptography.X509Certificates.X509Certificate2Collection($key)",
        "    $cms = New-Object System.Security.Cryptography.Pkcs.EnvelopedCms",
        f"    $cms.Decode([IO.File]::ReadAllBytes((Resolve-Path .\\{SEALED_NAME}).Path))",
        "    $cms.Decrypt($keys)",
        '    [IO.File]::WriteAllBytes("$PWD\\secrets.tar", $cms.ContentInfo.Content)',
        "    tar -xf .\\secrets.tar",
        "",
        "Do it on the machine being rebuilt, and delete `secrets.tar` afterwards.",
        "",
        "## The command that does it",
        "",
        "On a KVM install whose manager VM is lost, and whose agent and host are not:",
        "`bootfact-kvm-install.sh --restore-manager` with the share, the certificate",
        "and its key (docs/kvm/INSTALL.md, *Protect the manager*). On a",
        "manager installed again by hand, steps 3 to 5 below are",
        "`vmbackup appliance --restore --key-file KEY` (with `vmbackup-api` stopped),",
        "then `deploy/setup-database.sh`, which gives the web tier's database user the",
        "restored password.",
        "",
        "## Only for the same agents",
        "",
        "The keys and the configuration in this bundle reach the agents this",
        "appliance had. Put them back only where those agents still are. Where the",
        "agents were installed again (a new KVM host, say), they have new keys: do",
        "not restore this bundle over that install. Read it instead, as the record",
        "of what to set up again (accounts, schedules, alerts, retention).",
        "",
        "## Order that works",
        "",
        "1. Install the same vmbackup version on a fresh appliance.",
        "2. Stop `vmbackup-api`.",
        "3. Put `config.yaml` in /etc/vmbackup/, and each file in `secrets/` back at",
        "   the path `manifest.json` gives it (`secrets.files`, each `source`):",
        "   `secrets/keys/…` mirror their own paths (the keys to the agents, desks",
        "   and NASes), `secrets/ssh/known_hosts` is root's (the agents' pinned host keys),",
        "   `secrets/trusted-ca/` is /etc/vmbackup/trusted-ca/. Each key root-only (0600).",
        "4. Put `vmbackup.db` at the path `api.database` names.",
        "5. Restore the web tier database if `web.sql` is present:",
        "   `mysql -u<user> -p <database> < web.sql`.",
        "6. Point the storage target at the repository that holds the images",
        "   (`vmbackup storage --nfs HOST:/EXPORT`, or `--path` for a share",
        "   mounted by hand), then `vmbackup verify`.",
        "7. Start `vmbackup-api` and check `vmbackup doctor`.",
        "",
        "## After a restore: this history is a snapshot, not the present",
        "",
        "A bundle records the appliance as it was. If retention has pruned images",
        "since it was taken, the restored `vmbackup.db` still lists them as",
        "present, because nothing in this bundle can know they are gone. Step 6's",
        "`vmbackup verify` will therefore report those images as **missing** —",
        "which is otherwise the alarm for a backup that vanished unexplained. From",
        "an older bundle that result is expected, and there is no command yet that",
        "reconciles it; read the images it names before treating them as a loss.",
        "",
        "Read `manifest.json` for the file hashes and for anything this bundle",
        "could not include — it records what was missing rather than hiding it.",
        "",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# inventory: what the folder holds, and whether we may write there
# ---------------------------------------------------------------------------


def _bundle_files(path: Path) -> List[Path]:
    return sorted(item for item in path.rglob("*") if item.is_file())


def _classify_entry(
    entry: Path, *, appliance: str, identity_value: str
) -> Dict[str, Any]:
    """One timestamped directory, judged: ours, another appliance's, or unknown.

    "Unknown" is not a synonym for "foreign" — it is what a half-written bundle
    would look like, and it is treated as foreign for consent purposes, because
    guessing in favour of deleting is the wrong direction on a datastore.
    """
    manifest = _read_json(entry / MANIFEST_NAME)
    record: Dict[str, Any] = {
        "name": entry.name,
        "path": str(entry),
        "appliance": None,
        "identity": None,
        "created_utc": None,
        "created_epoch": None,
        "bytes": 0,
        "files": 0,
        "class": "unknown",
        "problems": [],
    }
    if manifest is None:
        record["problems"].append(f"no readable {MANIFEST_NAME}")
    else:
        record["appliance"] = manifest.get("appliance")
        record["identity"] = manifest.get("identity")
        record["created_utc"] = manifest.get("created_utc")
        record["created_epoch"] = manifest.get("created_epoch")
        if manifest.get("kind") != "vmbackup-appliance-bundle":
            record["problems"].append("not a vmbackup appliance bundle")
        elif manifest.get("appliance") != appliance:
            record["class"] = "other-appliance"
        elif manifest.get("identity") != identity_value:
            # Same name, different database: this is what a rebuilt appliance
            # sees, and those bundles may be the only catalogue left.
            record["class"] = "other-identity"
            record["problems"].append(
                "built by a different installation of this appliance"
            )
        else:
            record["class"] = "ours"

    for path in _bundle_files(entry):
        record["bytes"] += path.stat().st_size
        record["files"] += 1
    return record


def _looks_like_series(path: Path) -> bool:
    """A folder of bundles built by *another* appliance, by the same rules.

    The documented layout expects sibling appliance series in one destination,
    and rotation never touches them, so their presence is not a reason to stop
    and ask. A folder that is merely a folder is.
    """
    try:
        entries = [item for item in path.iterdir() if item.is_dir()]
    except OSError:
        return False
    for entry in entries:
        manifest = _read_json(entry / MANIFEST_NAME)
        if manifest and manifest.get("kind") == "vmbackup-appliance-bundle":
            return True
    return False


def inventory(config, database, *, mount: bool = False) -> Dict[str, Any]:
    """What ``backup-appliance`` holds, judged rather than merely listed.

    The verdict is what the CLI and the UI act on:

    ``create``
        Nothing is there. Write.
    ``rotate``
        Everything present is ours. Rotate silently — prompting here would
        deadlock every unattended run, because after the first backup the folder
        always exists.
    ``confirm``
        Something is there that we cannot prove is ours, or the bundles carry a
        different identity than this database. Stop and ask.
    """
    root = destination_root(config, database, mount=mount)
    appliance = appliance_name()
    identity_value = identity(database)

    report: Dict[str, Any] = {
        "root": str(root),
        "exists": root.is_dir(),
        "appliance": appliance,
        "identity": identity_value,
        "marker": None,
        "marker_problem": None,
        "marker_foreign": False,
        "entries": [],
        "foreign": [],
        "siblings": [],
        "incomplete": [],
        "verdict": "create",
        "problems": [],
    }
    if not report["exists"]:
        return report

    marker = _read_json(root / MARKER_NAME)
    report["marker"] = marker
    report["marker_foreign"] = False
    if marker is None:
        # An existing folder that holds *something* with no marker is the case
        # the operator asked to be told about. An empty one is not: there is
        # nothing there to lose, so the first run simply claims it.
        try:
            empty = not any(root.iterdir())
        except OSError:
            empty = False
        if not empty:
            report["marker_problem"] = f"{MARKER_NAME} is missing or unreadable"
            report["verdict"] = "confirm"
    elif marker.get("kind") != "vmbackup-appliance":
        report["marker_problem"] = "the marker belongs to something else"
        report["marker_foreign"] = True
        report["verdict"] = "confirm"

    try:
        children = sorted(root.iterdir())
    except OSError as exc:
        raise UnavailableError(f"cannot read {root}: {exc}") from exc

    for child in children:
        if child.name in (MARKER_NAME,):
            continue
        if not child.is_dir():
            report["foreign"].append({"name": child.name, "path": str(child)})
            continue
        if child.name.startswith(INCOMPLETE_PREFIX):
            # Our own crash, from a run that never published. Ours to clean, and
            # never a reason to ask the operator for permission to continue.
            report["incomplete"].append({"name": child.name, "path": str(child)})
            continue
        if child.name != appliance:
            if _looks_like_series(child):
                report["siblings"].append({"name": child.name, "path": str(child)})
            else:
                report["foreign"].append(
                    {"name": child.name, "path": str(child), "class": "other-appliance"}
                )
            continue
        for entry in sorted(item for item in child.iterdir() if item.is_dir()):
            report["entries"].append(
                _classify_entry(entry, appliance=appliance, identity_value=identity_value)
            )

    for record in report["entries"]:
        if record["class"] != "ours":
            report["verdict"] = "confirm"
    if report["foreign"] or report["marker_problem"]:
        report["verdict"] = "confirm"

    report["entries"].sort(key=lambda item: item["name"])
    # Rotation removes the *oldest*, so the series is ordered by the creation time
    # each manifest recorded — not by folder name. The names carry a random
    # suffix to survive two runs inside one second, which means they are unique
    # but no longer reliably ordered.
    report["ours"] = sorted(
        (item for item in report["entries"] if item["class"] == "ours"),
        key=lambda item: (
            item.get("created_epoch") or 0.0,
            item.get("created_utc") or "",
            item["name"],
        ),
    )
    report["bytes"] = sum(item["bytes"] for item in report["entries"])
    if report["verdict"] != "confirm":
        # Our marker means the folder is ours, so writing needs no permission —
        # even when a crashed run left no published bundle behind yet. "create"
        # is for a destination that does not exist at all.
        report["verdict"] = (
            "rotate" if (report["entries"] or report["marker"]) else "create"
        )
    return report


def describe_location(config, database) -> Dict[str, Any]:
    """Where a bundle would go, and whether the repository is reachable.

    Used by the read-only commands so that looking costs nothing: no mount is
    attempted here.
    """
    from . import storage

    state = storage.status(config, database)
    return {
        "repository": state["repository"],
        "root": str(Path(state["repository"]) / BUNDLE_DIRNAME),
        "target": state["target"],
        "mounted": state["mounted"],
        "writable": state["writable"],
        "free_bytes": state.get("free_bytes"),
        "problems": state.get("problems") or [],
    }


# ---------------------------------------------------------------------------
# building
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BuildResult:
    path: Optional[str]
    bytes: int
    files: int
    identity: str
    appliance: str
    manifest: Dict[str, Any]
    pruned: List[str]
    warnings: List[str]

    def as_dict(self) -> Dict[str, Any]:
        return {
            "path": self.path,
            "bytes": self.bytes,
            "files": self.files,
            "appliance": self.appliance,
            "identity": self.identity,
            "pruned": self.pruned,
            "warnings": self.warnings,
            "manifest": self.manifest,
        }


def _write_marker(root: Path, *, appliance: str) -> Dict[str, Any]:
    marker = {
        "kind": "vmbackup-appliance",
        "scheme": SCHEME_VERSION,
        "appliance": appliance,
        "created_utc": utcnow_iso(),
    }
    (root / MARKER_NAME).write_text(
        json.dumps(marker, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return marker


def _verify_published(bundle: Path, manifest: Dict[str, Any]) -> List[str]:
    """Re-read every recorded file and compare its hash.

    This is the step that makes "publish then prune" safe rather than merely
    tidy: nothing is ever removed on the strength of a write that was assumed to
    have worked.
    """
    problems: List[str] = []
    recorded = {record["name"] for record in manifest.get("files", [])}
    for record in manifest.get("files", []):
        path = bundle / record["name"]
        if not path.is_file():
            problems.append(f"{record['name']} is missing after writing")
            continue
        actual = sha256_file(path)
        if actual != record["sha256"]:
            problems.append(f"{record['name']} does not hash to what was recorded")
    # And nothing else may be in there. A manifest that does not describe every
    # file is not an inventory of the bundle, and a stray `-wal` beside a database
    # is the specific case this was written after seeing.
    for path in _bundle_files(bundle):
        relative = str(path.relative_to(bundle))
        if relative not in recorded and relative != MANIFEST_NAME:
            problems.append(f"{relative} is in the bundle but not in the manifest")
    return problems


def build_bundle(
    config,
    database,
    *,
    keep: Optional[int] = None,
    confirm: bool = False,
    log=None,
) -> BuildResult:
    """Write one bundle, verify it, publish it, then rotate.

    ``confirm`` is the operator saying "yes, the content that is already there is
    fine to rotate around" — required only when :func:`inventory` returns
    ``confirm``. It is never required twice for our own bundles.
    """
    appliance = appliance_name()
    identity_value = identity(database)
    keep = int(keep if keep is not None else config.appliance_backup.keep)
    if keep < 1:
        raise ConflictError("keep must be at least 1")

    root = destination_root(config, database, mount=True)
    # Decide *before* creating anything: a folder this call has just made would
    # otherwise look like a pre-existing folder with no marker, and every first
    # backup would demand confirmation of its own empty directory.
    report = inventory(config, database)
    if report["marker_foreign"]:
        # Not an adoption to be confirmed: the folder is claimed by something
        # that is not us, and the marker is the evidence an operator has.
        raise ConflictError(
            f"{root} already holds a {MARKER_NAME} that is not this appliance's"
        )
    if report["verdict"] == "confirm" and not confirm:
        detail = []
        if report["marker_problem"]:
            detail.append(report["marker_problem"])
        for item in report["foreign"]:
            detail.append(f"{item['name']} (not ours)")
        for item in report["entries"]:
            if item["class"] != "ours":
                detail.append(
                    f"{item['path']} ({item['class']}: {'; '.join(item['problems']) or 'unrecognised'})"
                )
        raise ConflictError(
            f"{root} already holds data that is not this appliance's, so writing "
            "there needs confirmation: " + "; ".join(detail)
        )

    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise UnavailableError(f"cannot create {root}: {exc}") from exc

    if report["marker"] is None:
        # Claim the folder before the first bundle, so a crash can never leave a
        # bundle sitting in a folder that nothing says is ours.
        _write_marker(root, appliance=appliance)

    
    now = datetime.now(timezone.utc)
    # Microseconds in the name, because two runs can share a second and rotation
    # has to know which came first. A suffix is added only if even that collides.
    base = now.strftime("%Y%m%dT%H%M%SZ") + f"-{now.microsecond:06d}"
    stamp = base
    attempt = 0
    while (root / appliance / stamp).exists():
        attempt += 1
        stamp = f"{base}-{attempt}"
    staging = root / f"{INCOMPLETE_PREFIX}{stamp}"
    warnings: List[str] = []
    try:
        staging.mkdir(parents=True, exist_ok=False)

        # 1. The history, through SQLite's own backup API.
        history = snapshot_sqlite(Path(config.api.database), staging / "vmbackup.db")
        # 0600, like the credentials. This file is the catalogue the bundle
        # exists to protect, and it is written onto a share; it was 0644 until
        # this was noticed, because the snapshot is created fresh and so took the
        # umask, while every file *copied* in kept the restrictive mode of its
        # source. Nothing outside root needs to read any of it.
        os.chmod(staging / "vmbackup.db", 0o600)

        # 2. The configuration, verbatim.
        shutil.copy2(config.path, staging / "config.yaml")
        # Forced rather than inherited. The source is 0640 on this appliance,
        # because the web tier reads it live, but that is a property of the
        # source and not a guarantee: a config that allows an inline webhook URL
        # (see notify.url) can carry a token, and a bundle must not depend on how
        # the file it was copied from happened to be protected.
        os.chmod(staging / "config.yaml", 0o600)

        # 3 and 4. The web tier's dump and the credentials: sealed together,
        # never in the clear. The bundle is built on a share that more than
        # this appliance can read (root squash made a 0600
        # file there readable from ACME-VMWARE), so a secret is either encrypted
        # to the recipient certificate or not written at all.
        recipient = recipient_info(config.appliance_backup.secrets_recipient)
        secrets: List[Dict[str, Any]] = []
        members: List[Tuple[str, bytes]] = []
        import tempfile  # noqa: PLC0415

        with tempfile.TemporaryDirectory(prefix="vmbackup-bundle-") as private:
            web = snapshot_web_database(
                config.appliance_backup.mariadb, Path(private) / "web.sql")
            if not web.get("dumped"):
                warnings.append(f"web tier database not included: {web.get('reason')}")
            elif recipient is None:
                web = {**web, "dumped": False, "reason": "no recipient certificate"}
            else:
                members.append(("web.sql", (Path(private) / "web.sql").read_bytes()))
                web = {**web, "sealed_in": SEALED_NAME}
        if config.appliance_backup.include_secrets:
            for record in secret_files(config):
                if not record["present"]:
                    if not record.get("optional"):
                        warnings.append(f"referenced secret {record['source']} is missing")
                    secrets.append({**record, "included": False})
                    continue
                if recipient is None:
                    secrets.append({**record, "included": False})
                    continue
                members.append((f"{SECRETS_DIRNAME}/{record['arcname']}",
                                Path(record["source"]).read_bytes()))
                secrets.append({**record, "included": True})
        else:
            warnings.append("secrets were excluded by configuration")
        if recipient is None and (config.appliance_backup.include_secrets or web.get("reason")):
            warnings.append(
                "secrets and the web tier's dump were NOT included: no recipient "
                f"certificate at {config.appliance_backup.secrets_recipient}, and they "
                "are never written to the share in the clear")
        if members:
            seal(members, recipient["path"], staging / SEALED_NAME)

        # 5. Everything else a rebuild wants to know.
        host = {
            "kernel": os.uname().release,
            "distro": _distro_name(),
            "python": _python_version(),
        }
        manifest: Dict[str, Any] = {            "kind": "vmbackup-appliance-bundle",
            "scheme": SCHEME_VERSION,
            "appliance": appliance,
            "identity": identity_value,
            "created_utc": utcnow_iso(),
            "created_epoch": now.timestamp(),
            "vmbackup_version": config.version,
            "repository": str(destination_root(config, database).parent),
            "history": history,
            "web_database": web,
            "secrets": {
                "included": any(r.get("included") for r in secrets),
                # No digest of any secret: a hash of a short password can be
                # brute-forced. Names and sizes only; the sealed file's own hash
                # is in `files`.
                "files": secrets,
                "sealed": SEALED_NAME if members else None,
                "cipher": SEALED_CIPHER if members else None,
                "recipient": recipient,
            },
            "host": host,
            "keep": keep,
            "warnings": warnings,
            "files": [],
        }
        (staging / "README.restore.md").write_text(
            _restore_readme(config, manifest), encoding="utf-8"
        )

        # 6. Hash what is really on disk, then record it.
        for path in _bundle_files(staging):
            manifest["files"].append(
                {
                    "name": str(path.relative_to(staging)),
                    "bytes": path.stat().st_size,
                    "sha256": sha256_file(path),
                }
            )
        (staging / MANIFEST_NAME).write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        manifest["files"].append(
            {
                "name": MANIFEST_NAME,
                "bytes": (staging / MANIFEST_NAME).stat().st_size,
                "sha256": sha256_file(staging / MANIFEST_NAME),
            }
        )

        # 7. Verify before publishing, then publish.
        problems = _verify_published(staging, manifest)
        if problems:
            raise UnavailableError("the bundle did not verify: " + "; ".join(problems))
        if not (root / appliance).is_dir():
            (root / appliance).mkdir(parents=True, exist_ok=True)
        published = root / appliance / stamp
        if published.exists():
            raise ConflictError(f"{published} already exists")
        os.replace(staging, published)
        _fsync_dir(root / appliance)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    # Incomplete leftovers are our own crash, and are cleaned here rather than
    # left for somebody to wonder about.
    for item in report["incomplete"]:
        shutil.rmtree(item["path"], ignore_errors=True)

    pruned = rotate(config, database, keep=keep, log=log)
    total_bytes = sum(record["bytes"] for record in manifest["files"])
    if log is not None:
        log.info(
            f"Appliance bundle written to {published} "
            f"({total_bytes} bytes, {len(manifest['files'])} files)"
        )
        for warning in warnings:
            log.warning(f"Appliance bundle: {warning}")

    return BuildResult(
        path=str(published),
        bytes=total_bytes,
        files=len(manifest["files"]),
        identity=identity_value,
        appliance=appliance,
        manifest=manifest,
        pruned=pruned,
        warnings=warnings,
    )


def rotate(config, database, *, keep: int, log=None) -> List[str]:
    """Remove our oldest bundles beyond ``keep``. Returns what was removed.

    Only ever our own, only ever after a verified publish, and never below one
    entry — the count is a policy, and a policy that can empty the folder is a
    bug.
    """
    report = inventory(config, database)
    ours = report.get("ours") or []
    if len(ours) <= keep:
        return []
    removed: List[str] = []
    for record in ours[: max(0, len(ours) - keep)]:
        path = Path(record["path"])
        try:
            shutil.rmtree(path)
        except OSError as exc:  # pragma: no cover - depends on the filesystem
            if log is not None:
                log.warning(f"Could not remove old bundle {path}: {exc}")
            continue
        removed.append(str(path))
        if log is not None:
            log.info(f"Removed old appliance bundle {path} (keep={keep})")
    return removed


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:  # pragma: no cover - depends on the filesystem
        return
    try:
        os.fsync(fd)
    except OSError:  # pragma: no cover
        pass
    finally:
        os.close(fd)


def _distro_name() -> str:
    try:
        text = Path("/etc/redhat-release").read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return text


def _python_version() -> str:
    import platform

    return platform.python_version()


# ---------------------------------------------------------------------------
# reporting
# ---------------------------------------------------------------------------


def status(config, database) -> Dict[str, Any]:
    """Everything the CLI, `doctor` and the settings card need to say about the
    appliance's own backup — read-only, and it never mounts anything."""
    file_config = config
    config = effective_config(config, database)
    destination = describe_location(config, database)
    report = inventory(config, database)
    ours = report.get("ours") or []
    newest = ours[-1] if ours else None
    age = None
    if newest and newest.get("created_utc"):
        age = _age_seconds(newest["created_utc"])
    problems: List[str] = list(destination["problems"])
    if report["verdict"] == "confirm":
        problems.append(
            f"{report['root']} holds data that is not this appliance's; "
            "writing there needs confirmation"
        )
    if config.appliance_backup.enabled and not ours:
        problems.append("no appliance bundle exists yet")
    elif ours and age is not None and age > STALE_AFTER_SECONDS:
        problems.append(
            f"the newest bundle is {age // 3600}h old, older than "
            f"{STALE_AFTER_SECONDS // 3600}h"
        )
    if newest and newest.get("problems"):
        problems.extend(newest["problems"])

    return {
        "enabled": config.appliance_backup.enabled,
        "keep": config.appliance_backup.keep,
        "include_secrets": config.appliance_backup.include_secrets,
        "appliance": report["appliance"],
        "identity": report["identity"],
        "root": report["root"],
        "exists": report["exists"],
        "settings_source": "database" if stored_settings(database) else "config",
        # What the file says, so the card can show "changed from 03:30" rather
        # than silently disagreeing with the operator's config.yaml.
        "schedule_from_config": describe_schedule(file_config),
        "verdict": report["verdict"],
        "count": len(ours),
        "newest": newest,
        "newest_age_seconds": age,
        "bytes": report.get("bytes", 0),
        "entries": report["entries"],
        "foreign": report["foreign"],
        "siblings": report.get("siblings", []),
        "marker_problem": report["marker_problem"],
        "repository": destination["repository"],
        "target": destination["target"],
        "problems": problems,
    }


def _age_seconds(stamp: str) -> Optional[int]:
    
    try:
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0, int((datetime.now(timezone.utc) - when).total_seconds()))


# ---------------------------------------------------------------------------
# the schedule
# ---------------------------------------------------------------------------


def schedule_dict(config, *, last_run_utc: Optional[str] = None) -> Dict[str, Any]:
    """The appliance schedule in the shape the scheduler's helpers expect.

    The date arithmetic itself is *not* reimplemented here: a second
    implementation of "which slot does this owe" is a second set of bugs, and the
    scrub already made that point.
    """
    ab = config.appliance_backup
    return {
        "enabled": 1 if ab.enabled else 0,
        "time_of_day": ab.time_of_day,
        "days": ab.days,
        "timezone": ab.timezone,
        "last_run_utc": last_run_utc,
    }


def due_slot(config, now, *, last_run_utc: Optional[str] = None):
    """The slot this appliance backup owes, or None when it is up to date."""
    ab = config.appliance_backup
    if not ab.enabled:
        return None
    slot = latest_slot(
        time_of_day=ab.time_of_day, days=ab.days, timezone_name=ab.timezone, now=now
    )
    if slot is None:
        return None
    last = parse_iso(last_run_utc)
    if last is not None and last >= slot:
        return None
    if ab.grace_seconds > 0:
        overdue = (now.astimezone(timezone.utc) - slot).total_seconds()
        if overdue > ab.grace_seconds:
            return None
    return slot


def next_due(config, now, *, last_run_utc: Optional[str] = None):
    """When it is next due, for the monitoring payload — the owed slot if it is
    already owed, so an overdue backup does not look comfortably scheduled."""
    return due_slot(config, now, last_run_utc=last_run_utc) or next_instant(
        schedule_dict(config), now
    )


def describe_schedule(config) -> str:
    """One line for the log, `doctor` and `/monitor`."""
    ab = config.appliance_backup
    if not ab.enabled:
        return "disabled"
    days = parse_days(ab.days)
    cadence = "daily" if len(days) == 7 else (",".join(days) or "never")
    return f"{ab.time_of_day} on {cadence}"


def monitor_state(config, database, *, now=None) -> Dict[str, Any]:
    """The block ``/monitor`` publishes — and it always publishes every field.

    A JSONPath that finds nothing leaves the Zabbix item on its *previous* value,
    so a missing field is a lie that persists until the next request that does
    find it. Numbers are therefore always numbers: ``age_seconds`` is 0 when
    there is no bundle, which is only meaningful read together with ``count``.
    """
    moment = now or utcnow()
    config = effective_config(config, database)
    state = status(config, database)
    last = database.latest_appliance_backup() if database is not None else None
    last_utc = (last or {}).get("started_utc")
    due = due_slot(config, moment, last_run_utc=last_utc)
    return {
        "enabled": 1 if config.appliance_backup.enabled else 0,
        "schedule": describe_schedule(config),
        "keep": config.appliance_backup.keep,
        "last_utc": last_utc or "",
        "last_status": (last or {}).get("status") or "",
        "age_seconds": state["newest_age_seconds"] or 0,
        "count": state["count"],
        "failed": 1 if (last or {}).get("status") == "failed" else 0,
        "overdue": 1 if due is not None else 0,
        "next_due_utc": to_iso(next_due(config, moment, last_run_utc=last_utc)) or "",
        "problems": list(state["problems"]),
    }


class ApplianceBackupper:
    """Writes the appliance's own bundle when the schedule says it is due.

    Shaped like ``Scrubber`` on purpose: a daemon thread, a poll loop, and a
    ``tick`` that takes an explicit ``now`` so the rules are testable without a
    clock.
    """

    def __init__(self, config, database, log: Optional[LoggerLike] = None) -> None:
        self.config = config
        self.db = database
        self.log: LoggerLike = log or NullLogger()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        #: One bundle at a time: the poll is short compared with a run.
        self._running = threading.Lock()

    def start(self) -> None:
        # A 'running' row here can only be a previous process's. Close them out
        # before the first tick, or a run killed by a restart looks like one still
        # in progress and the staleness alarm never fires.
        orphans = self.db.fail_orphan_appliance_backups(
            "the appliance restarted while this bundle was being written"
        )
        if orphans:
            self.log.warning(
                f"Marked {orphans} interrupted appliance backup(s) as failed"
            )
        effective = effective_config(self.config, self.db)
        if not effective.appliance_backup.enabled:
            self.log.info(
                "Scheduled appliance backup is disabled in the configuration"
            )
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="vmbackup-appliance", daemon=True
        )
        self._thread.start()
        self.log.info(
            f"Appliance backup started (schedule: {describe_schedule(effective)})"
        )

    def stop(self, timeout: int = 10) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None

    def _loop(self) -> None:
        effective = effective_config(self.config, self.db)
        interval = max(5, effective.appliance_backup.poll_seconds)
        # Tick before the first wait: an appliance that has just come back from an
        # outage is exactly when a missed slot should run.
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:  # pragma: no cover - defensive
                self.log.error(f"Appliance backup tick failed: {exc}")
            if self._stop.wait(interval):
                break

    def tick(self, now=None) -> Optional[Dict[str, Any]]:
        """Write a bundle if one is due. Returns the recorded row, or None."""
        # Resolved per tick rather than once at construction: the interface can
        # change the schedule, and a change that needs a restart is a change that
        # silently does not happen.
        config = effective_config(self.config, self.db)
        if not config.appliance_backup.enabled:
            return None
        if not self._running.acquire(blocking=False):
            return None
        try:
            moment = now or utcnow()
            last = self.db.latest_appliance_backup()
            slot = due_slot(
                config, moment, last_run_utc=(last or {}).get("started_utc")
            )
            if slot is None:
                return None

            entry_id = self.db.start_appliance_backup(due_utc=to_iso(slot))
            self.log.info(f"Writing the appliance's own bundle (due {to_iso(slot)})")
            try:
                result = build_bundle(config, self.db, log=self.log)
            except Exception as exc:  # noqa: BLE001 - recorded, then reported
                self.db.finish_appliance_backup(
                    entry_id, status="failed", error=str(exc)
                )
                self.log.error(f"Appliance backup failed: {exc}")
                return self.db.latest_appliance_backup()
            self.db.finish_appliance_backup(
                entry_id,
                status="success",
                path=result.path,
                bytes=result.bytes,
                files=result.files,
            )
            return self.db.latest_appliance_backup()
        finally:
            self._running.release()


# ---------------------------------------------------------------------------
# what the settings page shows, and what its button does
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# the settings in force
# ---------------------------------------------------------------------------


def stored_settings(database) -> Dict[str, Any]:
    """What the interface last saved, or an empty mapping."""
    if database is None:
        return {}
    raw = database.get_setting(SETTINGS_KEY)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def effective_config(config, database):
    """``config`` with the appliance-backup settings the interface has saved.

    Same shape as :func:`vmbackup.storage.effective_config`: resolved in one
    place, so the tick, the status page, `doctor` and monitoring cannot disagree
    about whether it is enabled or when it runs. An invalid stored value is
    ignored rather than obeyed — the file then decides, which is the safe way for
    a corrupt row to fail.
    """
    stored = stored_settings(database)
    if not stored:
        return config
    fields: Dict[str, Any] = {}
    if isinstance(stored.get("enabled"), bool):
        fields["enabled"] = stored["enabled"]
    if isinstance(stored.get("time_of_day"), str) and stored["time_of_day"].strip():
        fields["time_of_day"] = stored["time_of_day"].strip()
    if isinstance(stored.get("keep"), int) and not isinstance(stored["keep"], bool) and stored["keep"] >= 1:
        fields["keep"] = stored["keep"]
    if not fields:
        return config
    return replace(config, appliance_backup=replace(config.appliance_backup, **fields))


def update_settings(
    config,
    database,
    *,
    enabled: Optional[bool] = None,
    time_of_day: Optional[str] = None,
    keep: Optional[int] = None,
    reset: bool = False,
    actor: Optional[str] = None,
    log: Optional[LoggerLike] = None,
) -> Dict[str, Any]:
    """Change what the interface can change, and say what it is now.

    Validated before it is stored: a schedule that cannot be parsed would
    otherwise disable the appliance's own backup silently, which is the failure
    this whole feature exists to prevent.
    """
    from .scheduler import parse_time_of_day

    logger = log or NullLogger()
    if reset:
        database.delete_setting(SETTINGS_KEY)
        logger.warning("Appliance backup settings reset to the configuration file")
    else:
        stored = dict(stored_settings(database))
        if enabled is not None:
            stored["enabled"] = bool(enabled)
        if time_of_day is not None:
            try:
                parse_time_of_day(time_of_day)
            except Exception as exc:
                raise BadRequestError(f"'{time_of_day}' is not a time of day: {exc}") from None
            stored["time_of_day"] = time_of_day
        if keep is not None:
            if keep < 1:
                raise BadRequestError("keep must be at least 1")
            stored["keep"] = int(keep)
        database.set_setting(SETTINGS_KEY, json.dumps(stored, sort_keys=True))
        changed = ", ".join(f"{k}={v}" for k, v in sorted(stored.items()))
        logger.warning(
            f"Appliance backup settings changed"
            f"{f' by {actor}' if actor else ''}: {changed}"
        )

    effective = effective_config(config, database)
    return {
        "enabled": effective.appliance_backup.enabled,
        "time_of_day": effective.appliance_backup.time_of_day,
        "keep": effective.appliance_backup.keep,
        "schedule": describe_schedule(effective),
        "source": "database" if stored_settings(database) else "config",
        "stored": stored_settings(database),
    }


def status_payload(config, database) -> Dict[str, Any]:
    """Everything the appliance-backup card needs, in one read.

    Read-only, and it never mounts anything: looking at the page must not be what
    brings a share up. The folder inventory is included because the operator asked
    for it — "check if the folder already exists and what it holds" is the consent
    question, and it belongs in the same answer as the status.
    """
    file_config = config
    config = effective_config(config, database)
    state = status(config, database)
    last = database.latest_appliance_backup() if database is not None else None
    report = inventory(config, database)
    ours = report.get("ours") or []

    bundles = [
        {
            "name": item["name"],
            "created_utc": item["created_utc"],
            "age_seconds": _age_seconds(item.get("created_utc") or ""),
            "bytes": item["bytes"],
            "files": item["files"],
        }
        for item in reversed(ours)  # newest first
    ]

    return {
        "enabled": config.appliance_backup.enabled,
        "schedule": describe_schedule(config),
        "keep": config.appliance_backup.keep,
        "include_secrets": config.appliance_backup.include_secrets,
        "destination": state["root"],
        "repository": state["repository"],
        "target": state["target"],
        "count": state["count"],
        "bytes": state["bytes"],
        "newest": bundles[0] if bundles else None,
        "bundles": bundles,
        "last_run": (
            {
                "status": last.get("status"),
                "due_utc": last.get("due_utc"),
                "started_utc": last.get("started_utc"),
                "finished_utc": last.get("finished_utc"),
                "error": last.get("error"),
            }
            if last
            else None
        ),
        # "create" (nothing there), "rotate" (all ours) or "confirm" (something
        # that is not ours, or a rebuilt appliance's bundles).
        "settings_source": "database" if stored_settings(database) else "config",
        # What the file says, so the card can show "changed from 03:30" rather
        # than silently disagreeing with the operator's config.yaml.
        "schedule_from_config": describe_schedule(file_config),
        "verdict": report["verdict"],
        "folder": {
            "root": report["root"],
            "exists": report["exists"],
            "marker_problem": report["marker_problem"],
            "foreign": report["foreign"],
            "siblings": report.get("siblings") or [],
        },
        "problems": state["problems"],
    }


def run_now(
    config,
    database,
    *,
    confirm: bool = False,
    actor: Optional[str] = None,
    log: Optional[LoggerLike] = None,
) -> Dict[str, Any]:
    """Write a bundle now, recorded like a scheduled run.

    Recording it matters: the next scheduled tick must see the slot as covered,
    and monitoring must report who asked for it. ``confirm`` is the operator
    answering the consent question the inventory asked.
    """
    logger = log or NullLogger()
    entry_id = database.start_appliance_backup(actor=actor or "api")
    try:
        result = build_bundle(config, database, confirm=confirm, log=logger)
    except Exception as exc:  # noqa: BLE001 - recorded, then re-raised
        database.finish_appliance_backup(entry_id, status="failed", error=str(exc))
        raise
    database.finish_appliance_backup(
        entry_id,
        status="success",
        path=result.path,
        bytes=result.bytes,
        files=result.files,
    )
    return {
        "path": result.path,
        "bytes": result.bytes,
        "files": result.files,
        "pruned": result.pruned,
        "warnings": result.warnings,
        "count": len(inventory(config, database).get("ours") or []),
    }


__all__ = [
    "ApplianceBackupper",
    "BUNDLE_DIRNAME",
    "MARKER_NAME",
    "MANIFEST_NAME",
    "SCHEME_VERSION",
    "appliance_name",
    "build_bundle",
    "describe_location",
    "describe_schedule",
    "due_slot",
    "monitor_state",
    "run_now",
    "status_payload",
    "stored_settings",
    "update_settings",
    "effective_config",
    "next_due",
    "destination_root",
    "identity",
    "inventory",
    "rotate",
    "secret_files",
    "snapshot_sqlite",
    "snapshot_web_database",
    "status",
]
