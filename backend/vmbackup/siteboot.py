"""Which captured site image a boot verdict proves, and which verdict is newest.

One question, two askers, and they must not answer it differently:

* the **intake's report** asks "is the image this site is holding proved to
  boot?" — because that is the claim the appliance shows and alarms on;
* the **boot-check timer** asks "is there anything left to check?" — because a
  timer that re-boots an image already proved would cost a copy of the image and
  3 GB of RAM on every tick, for ever, on an idle VM.

A verdict is about **bytes, not a directory**. Every capture at a site is a full,
and the intake stores a second full that matches an older one as a **hard link**
rather than a second copy — so the newest run often has no `bootcheck.json` of
its own while the bytes it names have been booted. The identity of an image is
its digest, so a verdict transfers when the digest matches: the same content,
whichever run directory it is filed under.

That gives two different facts, and the report needs both:

* :func:`proof` — the verdict covering **the image being held**, which is what
  "unproved" counts and what the timer skips on. ``is_newest_run`` says whether
  it was taken on the held run itself or on an older run holding the same bytes;
* :func:`latest` — the newest verdict **this site recorded at all**, whatever
  image it was about. Without this a site that checked yesterday's image and has
  since captured a changed one would be reported as *never checked*, which reads
  as "this site has never proved anything" when it plainly has.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any, Dict, Optional

from . import guestagent, sitekinds

#: The verdicts a check can record. Anything else is not a verdict this code
#: understands, and is reported as *never* rather than as a pass.
VERDICTS = ("passed", "failed", "inconclusive")

#: The agent kinds whose images are boot-checked. Only there can a machine have a
#: run proved to boot, so only there is "no known-good backup" a fault; a
#: Docker project or a Windows/Linux computer has no boot check to pass.
BOOT_CHECKED_KINDS = sitekinds.names(boot_proved=True)

#: A status the *report* can carry that no check ever writes: the capture
#: recorded a guest whose agent did not answer, so no check of this image can
#: ever pass and the check refuses to run. Distinct from `never`, which means
#: nobody has asked yet (vmbackup/guestagent.py).
UNPROVABLE = "unprovable"

#: What a run with no usable verdict looks like. `never` is not a pass and not a
#: failure: nobody has asked yet.
UNPROVED: Dict[str, Any] = {
    "status": "never",
    "checked_utc": "",
    "evidence": "",
    "run": "",
    "is_newest_run": True,
    "proves_held_image": False,
}


def carry_verdict(previous_image: Path, run_dir: Path) -> bool:
    """Copy the verdict that belongs to these *bytes* into a new run.

    An unchanged capture is hard-linked rather than stored again, so the run that
    was just written holds the same image as the run the verdict was taken on —
    the digest match is exactly the proof :func:`proof` uses to transfer it. But
    that proof lives in the *older run's directory*, and the intake prunes to a
    keep count: measured 2026-09-24 on ACME-DESK, two unchanged captures with a
    keep of two pruned away the only run holding the ``passed`` verdict, and the
    appliance then reported an image whose bytes had been booted as ``never``.
    Carrying the file forward is what stops the verdict dying with a directory it
    does not really belong to.

    Returns whether a verdict was there to carry; never raises, because failing
    to copy a cache of a past answer must not fail the capture that just worked.
    """
    verdict = Path(previous_image).parent / "bootcheck.json"
    try:
        if verdict.is_file():
            shutil.copy2(verdict, Path(run_dir) / "bootcheck.json")
            return True
    except OSError:
        pass
    return False


def read_verdict(run_dir: Path) -> Optional[Dict[str, Any]]:
    """One run's recorded verdict, or ``None`` when it has none at all.

    An unreadable or unrecognised verdict comes back as ``never`` with the reason
    in ``evidence`` rather than raised: one damaged file must not stop a report,
    and it must never read as a pass.
    """
    path = Path(run_dir) / "bootcheck.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001 - an unreadable verdict is not a passing one
        return dict(UNPROVED, evidence="verdict unreadable")
    status = str(data.get("status") or "")
    return {
        "status": status if status in VERDICTS else "never",
        "checked_utc": str(data.get("finished_utc") or ""),
        "evidence": str(data.get("evidence") or ""),
        # The check left its throwaway VM in place, powered off, for inspection
        # (vmwareboot: any verdict but passed). The manager mails it (2026-10-22).
        "kept": bool(data.get("kept")),
        "is_newest_run": True,
        "proves_held_image": False,
    }


def _manifests_newest_first(vm_dir: Path) -> list:
    """Every run's manifest, newest run name first (names are timestamps)."""
    return sorted(Path(vm_dir).glob("*/manifest.json"), reverse=True)


def proof(vm_dir: Path, *, newest_run: str, digest: str) -> Dict[str, Any]:
    """The verdict covering the image this VM is holding now.

    ``newest_run`` is the run directory the site is keeping; ``digest`` is that
    image's recorded SHA-256. A verdict filed under another run counts only when
    that run's digest matches — the same bytes, so the same proof. The held run is
    examined first, so a verdict taken on it is never reported as one about older
    content.
    """
    unproved = dict(UNPROVED, run=newest_run)
    for manifest_path in _manifests_newest_first(vm_dir):
        run_dir = manifest_path.parent
        held = run_dir.name == newest_run
        if not held:
            if not digest:
                continue
            if _digest_of(manifest_path) != digest:
                continue
        found = read_verdict(run_dir)
        if found is None:
            # No verdict here. For the held run that is the case this function
            # exists for: keep looking at older runs holding the same bytes.
            continue
        found["run"] = run_dir.name
        found["is_newest_run"] = held
        found["proves_held_image"] = found["status"] != "never"
        return found
    return unproved


def latest(vm_dir: Path, *, newest_run: str) -> Dict[str, Any]:
    """The newest verdict this site recorded for the VM, whatever it was about.

    Kept apart from :func:`proof` so the two facts stay distinguishable: *the
    machinery has produced verdicts here* and *the image being held is proved*.
    ``is_newest_run`` is true only when that newest verdict happens to be about
    the run being held.
    """
    for manifest_path in _manifests_newest_first(vm_dir):
        found = read_verdict(manifest_path.parent)
        if found is None:
            continue
        held = manifest_path.parent.name == newest_run
        found["run"] = manifest_path.parent.name
        found["is_newest_run"] = held
        found["proves_held_image"] = held and found["status"] != "never"
        return found
    return dict(UNPROVED, run=newest_run)


def verdict_for_held_image(vm_dir: Path, *, newest_run: str, digest: str) -> Dict[str, Any]:
    """The verdict the report should carry for the image being held.

    The proof when there is one, and otherwise the newest verdict the site has —
    so ``is_newest_run: false`` means exactly one thing: *that verdict was taken
    on different content, and the image being held has not been booted*.
    """
    found = proof(vm_dir, newest_run=newest_run, digest=digest)
    if found["status"] != "never":
        return found
    older = latest(vm_dir, newest_run=newest_run)
    if older["status"] != "never":
        older["proves_held_image"] = False
        return older
    # Nothing has proved these bytes, and the capture recorded that nothing
    # inside the guest could be asked. That is not "nobody has got round to it":
    # a check of this image can only ever report the same thing, and the check
    # refuses, so the report must not present it as merely unproved.
    # Ordered *after* the verdict above on purpose: an unchanged capture is
    # hard-linked, and a verdict on identical bytes was taken when the guest
    # still answered — those bytes are proved, whatever the agent is doing now.
    refusal = guestagent.refusal(_manifest_of(vm_dir, newest_run))
    if refusal:
        return dict(
            UNPROVED, status="unprovable", run=newest_run, evidence=refusal,
        )
    return found


def _manifest_of(vm_dir: Path, newest_run: str) -> Dict[str, Any]:
    """The held run's manifest, or ``{}`` when it cannot be read."""
    try:
        return json.loads(
            (Path(vm_dir) / str(newest_run) / "manifest.json").read_text(
                encoding="utf-8-sig"
            )
        )
    except Exception:  # noqa: BLE001 - an unreadable manifest claims nothing
        return {}


def proved(vm_dir: Path, *, newest_run: str, digest: str) -> bool:
    """Whether the image being held has been booted."""
    return proof(vm_dir, newest_run=newest_run, digest=digest)["proves_held_image"]


def identity(manifest: Dict[str, Any]) -> str:
    """What a verdict about this run is really about.

    For a site's own capture that is the image's digest. For a run that is part of
    a **chain** — the appliance's runs, transferred whole — it is
    ``chain_sha256``: the boot check materialises the full and its deltas in order,
    so the thing that was booted is the chain, and a verdict has to travel with it
    rather than with whichever delta happened to be newest that day.
    """
    if not isinstance(manifest, dict):
        return ""
    return str(manifest.get("chain_sha256") or manifest.get("sha256") or "")


def _digest_of(manifest_path: Path) -> str:
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001 - an unreadable manifest cannot help
        return ""
    return identity(data)


__all__ = [
    "BOOT_CHECKED_KINDS",
    "UNPROVED",
    "VERDICTS",
    "identity",
    "carry_verdict",
    "latest",
    "proof",
    "proved",
    "read_verdict",
    "verdict_for_held_image",
]
