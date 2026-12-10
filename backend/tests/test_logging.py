"""Job log writing and incremental reading."""

from __future__ import annotations

import json
from pathlib import Path

from vmbackup.logging_setup import JobLogger, read_log_since


def test_logger_writes_jsonl_records(tmp_path: Path):
    path = tmp_path / "job.jsonl"

    with JobLogger(path) as logger:
        logger.info("first")
        logger.warning("second")
        logger.error("third")

    lines = path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 3

    first = json.loads(lines[0])
    assert first["level"] == "info"
    assert first["message"] == "first"
    assert first["ts"].endswith("Z")


def test_read_log_since_returns_everything_from_zero(tmp_path: Path):
    path = tmp_path / "job.jsonl"
    with JobLogger(path) as logger:
        logger.info("a")
        logger.info("b")

    records, offset, eof = read_log_since(path, 0, 65536)

    assert [record["message"] for record in records] == ["a", "b"]
    assert offset == path.stat().st_size
    assert eof is True


def test_read_log_since_resumes_from_offset(tmp_path: Path):
    path = tmp_path / "job.jsonl"

    with JobLogger(path) as logger:
        logger.info("a")

    _, offset, _ = read_log_since(path, 0, 65536)

    with JobLogger(path) as logger:
        logger.info("b")

    records, next_offset, eof = read_log_since(path, offset, 65536)

    assert [record["message"] for record in records] == ["b"]
    assert next_offset > offset
    assert eof is True


def test_partial_trailing_line_is_not_consumed(tmp_path: Path):
    """A half-written line must be left for the next poll, not emitted twice."""
    path = tmp_path / "job.jsonl"
    complete = json.dumps({"ts": "2025-01-01T00:00:00Z", "level": "info", "message": "done"})

    # One complete record followed by a partial one with no newline yet.
    path.write_bytes((complete + "\n" + '{"ts": "2025-01-01T00:00:0').encode("utf-8"))
    boundary = len(complete) + 1

    records, offset, eof = read_log_since(path, 0, 65536)

    assert [record["message"] for record in records] == ["done"]
    assert offset == boundary
    assert eof is False

    # Once the writer finishes the line, the next poll picks it up exactly once.
    path.write_bytes(
        (
            complete
            + "\n"
            + json.dumps({"ts": "2025-01-01T00:00:01Z", "level": "info", "message": "tail"})
            + "\n"
        ).encode("utf-8")
    )

    records, offset, eof = read_log_since(path, offset, 65536)
    assert [record["message"] for record in records] == ["tail"]
    assert eof is True


def test_limit_bounds_bytes_returned(tmp_path: Path):
    path = tmp_path / "job.jsonl"
    with JobLogger(path) as logger:
        for index in range(50):
            logger.info(f"message-{index:03d}")

    records, offset, eof = read_log_since(path, 0, 200)

    assert 0 < len(records) < 50
    assert offset < path.stat().st_size
    assert eof is False


def test_missing_file_is_reported_as_empty(tmp_path: Path):
    records, offset, eof = read_log_since(tmp_path / "absent.jsonl", 0, 1024)
    assert records == []
    assert offset == 0
    assert eof is True


def test_corrupt_record_does_not_break_the_stream(tmp_path: Path):
    path = tmp_path / "job.jsonl"
    path.write_text('{"broken\n{"ts":"t","level":"info","message":"ok"}\n', encoding="utf-8")

    records, _, _ = read_log_since(path, 0, 65536)
    assert len(records) == 2
    assert records[1]["message"] == "ok"
