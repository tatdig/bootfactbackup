"""What a successful capture left out, and what it only noted.

A capture that succeeded may still have skipped part of the machine - a disk, a
mount, a database dump, a volume - and that is the classic silent failure: a job
reports success for months while a volume is missing from every backup. So a
success is read in two halves from the agent's result metrics:

``skipped``
    Things the backup does **not** contain that the machine has. An agent names
    them in ``metrics["skipped"]``: a list of strings, or of objects with
    ``what`` and ``reason``. A run with any is *succeeded, but skipped
    something*: shown as its own state, counted, alarmed. Only the agent decides
    what goes here - the manager never guesses it from free text, because a
    guess that is wrong either way (a false alarm every night, or a missed skip)
    teaches people to stop reading.

``notes``
    Everything else the agent warned about (``metrics["warnings"]``): a live copy
    whose files changed while they were read, a restore limitation. Shown beside
    the run, never alarmed. Measured 2026-10-14: of 136 successful captures since
    10-07, five carried warnings, and most were "files changed while they were
    read" - alarming on those would be noise.

What an operator excluded on purpose (Docker's ``excluded`` from site.yaml) is
neither: it was asked for.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

#: At most this many items of each kind are kept, each cut to this many
#: characters: a result is the agent's text, and one with thousands of tar lines
#: must not grow the database or a monitoring payload without bound.
MAX_ITEMS = 20
MAX_CHARS = 300


def _text(item: Any) -> str:
    if isinstance(item, dict):
        what = str(item.get("what") or item.get("source") or item.get("path") or "").strip()
        reason = str(item.get("reason") or "").strip()
        text = f"{what}: {reason}" if what and reason else (what or reason)
    else:
        text = str(item if item is not None else "").strip()
    return text[:MAX_CHARS]


def _items(value: Any) -> List[str]:
    if isinstance(value, (str, dict)):
        value = [value]
    if not isinstance(value, list):
        return []
    out: List[str] = []
    for item in value:
        text = _text(item)
        if text and text not in out:
            out.append(text)
    return out


def capture_outcome(metrics: Any) -> Dict[str, List[str]]:
    """``{"skipped": [...], "notes": [...]}`` from a result's metrics (a dict or its JSON).

    Lenient like the rest of the reporting direction: anything unreadable is
    "nothing said", never an error. A note that repeats a skipped item is shown
    once, as the skip.
    """
    if isinstance(metrics, str):
        try:
            metrics = json.loads(metrics) if metrics else {}
        except ValueError:
            metrics = {}
    if not isinstance(metrics, dict):
        metrics = {}
    skipped = _items(metrics.get("skipped"))
    notes = [note for note in _items(metrics.get("warnings")) if note not in skipped]
    total_skipped, total_notes = len(skipped), len(notes)
    skipped, notes = skipped[:MAX_ITEMS], notes[:MAX_ITEMS]
    if total_skipped > MAX_ITEMS:
        skipped.append(f"(+{total_skipped - MAX_ITEMS} more)")
    if total_notes > MAX_ITEMS:
        notes.append(f"(+{total_notes - MAX_ITEMS} more)")
    # 2026-10-22: what makes the dashboard offer Reset change tracking (vSphere).
    cbt = _items(metrics.get("cbt_evidence"))[:MAX_ITEMS]
    return {"skipped": skipped, "notes": notes, "cbt_evidence": cbt}


def stored_metrics(metrics: Any, *, limit: int = 65536) -> str:
    """The metrics as JSON for the dispatch row, '' when there are none.

    Kept whole when small; above ``limit`` only what this module reads survives,
    so an agent that reports a huge metric cannot bloat the ledger.
    """
    if not isinstance(metrics, dict) or not metrics:
        return ""
    text = json.dumps(metrics, sort_keys=True, default=str)
    if len(text) <= limit:
        return text
    outcome = capture_outcome(metrics)
    return json.dumps({"skipped": outcome["skipped"], "warnings": outcome["notes"],
                       "cbt_evidence": outcome["cbt_evidence"], "truncated": True}, sort_keys=True)


__all__ = ["MAX_CHARS", "MAX_ITEMS", "capture_outcome", "stored_metrics"]
