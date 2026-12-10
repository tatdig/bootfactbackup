"""Offsite copies to S3 object storage (G1; docs/OFFSITE.md).

The site's agent copies each VM's newest chain to a bucket — Backblaze B2 for
ACME-VMWARE, chosen 2026-10-18 — as objects nothing can delete or overwrite before
their lock date (``COMPLIANCE`` mode), encrypted to the manager's secrets
certificate so the agent that writes them cannot read them back.

Per run, under ``<site>/<vm>/<run>/``:

* ``<image>.sbo`` for each disk image: its **data regions only** (a sparse image's
  holes are left out and come back as holes), compressed (zstd if the agent has
  it, else zlib), encrypted — one object, uploaded in parts in parallel;
* ``files.sbo``: the run's other files (manifest, change lists, extents maps,
  domain XML, NVRAM, verdicts) as a tar, encrypted the same way;
* ``index.json``, written **last** and in the clear: which objects, their sizes,
  ETags and the SHA-256 of each plaintext stream. Its presence is what "this run
  is copied" means; it says nothing a backup holds.

The envelope (``SBO1``): ``b"SBO1"``, a 4-byte length and the RSA-OAEP(SHA-256)
wrapped 64-byte key (32 to encrypt, 32 to authenticate), then the stream
encrypted with AES-256-CTR by openssl (key derived from the first half, given to
openssl by environment, never on its command line), then an HMAC-SHA256 over
everything before it: encrypt-then-MAC. Packed streams start ``b"SBP1"``, the
disk's virtual size and its regions, then the regions' bytes.

Only the standard library and the ``openssl`` (and, when present, ``zstd``)
commands: the agents carry nothing else.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import struct
import subprocess
import tarfile
import tempfile
import threading
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, BinaryIO, Callable, Dict, Iterator, List, Optional, Tuple
from . import offsitestores
from .util import vm_dir as repo_vm_dir, vm_folder

ENVELOPE_MAGIC = b"SBO1"
PACK_MAGIC = b"SBP1"
PART_SIZE = 64 << 20
DEFAULT_PARALLEL = 4
DEFAULT_LOCK_DAYS = 30
#: Files in a run that are disk images (packed by region); everything else is small.
IMAGE_SUFFIXES = (".raw", ".img", ".vmdk", ".qcow2", ".vhdx")
_OPENSSL_ENC = ["openssl", "enc", "-aes-256-ctr", "-pass", "env:SB_OFFSITE_KEY", "-pbkdf2",
                "-iter", "1", "-md", "sha256", "-nosalt"]


class OffsiteError(Exception):
    pass


# --- sparse packing -----------------------------------------------------------


def regions(path: Path) -> List[Tuple[int, int]]:
    """``(offset, length)`` of every data region (SEEK_DATA / SEEK_HOLE)."""
    found = []
    fd = os.open(path, os.O_RDONLY)
    try:
        end = os.fstat(fd).st_size
        position = 0
        while position < end:
            try:
                start = os.lseek(fd, position, os.SEEK_DATA)
            except OSError:
                break
            stop = os.lseek(fd, start, os.SEEK_HOLE)
            found.append((start, stop - start))
            position = stop
    finally:
        os.close(fd)
    return found


def pack(path: Path, chunk: int = 4 << 20) -> Iterator[bytes]:
    """The image as a packed stream: header, then each region's bytes in order."""
    size = os.path.getsize(path)
    found = regions(path)
    header = PACK_MAGIC + struct.pack(">QI", size, len(found))
    header += b"".join(struct.pack(">QQ", offset, length) for offset, length in found)
    yield header
    with open(path, "rb") as src:
        for offset, length in found:
            done = 0
            while done < length:
                data = os.pread(src.fileno(), min(chunk, length - done), offset + done)
                if not data:
                    raise OffsiteError(f"{path.name} ended early at {offset + done}")
                yield data
                done += len(data)


def unpack(stream: BinaryIO, target: Path) -> int:
    """Write a packed stream back as a sparse file; returns the bytes written."""
    head = stream.read(16)
    if head[:4] != PACK_MAGIC:
        raise OffsiteError("not a packed image stream")
    size, count = struct.unpack(">QI", head[4:16])
    table = [struct.unpack(">QQ", stream.read(16)) for _ in range(count)]
    written = 0
    with open(target, "wb") as out:
        out.truncate(size)
        for offset, length in table:
            done = 0
            while done < length:
                data = stream.read(min(4 << 20, length - done))
                if not data:
                    raise OffsiteError(f"the packed stream ended early at {offset + done}")
                os.pwrite(out.fileno(), data, offset + done)
                done += len(data)
                written += len(data)
        out.flush()
        os.fsync(out.fileno())
    return written


def small_files(run_dir: Path, chunk: int = 4 << 20) -> Iterator[bytes]:
    """The run's files that are not disk images, as one tar stream.

    Streamed through a pipe, never held whole: a Docker project's volume archives
    are files of this kind and run to gigabytes.
    """
    names = sorted(path for path in run_dir.iterdir()
                   if path.is_file() and not path.name.endswith(IMAGE_SUFFIXES))
    read_fd, write_fd = os.pipe()
    failure: List[BaseException] = []

    def write() -> None:
        try:
            with os.fdopen(write_fd, "wb", buffering=chunk) as out, \
                    tarfile.open(fileobj=out, mode="w|") as tar:
                for path in names:
                    tar.add(str(path), arcname=path.name)
        except BaseException as exc:  # noqa: BLE001 - reported to the reader
            failure.append(exc)

    writer = threading.Thread(target=write, daemon=True)
    writer.start()
    with os.fdopen(read_fd, "rb", buffering=0) as stream:
        while True:
            data = stream.read(chunk)
            if not data:
                break
            yield data
    writer.join()
    if failure:
        raise OffsiteError(f"{run_dir.name}: packing its files failed: {failure[0]}")


def upload(s3, key: str, parts: Iterator[bytes], *, parallel: int = DEFAULT_PARALLEL,
           retain_until: Optional[datetime] = None) -> str:
    """One PUT when the stream is a single part, else a multipart upload."""
    first = next(parts, b"")
    second = next(parts, None)
    if second is None:
        return s3.put(key, first, retain_until=retain_until)

    def all_parts() -> Iterator[bytes]:
        yield first
        yield second
        yield from parts

    return s3.multipart(key, all_parts(), parallel=parallel, retain_until=retain_until)


def wrap_key(key: bytes, recipient_pem: str) -> bytes:
    with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False) as cert:
        cert.write(recipient_pem)
    try:
        done = subprocess.run(
            ["openssl", "pkeyutl", "-encrypt", "-certin", "-inkey", cert.name,
             "-pkeyopt", "rsa_padding_mode:oaep", "-pkeyopt", "rsa_oaep_md:sha256",
             "-pkeyopt", "rsa_mgf1_md:sha256"],
            input=key, capture_output=True, check=False)
    finally:
        os.unlink(cert.name)
    if done.returncode != 0 or not done.stdout:
        raise OffsiteError(f"could not seal the key: {done.stderr.decode(errors='replace')[-300:]}")
    return done.stdout


def unwrap_key(wrapped: bytes, private_key_path: str) -> bytes:
    done = subprocess.run(
        ["openssl", "pkeyutl", "-decrypt", "-inkey", private_key_path,
         "-pkeyopt", "rsa_padding_mode:oaep", "-pkeyopt", "rsa_oaep_md:sha256",
         "-pkeyopt", "rsa_mgf1_md:sha256"],
        input=wrapped, capture_output=True, check=False)
    if done.returncode != 0 or len(done.stdout) != 64:
        raise OffsiteError("this private key does not open these copies (they are sealed to the secrets "
                           f"certificate): {done.stderr.decode(errors='replace').strip()[-200:]}")
    return done.stdout


def _cpus() -> int:
    try:
        return max(1, len(os.sched_getaffinity(0)))
    except (AttributeError, OSError):
        return max(1, os.cpu_count() or 1)


def _compressor() -> Optional[List[str]]:
    """zstd on every CPU the agent has; level 1 on a small agent (measured 2026-10-18:
    ACME-VMWARE's 2-vCPU agent ran both CPUs flat at level 3 with packing and
    encryption beside it; level 1 is ~30% faster for ~7% more bytes)."""
    if not shutil.which("zstd"):
        return None
    cpus = _cpus()
    return ["zstd", "-q", "-1" if cpus <= 2 else "-3", f"-T{cpus}", "-c"]


def sealed_parts(plain: Iterator[bytes], recipient_pem: str, *, part_size: int = PART_SIZE,
                 stats: Optional[Dict[str, Any]] = None) -> Iterator[bytes]:
    """The plaintext stream compressed, encrypted and authenticated, in parts.

    Every part is ``part_size`` bytes but the last (the multipart rule: 5 MiB at
    least). ``stats`` gets the plaintext's size and SHA-256 and the compression.
    """
    key = secrets.token_bytes(64)
    enc_key, mac_key = key[:32], key[32:]
    wrapped = wrap_key(key, recipient_pem)
    header = ENVELOPE_MAGIC + struct.pack(">I", len(wrapped)) + wrapped
    mac = hmac.new(mac_key, header, hashlib.sha256)
    env = dict(os.environ, SB_OFFSITE_KEY=enc_key.hex())
    compressor = _compressor()
    plain_hash = hashlib.sha256()
    counted = {"bytes": 0}
    error: List[BaseException] = []

    openssl = subprocess.Popen(_OPENSSL_ENC, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, env=env)
    zstd = None
    if compressor:
        zstd = subprocess.Popen(compressor, stdin=subprocess.PIPE, stdout=openssl.stdin,
                                stderr=subprocess.PIPE)
        openssl.stdin.close()            # zstd holds it now
        sink = zstd.stdin
    else:
        sink = openssl.stdin

    def feed() -> None:
        deflate = None if compressor else zlib.compressobj(1)
        try:
            for data in plain:
                plain_hash.update(data)
                counted["bytes"] += len(data)
                sink.write(deflate.compress(data) if deflate else data)
            if deflate:
                sink.write(deflate.flush())
        except BaseException as exc:  # noqa: BLE001 - reported by the reader
            error.append(exc)
        finally:
            try:
                sink.close()
            except OSError:
                pass

    feeder = threading.Thread(target=feed, daemon=True)
    feeder.start()
    pending = header
    cipher_bytes = 0
    try:
        while True:
            data = openssl.stdout.read(part_size)
            if not data:
                break
            mac.update(data)
            cipher_bytes += len(data)
            pending += data
            while len(pending) >= 2 * part_size:   # keep one part back: the last gets the MAC
                yield pending[:part_size]
                pending = pending[part_size:]
        feeder.join()
        if zstd is not None and zstd.wait() != 0:
            raise OffsiteError(f"zstd failed: {zstd.stderr.read().decode(errors='replace')[-300:]}")
        if openssl.wait() != 0:
            raise OffsiteError(f"openssl failed: {openssl.stderr.read().decode(errors='replace')[-300:]}")
        if error:
            raise error[0]
        pending += mac.digest()
        while len(pending) > part_size:
            yield pending[:part_size]
            pending = pending[part_size:]
        yield pending
        if stats is not None:
            stats.update({"plain_bytes": counted["bytes"], "plain_sha256": plain_hash.hexdigest(),
                          "sealed_bytes": len(header) + cipher_bytes + 32,
                          "compression": "zstd" if compressor else "zlib"})
    finally:
        for process in (zstd, openssl):
            if process is not None and process.poll() is None:
                process.kill()


def open_sealed(sealed: BinaryIO, private_key_path: str, out: BinaryIO, *, compression: str) -> str:
    """Check, decrypt and decompress a sealed object into ``out``; return its SHA-256.

    The MAC is checked over the whole object first: nothing is decrypted from an
    object that is not exactly what was sealed.
    """
    head = sealed.read(8)
    if head[:4] != ENVELOPE_MAGIC:
        raise OffsiteError("not a sealed object")
    (length,) = struct.unpack(">I", head[4:8])
    wrapped = sealed.read(length)
    key = unwrap_key(wrapped, private_key_path)
    enc_key, mac_key = key[:32], key[32:]
    body_start = sealed.tell()
    sealed.seek(0, os.SEEK_END)
    total = sealed.tell()
    sealed.seek(0)
    mac = hmac.new(mac_key, digestmod=hashlib.sha256)
    remaining = total - 32
    while remaining > 0:
        data = sealed.read(min(4 << 20, remaining))
        mac.update(data)
        remaining -= len(data)
    if not hmac.compare_digest(mac.digest(), sealed.read(32)):
        raise OffsiteError("the object does not authenticate: altered or truncated")
    sealed.seek(body_start)
    env = dict(os.environ, SB_OFFSITE_KEY=enc_key.hex())
    decrypt = subprocess.Popen(_OPENSSL_ENC + ["-d"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, env=env)
    digest = hashlib.sha256()

    def feed() -> None:
        left = total - 32 - body_start
        try:
            while left > 0:
                data = sealed.read(min(4 << 20, left))
                decrypt.stdin.write(data)
                left -= len(data)
        finally:
            decrypt.stdin.close()

    feeder = threading.Thread(target=feed, daemon=True)
    feeder.start()
    if compression == "zstd":
        unzstd = subprocess.Popen(["zstd", "-q", "-d", "-c"], stdin=decrypt.stdout,
                                  stdout=subprocess.PIPE)
        decrypt.stdout.close()
        source = unzstd.stdout
        inflate = None
    else:
        unzstd, source, inflate = None, decrypt.stdout, zlib.decompressobj()
    while True:
        data = source.read(4 << 20)
        if not data:
            break
        if inflate is not None:
            data = inflate.decompress(data)
        digest.update(data)
        out.write(data)
    if inflate is not None:
        tail = inflate.flush()
        digest.update(tail)
        out.write(tail)
    feeder.join()
    if decrypt.wait() != 0 or (unzstd is not None and unzstd.wait() != 0):
        raise OffsiteError("decrypting or decompressing failed")
    return digest.hexdigest()


# --- what to copy, and copying it ----------------------------------------


def _manifest(run_dir: Path) -> Optional[Dict[str, Any]]:
    try:
        return json.loads((run_dir / "manifest.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None


def newest_chain(root: Path, vm: str) -> List[Path]:
    """The run directories of this VM's newest chain, oldest first."""
    from .diskchain import disk_chain  # noqa: PLC0415

    vm_dir = repo_vm_dir(root, vm)
    runs = []
    for run_dir in vm_dir.iterdir() if vm_dir.is_dir() else []:
        data = _manifest(run_dir) if run_dir.is_dir() else None
        if data is not None:
            runs.append((str(data.get("created_utc") or ""), run_dir.name, run_dir, data))
    if not runs:
        return []
    runs.sort()
    newest_dir, newest = runs[-1][2], runs[-1][3]
    disks = newest.get("disks") or []
    if not disks:
        return [newest_dir]
    try:
        images = disk_chain(newest_dir, disks[0])
    except Exception:  # noqa: BLE001 - a chain that cannot be followed: the run alone
        return [newest_dir]
    chain = []
    for image in images:
        if image.parent not in chain:
            chain.append(image.parent)
    return chain


def copied_runs(s3, site: str, vm: str) -> Dict[str, str]:
    """``run -> index key`` for the runs of this VM already copied."""
    prefix = f"{site}/{vm_folder(vm)}/"
    return {obj["key"][len(prefix):].split("/", 1)[0]: obj["key"]
            for obj in s3.list(prefix) if obj["key"].endswith("/index.json")}


#: The bucket's lifecycle rule (OFFSITE.md, *Costs*): hidden 35 days after upload,
#: deleted a day later. The manager's ``offsite.expire_days``; past it, plus
#: :data:`EXPIRE_GRACE_DAYS`, a copy still in the bucket means the rule is not
#: deleting and storage only grows.
DEFAULT_EXPIRE_DAYS = 36
EXPIRE_GRACE_DAYS = 3


def bucket_census(s3, site: str, *, now: Optional[datetime] = None) -> Dict[str, Any]:
    """What the bucket holds under ``<site>/``, every version counted: objects,
    bytes billed, and the oldest upload - which is how a lifecycle rule that has
    stopped deleting shows (the agent's key cannot delete, so nothing else does)."""
    moment = now or datetime.now(timezone.utc)
    versions = s3.versions(f"{site}/")
    stamps = sorted(v["modified"] for v in versions if v.get("modified"))
    billed = sum(int(v.get("size") or 0) for v in versions if v.get("delete_marker") != "true")
    hidden = sum(1 for v in versions if v.get("latest") != "true" or v.get("delete_marker") == "true")
    return {"versions": len(versions), "hidden": hidden, "bytes": billed,
            "oldest_utc": stamps[0] if stamps else "", "newest_utc": stamps[-1] if stamps else "",
            "checked_utc": moment.strftime("%Y-%m-%dT%H:%M:%SZ")}


def expiry(config) -> int:
    """``offsite.expire_days``: the bucket's lifecycle rule, in days after upload."""
    path = str(getattr(config, "path", "") or "")
    section = _section(path) if path else {}
    try:
        days = int(section.get("expire_days", DEFAULT_EXPIRE_DAYS))
    except (TypeError, ValueError):
        days = DEFAULT_EXPIRE_DAYS
    return days if days > 0 else DEFAULT_EXPIRE_DAYS


def copy_run(s3, run_dir: Path, *, site: str, vm: str, recipient_pem: str,
             lock_days: int = DEFAULT_LOCK_DAYS, parallel: int = DEFAULT_PARALLEL,
             log: Callable[[str], None] = lambda _m: None,
             now: Optional[datetime] = None) -> Dict[str, Any]:
    """Seal and upload one run; its ``index.json`` goes last."""
    moment = now or datetime.now(timezone.utc)
    retain = moment + timedelta(days=lock_days) if lock_days > 0 else None
    prefix = f"{site}/{vm_folder(vm)}/{run_dir.name}/"
    objects = []
    images = sorted(p for p in run_dir.iterdir() if p.is_file() and p.name.endswith(IMAGE_SUFFIXES))
    for image in images:
        stats: Dict[str, Any] = {}
        key = prefix + image.name + ".sbo"
        etag = s3.multipart(key, sealed_parts(pack(image), recipient_pem, stats=stats),
                            parallel=parallel, retain_until=retain)
        objects.append({"key": key, "kind": "image", "name": image.name, "etag": etag,
                        "virtual_size": os.path.getsize(image), **stats})
        log(f"{vm} {run_dir.name}: {image.name} sealed, {stats['plain_bytes'] / 2**20:.0f} MiB of "
            f"data -> {stats['sealed_bytes'] / 2**20:.0f} MiB ({stats['compression']})")
    stats = {}
    key = prefix + "files.sbo"
    etag = upload(s3, key, sealed_parts(small_files(run_dir), recipient_pem, stats=stats),
                  parallel=parallel, retain_until=retain)
    objects.append({"key": key, "kind": "files", "etag": etag, **stats})
    if stats["plain_bytes"] >= PART_SIZE:
        log(f"{vm} {run_dir.name}: files sealed, {stats['plain_bytes'] / 2**20:.0f} MiB -> "
            f"{stats['sealed_bytes'] / 2**20:.0f} MiB ({stats['compression']})")
    index = {"version": 1, "site": site, "vm": vm, "run": run_dir.name,
             "copied_utc": moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
             "retain_until_utc": retain.strftime("%Y-%m-%dT%H:%M:%SZ") if retain else None,
             "manifest_sha256": (_manifest(run_dir) or {}).get("sha256"),
             "objects": objects}
    s3.put(prefix + "index.json", json.dumps(index, indent=1).encode("utf-8"),
           retain_until=retain, content_type="application/json")
    return index


def copy_vm(s3, root: Path, vm: str, *, site: str, recipient_pem: str, lock_days: int = DEFAULT_LOCK_DAYS,
            parallel: int = DEFAULT_PARALLEL, log: Callable[[str], None] = lambda _m: None,
            now: Optional[datetime] = None) -> Dict[str, Any]:
    """Copy the runs of this VM's newest chain that are not there yet, oldest first."""
    chain = newest_chain(root, vm)
    have = copied_runs(s3, site, vm)
    todo = [run for run in chain if run.name not in have]
    copied = []
    for run_dir in todo:
        index = copy_run(s3, run_dir, site=site, vm=vm, recipient_pem=recipient_pem,
                         lock_days=lock_days, parallel=parallel, log=log, now=now)
        copied.append(index)
    return {"vm": vm, "chain": [r.name for r in chain], "already": sorted(set(have) & {r.name for r in chain}),
            "copied": [i["run"] for i in copied],
            "sealed_bytes": sum(o.get("sealed_bytes", 0) for i in copied for o in i["objects"]),
            "plain_bytes": sum(o.get("plain_bytes", 0) for i in copied for o in i["objects"]),
            "newest": chain[-1].name if chain else ""}


# --- the monthly archive (TODO 4a, 2026-10-22) ------------------------------
#
# The nightly copy keeps each VM's newest chain for about five weeks: no copy
# anywhere is older than that, and a network compromised six weeks before it was
# noticed has no clean copy left. So once a month each VM's newest full is also
# copied to a second bucket, locked far longer (``offsite.archive.lock_days``,
# 400 by default: twelve monthly points and a margin). Same format, same
# encryption, its own bucket so its own lock and lifecycle rule; nothing about it
# can shorten the nightly copies.

#: Twelve months of monthly fulls and a month's margin.
DEFAULT_ARCHIVE_LOCK_DAYS = 400
#: The day of the month after which a VM with no archive copy for the month is late:
#: a weekly full lands within the first week.
DEFAULT_ARCHIVE_LATE_DAY = 8


def run_month(run_dir: Path) -> str:
    """``YYYYMM`` of a run, from its name (every agent names runs ``YYYYMMDDT...``),
    else from its manifest's ``created_utc``; "" when neither says."""
    name = run_dir.name
    if len(name) >= 8 and name[:8].isdigit():
        return name[:6]
    created = str((_manifest(run_dir) or {}).get("created_utc") or "")
    return created[:4] + created[5:7] if len(created) >= 7 and created[:4].isdigit() else ""


def archived_months(s3, site: str, vm: str) -> Dict[str, str]:
    """``YYYYMM -> run`` for the months this VM already has an archive copy of."""
    out: Dict[str, str] = {}
    for run in sorted(copied_runs(s3, site, vm)):
        if len(run) >= 8 and run[:8].isdigit():
            out.setdefault(run[:6], run)
    return out


def archive_vm(s3, root: Path, vm: str, *, site: str, recipient_pem: str,
               lock_days: int = DEFAULT_ARCHIVE_LOCK_DAYS, parallel: int = DEFAULT_PARALLEL,
               log: Callable[[str], None] = lambda _m: None,
               now: Optional[datetime] = None) -> Dict[str, Any]:
    """Copy this VM's newest full to the archive bucket, unless its month is there.

    The full is the first run of the newest chain, a chain of one, so an archive
    copy restores on its own. At most one copy per calendar month of the full's
    own date: a full from the end of last month is last month's point.
    """
    chain = newest_chain(root, vm)
    if not chain:
        return {"vm": vm, "month": "", "run": "", "archived": False, "reason": "no backup held"}
    full = chain[0]
    month = run_month(full)
    have = archived_months(s3, site, vm)
    if month and month in have:
        return {"vm": vm, "month": month, "run": have[month], "archived": False,
                "reason": "this month is already archived"}
    index = copy_run(s3, full, site=site, vm=vm, recipient_pem=recipient_pem, lock_days=lock_days,
                     parallel=parallel, log=log, now=now)
    sealed = sum(o.get("sealed_bytes", 0) for o in index["objects"])
    log(f"{vm}: archived the full {full.name} for {month or 'an unknown month'} "
        f"({sealed / 2**20:.0f} MiB sealed, locked until {index.get('retain_until_utc') or 'never'})")
    return {"vm": vm, "month": month, "run": full.name, "archived": True, "sealed_bytes": sealed,
            "retain_until_utc": index.get("retain_until_utc")}


def archive_params(section: Dict[str, Any], site: str) -> Optional[Dict[str, Any]]:
    """The ``archive`` part of a site's offsite job, or None when not archived.

    ``offsite.archive: {bucket, lock_days, sites}``: ``sites`` defaults to every
    site in ``offsite.sites``; a bucket of its own is required (its lock and its
    lifecycle rule are not the nightly bucket's)."""
    block = section.get("archive")
    if not isinstance(block, dict) or not block.get("bucket"):
        return None
    sites = block.get("sites")
    if isinstance(sites, list) and site not in [str(n) for n in sites]:
        return None
    bucket = str(block["bucket"])
    if bucket == str(section.get("bucket") or ""):
        raise ValueError("offsite.archive.bucket must be a bucket of its own, not the nightly one")
    try:
        lock_days = int(block.get("lock_days", DEFAULT_ARCHIVE_LOCK_DAYS))
    except (TypeError, ValueError):
        raise ValueError("offsite.archive.lock_days must be a number of days") from None
    if lock_days < 1:
        raise ValueError("offsite.archive.lock_days must be at least 1")
    return {"bucket": bucket, "lock_days": lock_days}


def archive_watch(config) -> Tuple[List[str], int]:
    """The sites whose monthly archive is watched, and the day of the month after
    which a VM without this month's archive copy is late."""
    path = str(getattr(config, "path", "") or "")
    section = _section(path) if path else {}
    block = section.get("archive") if isinstance(section.get("archive"), dict) else None
    if not block or not block.get("bucket"):
        return [], DEFAULT_ARCHIVE_LATE_DAY
    sites = block.get("sites") if isinstance(block.get("sites"), list) else section.get("sites")
    try:
        day = int(block.get("late_day", DEFAULT_ARCHIVE_LATE_DAY))
    except (TypeError, ValueError):
        day = DEFAULT_ARCHIVE_LATE_DAY
    return [str(n) for n in sites or []], min(max(day, 1), 28)


#: A run's name as the agents write it, and the only shape fetched: its UTC stamp, and
#: for the KVM and Docker agents eight hex digits after it (the stamp alone, VMware's,
#: was all the desk took - no release site's copy could be listed or fetched, found
#: against a test bucket 2026-11-02).
RUN_NAME = re.compile(r"^[0-9]{8}T[0-9]{6}Z(-[0-9a-f]{8})?$")


def plain_name(name: Any) -> bool:
    """A file or VM name that stays where it is put: no path, no dot names, no NUL."""
    text = str(name or "")
    return bool(text) and "/" not in text and "\\" not in text and "\0" not in text \
        and text not in (".", "..") and not text.startswith(".")


def _open_into(sealed: BinaryIO, private_key_path: str, obj: Dict[str, Any], target: Path) -> str:
    """Open one sealed object straight into the run folder ``target`` (an image
    unpacked as a sparse file, the small files untarred); returns the stream's SHA-256."""
    read_fd, write_fd = os.pipe()
    reader = os.fdopen(read_fd, "rb", buffering=4 << 20)
    failure: List[BaseException] = []

    def consume() -> None:
        try:
            if obj["kind"] == "image":
                unpack(reader, target / str(obj["name"]))
            else:
                with tarfile.open(fileobj=reader, mode="r|") as tar:
                    tar.extractall(target, filter="data")
            while reader.read(4 << 20):
                pass
        except BaseException as exc:  # noqa: BLE001 - reported below
            failure.append(exc)
            while reader.read(4 << 20):
                pass

    worker = threading.Thread(target=consume, daemon=True)
    worker.start()
    try:
        with os.fdopen(write_fd, "wb", buffering=4 << 20) as writer:
            digest = open_sealed(sealed, private_key_path, writer, compression=str(obj["compression"]))
    finally:
        worker.join()
        reader.close()
    if failure:
        raise OffsiteError(f"{obj['key']}: {failure[0]}")
    return digest


def restore_run(s3, site: str, vm: str, run: str, target: Path, private_key_path: str, *,
                index: Optional[Dict[str, Any]] = None, sizes: Optional[Dict[str, int]] = None,
                scratch: Optional[Path] = None, log: Callable[[str], None] = lambda _m: None
                ) -> Dict[str, Any]:
    """Fetch, check and unpack one copied run into ``target`` (a new directory).

    Each object is downloaded in ranges to a temporary file beside the target,
    authenticated whole before anything is decrypted, and unpacked as it is
    decrypted; its SHA-256 must be the index's. The run is built in
    ``<target>.partial`` and renamed when every object is in, so a run folder that
    exists is complete. Every name the bucket gives (run, VM, image) must be a plain
    name, and so must the manifest's images: the result is opened as root.
    """
    if not RUN_NAME.match(run) or not plain_name(vm) or not plain_name(site):
        raise OffsiteError(f"refusing the names {site!r}/{vm!r}/{run!r}")
    prefix = f"{site}/{vm_folder(vm)}/{run}/"
    if index is None:
        index = json.loads(s3.get(prefix + "index.json"))
    if target.exists():
        raise OffsiteError(f"{target} already exists")
    partial = target.with_name(target.name + ".partial")
    if partial.exists():
        shutil.rmtree(partial)
    partial.mkdir(parents=True)
    checked = []
    try:
        for obj in index.get("objects") or []:
            key = str(obj.get("key") or "")
            if obj.get("kind") == "image":
                name = str(obj.get("name") or "")
                if not plain_name(name) or not name.endswith(IMAGE_SUFFIXES) or key != prefix + name + ".sbo":
                    raise OffsiteError(f"refusing the image entry {name!r} ({key})")
            elif obj.get("kind") != "files" or key != prefix + "files.sbo":
                raise OffsiteError(f"refusing the index entry {key!r}")
            with tempfile.TemporaryFile(dir=scratch or target.parent) as sealed:
                s3.download(key, sealed, size=(sizes or {}).get(key))
                sealed.seek(0)
                digest = _open_into(sealed, private_key_path, obj, partial)
            if digest != obj.get("plain_sha256"):
                raise OffsiteError(f"{key}: SHA-256 {digest}, the index says {obj.get('plain_sha256')}")
            checked.append(key)
            log(f"{vm} {run}: {obj.get('name') or 'files'} fetched and opened, its digest is the index's")
        manifest = _manifest(partial)
        if manifest is None:
            raise OffsiteError(f"{run}: no manifest.json came back")
        for disk in manifest.get("disks") or []:
            for field in ("image", "parent_image"):
                value = disk.get(field)
                if value and not plain_name(value):
                    raise OffsiteError(f"{run}: the manifest names {value!r} as {field}")
            if not (partial / str(disk.get("image") or "")).is_file():
                raise OffsiteError(f"{run}: the manifest's image {disk.get('image')!r} did not come back")
        partial.rename(target)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    return {"run": run, "objects": checked, "target": str(target)}


def bucket_runs(s3, site: str, vm: str) -> Dict[str, Dict[str, Any]]:
    """``run -> index`` for every run of this VM in the bucket (plain names only)."""
    return {run: json.loads(s3.get(key)) for run, key in sorted(copied_runs(s3, site, vm).items())
            if RUN_NAME.match(run)}


def chain_runs(indexes: Dict[str, Dict[str, Any]], run: str, manifests: Callable[[str], Dict[str, Any]]
               ) -> List[str]:
    """The runs ``run`` needs, oldest first: itself and, through each disk's
    ``parent_image``, the runs holding its parents, back to the full.

    ``manifests(run)`` gives a run's manifest (fetched as the walk goes, so it is
    only ever the walk's own runs that are downloaded).
    """
    owner = {str(o.get("name")): r for r, ix in indexes.items()
             for o in ix.get("objects") or [] if o.get("kind") == "image"}
    needed, todo = [], [run]
    while todo:
        current = todo.pop()
        if current in needed:
            continue
        if current not in indexes:
            raise OffsiteError(f"{current} is not in the bucket: the chain to {run} is incomplete")
        needed.append(current)
        for disk in manifests(current).get("disks") or []:
            parent = str(disk.get("parent_image") or "")
            if parent:
                if parent not in owner:
                    raise OffsiteError(f"{parent} (needed by {current}) is in no copied run")
                todo.append(owner[parent])
        if len(needed) > 1000:
            raise OffsiteError(f"the chain to {run} does not end")
    return sorted(needed)


def verify_runs(run_dirs: Dict[str, Path]) -> List[Dict[str, Any]]:
    """Each run's disks against its own manifest (the capture-time digests), and its
    ``chain_sha256`` against the digests of the chain's images. ``run -> folder``
    (a chain may be part fetched now, part earlier); oldest first."""
    from .digest import digest_for_kind  # noqa: PLC0415
    from .transfer import chain_sha256  # noqa: PLC0415

    known: Dict[str, str] = {}
    results = []
    for run in sorted(run_dirs):
        folder = run_dirs[run]
        manifest = _manifest(folder) or {}
        disks = []
        for disk in manifest.get("disks") or []:
            name = str(disk.get("image") or "")
            got = digest_for_kind(folder / name, disk.get("hash_kind"))
            known[name] = got
            disks.append({"image": name, "ok": got == disk.get("sha256"), "digest": got,
                          "recorded": str(disk.get("sha256") or "")})
        chain_ok = None
        if manifest.get("chain_sha256"):
            chain = [known.get(Path(str(n)).name, "") for n in manifest.get("chain") or []]
            chain_ok = all(chain) and chain_sha256(chain) == manifest["chain_sha256"]
        results.append({"run": run, "backup_type": str(manifest.get("backup_type") or ""),
                        "disks": disks, "chain_ok": chain_ok,
                        "ok": bool(disks) and all(d["ok"] for d in disks) and chain_ok is not False})
    return results


def job_params(config_path: str, site: str, database=None) -> Dict[str, Any]:
    """An offsite job's parameters for ``site``, from the config's ``offsite`` section.

    ``offsite: {endpoint, bucket, lock_days, parallel, recipient, sites: [...]}``;
    ``recipient`` is a certificate file (default: the secrets certificate). The
    certificate's PEM travels in the job, so an agent needs only its key.
    """
    import yaml  # noqa: PLC0415

    raw = yaml.safe_load(Path(config_path).read_text(encoding="utf-8")) or {}
    section = raw.get("offsite") if isinstance(raw, dict) else None
    if not isinstance(section, dict):
        raise ValueError("the config has no 'offsite' section (docs/OFFSITE.md)")
    allowed = section.get("sites")
    if isinstance(allowed, list) and site not in allowed:
        raise ValueError(f"'{site}' is not in offsite.sites ({', '.join(map(str, allowed))})")
    endpoint, bucket = str(section.get("endpoint") or ""), str(section.get("bucket") or "")
    if not endpoint.startswith("https://") or not bucket:
        raise ValueError("offsite needs endpoint (https://...) and bucket")
    recipient_path = str(section.get("recipient") or "/etc/vmbackup/secrets-recipient.crt")
    try:
        recipient = Path(recipient_path).read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"cannot read the recipient certificate {recipient_path}: {exc}") from None
    if "BEGIN CERTIFICATE" not in recipient:
        raise ValueError(f"{recipient_path} is not a PEM certificate")
    params = {"endpoint": endpoint, "bucket": bucket, "prefix": str(section.get("prefix_" + site) or site),
              "lock_days": int(section.get("lock_days", DEFAULT_LOCK_DAYS)),
              "parallel": int(section.get("parallel", DEFAULT_PARALLEL)), "recipient": recipient}
    # The store's region and storage class, where the endpoint does not say them
    # (vmbackup.offsitestores: Amazon S3 and other stores beside B2).
    try:
        expire_days = int(section.get("expire_days", DEFAULT_EXPIRE_DAYS))
    except (TypeError, ValueError):
        expire_days = DEFAULT_EXPIRE_DAYS
    params.update(offsitestores.settings(section, expire_days=expire_days if expire_days > 0
                                         else DEFAULT_EXPIRE_DAYS))
    archive = archive_params(section, site)
    if archive is not None:
        params["archive"] = archive
    only, exclude = site_selection(section, site)
    only = scheduled_only(only, database, site)
    exclude = sorted(set(exclude) | set(unticked(database, site)))
    if only is not None:
        params["only"] = only
    if exclude:
        params["exclude"] = exclude
    return params


def site_selection(section: Dict[str, Any], site: str) -> Tuple[Optional[List[str]], List[str]]:
    """Which of ``site``'s VMs go offsite: ``(only, exclude)``.

    ``offsite.only.<site>`` lists the only VMs copied (``None``: every VM the site
    holds); ``offsite.exclude.<site>`` lists VMs never copied. Names are the VMs'
    real names, as the Schedules page shows them::

        offsite:
          sites: [ACME-VMWARE]
          exclude:
            ACME-VMWARE: ["VMware vCenter Server"]

    Since 2026-10-22 only a VM with an enabled schedule whose *Copy offsite* is
    ticked is copied at all (:func:`scheduled_only`); these lists narrow that.
    """
    def names(key: str) -> Optional[List[str]]:
        block = section.get(key)
        value = block.get(site) if isinstance(block, dict) else None
        if value is None:
            return None
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list):
            raise ValueError(f"offsite.{key}.{site} must be a list of VM names")
        return [str(name) for name in value]

    return names("only"), names("exclude") or []


def unticked(database, site: str) -> List[str]:
    """The VMs of ``site`` whose schedule has *Copy offsite* unticked."""
    if database is None:
        return []
    return sorted(str(row["vm"]) for row in database.list_schedules()
                  if str(row.get("agent") or "") == site and not int(row.get("offsite", 1) or 0))


def scheduled(database, site: str) -> List[str]:
    """The VMs of ``site`` with an enabled schedule whose *Copy offsite* is ticked:
    the only ones copied offsite (decided 2026-10-22) - a VM backed up once by
    hand, or whose schedule is off, stays local."""
    if database is None:
        return []
    return sorted(str(row["vm"]) for row in database.list_schedules()
                  if str(row.get("agent") or "") == site and int(row.get("enabled", 1) or 0)
                  and int(row.get("offsite", 1) or 0))


def scheduled_only(only: Optional[List[str]], database, site: str) -> Optional[List[str]]:
    """``only`` narrowed to the scheduled VMs (:func:`scheduled`). Without a
    database (a CLI or a test that has none) the config alone decides."""
    if database is None:
        return only
    wanted = scheduled(database, site)
    return wanted if only is None else [name for name in only if name in wanted]


def selected(vm: str, only: Optional[List[str]], exclude: List[str]) -> bool:
    """Whether ``vm`` goes offsite under ``(only, exclude)``."""
    return (only is None or vm in only) and vm not in exclude


def selection(config, site: str, database=None) -> Tuple[Optional[List[str]], List[str]]:
    """:func:`site_selection` from the manager's config, plus the VMs unticked on
    the Schedules page (:func:`unticked`); the config's part is ``(None, [])``
    when it cannot be read."""
    path = str(getattr(config, "path", "") or "")
    try:
        only, exclude = site_selection(_section(path) if path else {}, site)
    except ValueError:
        only, exclude = None, []
    return scheduled_only(only, database, site), sorted(set(exclude) | set(unticked(database, site)))


#: When the nightly job is sent, unless ``offsite.time_of_day`` says otherwise: after
#: the night's captures (an agent runs one job at a time, so one still running
#: only delays it).
DEFAULT_TIME_OF_DAY = "06:00"


#: How old a VM's newest offsite copy may get before the manager alarms: a
#: nightly job, so a day and a half is one missed night (``offsite.alarm_hours``).
DEFAULT_ALARM_HOURS = 36


def lock(config) -> int:
    """``offsite.lock_days``: how long each copy is locked after its upload."""
    path = str(getattr(config, "path", "") or "")
    section = _section(path) if path else {}
    try:
        days = int(section.get("lock_days", DEFAULT_LOCK_DAYS))
    except (TypeError, ValueError):
        days = DEFAULT_LOCK_DAYS
    return days if days > 0 else DEFAULT_LOCK_DAYS


def watched(config) -> Tuple[List[str], int]:
    """The sites whose offsite copies the manager watches (``offsite.sites``), and
    the age in hours past which a VM's newest copy is late."""
    path = str(getattr(config, "path", "") or "")
    section = _section(path) if path else {}
    sites = section.get("sites") if isinstance(section.get("sites"), list) else []
    try:
        hours = int(section.get("alarm_hours", DEFAULT_ALARM_HOURS))
    except (TypeError, ValueError):
        hours = DEFAULT_ALARM_HOURS
    return [str(name) for name in sites], hours if hours > 0 else DEFAULT_ALARM_HOURS


def _section(config_path: str) -> Dict[str, Any]:
    import yaml  # noqa: PLC0415

    try:
        raw = yaml.safe_load(Path(config_path).read_text(encoding="utf-8")) or {}
    except (OSError, ValueError):
        return {}
    section = raw.get("offsite") if isinstance(raw, dict) else None
    return section if isinstance(section, dict) else {}


def desk_settings(config, mounts: Dict[str, str]) -> Optional[Dict[str, Any]]:
    """What a desk's ``vmbackup-offsite`` needs: the bucket, and its own sites only.

    The sites are those in ``offsite.sites`` whose repository the desk mounts
    (``mounts``: mount name -> site), as restores are site-bound. ``None`` when
    the desk has none of them, or the manager copies nothing offsite. No key is in
    it: the operator brings a read key and the secrets key at each fetch.
    """
    path = str(getattr(config, "path", "") or "")
    section = _section(path) if path else {}
    endpoint, bucket = str(section.get("endpoint") or ""), str(section.get("bucket") or "")
    listed = section.get("sites") if isinstance(section.get("sites"), list) else []
    mounted = set((mounts or {}).values())
    sites = [str(s) for s in listed if str(s) in mounted]
    if not sites or not endpoint.startswith("https://") or not bucket:
        return None
    desk = {"endpoint": endpoint, "bucket": bucket, "sites": sites}
    try:
        region = offsitestores.settings(section, expire_days=expiry(config)).get("region")
    except ValueError:
        region = None  # the offsite job refuses the same settings, in words
    if region:
        desk["region"] = region
    return desk


def todays_slot(now: datetime, time_of_day: str, timezone_name: str = "") -> datetime:
    """Today's send time, in UTC (local to ``timezone_name``, else the manager's)."""
    from zoneinfo import ZoneInfo  # noqa: PLC0415

    hours, minutes = (int(x) for x in str(time_of_day).split(":", 1))
    local = now.astimezone(ZoneInfo(timezone_name)) if timezone_name else now.astimezone()
    slot = local.replace(hour=hours, minute=minutes, second=0, microsecond=0)
    return slot.astimezone(timezone.utc)


def send_due(config, database, now: Optional[datetime] = None,
             log: Callable[[str], None] = lambda _m: None, send=None) -> List[str]:
    """The nightly offsite job: once a day per site in ``offsite.sites``.

    Sent at ``offsite.time_of_day`` (default 06:00, ``offsite.timezone`` or the
    manager's zone) once that time has passed today and no offsite job has gone
    to the site since it — one sent by hand counts. Not to a frozen site, nor to
    an agent that does not declare ``offsite`` (no key there). Returns job ids.
    """
    from . import lifecycle  # noqa: PLC0415
    from .health import _json_object  # noqa: PLC0415
    from .protocol import declared_kinds  # noqa: PLC0415

    path = str(getattr(config, "path", "") or "")
    section = _section(path) if path else {}
    sites = section.get("sites") if isinstance(section.get("sites"), list) else []
    if not sites or database is None:
        return []
    if send is None:
        from .dispatch import dispatch as send  # noqa: PLC0415
    moment = now or datetime.now(timezone.utc)
    slot = todays_slot(moment, str(section.get("time_of_day") or DEFAULT_TIME_OF_DAY),
                       str(section.get("timezone") or ""))
    if moment < slot:
        return []
    held = lifecycle.declared(database)
    started = []
    for name in sites:
        site = (getattr(config, "sites", None) or {}).get(str(name))
        if site is None or name in held:
            continue
        row = database.get_site(str(name)) or {}
        if "offsite" not in declared_kinds(_json_object(row.get("capabilities"))):
            continue
        if database.recent_dispatch(str(name), "offsite", since_utc=slot.strftime("%Y-%m-%dT%H:%M:%SZ")):
            continue
        try:
            params = job_params(path, str(name), database)
            sent = send(database, site, kind="offsite", vm="", params=params)
        except Exception as exc:  # noqa: BLE001 - one site must not stop the rest
            log(f"Nightly offsite job for {name} not sent: {exc}")
            continue
        job = str((sent or {}).get("job") or "")
        started.append(job)
        log(f"Nightly offsite job sent to {name} ({params['bucket']}), job {job}")
    return started


__all__ = ["DEFAULT_ARCHIVE_LATE_DAY", "DEFAULT_ARCHIVE_LOCK_DAYS", "archive_params", "archive_vm",
           "archive_watch", "archived_months", "run_month", "DEFAULT_EXPIRE_DAYS", "EXPIRE_GRACE_DAYS", "bucket_census", "expiry", "DEFAULT_ALARM_HOURS", "DEFAULT_LOCK_DAYS", "DEFAULT_PARALLEL", "ENVELOPE_MAGIC", "OffsiteError", "PACK_MAGIC",
           "DEFAULT_TIME_OF_DAY", "PART_SIZE", "RUN_NAME", "bucket_runs", "chain_runs", "copied_runs", "copy_run", "copy_vm", "job_params",
           "scheduled", "scheduled_only", "selected", "selection", "unticked", "send_due", "site_selection", "todays_slot", "watched", "newest_chain", "open_sealed", "pack",
           "plain_name", "regions", "restore_run", "verify_runs", "sealed_parts", "small_files", "upload", "unpack", "unwrap_key", "wrap_key"]
