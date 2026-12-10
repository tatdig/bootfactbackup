"""Which stored runs depend on which, so retention cannot leave a delta orphaned.

A site's runs used to be independent: every capture is a full, so "keep the newest
N" was a complete rule. Transferred appliance runs are **chains** — a full and the
deltas built on it — and a delta without its full is not a restore point, it is a
file with a manifest. Keep two *runs* of a six-run chain and what is left is a
delta and its parent, or a delta alone: either way the repository claims a restore
point it cannot produce.

So the unit of retention is the **chain**:

* a run is a chain head when its first disk has no ``parent_image`` (the appliance
  writes that for a full, and a site's own captures are all fulls);
* every other run belongs to the chain of the head it descends from, so the
  dependency is read from manifests the repository already holds — no database, no
  hypervisor, nothing to keep in step;
* keeping ``N`` keeps the newest ``N`` chains *entirely*, and removes the others
  entirely. Nothing is ever kept whose ancestors were removed.

For a repository of independent fulls this is exactly the old rule, because every
full is its own chain — which is what makes it safe to apply to sites that have
never seen a delta.

A chain whose head is missing (the appliance's retention pruned an old full) is its
own chain and is *kept if it falls within the count*: deleting an orphan is not
retention's job, and a caller that wants to complain about it can see it in
:func:`orphans`.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple


@dataclass(frozen=True)
class Stored:
    """One stored run: its directory and the manifest that describes it."""

    run: Path
    manifest: Dict[str, Any]

    @property
    def label(self) -> str:
        return Path(self.run).name

    @property
    def managed(self) -> bool:
        """Whether this run has a manifest this code can reason about.

        An unreadable manifest is not a reason to delete a directory, and it is not
        a reason to keep it either *by this rule*: retention cannot tell how old it
        is, so it leaves it alone and :func:`unmanaged` reports it. Guessing —
        treating it as oldest, which an empty ``created_utc`` would do — is how a
        migration's only copy of something gets pruned for being illegible.

        A readable manifest without ``created_utc`` is not one either: it is a run
        still being finished. A vSphere capture's engine writes its own manifest
        (``finished_utc``, no ``created_utc``) and the site's replaces it only after
        the snapshot is removed, about 40 s later. On 2026-10-23 the intake's prune
        ran in that window, sorted the new run as the oldest (empty
        ``created_utc``) and deleted dc-kvm.lab_'s newest full, 18 GB, while its
        job was translating the manifest. Every site manifest has the field.
        """
        return bool(self.manifest) and bool(self.created_utc)

    @property
    def created_utc(self) -> str:
        return str(self.manifest.get("created_utc") or "")

    @property
    def image(self) -> str:
        """The first disk's image, as a bare name — what a parent refers to."""
        disks = self.manifest.get("disks") or [{}]
        name = str((disks[0] or {}).get("image") or "")
        return Path(name).name if name else ""

    @property
    def images(self) -> List[str]:
        """Every disk's image, as bare names: a parent may name any of them."""
        names = [str((disk or {}).get("image") or "") for disk in self.manifest.get("disks") or []]
        return [Path(name).name for name in names if name]

    @property
    def parent(self) -> str:
        """The image this run must be applied on top of, or ``""`` for a full.

        Taken from *any* disk that names one, not only the first: on Proxmox one
        disk can start a fresh bitmap (a full) while another builds on the
        previous run, and a run listing the full disk first must still depend on
        the run its other disk needs — or retention could remove that run.
        """
        for disk in self.manifest.get("disks") or []:
            parent = str((disk or {}).get("parent_image") or "")
            if parent:
                return Path(parent).name
        return ""

    @property
    def is_full(self) -> bool:
        return not self.parent

    @property
    def sort_key(self) -> Tuple[str, float, str]:
        """Newest last. The same rule both site prunes already use.

        The directory name carries a timestamp but two runs inside one second tie
        on it; the manifest's ``created_utc`` breaks most ties and the directory's
        mtime breaks the rest, because the manifest is written last.
        """
        try:
            mtime = Path(self.run).stat().st_mtime
        except OSError:
            mtime = 0.0
        return (self.created_utc, mtime, self.label)


def load(vm_dir: Path) -> List[Stored]:
    """Every run of a VM, newest first.

    An unreadable manifest is not a crash and not a deletion: the run is kept as a
    manifest-less entry so the caller can see it, and it sorts by its directory
    (its ``created_utc`` is empty, which puts it oldest among equals rather than
    pretending to a time it does not have).
    """
    stored: List[Stored] = []
    for run in sorted(p for p in Path(vm_dir).iterdir() if p.is_dir()):
        manifest: Dict[str, Any] = {}
        try:
            data = json.loads((run / "manifest.json").read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                manifest = data
        except (OSError, ValueError):
            manifest = {}
        stored.append(Stored(run=run, manifest=manifest))
    return sorted(stored, key=lambda entry: entry.sort_key, reverse=True)


def chains(stored: Iterable[Stored]) -> List[List[Stored]]:
    """The runs grouped into chains, newest chain first, each oldest run first.

    Walks each run back to its head through ``parent_image``. A parent that is not
    in the list — pruned, or named by a manifest that cannot be read — ends the
    walk, which makes that run a head: the chain is then incomplete and
    :func:`orphans` says so.
    """
    entries = list(stored)
    by_image = {name: entry for entry in entries for name in entry.images}
    groups: List[List[Stored]] = []
    assigned = set()

    for entry in entries:  # newest first
        if entry.label in assigned:
            continue
        chain = [entry]
        assigned.add(entry.label)
        current = entry
        seen = {entry.label}
        while True:
            parent = by_image.get(current.parent) if current.parent else None
            if parent is None or parent.label in seen:
                break
            seen.add(parent.label)
            chain.append(parent)
            assigned.add(parent.label)
            current = parent
        chain.reverse()  # the full first, which is the order a restore applies
        groups.append(chain)
    return groups


def unmanaged(stored: Iterable[Stored]) -> List[Stored]:
    """Runs with no readable manifest: retention's business is elsewhere."""
    return [entry for entry in stored if not entry.managed]


def orphans(stored: Iterable[Stored]) -> List[Stored]:
    """Runs whose chain has no full: a delta nothing can be restored from.

    Reported rather than deleted. Retention's job is to bound growth, not to tidy
    up after a migration; and a delta whose full is missing is a fact about the
    repository that somebody should see.
    """
    entries = list(stored)
    by_image = {name: entry for entry in entries for name in entry.images}
    out = []
    for entry in entries:
        if entry.is_full:
            continue
        parent = by_image.get(entry.parent)
        if parent is None:
            out.append(entry)
    return out


#: The operator desktops' scan verdicts for this agent's runs, as the manager's
#: last ``verdicts`` job stored them (G3 phase 2). Absent: phase 1, boot proof alone.
SCAN_VERDICTS = Path("/var/lib/vmbackup/scan-verdicts.json")


def load_verdicts(path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """The stored verdicts, or ``None`` when there are none or they cannot be read
    (then retention keeps phase 1's rule rather than guessing)."""
    try:
        data = json.loads(Path(path or SCAN_VERDICTS).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("runs"), dict):
        return None
    return data


def known_good(stored: Iterable[Stored], verdicts: Optional[Dict[str, Any]] = None,
               *, use_stored: bool = True) -> Tuple[set, str]:
    """The labels of this machine's known-good runs, and what proves them.

    Without scan verdicts (phase 1): proved to boot. With them (phase 2, strict):
    proved to boot *and* scanned clean where the agent's images are boot-checked,
    or where this machine's backups are checked at all (a Docker project with a
    health check: its restore check passed); scanned clean alone where nothing
    is (computers, a project no check can prove). A run with no verdict, or an
    incomplete one, is not clean; an infected one never counts.
    """
    entries = [entry for entry in stored if entry.managed]
    if verdicts is None and use_stored:
        verdicts = load_verdicts()
    if verdicts is None:
        return boot_proven(entries), "boot"
    clean = {entry.label for entry in entries if _scanned(verdicts, entry) == "clean"}
    if verdicts.get("boot_checked") or _checked(entries):
        return boot_proven(entries) & clean, "boot+clean"
    return clean, "clean"


def _checked(entries: List[Stored]) -> bool:
    """Whether a check has passed or failed any of these runs: then a run counts
    only when its own check passed. 2026-12-09: docker-gitlab's restore check
    failed on its newest run, which scanned clean and so was its known-good, and
    keep-2 would have removed the last run whose check passed."""
    from . import siteboot  # noqa: PLC0415 - as boot_proven

    return any((siteboot.read_verdict(entry.run) or {}).get("status") in ("passed", "failed") for entry in entries)


def _scanned(verdicts: Dict[str, Any], entry: Stored) -> str:
    """This run's scan verdict, or "". A desk names a machine as its manifest
    does (``vm``), by its folder only when the manifest has no name: on ACME-VMWARE
    "VMware vCenter Server" lives in VMware-vCenter-Server-3849bc79, so looking
    it up by folder alone found none of its clean scans (2026-12-05)."""
    runs = verdicts.get("runs") or {}
    for name in (Path(entry.run).parent.name, str(entry.manifest.get("vm") or "")):
        verdict = (runs.get(name) or {}).get(entry.label) if name else None
        if verdict:
            return str(verdict)
    return ""


def boot_proven(stored: Iterable[Stored]) -> set:
    """The labels of the runs proved to boot: a ``passed`` boot check of their own,
    or the same image (by digest) as a run that has one — a verdict is about bytes,
    not a directory (:mod:`vmbackup.siteboot`)."""
    from . import siteboot  # noqa: PLC0415 - siteboot reads manifests through this module's callers

    entries = [entry for entry in stored if entry.managed]
    passed = {entry.label for entry in entries
              if (siteboot.read_verdict(entry.run) or {}).get("status") == "passed"}
    digests = {siteboot.identity(entry.manifest) for entry in entries if entry.label in passed}
    digests.discard("")
    return passed | {entry.label for entry in entries if siteboot.identity(entry.manifest) in digests}


def last_known_good(stored: Iterable[Stored], proven: Optional[set] = None) -> Optional[Stored]:
    """The newest known-good run, or ``None`` when no run is: proved to boot,
    and with scan verdicts also clean (:func:`known_good`)."""
    entries = sorted((entry for entry in stored if entry.managed), key=lambda e: e.sort_key, reverse=True)
    good = known_good(entries)[0] if proven is None else proven
    return next((entry for entry in entries if entry.label in good), None)


def held_back(stored: Iterable[Stored], keep: int, proven: Optional[set] = None) -> Optional[Stored]:
    """The last known-good run when keep-N alone would have removed its chain:
    what retention keeps beyond the count, and the reason to report. ``None`` when
    the count already keeps it, or no run is proved."""
    entries = [entry for entry in stored if entry.managed]
    if keep <= 0:
        return None
    good = last_known_good(entries, proven)
    if good is None:
        return None
    groups = chains(entries)
    for chain in groups[keep:]:
        if any(entry.label == good.label for entry in chain):
            return good
    return None


# --- the policy: how many chains, and older fulls kept as weekly / monthly points --


#: Each VM's retention as the manager last sent it (TODO P26), keyed by the VM's
#: repository folder: ``{"keep": N, "weekly": W, "monthly": M, "updated_utc": ...}``.
#: Every prune on the agent reads it - a capture's own, and a timer's that prunes
#: a whole repository - so one VM's setting never reaches another's runs. A VM
#: not in it keeps the agent's default.
RETENTION = Path("/var/lib/vmbackup/retention.json")
#: The most weekly / monthly points a VM may keep: a typo must not become a
#: repository that never frees anything.
MAX_POINTS = 520


@dataclass(frozen=True)
class Policy:
    keep: int
    weekly: int = 0
    monthly: int = 0

    def describe(self) -> str:
        extra = [f"{n} {unit}" for n, unit in ((self.weekly, "weekly"), (self.monthly, "monthly")) if n]
        return f"the newest {self.keep}" + (f" + {' + '.join(extra)} full(s)" if extra else "")


def parse_policy(value: Any) -> Optional[Policy]:
    """A policy from a job's ``retention`` parameter or the file, or ``None`` when
    it is not one. ``keep`` must be at least 1: "keep everything" is not sent from
    the page, and 0 here would mean it."""
    if not isinstance(value, dict):
        return None
    try:
        keep = int(value.get("keep"))
        weekly = int(value.get("weekly") or 0)
        monthly = int(value.get("monthly") or 0)
    except (TypeError, ValueError):
        return None
    if keep < 1 or not 0 <= weekly <= MAX_POINTS or not 0 <= monthly <= MAX_POINTS:
        return None
    return Policy(keep, weekly, monthly)


def _read_policies(path: Optional[Path] = None) -> Dict[str, Any]:
    try:
        data = json.loads(Path(path or RETENTION).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def policy_for(folder: str, default_keep: int, path: Optional[Path] = None) -> Policy:
    """This VM's policy (by repository folder), or the agent's default."""
    found = parse_policy(_read_policies(path).get(folder))
    return found if found is not None else Policy(default_keep)


def record_policy(folder: str, policy: Policy, path: Optional[Path] = None) -> bool:
    """Remember a VM's policy; ``True`` when it changed."""
    import os  # noqa: PLC0415
    import time  # noqa: PLC0415

    target = Path(path or RETENTION)
    data = _read_policies(target)
    old = parse_policy(data.get(folder))
    if old == policy:
        return False
    data[folder] = {"keep": policy.keep, "weekly": policy.weekly, "monthly": policy.monthly,
                    "updated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, target)
    return True


def forget_policy(folder: str, path: Optional[Path] = None) -> bool:
    """Back to the agent's default for this VM; ``True`` when it had a policy."""
    import os  # noqa: PLC0415

    target = Path(path or RETENTION)
    data = _read_policies(target)
    if folder not in data:
        return False
    del data[folder]
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, target)
    return True


#: When this agent ran a capture asked for by hand (not by a schedule), per VM
#: folder: ``{"<folder>": [["<start>", "<end or ''>"], ...]}``. A chain whose full
#: was taken inside one of these does not count towards ``keep``: a test or
#: a re-run must not push the scheduled history out. Kind-agnostic on purpose -
#: each capture writes its own manifest, and the time is what they all share.
ON_DEMAND = Path("/var/lib/vmbackup/on-demand.json")
#: Windows older than this are dropped: no chain lives that long.
ON_DEMAND_DAYS = 400


def _read_on_demand(path: Optional[Path] = None) -> Dict[str, Any]:
    try:
        data = json.loads(Path(path or ON_DEMAND).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_on_demand(data: Dict[str, Any], path: Optional[Path] = None) -> None:
    import os  # noqa: PLC0415

    target = Path(path or ON_DEMAND)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, target)


def _stamp(moment=None) -> str:
    import time  # noqa: PLC0415

    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(moment))


def on_demand_begin(folder: str, path: Optional[Path] = None) -> str:
    """A by-hand capture of this VM starts now; returns its start, for :func:`on_demand_end`."""
    import time  # noqa: PLC0415

    data = _read_on_demand(path)
    start = _stamp()
    floor = _stamp(time.time() - ON_DEMAND_DAYS * 86400)
    windows = [w for w in data.get(folder) or [] if isinstance(w, list) and len(w) == 2
               and (w[1] or w[0]) >= floor]
    windows.append([start, ""])
    data[folder] = windows
    _write_on_demand(data, path)
    return start


def on_demand_end(folder: str, start: str, path: Optional[Path] = None) -> None:
    data = _read_on_demand(path)
    for window in data.get(folder) or []:
        if isinstance(window, list) and len(window) == 2 and window[0] == start and not window[1]:
            window[1] = _stamp()
    _write_on_demand(data, path)


def by_hand(folder: str, created: List[str], path: Optional[Path] = None) -> set:
    """Which of ``created`` (manifest times) fall inside a by-hand capture of this
    VM; a window still open (its capture is running) reaches to now."""
    windows = [(w[0], w[1] or "9999") for w in _read_on_demand(path).get(folder) or []
               if isinstance(w, list) and len(w) == 2 and w[0]]
    return {c for c in created if c and any(start <= c[:20] <= end for start, end in windows)}


def _moment(text: str):
    from datetime import datetime, timezone  # noqa: PLC0415

    try:
        return datetime.strptime(text[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def points(fulls: List[Tuple[Any, str]], *, weekly: int, monthly: int) -> set:
    """Which chains are weekly or monthly points: of ``(key, the full's
    created_utc)``, the newest full of each of the ``weekly`` most recent ISO
    weeks that have one, and of each of the ``monthly`` most recent calendar
    months that have one. The newest chains count towards these too ("4 weekly"
    is four weeks back, not four more), which is what a person reading the page
    expects. A full with no readable time is never a point."""
    newest: Dict[Tuple[str, Tuple[int, int]], Tuple[str, Any]] = {}
    for key, created in fulls:
        moment = _moment(created)
        if moment is None:
            continue
        for slot in (("w", tuple(moment.isocalendar())[:2]), ("m", (moment.year, moment.month))):
            if slot not in newest or created > newest[slot][0]:
                newest[slot] = (created, key)
    chosen = set()
    for kind, count in (("w", weekly), ("m", monthly)):
        slots = sorted((slot for slot in newest if slot[0] == kind), key=lambda slot: slot[1], reverse=True)
        chosen |= {newest[slot][1] for slot in slots[:count]}
    return chosen


def prune_plan(stored: Iterable[Stored], keep: int, proven: Optional[set] = None,
               *, weekly: int = 0, monthly: int = 0, hand: Optional[set] = None) -> List[Stored]:
    """The runs to delete so that the newest ``keep`` chains survive whole — and,
    whatever the count says, the chain holding the last known-good run.

    ``keep <= 0`` means "keep every chain", which is what an operator asks for when
    the repository is the only copy and they would rather have the disk full than a
    gap. Every run of every chain outside the newest ``keep`` is returned, oldest
    chain first, so a caller that logs as it deletes reads chronologically.

    Keep-N deletes by count, not by proof: two bad nights in a row (a corrupt
    guest, an encrypted disk) would otherwise rotate the last good backup away. So
    the chain holding the newest known-good run (``proven``: labels; by default
    :func:`known_good` - proved to boot, and scanned clean once the manager has
    sent scan verdicts) is never in the plan; :func:`held_back` says when that kept it. With no proved run at all
    this is plain keep-N: nothing to protect, and the report says so.
    """
    entries = [entry for entry in stored if entry.managed]
    if keep <= 0:
        return []
    groups = chains(entries)
    good = last_known_good(entries, proven)
    # An older chain that is a weekly or monthly point keeps its full alone -
    # a restore point on its own; the incrementals after it go as before.
    kept_points = points([(i, chain[0].created_utc) for i, chain in enumerate(groups)
                          if chain[0].is_full],
                         weekly=weekly, monthly=monthly) if (weekly or monthly) else set()
    # A chain whose full was taken by hand (``hand``: labels) does not count
    # towards ``keep``: it is kept beside the newest ``keep`` scheduled ones, and
    # goes with the older ones once it is older than them.
    hand = hand or set()
    doomed: List[Stored] = []
    counted = 0
    for i, chain in enumerate(groups):
        if counted < keep:
            if chain[0].label not in hand:
                counted += 1
            continue
        if good is not None and any(entry.label == good.label for entry in chain):
            continue
        doomed.extend(chain[1:] if i in kept_points else chain)
    return sorted(doomed, key=lambda entry: entry.sort_key)


def plan_for(vm_dir: Path, default_keep: int, proven: Optional[set] = None
             ) -> Tuple[Policy, List[Stored], Optional[Stored]]:
    """This VM's policy (:func:`policy_for`, by its folder), the runs it removes,
    and the run kept beyond the count as the last known-good (or ``None``)."""
    policy = policy_for(Path(vm_dir).name, default_keep)
    stored = load(vm_dir)
    times = by_hand(Path(vm_dir).name, [entry.created_utc for entry in stored])
    hand = {entry.label for entry in stored if entry.created_utc in times}
    return (policy,
            prune_plan(stored, policy.keep, proven, weekly=policy.weekly, monthly=policy.monthly,
                       hand=hand),
            held_back(stored, policy.keep, proven))


__all__ = [
    "plan_for",
    "MAX_POINTS",
    "Policy",
    "RETENTION",
    "Stored",
    "ON_DEMAND",
    "by_hand",
    "forget_policy",
    "on_demand_begin",
    "on_demand_end",
    "parse_policy",
    "points",
    "policy_for",
    "record_policy",
    "boot_proven",
    "chains",
    "held_back",
    "known_good",
    "last_known_good",
    "load",
    "load_verdicts",
    "orphans",
    "prune_plan",
    "unmanaged",
]


def prune(root: Path, keep: int, log=None) -> List[Path]:
    """Keep the newest ``keep`` *chains* per VM, whole; return what was removed.

    (Moved here from :mod:`vmbackup.pvecapture` 2026-10-29: every kind of agent prunes
    its repository with it.)

    A kvm site's own captures are fulls, so each is its own chain and this is
    "keep the newest N runs" — the same rule as before. The distinction matters for
    runs transferred from the appliance, where a delta without its full is not a
    restore point (:mod:`vmbackup.chains`).
    """
    note = log or (lambda _m: None)
    removed: List[Path] = []
    repository = Path(root) / "repository"
    if not repository.is_dir():
        return removed
    for vm_dir in sorted(p for p in repository.iterdir() if p.is_dir()):
        stored = load(vm_dir)
        for entry in unmanaged(stored):
            note(f"{entry.run} has no readable manifest; retention leaves it alone")
        # Each VM's own policy as the manager last sent it, else ``keep``.
        policy, plan, kept = plan_for(vm_dir, keep)
        if kept is not None:
            note(f"kept {kept.run} beyond {policy.describe()}: the last run proved to boot")
        for entry in plan:
            shutil.rmtree(entry.run, ignore_errors=True)
            removed.append(entry.run)
            note(f"pruned {entry.run}")
    return removed
