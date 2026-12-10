"""Which NFS minor versions this estate has measured, and what is wrong with them.

The version on an NFS mount is not a preference: it decides how many bytes a
whole-image operation has to read, and on this estate that has decided how long
it takes. It is **not** what a past read fault turned out to be.

* **No sparse-file support below 4.2.** ``SEEK_DATA``/``SEEK_HOLE`` arrived with
  4.2 (RFC 7862). On 3 and on 4.1 the client answers ``SEEK_HOLE(0)`` with the
  whole file size — there are no holes to tell it about — so a digest and a
  convert read the *apparent* size instead of the data. Measured on the ACME-DESK
  repository 2026-09-24: 32 GiB read to hash 2.7 GiB, ~300 s for that image
  against 26 s on 4.2, with an identical result. Deterministic, and the reason to
  ask for 4.2.
* **The read fault was a client-identity collision, not the version.** During a
  window that began 2026-09-23 23:32, ``qemu-img convert`` failed repeatedly on
  the ``vers=4.1`` mount (seven times, at shifting offsets from 3.79 to 6.26 GiB,
  including ``-m 1``, ``-T none`` and GRO off) while the agent's sparse digest of
  the same image matched and ``dd`` at the failing offsets succeeded. The cause
  was found on the NAS: **both agents presented one NFSv4 owner string** — same
  hostname, empty ``nfs4_unique_id`` — so the server kept one client registered
  and evicted the other, failing every request in flight. Every version was
  exposed to that, and 4.2 failed once too, before the identities were made
  distinct (``the project's design notes``, "Client identity: one owner string per client").
  4.1 was where it *showed*, because a 4.1 mount spends ~11× longer inside any
  window; that is correlation through read volume, not a defect in 4.1.

4.2 is therefore the version to ask for because it reads less — faster, and far
less exposed to a transient fault of any origin — not because 4.1 is broken.
These facts live here, and not only in a document, so the code can say them where
a version is chosen, and so the check that *would* have prevented the fault (a
distinct identity per client) can be made where a share is mounted. The sentences
are deliberately short: they end up in a log line.
"""

from __future__ import annotations

import re
import socket
from pathlib import Path
from typing import Dict, Tuple

#: The version to ask for when there is a choice: sparse-file support, a quarter
#: of the read time, and the least exposure to a transient read fault.
RECOMMENDED_VERSION = "4.2"

#: Versions without sparse-file support (``SEEK_DATA``/``SEEK_HOLE`` arrived in
#: 4.2), and the cost that follows. The value is the caution to show. Neither
#: entry is a claim that the version cannot read: a past NAS fault was an
#: identity collision, and every version saw it.
NO_SPARSE_VERSIONS: Dict[str, str] = {
    "4.1": (
        "NFS 4.1 has no sparse-file support (SEEK arrived in 4.2), so a digest "
        "and a convert read the image's whole apparent size, not its data "
        "(measured 32 GiB read for 2.7 GiB of data, 299 s against 26 s), and so "
        "spend ~11x longer inside any transient read fault. Use vers=4.2. The "
        "2026-09-24 EIO was two clients sharing one NFSv4 identity, not this "
        "version — see docs/NFS.md."
    ),
    "3": (
        "NFS 3 has no sparse-file support (SEEK_DATA/SEEK_HOLE arrived in 4.2), "
        "so a digest and a convert walk the image's whole apparent size instead "
        "of its data (measured 299 s against 26 s on vers=4.2), and its locking "
        "is NLM/rpc.statd rather than leases. Prefer vers=4.2."
    ),
}

#: The one read fault this estate has measured, and what it actually was. Kept as
#: a sentence because the mistake worth preventing is the one already made: an
#: intermittent fault on a 4.1 mount was read as a property of 4.1, and the
#: version was "fixed" while the cause — two clients with one identity — stayed.
IDENTITY_NOTE = (
    "A past read fault (qemu-img convert failing with EIO at shifting "
    "offsets) was two clients presenting one NFSv4 owner string: both agents "
    "were named 'vmbackup-agent' with an empty nfs4_unique_id, so "
    "nas01.lab kept one client registered and evicted the other, failing "
    "every request in flight. It is not a property of any version — 4.2 failed "
    "once too, before the identities were made distinct. See docs/NFS.md, "
    "'Client identity: one owner string per client'."
)

#: Hostnames that give a client no identity of its own. The NFSv4 owner string is
#: the hostname plus ``nfs4_unique_id``, so a host called one of these *and*
#: without a unique id is indistinguishable from any other such host.
GENERIC_HOSTNAMES = frozenset({"", "localhost", "vmbackup-agent"})

#: Where the kernel exposes the parameter, and where a host that has not yet
#: loaded the module declares it.
UNIQUE_ID_PARAM = Path("/sys/module/nfs/parameters/nfs4_unique_id")
UNIQUE_ID_CONF = Path("/etc/modprobe.d/nfs-unique-id.conf")

#: A `vers=` option value, as the operator spells it: `4`, `4.1`, `4.2`, `3`.
_VERSION = re.compile(r"\Avers=(\d+(?:\.\d+)?)\Z")

#: `options nfs nfs4_unique_id=<value>` in a modprobe.d file.
_UNIQUE_ID_LINE = re.compile(
    r"^\s*options\s+nfs\b.*?\bnfs4_unique_id=(\S+)", re.MULTILINE
)


def version_in_options(options: str) -> str:
    """The ``vers=`` value in an NFS option string, or ``""`` if it names none.

    The option string is the comma-separated form ``mount -o`` takes, and the
    same form the kernel prints in ``/proc/mounts``, so one parser serves both.
    """
    for part in (options or "").split(","):
        match = _VERSION.match(part.strip())
        if match:
            return match.group(1)
    return ""


def caution_for(version: str) -> str:
    """One sentence about a version with a known cost, or ``""``.

    Empty for the recommended version and for any version not measured here:
    this warns where there is evidence, never on a hunch. Callers are expected
    to log the sentence, not to treat it as an error — a server that answers only
    4.1 or 3 leaves the operator no choice, and the share still works.
    """
    text = str(version or "").strip()
    return NO_SPARSE_VERSIONS.get(text) or ""


def caution_for_options(options: str) -> str:
    """The caution for whatever version an option string names, or ``""``."""
    return caution_for(version_in_options(options))


def local_identity(
    *, param: Path = UNIQUE_ID_PARAM, conf: Path = UNIQUE_ID_CONF,
    hostname: str = "",
) -> Tuple[str, str]:
    """``(hostname, unique_id)`` as this client's NFSv4 owner string will use them.

    Read from the running kernel when the module is loaded, otherwise from the
    modprobe.d file a host declares it in, so the check works before the first
    mount as well as after it. ``unique_id`` is ``""`` when neither says.
    """
    host = hostname or socket.gethostname()
    unique_id = ""
    try:
        unique_id = param.read_text(encoding="utf-8").strip()
    except OSError:
        unique_id = ""
    if not unique_id:
        try:
            match = _UNIQUE_ID_LINE.search(conf.read_text(encoding="utf-8"))
        except OSError:
            match = None
        if match:
            unique_id = match.group(1).strip().strip('"').strip("'")
    return host, unique_id


def identity_caution(hostname: str, unique_id: str = "") -> str:
    """A sentence when this client has no identity of its own, else ``""``.

    The measured fault was not a slow read or a bad server: it was two hosts
    answering to one owner string. A distinct hostname is enough (the owner
    string is the hostname plus ``nfs4_unique_id``), so this is silent for a host
    already named for its site and speaks only for a host that is not.
    """
    if str(unique_id or "").strip():
        return ""
    host = str(hostname or "").strip()
    if host.lower() not in GENERIC_HOSTNAMES:
        return ""
    return (
        f"this client's NFSv4 identity is '{host or '(no hostname)'}' with no "
        "nfs4_unique_id, so it shares an owner string with any other host named "
        "the same and the server will evict one for the other (measured: ~240 "
        "attach/detach events an hour and qemu-img convert failing with EIO). "
        "Give it a distinct hostname or write 'options nfs "
        "nfs4_unique_id=<this-site>' to /etc/modprobe.d/nfs-unique-id.conf, then "
        "remount. See docs/NFS.md."
    )


def identity_caution_for_options(
    options: str, *, hostname: str = "", unique_id: str = ""
) -> str:
    """The identity caution for a mount, or ``""`` when it cannot apply.

    Only a v4 mount carries a client identity; a ``vers=3`` mount has leases of
    its own and no owner string, so warning about one there would be noise.
    """
    version = version_in_options(options)
    if version and not version.startswith("4"):
        return ""
    return identity_caution(hostname, unique_id)


__all__ = [
    "GENERIC_HOSTNAMES",
    "IDENTITY_NOTE",
    "NO_SPARSE_VERSIONS",
    "RECOMMENDED_VERSION",
    "caution_for",
    "caution_for_options",
    "identity_caution",
    "identity_caution_for_options",
    "local_identity",
    "version_in_options",
]
