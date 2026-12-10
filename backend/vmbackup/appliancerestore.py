"""A manager rebuilt from its own backup (vmbackup.appliance), the way back.

The bundle holds the history (``vmbackup.db``), the configuration and, sealed to
the administrator's certificate, the keys, the passwords and the web tier's
accounts (``secrets.tar.cms``). On KVM, ``bootfact-kvm-install.sh
--restore-manager`` makes a fresh manager VM and asks it, over the host's command,
to run this with the private key on standard input; by hand it is
``vmbackup appliance --restore``. In order:

1. Find the bundle (the newest, or one named) on the storage target and check it
   as the backup itself did: every file's hash, nothing extra.
2. Check the key before anything is changed: the certificate's fingerprint is
   the one the bundle was sealed to, and the key is that certificate's.
3. Open the sealed part in memory: the key is written only to a private file on
   tmpfs for openssl, and removed at once.
4. Put each file back where it came from (``manifest.json`` names every
   secret's ``source``), the history where the restored configuration says, and
   load the web tier's accounts.

A file that is already there keeps its owner and mode (the installer gave the web
server's group the ones it reads); a new one is root's, 0600. The caller stops the
API first and starts it after (deploy/kvm/manager-host-command.sh). Code older
than the bundle is refused: its history may hold what that code cannot read.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from . import appliance
from .errors import BadRequestError, ConflictError, UnavailableError

#: A private key in PEM is a few KiB; anything far bigger is not one.
MAX_KEY_BYTES = 64 * 1024

#: Where a restore may write. The bundle is on a share, and its manifest and
#: configuration are not signed: whoever can write there must not be able to name
#: /etc/sudoers.d as a "secret's source" and have root put a file there. The
#: monitoring token has a folder of its own (deploy/install.sh), and the backup
#: carries it (found on the 0.2.0 test install, 2026-11-24: refused as outside).
ALLOWED = ("/etc/vmbackup/", "/var/lib/vmbackup/", "/etc/vmbackup-monitor/", "/root/.ssh/known_hosts")


def allowed(path: str) -> bool:
    clean = os.path.normpath(str(path))
    return clean == ALLOWED[-1] or any(clean.startswith(prefix) for prefix in ALLOWED[:-1])


def bundles(root: Path) -> List[Path]:
    """Every complete bundle under ``<repository>/backup-appliance``, oldest first."""
    found = [manifest.parent for manifest in root.glob(f"*/*/{appliance.MANIFEST_NAME}")
             if not manifest.parent.name.startswith(appliance.INCOMPLETE_PREFIX)]
    return sorted(found, key=lambda path: path.name)


def find_bundle(root: Path, name: str = "") -> Path:
    """The bundle to restore: ``name`` (``<stamp>`` or ``<appliance>/<stamp>``), or
    the newest. Two managers' series on one share are not guessed between."""
    found = bundles(root)
    if not found:
        raise ConflictError(f"no backup of a manager under {root}")
    if name:
        wanted = [path for path in found
                  if path.name == name or f"{path.parent.name}/{path.name}" == name]
        if len(wanted) != 1:
            raise BadRequestError(f"no single bundle called {name} under {root}")
        return wanted[0]
    series = sorted({path.parent.name for path in found})
    if len(series) > 1:
        raise ConflictError(f"{root} holds the backups of {', '.join(series)}: name the bundle "
                            "(<manager>/<stamp>, from vmbackup appliance --list)")
    return found[-1]


def _version(text: str) -> tuple:
    return tuple(int(part) for part in re.findall(r"\d+", text or "0")[:3])


def check_bundle(bundle: Path, *, running: str) -> Dict[str, Any]:
    """The bundle's manifest, once every file hashes as it was written."""
    try:
        manifest = json.loads((bundle / appliance.MANIFEST_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConflictError(f"{bundle}: no readable {appliance.MANIFEST_NAME} ({exc})") from exc
    if manifest.get("kind") != "vmbackup-appliance-bundle" or manifest.get("scheme") != appliance.SCHEME_VERSION:
        raise ConflictError(f"{bundle} is not a manager backup this release can read")
    problems = appliance._verify_published(bundle, manifest)
    if problems:
        raise ConflictError(f"{bundle} does not check: " + "; ".join(problems))
    made_by = str(manifest.get("vmbackup_version") or "")
    if _version(made_by) > _version(running):
        raise ConflictError(f"{bundle} was made by {made_by}, newer than this manager's {running}: "
                            "restore with that release or a later one")
    return manifest


def _public_key(argv: List[str], data: bytes) -> bytes:
    done = subprocess.run(argv, input=data, capture_output=True)
    if done.returncode != 0:
        raise BadRequestError(done.stderr.decode("utf-8", "replace").strip()[-200:] or "openssl refused it")
    return done.stdout


def check_key(manifest: Dict[str, Any], key_pem: bytes, certificate: str) -> None:
    """The certificate is the one the bundle was sealed to, and the key is its key."""
    if not key_pem.strip() or len(key_pem) > MAX_KEY_BYTES or b"PRIVATE KEY" not in key_pem:
        raise BadRequestError("that is not a private key in PEM")
    sealed_to = ((manifest.get("secrets") or {}).get("recipient") or {}).get("sha256", "")
    if not sealed_to:
        raise ConflictError("this bundle has no sealed part: nothing in it needs the key")
    info = appliance.recipient_info(certificate)
    if info is None:
        raise BadRequestError(f"{certificate} is not a certificate")
    if info["sha256"].replace(":", "").lower() != sealed_to.replace(":", "").lower():
        raise ConflictError(f"the bundle was sealed to the certificate {sealed_to}, not to {certificate}")
    from_cert = _public_key(["openssl", "x509", "-noout", "-pubkey"], Path(certificate).read_bytes())
    from_key = _public_key(["openssl", "pkey", "-pubout"], key_pem)
    if from_cert.strip() != from_key.strip():
        raise ConflictError("that private key is not the certificate's")


def open_sealed(bundle: Path, manifest: Dict[str, Any], key_pem: bytes) -> Dict[str, bytes]:
    """The sealed part's members, decrypted in memory."""
    sealed = bundle / str((manifest.get("secrets") or {}).get("sealed") or appliance.SEALED_NAME)
    private = "/run" if os.path.isdir("/run") and os.access("/run", os.W_OK) else None
    with tempfile.TemporaryDirectory(prefix="vmbackup-restore-", dir=private) as work:
        os.chmod(work, 0o700)
        key = Path(work) / "key.pem"
        descriptor = os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(key_pem)
        try:
            done = subprocess.run(["openssl", "cms", "-decrypt", "-binary", "-inform", "DER",
                                   "-in", str(sealed), "-inkey", str(key)], capture_output=True)
        finally:
            key.unlink(missing_ok=True)
    if done.returncode != 0:
        raise UnavailableError("the sealed part did not open: "
                               + done.stderr.decode("utf-8", "replace").strip()[-200:])
    members: Dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(done.stdout)) as archive:
        for member in archive.getmembers():
            if member.isfile():
                members[member.name] = archive.extractfile(member).read()
    return members


def _put(dest: Path, data: bytes) -> None:
    """Write ``dest`` in place of what is there, keeping its owner and mode."""
    before = dest.stat() if dest.exists() else None
    dest.parent.mkdir(parents=True, exist_ok=True)
    temporary = dest.with_name(f".{dest.name}.restoring")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    if before is not None:
        os.chmod(temporary, before.st_mode & 0o7777)
        try:
            os.chown(temporary, before.st_uid, before.st_gid)
        except PermissionError:
            pass
    os.replace(temporary, dest)


def match_public_half(key: Path, *, run: Callable[..., Any] = subprocess.run) -> bool:
    """Write ``key``.pub again from the restored private key, if one is there.

    ssh offers the public half from the ``.pub`` beside an identity file, so a
    leftover from the fresh install (deploy/install.sh makes a site fetch key when
    there is none) made the agent refuse the restored key (found on the 0.2.0 test
    install, 2026-11-24). Not an SSH key, or no ``.pub``: nothing is done."""
    public = key.with_name(key.name + ".pub")
    if not public.exists():
        return False
    done = run(["ssh-keygen", "-y", "-f", str(key)], capture_output=True)
    if done.returncode != 0 or not done.stdout.startswith(b"ssh-"):
        return False
    _put(public, done.stdout)
    return True


#: The account a dump is loaded as, made for the load and dropped after.
LOAD_USER = "vmbackup_restore"
_DATABASE = re.compile(r"^[A-Za-z0-9_]{1,64}$")


def load_web(dump: bytes, mariadb, *, run: Callable[..., Any] = subprocess.run) -> None:
    """The web tier's accounts and audit trail, loaded into its own database only.

    The sealed part is encrypted to a public certificate, not signed: whoever can
    write the share and has the certificate can make one, so ``web.sql`` is not
    trusted (2c-restore review). It is loaded by a throwaway account that holds
    every right on that one database and nothing else - no FILE, SUPER or GRANT,
    so no ``INTO OUTFILE``, plugin or other database - through a client that runs
    no client commands (``--binary-mode``: no ``\\!`` or ``system``) and reads no
    local file (``--local-infile=0``). MariaDB's root (its socket) only makes and
    drops that account.
    """
    import secrets  # noqa: PLC0415

    tool = shutil.which("mariadb") or shutil.which("mysql")
    if tool is None:
        raise UnavailableError("no mariadb or mysql client here to load the accounts")
    name = str(mariadb.name)
    if not _DATABASE.match(name):
        # From the bundle's config.yaml, which is not signed either.
        raise ConflictError(f"{name!r} is not a database name the accounts can be loaded into")
    account = f"'{LOAD_USER}'@'localhost'"
    password = secrets.token_hex(24)

    def as_root(sql: str) -> Any:
        return run([tool, "--protocol=socket", "-uroot", "--binary-mode"], input=sql.encode(),
                   capture_output=True)

    def said(done: Any) -> str:
        return (done.stderr or b"").decode("utf-8", "replace").strip()[-200:]

    made = as_root(f"DROP USER IF EXISTS {account};\n"
                   f"CREATE USER {account} IDENTIFIED BY '{password}';\n"
                   f"GRANT ALL PRIVILEGES ON `{name}`.* TO {account};\n")
    if made.returncode != 0:
        raise UnavailableError(f"the account to load the accounts with could not be made: {said(made)}")
    try:
        done = run([tool, "--protocol=socket", f"--user={LOAD_USER}", "--binary-mode", "--local-infile=0",
                    "--one-database", name], input=dump, capture_output=True,
                   env=dict(os.environ, MYSQL_PWD=password))
    finally:
        as_root(f"DROP USER IF EXISTS {account};\n")
    if done.returncode != 0:
        raise UnavailableError(f"the accounts did not load: {said(done)}")


def restore(
    bundle: Path,
    key_pem: bytes,
    certificate: str,
    *,
    config_path: str,
    running: str,
    root: Path = Path("/"),
    web: Optional[Callable[[bytes, Any], None]] = None,
    log=print,
) -> Dict[str, Any]:
    """Put the manager back as the bundle has it. Everything is checked first."""
    from .config import load_config  # noqa: PLC0415

    manifest = check_bundle(bundle, running=running)
    check_key(manifest, key_pem, certificate)
    members = open_sealed(bundle, manifest, key_pem)
    log(f"opened {bundle.parent.name}/{bundle.name} ({manifest.get('created_utc')}, "
        f"{manifest.get('vmbackup_version')}): {len(members)} sealed file(s)")

    def under(path: str) -> Path:
        return root / str(path).lstrip("/")

    wanted = [record for record in (manifest.get("secrets") or {}).get("files") or []
              if record.get("included")]
    # The configuration read where it is, before anything is written: where the
    # history goes, and the web tier's database, come from it.
    config = load_config(str(bundle / "config.yaml"))
    outside = [record["source"] for record in wanted if not allowed(record["source"])]
    outside += [path for path in (config_path, config.api.database) if not allowed(path)]
    if outside:
        raise ConflictError("the bundle would put files outside the manager's own folders: "
                            + ", ".join(outside))
    lacking = [record["arcname"] for record in wanted
               if f"{appliance.SECRETS_DIRNAME}/{record['arcname']}" not in members]
    if lacking:
        raise ConflictError("the sealed part lacks what the manifest lists: " + ", ".join(lacking))
    restored: List[str] = []
    for record in wanted:
        _put(under(record["source"]), members[f"{appliance.SECRETS_DIRNAME}/{record['arcname']}"])
        restored.append(record["source"])
    sources = {str(Path(record["source"])) for record in wanted}
    for source in sorted(sources):
        if source + ".pub" not in sources and match_public_half(under(source)):
            restored.append(source + ".pub")
    _put(under(config_path), (bundle / "config.yaml").read_bytes())
    restored.append(config_path)
    history = under(config.api.database)
    for leftover in ("-wal", "-shm"):
        Path(str(history) + leftover).unlink(missing_ok=True)
    _put(history, (bundle / "vmbackup.db").read_bytes())
    restored.append(config.api.database)
    for path in restored:
        log(f"  put back {path}")
    accounts = False
    if "web.sql" in members:
        (web or load_web)(members["web.sql"], config.appliance_backup.mariadb)
        accounts = True
        log("  loaded the web interface's accounts and audit trail")
    return {"bundle": str(bundle), "created_utc": manifest.get("created_utc"),
            "made_by": manifest.get("vmbackup_version"), "files": restored, "accounts": accounts,
            "warnings": list(manifest.get("warnings") or [])}
