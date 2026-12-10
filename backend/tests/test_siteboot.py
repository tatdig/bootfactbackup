"""Which image a boot verdict proves, and what the timer does about it.

`vmbackup.siteboot` is the one definition of that question, shared by the site's
intake (which reports it) and the site's boot-check timer (which skips on it).
These tests pin the rule itself; `test_site_intake.py` pins the report built from
it and `test_site_bootcheck.py` pins the timer.
"""

from __future__ import annotations

import json
from pathlib import Path

from vmbackup.siteboot import latest, proof, proved, read_verdict, verdict_for_held_image


def a_run(vm_dir: Path, stamp: str, *, digest: str = "a" * 64,
          verdict: dict | None = None) -> Path:
    run = vm_dir / stamp
    run.mkdir(parents=True, exist_ok=True)
    (run / "manifest.json").write_text(
        json.dumps({"vm": vm_dir.name, "sha256": digest, "created_utc": "2026-09-21T00:00:00Z",
                    "disks": [{"key": "scsi0-0", "image": f"{stamp}.raw"}]}) + "\n",
        encoding="utf-8",
    )
    (run / f"{stamp}.raw").write_bytes(b"x")
    if verdict is not None:
        (run / "bootcheck.json").write_text(json.dumps(verdict) + "\n", encoding="utf-8")
    return run


def passed(finished: str = "2026-09-21T21:28:22Z") -> dict:
    return {"status": "passed", "finished_utc": finished, "evidence": "heartbeat OK"}


def test_a_verdict_on_the_held_run_is_about_the_held_image(tmp_path):
    a_run(tmp_path / "linux-hv01", "20260921T230000Z", verdict=passed())

    found = proof(tmp_path / "linux-hv01", newest_run="20260921T230000Z", digest="a" * 64)

    assert found["status"] == "passed"
    assert found["run"] == "20260921T230000Z"
    assert found["is_newest_run"] is True
    assert found["proves_held_image"] is True
    assert proved(tmp_path / "linux-hv01", newest_run="20260921T230000Z", digest="a" * 64)


def test_a_verdict_on_identical_bytes_proves_the_held_image(tmp_path):
    """The hard-linked case: a different directory, the same image."""
    vm_dir = tmp_path / "linux-hv01"
    a_run(vm_dir, "20260921T195205Z", digest="d" * 64, verdict=passed())
    a_run(vm_dir, "20260921T230000Z", digest="d" * 64)

    found = proof(vm_dir, newest_run="20260921T230000Z", digest="d" * 64)

    assert found["status"] == "passed"
    assert found["run"] == "20260921T195205Z", "that is where the verdict actually is"
    assert found["is_newest_run"] is False
    assert found["proves_held_image"] is True
    assert proved(vm_dir, newest_run="20260921T230000Z", digest="d" * 64)


def test_a_verdict_on_different_bytes_proves_nothing_about_the_held_image(tmp_path):
    """Different content is a different image, however recently it was checked."""
    vm_dir = tmp_path / "linux-hv01"
    a_run(vm_dir, "20260921T195205Z", digest="a" * 64, verdict=passed())
    a_run(vm_dir, "20260921T230000Z", digest="b" * 64)

    found = proof(vm_dir, newest_run="20260921T230000Z", digest="b" * 64)

    assert found["status"] == "never"
    assert found["proves_held_image"] is False
    assert not proved(vm_dir, newest_run="20260921T230000Z", digest="b" * 64)
    # ...but the site has still proved it can boot *an* image, which is a
    # different and also useful fact.
    older = latest(vm_dir, newest_run="20260921T230000Z")
    assert older["status"] == "passed"
    assert older["is_newest_run"] is False
    assert older["proves_held_image"] is False


def test_the_report_gets_the_proof_when_there_is_one_and_the_history_otherwise(tmp_path):
    vm_dir = tmp_path / "linux-hv01"
    a_run(vm_dir, "20260921T195205Z", digest="a" * 64, verdict=passed())

    # Held run is the proven one.
    a_run(vm_dir, "20260921T230000Z", digest="a" * 64)
    held_proved = verdict_for_held_image(vm_dir, newest_run="20260921T230000Z", digest="a" * 64)
    assert held_proved["status"] == "passed" and held_proved["proves_held_image"] is True

    # A later capture with different content: the old verdict is still reported,
    # and says plainly that it does not cover what is being held.
    a_run(vm_dir, "20260921T235959Z", digest="b" * 64)
    stale = verdict_for_held_image(vm_dir, newest_run="20260921T235959Z", digest="b" * 64)
    assert stale["status"] == "passed"
    assert stale["is_newest_run"] is False
    assert stale["proves_held_image"] is False


def test_a_never_checked_vm_says_never(tmp_path):
    vm_dir = tmp_path / "fresh"
    a_run(vm_dir, "20260921T100000Z")

    found = verdict_for_held_image(vm_dir, newest_run="20260921T100000Z", digest="a" * 64)

    assert found["status"] == "never"
    assert found["is_newest_run"] is True
    assert found["proves_held_image"] is False
    assert latest(vm_dir, newest_run="20260921T100000Z")["status"] == "never"


def test_the_newest_verdict_of_several_is_the_one_reported(tmp_path):
    """A later check supersedes an earlier one, whatever each concluded."""
    vm_dir = tmp_path / "linux-hv01"
    a_run(vm_dir, "20260921T100000Z", digest="a" * 64,
          verdict={"status": "failed", "finished_utc": "2026-09-21T10:05:00Z", "evidence": "no hb"})
    a_run(vm_dir, "20260921T110000Z", digest="a" * 64,
          verdict={"status": "passed", "finished_utc": "2026-09-21T11:05:00Z", "evidence": "hb"})

    found = proof(vm_dir, newest_run="20260921T110000Z", digest="a" * 64)

    assert found["status"] == "passed" and found["run"] == "20260921T110000Z"
    assert latest(vm_dir, newest_run="20260921T110000Z")["status"] == "passed"


def test_an_unreadable_or_unknown_verdict_is_never_a_pass(tmp_path):
    vm_dir = tmp_path / "linux-hv01"
    run = a_run(vm_dir, "20260921T100000Z", digest="a" * 64, verdict=passed())
    (run / "bootcheck.json").write_text("{ truncated", encoding="utf-8")
    assert read_verdict(run)["status"] == "never"
    assert read_verdict(run)["evidence"] == "verdict unreadable"

    (run / "bootcheck.json").write_text(json.dumps({"status": "probably-fine"}), encoding="utf-8")
    assert read_verdict(run)["status"] == "never"
    assert not proved(vm_dir, newest_run="20260921T100000Z", digest="a" * 64)


def test_a_run_with_no_verdict_file_is_none_rather_than_never(tmp_path):
    """`None` and `never` are different: no file at all vs a file that says nothing."""
    run = a_run(tmp_path / "linux-hv01", "20260921T100000Z")

    assert read_verdict(run) is None
    assert latest(tmp_path / "linux-hv01", newest_run=run.name)["status"] == "never"


def test_a_missing_digest_cannot_transfer_a_verdict(tmp_path):
    """Without a digest there is nothing to match on, so only the held run counts."""
    vm_dir = tmp_path / "linux-hv01"
    a_run(vm_dir, "20260921T195205Z", digest="a" * 64, verdict=passed())
    a_run(vm_dir, "20260921T230000Z", digest="b" * 64)

    found = proof(vm_dir, newest_run="20260921T230000Z", digest="")

    assert found["status"] == "never"
    assert found["proves_held_image"] is False
