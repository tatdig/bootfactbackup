"""One boot check of a VM at a time on this agent.

A check's throwaway has a stable name (``<vm>-bootcheck``), so a check that died
is cleaned up by the next one: a throwaway found under that name is removed
before a new one is built. That is only safe when no other check of the same VM
is still running, and two runners start checks here: the timer
(vmbackup-bootcheck.service, under the intake's lock) and a check sent from the
manager (vmbackup-jobs, under its work lock). Neither holds the other's lock, so
on acme-kvm (2026-11-16) the second check of deb12-bios removed the first one's
throwaway while it booted and the first was left to call it inconclusive.

The lock is per throwaway name and held for the whole check (build, boot,
judge, remove); a second check of the same VM waits for it. Checks of other VMs
are not held up.
"""

from __future__ import annotations

import fcntl
import functools
import os
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

LOCK_DIR = Path("/run/lock/vmbackup-bootcheck")


def lock_path(name: str, directory: Optional[Path] = None) -> Path:
    slug = re.sub(r"[^A-Za-z0-9.-]+", "-", name).strip("-.") or "vm"
    return Path(directory or LOCK_DIR) / f"{slug}.lock"


@contextmanager
def one_check(name: str, *, log: Optional[Callable[[str], None]] = None,
              directory: Optional[Path] = None) -> Iterator[None]:
    """Hold the lock for throwaway ``name``, waiting while another check holds it."""
    path = lock_path(name, directory)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if log:
                log(f"another check is building or booting {name}; waiting for it to finish")
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def one_at_a_time(throwaway_name: Callable[[str], str]) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Decorate a ``boot_check(vm, *, ..., log=...)`` to hold its VM's lock throughout."""
    def decorate(check: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(check)
        def held(vm: str, *args: Any, **kwargs: Any) -> Any:
            with one_check(throwaway_name(vm), log=kwargs.get("log")):
                return check(vm, *args, **kwargs)
        return held
    return decorate
