"""Who the alert e-mails go to, and how much each address is told.

Each address is **private** or **public** (2026-10-22):

* a private address gets the messages as they are: machine names, the error in
  the agent's own words, file paths - what an administrator needs to act without
  opening the web interface;
* a public address - a shared mailbox, a phone, someone outside the team - gets
  a short message: what kind of thing happened and at which site, and "look at
  site X". Nothing in it names a machine, a host, a path or an error.

``notify.smtp.to`` in config.yaml holds the private addresses (what every address
was before this existed), ``notify.smtp.to_short`` the public ones. The Settings
page can replace both with its own list, stored in the database like the log
forwarding's settings, one tick per address; *Back to config.yaml* forgets it.

A public address is never sent the detailed text: the two are separate outbox
rows (transports ``smtp`` and ``smtp-short``), each rendered for its readers when
it is queued, so a failure of one cannot make the other carry its text.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple

from .errors import BadRequestError

SETTINGS_KEY = "notify_recipients"
#: What a recipient list may hold at most: a page, not a mailing list.
MAX_RECIPIENTS = 50
#: Deliberately loose: one @, no spaces, commas or angle brackets. The mail
#: server decides the rest, and its refusal is reported per delivery.
ADDRESS = re.compile(r"\A[^\s@,;<>\"]+@[^\s@,;<>\"]+\.[^\s@,;<>\"]+\Z")


def _entry(address: str, private: bool) -> Dict[str, Any]:
    return {"address": address, "private": private}


def from_config(config) -> List[Dict[str, Any]]:
    smtp = getattr(getattr(config, "notify", None), "smtp", None)
    if smtp is None:
        return []
    return ([_entry(a, True) for a in smtp.recipients]
            + [_entry(a, False) for a in getattr(smtp, "recipients_short", ()) or ()])


def check(entries: Any) -> List[Dict[str, Any]]:
    """A list of {address, private}, validated: refused whole, in words, never trimmed."""
    if not isinstance(entries, list):
        raise BadRequestError("recipients must be a list of addresses, each private or public")
    if not entries:
        raise BadRequestError("name at least one address, or the alerts would go to nobody")
    if len(entries) > MAX_RECIPIENTS:
        raise BadRequestError(f"at most {MAX_RECIPIENTS} addresses")
    seen = set()
    out = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise BadRequestError("each recipient must be an address and whether it is private")
        address = str(entry.get("address") or "").strip()
        if not ADDRESS.match(address):
            raise BadRequestError(f"'{address}' is not an e-mail address")
        if address.lower() in seen:
            raise BadRequestError(f"{address} is listed twice")
        if not isinstance(entry.get("private"), bool):
            raise BadRequestError(f"{address}: say whether it is private (true) or public (false)")
        seen.add(address.lower())
        out.append(_entry(address, entry["private"]))
    return out


def stored(database) -> Optional[List[Dict[str, Any]]]:
    """The Settings page's list, or None when it has none (or holds nothing usable)."""
    if database is None:
        return None
    raw = database.get_setting(SETTINGS_KEY)
    if not raw:
        return None
    try:
        return check(json.loads(raw))
    except (ValueError, BadRequestError):
        # A corrupt row must not be what sends the alerts to nobody: the file decides.
        return None


def effective(config, database) -> Tuple[List[Dict[str, Any]], str]:
    """The recipients in force, and where they come from ("page" or "config.yaml")."""
    page = stored(database)
    if page is not None:
        return page, "page"
    return from_config(config), "config.yaml"


def addresses(config, database, *, private: bool) -> Tuple[str, ...]:
    entries, _ = effective(config, database)
    return tuple(e["address"] for e in entries if e["private"] is private)


def update(config, database, entries: Any, *, reset: bool = False, actor: Optional[str] = None,
           log=None) -> Dict[str, Any]:
    if reset:
        database.delete_setting(SETTINGS_KEY)
        if log:
            log.warning(f"Alert recipients reset to config.yaml{f' by {actor}' if actor else ''}")
        return status_payload(config, database)
    checked = check(entries)
    database.set_setting(SETTINGS_KEY, json.dumps(checked))
    if log:
        private = sum(1 for e in checked if e["private"])
        log.info(f"Alert recipients set on the Settings page{f' by {actor}' if actor else ''}: "
                 f"{private} private, {len(checked) - private} public")
    return status_payload(config, database)


def status_payload(config, database) -> Dict[str, Any]:
    entries, source = effective(config, database)
    return {"recipients": entries, "source": source, "file": from_config(config),
            "smtp_enabled": bool(config.notify.smtp.enabled and config.notify.enabled)}


__all__ = ["SETTINGS_KEY", "addresses", "check", "effective", "from_config", "status_payload", "stored",
           "update"]
