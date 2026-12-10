#!/usr/bin/env python3
"""The manager container's one process: it runs what systemd runs on a manager VM.

Long-running: the API (``vmbackup serve``, which also runs the scheduler),
php-fpm and httpd - each restarted when it exits, with a growing pause, and the
container stopped when one keeps failing, so ``docker compose ps`` says so
instead of serving half a manager. Periodic: the three timers of
deploy/systemd, as loops - a run that is still going when the next is due is
not started twice. Every line goes to stdout with the name of what said it.
SIGTERM stops everything, the API last, so a job in hand is not cut short by
the web tier going first.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import List, Optional

VMBACKUP = os.environ.get("VMBACKUP", "/opt/vmbackup-venv/bin/vmbackup")

#: (name, argv) of what must always run, in starting order.
SERVICES = [
    ("api", [VMBACKUP, "serve", "--log-level", "info"]),
    ("php-fpm", ["php-fpm", "--nodaemonize"]),
    ("httpd", ["httpd", "-DFOREGROUND"]),
]
#: (name, argv, every seconds, at minute) as in deploy/systemd/*.timer.
PERIODIC = [
    ("sites", [VMBACKUP, "sites", "--fetch"], 15 * 60, None),
    ("collect", [VMBACKUP, "dispatch", "--collect", "--active"], 60, None),
    ("journals", [VMBACKUP, "journals", "--pull"], None, 20),
    # Every two hours; with no desk configured it does nothing.
    ("signatures", [VMBACKUP, "signatures"], 2 * 3600, None),
    # The weekly scan of the manager's own system: looked at hourly, run once a week.
    ("syscan", ["/usr/local/sbin/vmbackup-syscan", "scan", "--if-due"], 3600, None),
]
#: A service that exits this many times within WINDOW seconds stops the container.
GIVE_UP_AFTER = 5
WINDOW = 300

stopping = threading.Event()
print_lock = threading.Lock()


def say(name: str, line: str) -> None:
    with print_lock:
        sys.stdout.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {name}: {line.rstrip()}\n")
        sys.stdout.flush()


def relay(name: str, proc: subprocess.Popen) -> None:
    assert proc.stdout is not None
    for raw in proc.stdout:
        say(name, raw.decode("utf-8", "replace"))


def start(name: str, argv: List[str]) -> subprocess.Popen:
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    threading.Thread(target=relay, args=(name, proc), daemon=True).start()
    return proc


@dataclass
class Service:
    name: str
    argv: List[str]
    proc: Optional[subprocess.Popen] = None
    exits: List[float] = field(default_factory=list)


def keep_running(service: Service, failed: threading.Event) -> None:
    pause = 1.0
    while not stopping.is_set():
        service.proc = start(service.name, service.argv)
        code = service.proc.wait()
        if stopping.is_set():
            return
        now = time.monotonic()
        service.exits = [t for t in service.exits if now - t < WINDOW] + [now]
        say("supervise", f"{service.name} exited with {code} ({len(service.exits)} in {WINDOW // 60} min)")
        if len(service.exits) >= GIVE_UP_AFTER:
            say("supervise", f"{service.name} keeps failing: stopping the container")
            failed.set()
            return
        stopping.wait(pause)
        pause = min(pause * 2, 60.0)


def seconds_to_next(every: Optional[int], at_minute: Optional[int], now: float) -> float:
    if at_minute is not None:
        local = time.localtime(now)
        wait = ((at_minute - local.tm_min) % 60) * 60 - local.tm_sec
        return wait if wait > 0 else wait + 3600
    return float(every or 60)


def periodic(name: str, argv: List[str], every: Optional[int], at_minute: Optional[int]) -> None:
    # The first run waits a while, as OnBootSec does: the API comes up first.
    if stopping.wait(90 if at_minute is None else seconds_to_next(None, at_minute, time.time())):
        return
    while not stopping.is_set():
        began = time.monotonic()
        proc = start(name, argv)
        code = proc.wait()
        if code:
            say("supervise", f"{name} exited with {code}")
        if at_minute is None:
            wait = max(1.0, float(every) - (time.monotonic() - began))
        else:
            wait = seconds_to_next(None, at_minute, time.time())
        if stopping.wait(wait):
            return


def main() -> int:
    failed = threading.Event()
    services = [Service(name, argv) for name, argv in SERVICES]

    def stop(signum, _frame):
        say("supervise", f"signal {signum}: stopping")
        stopping.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    for service in services:
        threading.Thread(target=keep_running, args=(service, failed), daemon=True).start()
        time.sleep(1)
    for name, argv, every, at_minute in PERIODIC:
        threading.Thread(target=periodic, args=(name, argv, every, at_minute), daemon=True).start()
    while not stopping.is_set() and not failed.is_set():
        stopping.wait(1)
    stopping.set()
    # The web tier first, the API last.
    for service in reversed(services):
        if service.proc and service.proc.poll() is None:
            service.proc.terminate()
            try:
                service.proc.wait(timeout=60 if service.name == "api" else 15)
            except subprocess.TimeoutExpired:
                service.proc.kill()
    return 1 if failed.is_set() else 0


if __name__ == "__main__":
    sys.exit(main())
