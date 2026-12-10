#!/usr/bin/env python3
"""The Docker desk's one process: what systemd runs on a desk VM, without systemd.

The container runs with Docker's defaults - no added capability, the default
AppArmor and seccomp profiles, no device (decided 2026-11-01) - and systemd cannot
start there (it needs its cgroup writable, which takes SYS_ADMIN). So this runs:

* the services - sshd (the operators' tunnel keys, the manager's keys), xrdp and
  its session manager, freshclam - each restarted when it exits, with a growing
  pause, and the container stopped when one keeps failing; freshclam no more once
  the manager sends the signatures;
* then the desk's setup (desk-setup.sh: install-desk.sh --docker), with
  /etc/bootfact-desk/desk.env in its environment - after the services, as on a VM,
  because it reloads sshd and restarts xrdp; its outcome is written to
  /run/bootfact-desk/setup ("ready", or "failed: ...") for add-desk.sh. A failed
  setup stops the services: a desk set up half-way serves nothing;
* the desk's timers as loops: the scan summary hourly, the nightly scan of every
  newest backup inside the sites' backup windows (09:30 in the desk's time zone
  where the manager sets none), the weekly scan of its own
  system (tried hourly);
* on SIGTERM, vmbackup-release (open backups closed, a scan stopped), then the rest.

Each service's PID is in /run/bootfact-desk/<name>.pid: the desk's systemctl
stand-in (desk-systemctl) reads it for is-active, and a restart it asks for
(<name>.restart) is not counted as a failure. sshd's lines are also kept in
/var/log/bootfact-desk/sshd.log, where vmbackup-desk-access reads when a tunnel
key was last used (a desk VM reads the journal).
"""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

RUN = Path("/run/bootfact-desk")
LOGS = Path("/var/log/bootfact-desk")
CONF = Path("/etc/bootfact-desk/desk.env")

#: (name, argv) of what must always run, in starting order.
SERVICES = [
    ("sshd", ["/usr/sbin/sshd", "-D", "-e"]),
    ("xrdp-sesman", ["/usr/sbin/xrdp-sesman", "--nodaemon"]),
    ("xrdp", ["/usr/sbin/xrdp", "--nodaemon"]),
    ("freshclam", ["/usr/bin/freshclam", "-d", "--foreground"]),
]
#: A service not run once this file exists: freshclam, after the manager's first
#: delivery of signatures (vmbackup-scan, "signatures from the manager").
OFF_WHEN = {"freshclam": Path("/var/lib/vmbackup-scan/signatures-from-manager")}
#: (name, argv, every seconds, at "HH:MM") as the desk's vmbackup-scan*.timer.
PERIODIC = [
    ("scan-summary", ["/usr/local/bin/vmbackup-scan", "summary"], 3600, None),
    # Every quarter hour: scans when the manager's window allows, else at 09:30.
    ("scan", ["/usr/local/bin/vmbackup-scan", "nightly"], 900, None),
    # The weekly scan of the desk's own system: tried hourly, run once a week when idle.
    ("syscan", ["/usr/local/sbin/vmbackup-syscan", "scan", "--if-due"], 3600, None),
]
#: A service that exits this many times within WINDOW seconds stops the container.
GIVE_UP_AFTER = 5
WINDOW = 300

stopping = threading.Event()
print_lock = threading.Lock()


def say(name: str, line: str) -> None:
    stamp = f"{datetime.now():%Y-%m-%d %H:%M:%S}"
    with print_lock:
        sys.stdout.write(f"{stamp} {name}: {line.rstrip()}\n")
        sys.stdout.flush()
        if name == "sshd":
            with open(LOGS / "sshd.log", "a") as log:
                log.write(f"{datetime.now().astimezone().isoformat(timespec='seconds')} {line.rstrip()}\n")


def relay(name: str, proc: subprocess.Popen) -> None:
    assert proc.stdout is not None
    for raw in proc.stdout:
        say(name, raw.decode("utf-8", "replace"))


def start(name: str, argv: List[str], env: Optional[Dict[str, str]] = None) -> subprocess.Popen:
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                            env=env)
    threading.Thread(target=relay, args=(name, proc), daemon=True).start()
    return proc


def desk_env() -> Dict[str, str]:
    """The environment with desk.env in it, read as systemd's EnvironmentFile does."""
    env = dict(os.environ)
    try:
        lines = CONF.read_text().splitlines()
    except OSError:
        return env
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            words = shlex.split(value)
            env[key.strip()] = words[0] if words else ""
    return env


@dataclass
class Service:
    name: str
    argv: List[str]
    proc: Optional[subprocess.Popen] = None
    exits: List[float] = field(default_factory=list)


def keep_running(service: Service, failed: threading.Event) -> None:
    pause = 1.0
    pidfile, asked = RUN / f"{service.name}.pid", RUN / f"{service.name}.restart"
    off = OFF_WHEN.get(service.name)
    while not stopping.is_set():
        if off is not None and off.exists():
            say("supervise", f"{service.name} is off ({off} exists)")
            return
        service.proc = start(service.name, service.argv)
        pidfile.write_text(f"{service.proc.pid}\n")
        code = service.proc.wait()
        pidfile.unlink(missing_ok=True)
        if stopping.is_set():
            return
        if off is not None and off.exists():
            continue
        if asked.exists():
            # A restart desk-systemctl asked for (xrdp moved behind the tunnel): no failure.
            asked.unlink(missing_ok=True)
            say("supervise", f"{service.name} restarted on request")
            continue
        now = time.monotonic()
        service.exits = [t for t in service.exits if now - t < WINDOW] + [now]
        say("supervise", f"{service.name} exited with {code} ({len(service.exits)} in {WINDOW // 60} min)")
        if len(service.exits) >= GIVE_UP_AFTER:
            say("supervise", f"{service.name} keeps failing: stopping the container")
            failed.set()
            return
        stopping.wait(pause)
        pause = min(pause * 2, 60.0)


def seconds_to_next(every: Optional[int], at: Optional[str], now: float) -> float:
    if at is None:
        return float(every or 60)
    hour, minute = (int(part) for part in at.split(":"))
    local = time.localtime(now)
    wait = ((hour - local.tm_hour) * 3600 + (minute - local.tm_min) * 60 - local.tm_sec) % 86400
    return float(wait or 86400)


def periodic(name: str, argv: List[str], every: Optional[int], at: Optional[str]) -> None:
    # The first run waits, as OnBootSec does: the services come up first.
    if stopping.wait(120 if at is None else seconds_to_next(None, at, time.time())):
        return
    while not stopping.is_set():
        began = time.monotonic()
        code = start(name, argv).wait()
        if code:
            say("supervise", f"{name} exited with {code}")
        wait = max(1.0, float(every) - (time.monotonic() - began)) if at is None else seconds_to_next(None, at, time.time())
        if stopping.wait(wait):
            return


def setup() -> bool:
    """The desk's tools and keys, before anything serves (desk-setup.sh)."""
    (RUN / "setup").write_text("running\n")
    code = start("setup", ["/usr/local/sbin/bootfact-desk-setup"], env=desk_env()).wait()
    (RUN / "setup").write_text("ready\n" if code == 0 else f"failed: desk-setup.sh exited with {code}\n")
    return code == 0


def main() -> int:
    for path, owner in ((RUN, None), (RUN / "units", None), (LOGS, None), (Path("/run/sshd"), None),
                        (Path("/run/xrdp"), "xrdp"), (Path("/run/clamav"), "clamav")):
        path.mkdir(parents=True, exist_ok=True)
        if owner:
            subprocess.run(["chown", f"{owner}:{owner}", str(path)], check=False)
    failed = threading.Event()

    def stop(signum, _frame):
        say("supervise", f"signal {signum}: stopping")
        stopping.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    # This desk's own SSH host keys, made once (they live on the desk-ssh volume):
    # the image carries none, so no two desks share one. The setup needs them (sshd -t).
    subprocess.run(["ssh-keygen", "-A"], check=False)
    services = [Service(name, argv) for name, argv in SERVICES]
    for service in services:
        threading.Thread(target=keep_running, args=(service, failed), daemon=True).start()
        time.sleep(1)
    if not setup():
        say("supervise", "the desk's setup failed: serving nothing (docker compose logs desk shows why)")
        stopping.set()
        for service in services:
            if service.proc and service.proc.poll() is None:
                service.proc.terminate()
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        while True:   # kept up, so its log and files can be read; docker stop ends it
            time.sleep(3600)
    for name, argv, every, at in PERIODIC:
        threading.Thread(target=periodic, args=(name, argv, every, at), daemon=True).start()
    while not stopping.is_set() and not failed.is_set():
        stopping.wait(1)
    stopping.set()
    # As vmbackup-release.service does at a VM's shutdown: open backups closed first.
    subprocess.run(["/usr/local/bin/vmbackup-release"], check=False, timeout=120)
    for service in reversed(services):
        if service.proc and service.proc.poll() is None:
            service.proc.terminate()
            try:
                service.proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                service.proc.kill()
    return 1 if failed.is_set() else 0


if __name__ == "__main__":
    sys.exit(main())
