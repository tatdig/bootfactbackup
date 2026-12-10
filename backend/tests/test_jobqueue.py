"""The smart job queue: its policies, and the simulator that judges them.

The policies must keep their promises whatever the sizes (one job at a time,
slots never exceeded, never two long jobs side by side); the simulator must be
exact for its model, or its verdict on real nights means nothing.
"""

from __future__ import annotations

import itertools
import json
import sqlite3
from pathlib import Path

import pytest

from vmbackup import queuesim
from vmbackup.db import Database
from vmbackup.jobqueue import (LONG, LONG_FROM, MEDIUM, SHORT, SHORT_BELOW, History, Job, Lanes,
                               Parallel, Sequential, Speed, classify, fit_speed, ordered)
from vmbackup.queuesim import SimJob, simulate

MIB = 2 ** 20
#: 10 s fixed, 10 MiB/s: easy to reason about.
SPEED = Speed(10.0, 10 * MIB)


def job(name, seconds, overhead=0.0, kind="incremental", known=True):
    """A job that takes ``seconds`` alone; its prediction is exact unless ``known`` is False."""
    data = seconds - overhead
    expected = (seconds - SPEED.overhead_seconds) * SPEED.bytes_per_second if known else None
    return SimJob(Job(name, name, kind, None if expected is None else max(0.0, expected)), overhead, data)


# ---------------------------------------------------------------------------
# fitting and predicting
# ---------------------------------------------------------------------------

def test_the_fit_recovers_overhead_and_rate():
    samples = [(b, 18 + b / (38 * MIB)) for b in (0, 50 * MIB, 239 * MIB, 4.9 * 2**30)]
    speed = fit_speed(samples)
    assert speed.overhead_seconds == pytest.approx(18, abs=1e-6)
    assert speed.bytes_per_second == pytest.approx(38 * MIB, rel=1e-6)


@pytest.mark.parametrize("samples", [
    [(100 * MIB, 10.0)],                                  # one sample
    [(100 * MIB, 10.0), (100 * MIB, 30.0)],               # one size
    [(10 * MIB, 50.0), (500 * MIB, 20.0)],                # bigger was faster
])
def test_a_degenerate_fit_never_predicts_a_negative_or_infinite_duration(samples):
    speed = fit_speed(samples)
    assert speed.overhead_seconds >= 0 and speed.bytes_per_second >= 1
    assert 0 <= speed.seconds(1 * 2**30) < float("inf")


def test_no_samples_is_refused():
    with pytest.raises(ValueError):
        fit_speed([])


def test_a_prediction_is_the_machines_own_recent_captures_of_that_kind():
    past = History(keep=3)
    for size in (100, 1, 2, 3, 4):           # the old outlier ages out
        past.record("w11", "incremental", size)
    past.record("w11", "full", 5000)
    assert past.predict("w11", "incremental") == 3
    assert past.predict("w11", "full") == 5000
    past.record("app01", "full", 700)
    assert past.predict("app01", "incremental") == 700, "another kind before nothing"
    assert past.predict("never-seen", "full") is None


@pytest.mark.parametrize("seconds, expected", [
    (SHORT_BELOW - 1, SHORT), (SHORT_BELOW, MEDIUM), (LONG_FROM - 1, MEDIUM), (LONG_FROM, LONG)])
def test_classes_are_bounds_on_the_expected_duration(seconds, expected):
    size = (seconds - SPEED.overhead_seconds) * SPEED.bytes_per_second
    assert classify(size, SPEED) == expected


def test_an_unknown_size_is_medium():
    assert classify(None, SPEED) == MEDIUM


def test_orders():
    jobs = [job("b", 100).job, job("a", 3000).job, job("c", 20).job, job("u", 0, known=False).job]
    assert [j.id for j in ordered(jobs, "id", SPEED)] == ["a", "b", "c", "u"]
    assert [j.id for j in ordered(jobs, "sjf", SPEED)] == ["c", "b", "u", "a"], "unknown sorts as medium"
    assert [j.id for j in ordered(jobs, "ljf", SPEED)] == ["a", "u", "b", "c"]
    with pytest.raises(ValueError):
        ordered(jobs, "random", SPEED)


# ---------------------------------------------------------------------------
# the policies' promises
# ---------------------------------------------------------------------------

def test_sequential_runs_one_job_at_a_time():
    queue = [job("a", 10).job, job("b", 5).job]
    assert len(Sequential("sjf").pick(queue, [], SPEED)) == 1
    assert Sequential("sjf").pick(queue, [queue[0]], SPEED) == []


@pytest.mark.parametrize("slots", [1, 2, 3])
def test_parallel_never_exceeds_its_slots(slots):
    queue = [job(str(i), 10 * i + 10).job for i in range(6)]
    running = []
    picked = Parallel(slots, "sjf").pick(queue, running, SPEED)
    assert len(picked) == slots
    assert Parallel(slots, "sjf").pick(queue[slots:], picked, SPEED) == []


def test_lanes_never_run_two_long_jobs_side_by_side():
    longs = [job(f"L{i}", LONG_FROM + 100 * i).job for i in range(3)]
    picked = Lanes(1, 1, 1).pick(longs, [], SPEED)
    assert [j.id for j in picked] == ["L0"], "the medium and short lanes are not lent upwards"


def test_short_jobs_keep_moving_while_a_long_job_runs():
    long_job = Lanes(1, 1, 1).pick([job("L", LONG_FROM * 2).job], [], SPEED)
    shorts = [job(f"s{i}", 30).job for i in range(5)]
    picked = Lanes(1, 1, 1).pick(shorts, long_job, SPEED)
    # The short lane, and the idle medium lane lent downwards.
    assert len(picked) == 2 and all(j.id.startswith("s") for j in picked)
    assert Lanes(1, 1, 1, lend=False).pick(shorts, long_job, SPEED)[0].id == "s0"
    assert len(Lanes(1, 1, 1, lend=False).pick(shorts, long_job, SPEED)) == 1


# ---------------------------------------------------------------------------
# the simulator is exact for its model
# ---------------------------------------------------------------------------

def test_sequential_replays_the_history_it_came_from():
    jobs = [job("a", 30, overhead=10), job("b", 5, overhead=5), job("c", 100, overhead=10)]
    outcome = simulate(jobs, Sequential("id"), SPEED, k=1)
    assert outcome.finished == {"a": 30, "b": 35, "c": 135}
    assert outcome.makespan() == sum(j.solo for j in jobs)


@pytest.mark.parametrize("policy", [Parallel(2, "sjf"), Parallel(3, "id"), Lanes(1, 1, 1)])
def test_a_fully_shared_bottleneck_ends_the_night_no_sooner(policy):
    """k = 1 and no overhead: the work is the work - parallel slots only reorder it."""
    jobs = [job("a", 300), job("b", 40), job("c", 2000), job("d", 90)]
    outcome = simulate(jobs, policy, SPEED, k=1)
    assert outcome.makespan() == pytest.approx(sum(j.solo for j in jobs))


def test_with_room_for_everyone_each_job_takes_its_solo_time():
    jobs = [job("a", 300, 10), job("b", 40, 10), job("c", 2000, 10)]
    outcome = simulate(jobs, Parallel(3, "id"), SPEED, k=3)
    assert outcome.finished == pytest.approx({"a": 300, "b": 40, "c": 2000})


def test_overhead_overlaps_even_on_a_shared_bottleneck():
    jobs = [job("a", 60, overhead=60), job("b", 60, overhead=60)]
    assert simulate(jobs, Parallel(2, "id"), SPEED, k=1).makespan() == pytest.approx(60)
    assert simulate(jobs, Sequential("id"), SPEED, k=1).makespan() == pytest.approx(120)


def test_a_long_job_beside_a_short_one_is_slowed_by_exactly_the_shared_part():
    """The question asked: parallel jobs make the long one longer - by how much?"""
    jobs = [job("long", 1000), job("short", 100)]
    outcome = simulate(jobs, Parallel(2, "id"), SPEED, k=1)
    assert outcome.finished["short"] == pytest.approx(200)    # half speed while sharing
    assert outcome.finished["long"] == pytest.approx(1100)    # the short job's whole data, no more
    assert simulate(jobs, Parallel(2, "id"), SPEED, k=2).finished["long"] == pytest.approx(1000)


@pytest.mark.parametrize("k", [0.5, 1, 1.5, 2, 4])
@pytest.mark.parametrize("policy", [Sequential("id"), Sequential("sjf"), Parallel(2, "sjf"), Lanes(1, 1, 1)])
def test_every_job_runs_once_and_no_job_beats_its_solo_time(policy, k):
    jobs = [job(str(i), s, overhead=min(s, 15)) for i, s in enumerate([5, 400, 30, 2500, 60, 900, 12])]
    outcome = simulate(jobs, policy, SPEED, k=k)
    assert set(outcome.started) == set(outcome.finished) == {j.job.id for j in jobs}
    for sim in jobs:
        assert outcome.finished[sim.job.id] >= outcome.started[sim.job.id] + sim.solo - 1e-6


def test_shortest_first_minimises_the_average_wait_among_sequential_orders():
    sizes = [700, 20, 3000, 150, 45]
    jobs = [job(f"j{i}", s) for i, s in enumerate(sizes)]
    sjf = simulate(jobs, Sequential("sjf"), SPEED).mean_completion()
    for perm in itertools.permutations(sizes):
        total = sum(sum(perm[: i + 1]) for i in range(len(perm)))
        assert sjf <= total / len(perm) + 1e-6


def test_a_policy_that_never_starts_a_job_is_caught():
    class Idle(Sequential):
        def pick(self, queue, running, speed):
            return []

    with pytest.raises(RuntimeError):
        simulate([job("a", 10)], Idle(), SPEED)


def test_k_must_be_positive():
    with pytest.raises(ValueError):
        simulate([job("a", 10)], Sequential(), SPEED, k=0)


# ---------------------------------------------------------------------------
# replaying the manager's ledger
# ---------------------------------------------------------------------------

def ledger(tmp_path: Path, rows) -> str:
    """A manager database holding these settled captures: (id, agent, vm, created, finished, metrics)."""
    path = tmp_path / "manager.db"
    database = Database(str(path))
    for job_id, agent, vm, created, finished, metrics in rows:
        database.record_dispatch(job_id=job_id, agent=agent, kind="capture", vm=vm, created_utc=created,
                                 payload=json.dumps({"job": {"params": {"vm": vm, "backup_type": "incremental"}}}))
        database.record_result(job_id, status="success", evidence="", detail="", finished_utc=finished,
                               metrics=json.dumps(metrics))
    database.close()
    return str(path)


NIGHTS = [
    # night 1: one long, two short, one agent, run one after another
    ("n1a", "AG", "big", "2026-10-13T06:00:00Z", "2026-10-13T06:20:00Z", {"stored_bytes": 12 * 2**30}),
    ("n1b", "AG", "s1", "2026-10-13T06:00:01Z", "2026-10-13T06:20:30Z", {"stored_bytes": 5 * MIB}),
    ("n1c", "AG", "s2", "2026-10-13T06:00:02Z", "2026-10-13T06:21:00Z", {"stored_bytes": 9 * MIB}),
    # night 2: the same machines
    ("n2a", "AG", "s1", "2026-10-14T06:00:00Z", "2026-10-14T06:00:40Z", {"stored_bytes": 6 * MIB}),
    ("n2b", "AG", "big", "2026-10-14T06:00:01Z", "2026-10-14T06:21:00Z", {"stored_bytes": 12 * 2**30}),
    ("n2c", "AG", "s2", "2026-10-14T06:00:02Z", "2026-10-14T06:21:25Z", {"stored_bytes": 8 * MIB}),
]


def test_the_ledger_gives_each_job_its_own_duration(tmp_path):
    history = queuesim.load_history(ledger(tmp_path, NIGHTS))
    seconds = {row["id"]: row["seconds"] for row in history}
    assert seconds["n1a"] == 1200 and seconds["n1b"] == 30 and seconds["n1c"] == 30
    assert seconds["n2a"] == 40 and seconds["n2b"] == 1220 and seconds["n2c"] == 25
    assert [len(g) for g in queuesim.batches(history)["AG"]] == [3, 3]


def test_a_replay_predicts_from_earlier_nights_only(tmp_path, monkeypatch):
    seen = []
    real = queuesim.simulate

    def spy(jobs, policy, speed, *, k=1.0):
        seen.append({s.job.id: s.job.expected_bytes for s in jobs})
        return real(jobs, policy, speed, k=k)

    monkeypatch.setattr(queuesim, "simulate", spy)
    queuesim.replay(queuesim.load_history(ledger(tmp_path, NIGHTS)), ks=[1])
    first, last = seen[0], seen[-1]
    assert set(first.values()) == {None}, "the first night has no past"
    assert last["n2b"] == 12 * 2**30 and last["n2a"] == 5 * MIB


def test_the_report_is_relative_to_todays_queue(tmp_path, capsys):
    assert queuesim.main(["--db", ledger(tmp_path, NIGHTS), "--k", "1,2"]) == 0
    text = capsys.readouterr().out
    assert "AG: 2 batch(es)" in text
    line = next(l for l in text.splitlines() if l.strip().startswith("sequential-id@1 "))
    assert line.split()[1:5] == ["1.00x"] * 4


def test_the_ledger_is_only_read(tmp_path):
    path = ledger(tmp_path, NIGHTS)
    before = Path(path).stat().st_mtime_ns
    queuesim.load_history(path)
    assert Path(path).stat().st_mtime_ns == before
    with pytest.raises(sqlite3.OperationalError):
        sqlite3.connect(f"file:{path}?mode=ro", uri=True).execute("DELETE FROM dispatches")
