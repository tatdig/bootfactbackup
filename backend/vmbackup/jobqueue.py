"""Which queued job an agent starts next, and how many at once (the smart job queue).

Today an agent runs its queue strictly one job at a time, in job-id order -
effectively random (``site-jobs.py run``). A night's batch is a mix: on ACME-VMWARE
2026-10-14 two incrementals took seconds each while two others took 18 minutes,
and whichever came first, the rest waited behind it.

The decision has to be made **before** a job runs, so it rests on a prediction:
how much data the job will pull, from that machine's own recent captures of the
same kind (a full pulls the disk, an incremental what changed). The prediction
becomes an expected duration with the agent's measured fixed overhead and
throughput (:class:`Speed`), and that puts the job in a class: short, medium or
long.

Policies (all pure; :mod:`vmbackup.queuesim` replays real nights through them):

``Sequential(order)``
    One job at a time. ``"id"`` is today's behaviour; ``"sjf"`` - shortest
    expected first - is the cheapest change there is: same one-at-a-time safety,
    and no short job waits behind a long one.
``Parallel(slots, order)``
    Up to ``slots`` jobs at once, started in that order.
``Lanes(long, medium, short)``
    A slot per class: one long, one medium, one short job at a time, so ten short
    jobs can finish while one long job runs. An idle lane may lend its slot only
    to a *shorter* class (``lend``), never to a longer one, so a second long job
    can never start beside the first.

Whether parallel slots help at all depends on what limits the agent - a shared
link or disk (parallel jobs split it; the long job gets longer) or per-job
latency (snapshots, pauses, dumps; parallel jobs overlap it). That is measured,
not assumed: see :mod:`vmbackup.queuesim` and the project's design notes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from statistics import median
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

SHORT, MEDIUM, LONG = "short", "medium", "long"
CLASSES = (SHORT, MEDIUM, LONG)

#: Expected-duration bounds of the classes, in seconds: under 5 minutes is short,
#: 30 minutes or more is long. A fixed bound in time, not in bytes, so one rule
#: serves agents whose throughput differs tenfold.
SHORT_BELOW = 300.0
LONG_FROM = 1800.0


@dataclass(frozen=True)
class Speed:
    """An agent's measured cost of a job: fixed seconds, plus bytes at this rate."""

    overhead_seconds: float
    bytes_per_second: float

    def seconds(self, size: float) -> float:
        return self.overhead_seconds + max(0.0, size) / self.bytes_per_second


@dataclass(frozen=True)
class Job:
    """A queued job as the queue sees it: who, what kind, and its predicted size."""

    id: str
    vm: str
    backup_type: str = "incremental"
    expected_bytes: Optional[float] = None


def capture_bytes(metrics: Optional[dict]) -> Optional[float]:
    """What a capture pulled, by each agent's own name for it in its result's metrics."""
    for key in ("bytes_read", "stored_bytes", "bytes", "data_bytes"):
        value = metrics.get(key) if isinstance(metrics, dict) else None
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return None


def fit_speed(samples: Iterable[Tuple[float, float]], *, floor_rate: float = 1.0) -> Speed:
    """Least-squares ``seconds = overhead + bytes / rate`` from (bytes, seconds) pairs.

    Overhead is clipped at 0 and the rate at ``floor_rate`` bytes/s, so a noisy fit
    can never predict a negative or infinite duration.
    """
    points = [(float(b), float(s)) for b, s in samples if b is not None and s is not None and s >= 0]
    if not points:
        raise ValueError("no samples to fit")
    if len(points) == 1 or len({b for b, _ in points}) == 1:
        mean_s = sum(s for _, s in points) / len(points)
        mean_b = sum(b for b, _ in points) / len(points)
        return Speed(0.0, max(floor_rate, mean_b / mean_s if mean_s > 0 else floor_rate))
    n = len(points)
    mean_b = sum(b for b, _ in points) / n
    mean_s = sum(s for _, s in points) / n
    sxx = sum((b - mean_b) ** 2 for b, _ in points)
    sxy = sum((b - mean_b) * (s - mean_s) for b, s in points)
    slope = sxy / sxx if sxx else 0.0
    overhead = mean_s - slope * mean_b
    if slope <= 0:
        # Bigger jobs were not slower: the data says nothing about a rate.
        return Speed(max(0.0, mean_s), max(floor_rate, mean_b / mean_s if mean_s > 0 else floor_rate))
    return Speed(max(0.0, overhead), max(floor_rate, 1.0 / slope))


@dataclass
class History:
    """Recent captures per machine and kind: what the prediction is made from."""

    sizes: Dict[Tuple[str, str], List[float]] = field(default_factory=dict)
    keep: int = 5

    def record(self, vm: str, backup_type: str, size: float) -> None:
        series = self.sizes.setdefault((vm, backup_type), [])
        series.append(float(size))
        del series[:-self.keep]

    def predict(self, vm: str, backup_type: str) -> Optional[float]:
        """The median of the machine's last captures of this kind; else of any kind;
        else None (a machine never captured)."""
        series = self.sizes.get((vm, backup_type))
        if series:
            return median(series)
        any_kind = [size for (name, _), values in self.sizes.items() if name == vm for size in values]
        return median(any_kind) if any_kind else None


def classify(expected_bytes: Optional[float], speed: Speed) -> str:
    """short / medium / long from the expected duration. Unknown size is medium:
    neither allowed to jump the queue as short nor to block a lane as long."""
    if expected_bytes is None:
        return MEDIUM
    seconds = speed.seconds(expected_bytes)
    if seconds < SHORT_BELOW:
        return SHORT
    if seconds >= LONG_FROM:
        return LONG
    return MEDIUM


def _expected_seconds(job: Job, speed: Speed) -> float:
    # Unknown sizes sort as a medium job would take: between the bounds.
    if job.expected_bytes is None:
        return (SHORT_BELOW + LONG_FROM) / 2
    return speed.seconds(job.expected_bytes)


def ordered(queue: Sequence[Job], order: str, speed: Speed) -> List[Job]:
    if order == "id":
        return sorted(queue, key=lambda job: job.id)
    if order == "sjf":
        return sorted(queue, key=lambda job: (_expected_seconds(job, speed), job.id))
    if order == "ljf":
        return sorted(queue, key=lambda job: (-_expected_seconds(job, speed), job.id))
    raise ValueError(f"unknown order '{order}'")


class Policy:
    """Decides which queued jobs start now, given those running."""

    name = "policy"

    def pick(self, queue: Sequence[Job], running: Sequence[Job], speed: Speed) -> List[Job]:
        raise NotImplementedError


@dataclass
class Sequential(Policy):
    order: str = "id"

    @property
    def name(self) -> str:  # type: ignore[override]
        return f"sequential-{self.order}"

    def pick(self, queue, running, speed):
        if running or not queue:
            return []
        return ordered(queue, self.order, speed)[:1]


@dataclass
class Parallel(Policy):
    slots: int = 2
    order: str = "id"

    @property
    def name(self) -> str:  # type: ignore[override]
        return f"parallel{self.slots}-{self.order}"

    def pick(self, queue, running, speed):
        free = self.slots - len(running)
        return ordered(queue, self.order, speed)[:max(0, free)]


@dataclass
class Lanes(Policy):
    """One slot per class by default; ``lend`` lets an idle lane take a shorter class."""

    long: int = 1
    medium: int = 1
    short: int = 1
    lend: bool = True

    @property
    def name(self) -> str:  # type: ignore[override]
        return f"lanes{self.long}{self.medium}{self.short}" + ("" if self.lend else "-strict")

    def pick(self, queue, running, speed):
        capacity = {LONG: self.long, MEDIUM: self.medium, SHORT: self.short}
        # Which lane each running job occupies (a lent slot belongs to its lender).
        used = {LONG: 0, MEDIUM: 0, SHORT: 0}
        for job in running:
            lane = getattr(job, "lane", None) or classify(job.expected_bytes, speed)
            used[lane] += 1
        started: List[Job] = []
        waiting = ordered(queue, "sjf", speed)
        for job in waiting:
            kind = classify(job.expected_bytes, speed)
            # Its own lane first; with lending, an idle lane of a *longer* class
            # (a short job may use the idle medium or long slot, never the reverse).
            lanes = [kind]
            if self.lend:
                lanes += [lane for lane in (MEDIUM, LONG) if CLASSES.index(lane) > CLASSES.index(kind)]
            for lane in lanes:
                if used[lane] < capacity[lane]:
                    used[lane] += 1
                    started.append(_in_lane(job, lane))
                    break
        return started


@dataclass(frozen=True)
class _LanedJob(Job):
    lane: str = MEDIUM


def _in_lane(job: Job, lane: str) -> Job:
    return _LanedJob(job.id, job.vm, job.backup_type, job.expected_bytes, lane)


__all__ = ["CLASSES", "History", "capture_bytes", "Job", "LONG", "LONG_FROM", "Lanes", "MEDIUM", "Parallel",
           "Policy", "SHORT", "SHORT_BELOW", "Sequential", "Speed", "classify", "fit_speed", "ordered"]
