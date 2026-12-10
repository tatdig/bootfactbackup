"""Boot checks renewed on a rotation (TODO P2).

The agents already prove every *new* image: their boot-check timer checks any VM
whose held image is not yet proved, and a verdict on the same bytes counts. What
that leaves is an image that does not change: it keeps its first verdict for
ever, while the host, the hypervisor and the checking machinery move on. This
renews the oldest such proof, one VM per site per day, outside the site's
production hours, once it is older than ``scheduler.bootcheck_renew_days``
(default 30): the manager sends the agent an ordinary ``bootcheck`` job.

Everything it reads is what the manager already holds: the sites' reports (the
verdicts and their dates), their declared job kinds, their production hours and
the dispatch ledger: any boot check sent to the site in the last 20 hours, a
renewal or one sent by hand, is that day's (the job protocol takes no extra
parameter to tell them apart, and agents refuse one they do not know). Nothing
is sent to a frozen or paused site, nor to one that does not take a boot check.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

#: At most one boot check is sent per site in this long (a renewal or any other).
RENEW_INTERVAL = timedelta(hours=20)


def _parse(stamp: Any) -> Optional[datetime]:
    try:
        return datetime.strptime(str(stamp), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def stale_proofs(payload: Any, now: datetime, renew_days: int) -> List[Dict[str, Any]]:
    """The site's passed proofs of its held images older than ``renew_days``, oldest first."""
    from .health import site_bootchecks  # noqa: PLC0415

    if renew_days <= 0:
        return []
    limit = now - timedelta(days=renew_days)
    stale = []
    for verdict in site_bootchecks(payload).get("vms") or []:
        if verdict.get("status") != "passed" or not verdict.get("proves_held_image"):
            continue                # unproved or failed: the agent's own timer and alarms
        checked = _parse(verdict.get("checked_utc"))
        if checked is None or checked >= limit:
            continue
        stale.append({"vm": verdict["name"], "checked_utc": verdict["checked_utc"],
                      "age_days": (now - checked).days})
    stale.sort(key=lambda item: item["checked_utc"])
    return stale


def in_production(database, site: str, now: datetime) -> bool:
    from . import windows  # noqa: PLC0415

    stored = database.get_site_window(site) if database is not None else None
    if not stored or not stored.get("production"):
        return False
    try:
        return windows.in_production(now, str(stored.get("timezone") or ""), stored["production"])
    except Exception:  # noqa: BLE001 - hours that cannot be read: be quiet, not busy
        return True


def renew(config, database, now: Optional[datetime] = None,
          log: Optional[Callable[[str], None]] = None, send=None) -> List[str]:
    """Send at most one renewal boot check per site that is due one. Returns job ids."""
    from . import lifecycle  # noqa: PLC0415
    from .health import _json_object  # noqa: PLC0415
    from .protocol import declared_kinds  # noqa: PLC0415

    note = log or (lambda _m: None)
    now = now or datetime.now(timezone.utc)
    renew_days = int(getattr(config.scheduler, "bootcheck_renew_days", 30) or 0)
    if renew_days <= 0 or database is None:
        return []
    if send is None:
        from .dispatch import dispatch as send  # noqa: PLC0415
    held = lifecycle.declared(database)
    started = []
    for name, site in sorted((config.sites or {}).items()):
        if name in held:
            continue
        row = database.get_site(name) or {}
        if "bootcheck" not in declared_kinds(_json_object(row.get("capabilities"))):
            continue
        since = (now - RENEW_INTERVAL).strftime("%Y-%m-%dT%H:%M:%SZ")
        if database.recent_dispatch(name, "bootcheck", since_utc=since):
            continue
        # The report as stored (text): site_bootchecks reads it the way health does.
        stale = stale_proofs(row.get("payload"), now, renew_days)
        if not stale or in_production(database, name, now):
            continue
        oldest = stale[0]
        try:
            sent = send(database, site, kind="bootcheck", vm=oldest["vm"], params={})
        except Exception as exc:  # noqa: BLE001 - one site must not stop the rest
            note(f"Boot-check renewal for {oldest['vm']} on {name} not sent: {exc}")
            continue
        job = str((sent or {}).get("job") or "")
        started.append(job)
        note(f"Boot-check renewal sent to {name}: {oldest['vm']}, last proved "
             f"{oldest['checked_utc']} ({oldest['age_days']} days ago), job {job}")
    return started


__all__ = ["RENEW_INTERVAL", "in_production", "renew", "stale_proofs"]
