"""Job logging.

Each backup job owns one append-only file of newline-delimited JSON records::

    {"ts": "2025-09-12T15:14:08Z", "level": "info", "message": "..."}

JSONL is used because the API needs to serve the log **incrementally** by byte
offset (see ``GET /jobs/{id}/log``). A plain text file would force the API to
re-parse and guess where lines start; with JSONL the reader can seek to a known
offset and stop cleanly at the last complete line.

The logger is intentionally synchronous with an explicit flush on every record.
A backup that hangs is exactly the situation where the operator needs to see the
last line that was written, so buffering would defeat the purpose.
"""

from __future__ import annotations

import json
import logging
import sys
import threading
from pathlib import Path
from typing import IO, Optional, Protocol, runtime_checkable

from .util import utcnow_iso

LEVELS = ("debug", "info", "warning", "error")


@runtime_checkable
class LoggerLike(Protocol):
    """Anything the engine can log to."""

    def debug(self, message: str) -> None: ...
    def info(self, message: str) -> None: ...
    def warning(self, message: str) -> None: ...
    def error(self, message: str) -> None: ...


class NullLogger:
    """Discards everything. Useful in tests and for dry introspection."""

    def debug(self, message: str) -> None:  # noqa: D102
        pass

    def info(self, message: str) -> None:  # noqa: D102
        pass

    def warning(self, message: str) -> None:  # noqa: D102
        pass

    def error(self, message: str) -> None:  # noqa: D102
        pass


class StreamLogger:
    """Human-readable logging for the CLI, prefixed with a level tag.

    Writes to **stderr**, not stdout: diagnostics and data are different streams.
    They were the same until `backup --dry-run --json` produced output that could
    not be parsed — a JSON document preceded by `INFO: TLS thumbprint verified
    ...` is not JSON, and the same was true of every other command that logs
    while it works and then prints a machine-readable result. An interactive
    operator sees stderr on the terminal exactly as before.
    """

    def __init__(self, stream: Optional[IO[str]] = None, *, prefix: str = "") -> None:
        self._stream = stream if stream is not None else sys.stderr
        self._prefix = prefix
        self._lock = threading.Lock()

    def _emit(self, level: str, message: str) -> None:
        tag = level.upper()
        with self._lock:
            self._stream.write(f"{self._prefix}{tag}: {message}\n")
            self._stream.flush()

    def debug(self, message: str) -> None:  # noqa: D102
        self._emit("debug", message)

    def info(self, message: str) -> None:  # noqa: D102
        self._emit("info", message)

    def warning(self, message: str) -> None:  # noqa: D102
        self._emit("warning", message)

    def error(self, message: str) -> None:  # noqa: D102
        self._emit("error", message)


class PythonLogger:
    """Adapts a stdlib :class:`logging.Logger` to the :class:`LoggerLike` shape.

    The API and the worker use the standard library logger so that uvicorn's
    logging configuration applies; the engine only knows the tiny protocol.
    """

    def __init__(self, logger: "logging.Logger") -> None:
        self._logger = logger

    def debug(self, message: str) -> None:  # noqa: D102
        self._logger.debug(message)

    def info(self, message: str) -> None:  # noqa: D102
        self._logger.info(message)

    def warning(self, message: str) -> None:  # noqa: D102
        self._logger.warning(message)

    def error(self, message: str) -> None:  # noqa: D102
        self._logger.error(message)


class JobLogger:
    """Append-only JSONL logger for a single job.

    Writes are serialised with a lock because the engine, the nbdkit stderr
    pump thread and the qemu-img progress reader can all log concurrently.
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle: IO[str] = self.path.open("a", encoding="utf-8")
        self._lock = threading.Lock()

    def log(self, level: str, message: str) -> None:
        if level not in LEVELS:
            level = "info"
        record = {"ts": utcnow_iso(), "level": level, "message": message}
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with self._lock:
            if self._handle.closed:
                return
            self._handle.write(line)
            self._handle.flush()

    def debug(self, message: str) -> None:  # noqa: D102
        self.log("debug", message)

    def info(self, message: str) -> None:  # noqa: D102
        self.log("info", message)

    def warning(self, message: str) -> None:  # noqa: D102
        self.log("warning", message)

    def error(self, message: str) -> None:  # noqa: D102
        self.log("error", message)

    def close(self) -> None:
        with self._lock:
            if not self._handle.closed:
                self._handle.close()

    def __enter__(self) -> "JobLogger":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


def read_log_since(path: Path, offset: int, limit: int) -> tuple[list, int, bool]:
    """Read complete JSONL records starting at ``offset``.

    Returns ``(records, next_offset, eof)``.

    Only whole lines are returned: if the writer is midway through a line the
    trailing partial fragment is left for the next call and ``next_offset``
    points at its first byte. This is what stops a poller from rendering half a
    log message and then duplicating it on the next poll.
    """
    if not path.exists():
        return [], 0, True

    try:
        size = path.stat().st_size
    except OSError:
        return [], offset, True

    if offset < 0:
        offset = 0
    if offset >= size:
        # Compaction or truncation: restart from the beginning rather than
        # reporting a bogus empty tail forever.
        if offset > size:
            offset = 0
        else:
            return [], offset, True

    records: list = []
    consumed = offset
    eof = True

    with path.open("rb") as handle:
        handle.seek(offset)
        remaining = limit
        while remaining > 0:
            line = handle.readline(remaining + 1)
            if not line:
                break
            if not line.endswith(b"\n"):
                # Partial write in progress; do not consume it.
                eof = False
                break
            remaining -= len(line)
            consumed += len(line)
            text = line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                records.append(json.loads(text))
            except json.JSONDecodeError:
                # Never let one corrupt record break the whole log view.
                records.append(
                    {"ts": None, "level": "warning", "message": text}
                )

    return records, consumed, eof
