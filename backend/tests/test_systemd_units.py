"""The interval timers fire again after they are enabled without a reboot.

A timer with only OnBootSec and OnUnitActiveSec counts from the boot and from its
service's last run. Enabled again long after boot (an agent reinstalled or updated
in place) with a service that has not run since its unit file was replaced, it has
nothing to count from: systemd shows it "active (elapsed)" and it never fires. The
Docker agent claimed no job for a day and a half that way (2026-10-31). OnActiveSec
counts from the timer's own start, so every enable schedules a first run.
"""

from __future__ import annotations

from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
TIMERS = sorted(p for folder in ("deploy/docker", "deploy/systemd", "deploy/restore-workstation")
                for p in (REPO / folder).glob("*.timer"))


def _settings(path: Path) -> dict:
    found = {}
    for line in path.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            found.setdefault(key.strip(), value.strip())
    return found


@pytest.mark.skipif(not TIMERS, reason="no timers in this tree")
@pytest.mark.parametrize("timer", TIMERS, ids=lambda p: str(p.relative_to(REPO)))
def test_an_interval_timer_also_counts_from_its_own_start(timer):
    settings = _settings(timer)
    if "OnUnitActiveSec" in settings and "OnCalendar" not in settings:
        assert "OnActiveSec" in settings, f"{timer.name}: OnUnitActiveSec alone stalls after a re-enable"


def test_installers_restart_the_timers_they_enable():
    """enable --now leaves a running (or stalled) timer as it was: they are restarted."""
    docker = (REPO / "deploy/docker/install-agent.sh")
    if docker.exists():
        assert "systemctl restart vmbackup-intake.timer vmbackup-jobs.timer vmbackup-scrub.timer" in docker.read_text()
    manager = (REPO / "deploy/install-units.sh").read_text()
    # And an upgrade installs them too: one that replaced only the code left a
    # release's new units out (2026-11-02).
    assert 'bash "$REPO/deploy/install-units.sh" "$CONFIG"' in (REPO / "deploy/upgrade-manager.sh").read_text()
    assert "systemctl restart vmbackup-sites.timer" in manager and "systemctl restart vmbackup-collect.timer" in manager
