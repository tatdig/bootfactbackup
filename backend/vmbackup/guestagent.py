"""Whether anything inside a captured guest can be asked, and what that means.

A boot check has three verdicts, and the one this module is about is
*inconclusive*: the guest booted, but nothing inside could be asked. That is not
a defect in the check and not a defect in the image — it is a fact about the
guest that was captured, and it was knowable **at capture time**. A machine with
no working guest agent produces an image that no boot check on this estate can
ever pass.

Measured 2026-09-24 on the estate's own VM 10000: its ``qemu-guest-agent`` is dead
on the running production guest, so a throwaway restored from its image read
3225 MiB from disk and could not be asked anything. The check was right and the
answer was ``inconclusive`` — and every future check of every future capture of
that machine would spend another ~349 s of restore to produce the same answer.

So a capture records what it saw, and a check refuses to spend a restore proving
what it cannot prove. There are three states, and the third is why this is not
simply "refuse when no agent answers":

``answering``
    The guest was running and its agent answered. A boot check can pass.
``silent``
    The agent did not answer and its absence is established — the guest was
    running and nothing replied, or the hypervisor reports no agent installed at
    all. **This image cannot be proved to boot from this appliance**, so the check
    is refused with :func:`refusal`.
``unasked``
    The guest was not running and its agent's absence is *not* established, so
    the question was never put. The image may boot a perfectly good agent, so the
    check is allowed: the restored guest starts and its own agent is the answer.

No record at all is treated as ``unasked``. An image captured before this record
existed must not be silently declared unprovable — that would turn a missing
field into an accusation about the image.

Each hypervisor answers the question its own way, and the evidence is kept with
the record so a reader can see what was actually observed:

===============  ==========================================================
vSphere          VMware Tools' ``guest.toolsRunningStatus`` (``guestToolsRunning``),
                 asked only of a powered-on guest unless Tools reports itself
                 as not installed at all
Proxmox (kvm)    ``POST /nodes/<node>/qemu/<vmid>/agent/ping`` against the
                 running guest
Hyper-V          the ``Heartbeat`` integration service, whose ``OK`` is already
                 the pass evidence the boot check accepts
===============  ==========================================================
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Optional

#: The three states, in the words the record and the report use.
ANSWERING = "answering"
SILENT = "silent"
UNASKED = "unasked"

STATES = (ANSWERING, SILENT, UNASKED)


def _utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def record(
    *, answering: bool, asked: bool, detail: str, source: str, now: str = ""
) -> Dict[str, Any]:
    """What a capture observed about the guest's agent, as a manifest block.

    ``asked`` says whether the agent could be asked *or* its absence is otherwise
    established — the guest was running, or the hypervisor says no agent is
    installed at all; ``answering`` whether something inside replied. ``detail``
    is the raw observation — the status string a human would have to look up
    otherwise — and ``source`` names the mechanism, so a reader can tell a VMware
    Tools reading from a heartbeat.
    """
    if answering:
        status = ANSWERING
    elif asked:
        status = SILENT
    else:
        status = UNASKED
    return {
        "status": status,
        "answering": bool(answering),
        "asked": bool(asked),
        "detail": str(detail or ""),
        "source": str(source or ""),
        "checked_utc": now or _utcnow(),
    }


def of(data: Any) -> Dict[str, Any]:
    """The guest-agent record inside a manifest (or a record), or ``{}``.

    Accepts either because the appliance reads it out of a manifest it just wrote
    and the sites read it out of one they just parsed; a caller should not have to
    know which shape it is holding.
    """
    if not isinstance(data, dict):
        return {}
    block = data.get("guest_agent")
    if isinstance(block, dict):
        return block
    # A record itself, or the few columns a database keeps of one. Keyed on
    # fields no manifest carries at the top level, so a manifest without a record
    # can never be mistaken for one: the site manifests do carry a `source`, but
    # none of them carries a top-level `status`.
    if "status" in data and any(
        key in data for key in ("asked", "answering", "detail", "source")
    ):
        return data
    return {}


def from_stored(status: str, detail: str = "", *, source: str = "") -> Dict[str, Any]:
    """A record rebuilt from stored columns, for a refusal decision.

    The database keeps two columns, not the whole block: a status and the raw
    observation. That is everything :func:`unprovable` and :func:`refusal` need.
    """
    return {
        "status": str(status or "").strip().lower(),
        "detail": str(detail or ""),
        "source": str(source or ""),
    }


def status(data: Any) -> str:
    """One of :data:`STATES`, or ``""`` when nothing was recorded.

    An unrecognised string is returned as ``""`` rather than guessed at: a record
    written by a newer version must not be read as a claim about the guest.
    """
    value = str(of(data).get("status") or "").strip().lower()
    return value if value in STATES else ""


def unprovable(data: Any) -> bool:
    """Whether a boot check of this image could only ever report *nothing answered*.

    True for ``silent`` and only for ``silent``: a guest that was not running
    (``unasked``) may boot a working agent, and an image with no record at all is
    not accused of anything.
    """
    return status(data) == SILENT


def describe(data: Any) -> str:
    """One sentence for a report or a log: what was seen, or that nothing was."""
    block = of(data)
    state = status(data)
    if not state:
        return "guest agent: not recorded at capture"
    detail = str(block.get("detail") or "").strip()
    source = str(block.get("source") or "").strip()
    where = f" ({source}{': ' + detail if detail else ''})" if source else (
        f" ({detail})" if detail else ""
    )
    if state == ANSWERING:
        return f"guest agent: answering{where}"
    if state == SILENT:
        return f"guest agent: silent{where} — a boot check cannot ask this guest"
    return f"guest agent: not asked, the guest was not running{where}"


def refusal(data: Any) -> str:
    """Why a boot check must not run, or ``""`` when it may.

    The sentence is the whole point of the record: an operator who sees it knows
    the image is not the problem, the guest's tooling is, and what to do about it.
    """
    if not unprovable(data):
        return ""
    detail = str(of(data).get("detail") or "").strip()
    source = str(of(data).get("source") or "").strip()
    observed = f"{source}: {detail}" if detail and source else (detail or source)
    seen = f" ({observed})" if observed else ""
    return (
        f"this image was captured with no guest agent that answered{seen}, so a "
        "boot check can only report that nothing inside could be asked — this "
        "image cannot be proved to boot from here. Install or repair the guest "
        "agent and capture again; the check will run on the new image."
    )


def usable(manifest: Optional[Dict[str, Any]]) -> bool:
    """Whether a boot check may run against a manifest's image."""
    return not unprovable(manifest or {})


__all__ = [
    "ANSWERING",
    "SILENT",
    "STATES",
    "UNASKED",
    "describe",
    "from_stored",
    "of",
    "record",
    "refusal",
    "status",
    "unprovable",
    "usable",
]
