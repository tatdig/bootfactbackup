"""Replay real nights through job-queue policies, to see whether parallel jobs pay.

An agent's batch is replayed as it arrived (every job queued at once, as the
manager dispatches a night's schedules) through each policy of
:mod:`vmbackup.jobqueue`. Every job has two parts:

* **overhead** - snapshots, pauses, dumps, a VM's definition: time that does not
  compete with other jobs for the bottleneck, so it overlaps freely;
* **data** - the bytes it pulls. Jobs in this phase share the bottleneck: its
  capacity is ``k`` times one job's solo rate, and each job gets
  ``min(1, k / n)`` of its solo rate when ``n`` are reading.

``k`` is the one thing the history cannot tell: no two jobs have ever run at
once. ``k = 1`` is a fully shared bottleneck (one link or one disk: two jobs each
go at half speed, and parallel slots only reorder who waits); ``k = 2`` means two
jobs can each read at full speed. The replay is run across a range of ``k``, and
a measurement on the agent (the project's design notes) decides which row is true.

A job's solo duration is what it took in the sequential history; its overhead is
the agent's fitted overhead (capped at the duration), the rest is data. The
policy decides from **predicted** sizes - the machine's earlier captures only -
never from the size the job turned out to have.

    python -m vmbackup.queuesim --db /var/lib/vmbackup/vmbackup.db [--agent ACME-VMWARE] [--k 1,1.5,2,3]
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional, Sequence

from .jobqueue import (SHORT, History, Job, Lanes, Parallel, Policy, Sequential, Speed,
                       capture_bytes, classify, fit_speed)

#: Seconds a slot stays empty between one job and the next: the agent's runner
#: picks up queued work each minute, but within one run it goes straight on.
EPSILON = 1e-9


@dataclass
class SimJob:
    """A job to replay: what the policy sees (``job``) and what it really costs."""

    job: Job
    overhead: float          # seconds, not shared
    data: float              # seconds at the solo rate, shared

    @property
    def solo(self) -> float:
        return self.overhead + self.data


@dataclass
class Outcome:
    """When each job started and finished, in seconds from the batch's arrival."""

    started: Dict[str, float] = field(default_factory=dict)
    finished: Dict[str, float] = field(default_factory=dict)

    def makespan(self) -> float:
        return max(self.finished.values(), default=0.0)

    def mean_completion(self) -> float:
        return sum(self.finished.values()) / len(self.finished) if self.finished else 0.0


def simulate(jobs: Sequence[SimJob], policy: Policy, speed: Speed, *, k: float = 1.0) -> Outcome:
    """Run one batch, all jobs queued at time 0, through ``policy``.

    Event-driven and exact for this model: between events every rate is constant,
    so each step advances to the next phase change.
    """
    if k <= 0:
        raise ValueError("k must be positive")
    by_id = {sim.job.id: sim for sim in jobs}
    queue: List[Job] = [sim.job for sim in jobs]
    running: Dict[str, Job] = {}
    overhead_left: Dict[str, float] = {}
    data_left: Dict[str, float] = {}
    outcome = Outcome()
    now = 0.0

    def start_what_the_policy_picks() -> None:
        while True:
            picked = policy.pick(list(queue), list(running.values()), speed)
            if not picked:
                return
            for job in picked:
                queue[:] = [j for j in queue if j.id != job.id]
                running[job.id] = job
                outcome.started[job.id] = now
                overhead_left[job.id] = by_id[job.id].overhead
                data_left[job.id] = by_id[job.id].data

    start_what_the_policy_picks()
    guard = 0
    while running:
        guard += 1
        if guard > 100000:
            raise RuntimeError("simulation did not settle")
        reading = [jid for jid in running if overhead_left[jid] <= EPSILON and data_left[jid] > EPSILON]
        share = min(1.0, k / len(reading)) if reading else 0.0
        # Time to the next phase change of any running job.
        steps = []
        for jid in running:
            if overhead_left[jid] > EPSILON:
                steps.append(overhead_left[jid])
            elif data_left[jid] > EPSILON:
                steps.append(data_left[jid] / share)
            else:
                steps.append(0.0)
        step = min(steps)
        now += step
        for jid in list(running):
            if overhead_left[jid] > EPSILON:
                overhead_left[jid] -= step
            elif data_left[jid] > EPSILON:
                data_left[jid] -= step * share
            if overhead_left[jid] <= EPSILON and data_left[jid] <= EPSILON:
                outcome.finished[jid] = now
                del running[jid]
        start_what_the_policy_picks()
    if queue:
        raise RuntimeError(f"policy {policy.name} left {len(queue)} job(s) unstarted")
    return outcome


DEFAULT_POLICIES: Sequence[Policy] = (
    Sequential("id"), Sequential("sjf"), Parallel(2, "sjf"), Parallel(3, "sjf"), Lanes(1, 1, 1),
)


# ---------------------------------------------------------------------------
# the history
# ---------------------------------------------------------------------------

def _epoch(stamp: str) -> float:
    return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


#: Kept under its old name for callers of the simulator.
job_bytes = capture_bytes


def load_history(db_path: str) -> List[dict]:
    """Successful captures from the manager's ledger, read-only, with solo durations.

    The agents ran one job at a time, so a job's duration is its finish minus the
    later of its own dispatch and the previous job's finish on that agent.
    """
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = connection.execute(
            "SELECT id, agent, vm, created_utc, finished_utc, metrics, payload FROM dispatches "
            "WHERE kind = 'capture' AND state = 'success' AND finished_utc IS NOT NULL "
            "ORDER BY agent, finished_utc").fetchall()
    finally:
        connection.close()
    history: List[dict] = []
    previous_finish: Dict[str, float] = {}
    for job_id, agent, vm, created, finished, metrics, payload in rows:
        created_at, finished_at = _epoch(created), _epoch(finished)
        began = max(created_at, previous_finish.get(agent, 0.0))
        previous_finish[agent] = finished_at
        try:
            params = (json.loads(payload or "{}").get("job") or {}).get("params") or {}
        except ValueError:
            params = {}
        try:
            measured = json.loads(metrics) if metrics else {}
        except ValueError:
            measured = {}
        history.append({
            "id": job_id, "agent": agent, "vm": vm, "created_utc": created,
            "seconds": max(0.0, finished_at - began), "bytes": job_bytes(measured),
            "backup_type": str(measured.get("backup_type") or params.get("backup_type") or "incremental"),
        })
    return history


def batches(history: Iterable[dict], *, window_seconds: float = 900.0) -> Dict[str, List[List[dict]]]:
    """Per agent, the jobs dispatched together (within ``window_seconds`` of the first)."""
    out: Dict[str, List[List[dict]]] = defaultdict(list)
    for row in sorted(history, key=lambda r: (r["agent"], r["created_utc"])):
        groups = out[row["agent"]]
        if groups and _epoch(row["created_utc"]) - _epoch(groups[-1][0]["created_utc"]) <= window_seconds:
            groups[-1].append(row)
        else:
            groups.append([row])
    return out


@dataclass
class Totals:
    batches: int = 0
    jobs: int = 0
    makespan: float = 0.0
    completion: float = 0.0
    long_finish: float = 0.0       # sum over batches of the batch's longest job's finish
    short_finish: float = 0.0      # sum of short jobs' finish times
    shorts: int = 0


def replay(history: Sequence[dict], *, policies: Sequence[Policy] = DEFAULT_POLICIES,
           ks: Sequence[float] = (1.0, 1.5, 2.0, 3.0), min_jobs: int = 2,
           overhead_scale: float = 1.0) -> Dict[str, dict]:
    """Every agent's multi-job batches through every policy and ``k``.

    ``overhead_scale`` tests the fit: 0 treats every second as contended data (the
    worst case for parallel slots), 1 trusts the fitted overhead.

    Returns, per agent: the fitted speed, the batch count, and per (policy, k) the
    totals that answer the question - the night's end (makespan), the average
    wait for a result (mean completion), what happened to the longest job, and to
    the short ones.
    """
    report: Dict[str, dict] = {}
    for agent, groups in sorted(batches(history).items()):
        samples = [(r["bytes"], r["seconds"]) for group in groups if len(group) >= 2
                   for r in group if r["bytes"] is not None]
        if len(samples) < 3:
            continue
        fitted = fit_speed(samples)
        speed = Speed(fitted.overhead_seconds * overhead_scale, fitted.bytes_per_second)
        past = History()
        results: Dict[str, Totals] = {}
        replayed = 0
        for group in groups:
            jobs = [SimJob(Job(r["id"], r["vm"], r["backup_type"], past.predict(r["vm"], r["backup_type"])),
                           overhead=min(r["seconds"], speed.overhead_seconds),
                           data=max(0.0, r["seconds"] - speed.overhead_seconds))
                    for r in group]
            if len(group) >= min_jobs:
                replayed += 1
                longest = max(jobs, key=lambda s: s.solo).job.id
                shorts = [s.job.id for s in jobs if classify(s.job.expected_bytes, speed) == SHORT]
                for policy in policies:
                    for k in ks:
                        outcome = simulate(jobs, policy, speed, k=k)
                        t = results.setdefault(f"{policy.name}@{k:g}", Totals())
                        t.batches += 1
                        t.jobs += len(jobs)
                        t.makespan += outcome.makespan()
                        t.completion += sum(outcome.finished.values())
                        t.long_finish += outcome.finished[longest]
                        t.short_finish += sum(outcome.finished[j] for j in shorts)
                        t.shorts += len(shorts)
            # Only now does the night become history for the next prediction.
            for r in group:
                if r["bytes"] is not None:
                    past.record(r["vm"], r["backup_type"], r["bytes"])
        report[agent] = {"speed": speed, "batches": replayed, "results": results}
    return report


def render(report: Dict[str, dict]) -> str:
    lines: List[str] = []
    for agent, entry in report.items():
        speed: Speed = entry["speed"]
        lines += ["", f"{agent}: {entry['batches']} batch(es); fitted overhead "
                  f"{speed.overhead_seconds:.0f}s, {speed.bytes_per_second / 2**20:.0f} MiB/s per job",
                  f"  {'policy@k':24} {'night ends':>11} {'avg result':>11} {'longest job':>12} {'short jobs':>11}"]
        base = entry["results"].get("sequential-id@1")
        for name, t in sorted(entry["results"].items(), key=lambda item: (float(item[0].split("@")[1]), item[0])):
            def rel(value: float, ref: float) -> str:
                return f"{value / ref:6.2f}x" if ref else "     -"
            lines.append(
                f"  {name:24} {rel(t.makespan, base.makespan):>11} {rel(t.completion, base.completion):>11} "
                f"{rel(t.long_finish, base.long_finish):>12} "
                f"{rel(t.short_finish, base.short_finish) if t.shorts else '     -':>11}")
    lines += ["", "Each figure is relative to today's queue (sequential-id) on the same nights; "
              "below 1.00x is better. k = how many jobs the bottleneck can serve at full speed "
              "(1 = fully shared)."]
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--db", default="/var/lib/vmbackup/vmbackup.db")
    parser.add_argument("--agent", default="")
    parser.add_argument("--k", default="1,1.5,2,3")
    parser.add_argument("--overhead-scale", type=float, default=1.0,
                        help="0 = every second contends (worst case for parallel); 1 = the fit")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    history = [r for r in load_history(args.db) if not args.agent or r["agent"] == args.agent]
    report = replay(history, ks=[float(x) for x in args.k.split(",") if x.strip()],
                    overhead_scale=args.overhead_scale)
    if args.json:
        print(json.dumps({a: {"overhead_seconds": e["speed"].overhead_seconds,
                              "bytes_per_second": e["speed"].bytes_per_second, "batches": e["batches"],
                              "results": {n: vars(t) for n, t in e["results"].items()}}
                          for a, e in report.items()}, indent=2))
    else:
        print(render(report))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())


__all__ = ["DEFAULT_POLICIES", "Outcome", "SimJob", "batches", "job_bytes", "load_history", "main",
           "render", "replay", "simulate"]
