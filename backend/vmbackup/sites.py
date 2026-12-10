"""Reading a remote site's report when the site cannot push it.

The design is that a site pushes facts to this appliance and never pulls
anything. That works only if the site can reach the API — and this appliance's
API listens on loopback deliberately, so this site cannot. The fallback is the
one already in the site's own documentation: the site writes its report to a
file, and the appliance reads that file over the SSH access it already has.

Three rules hold this together, and all three exist because the bytes come from
a machine this appliance does not administer:

* **Nothing is trusted.** What arrives must be JSON, must be an object, and must
  pass the same checks the push endpoint applies — a report that says it is from
  somewhere else is refused rather than filed under the name that was asked for.
* **A fetch failure is not a report.** A site that does not answer leaves the
  previous report in place with its age, which is exactly what the staleness
  alarm is for. Nothing is written on a failure, so a dashboard never shows a
  fresh timestamp for a report that never arrived.
* **The key is for this one thing.** The account at the site only needs to read
  one file, so the recommended install restricts the key to the single command
  that prints it (see ``the project's design notes``).
"""

from __future__ import annotations

import json
import shlex
import subprocess
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from .config import SiteConfig
from .errors import VmbackupError
from .protocol import capabilities_problem, identity_problem
from .util import utcnow_iso


class SiteFetchError(VmbackupError):
    """A site's report could not be read or would not be accepted."""

    code = "site_fetch_failed"
    http_status = 502


@dataclass(frozen=True)
class FetchResult:
    """What one fetch attempt did, so the caller can report it honestly."""

    site: str
    ok: bool
    detail: str


def ssh_command(site: SiteConfig, *, ssh: str = "ssh") -> List[str]:
    """The argv that prints the site's report on stdout.

    The remote command is sent even though the recommended ``authorized_keys``
    entry ignores it in favour of a forced ``cat``: with the forced command the
    argument is discarded by sshd, and without it the fetch still works instead
    of opening a shell that never returns.
    """
    return [
        ssh,
        "-i", site.id_file,
        "-p", str(site.port),
        # Never prompt: this runs from a timer, where a prompt is a hang.
        "-o", "BatchMode=yes",
        # Use the key that was configured and no other. Without this an agent or
        # a default identity can be offered first, and the failure then looks
        # like the site refusing a key that was never sent.
        "-o", "IdentitiesOnly=yes",
        # Fail closed. A changed host key must stop the fetch rather than
        # silently accept a report from whatever is now answering on that port.
        "-o", "StrictHostKeyChecking=yes",
        "-o", f"ConnectTimeout={site.timeout_seconds}",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=2",
        "--",
        f"{site.user}@{site.host}",
        f"cat -- {shlex.quote(site.report_path)}",
    ]


def fetch_report(site: SiteConfig, *, run=None, ssh: str = "ssh", send: Optional[bytes] = None) -> Dict[str, Any]:
    """Run the fetch and return the parsed report, or raise :class:`SiteFetchError`.

    ``run`` is resolved per call rather than defaulted to ``subprocess.run`` at
    definition time: a default argument binds the function object once, so a test
    that patches ``subprocess.run`` afterwards would silently keep calling the
    real ssh.
    """
    runner = run or subprocess.run
    argv = ssh_command(site, ssh=ssh)
    try:
        completed = runner(
            argv,
            # What the far end's one command reads (a restore desk takes the
            # allow-list this way); nothing at all for a site's agent.
            input=send if send is not None else b"",
            capture_output=True,
            # The connection timeout bounds the dial; this bounds the whole
            # attempt, so a site that accepts the connection and then stops
            # talking cannot hold a timer for ever.
            timeout=site.timeout_seconds + 15,
        )
    except subprocess.TimeoutExpired:
        raise SiteFetchError(
            f"'{site.name}' did not answer within {site.timeout_seconds + 15}s"
        ) from None
    except OSError as exc:
        raise SiteFetchError(f"could not run ssh for '{site.name}': {exc}") from None

    if completed.returncode != 0:
        error = completed.stderr.decode("utf-8", "replace").strip()
        raise SiteFetchError(
            f"'{site.name}': ssh exited {completed.returncode}"
            + (f": {error.splitlines()[-1][:200]}" if error else "")
        )

    text = completed.stdout.decode("utf-8", "replace").strip()
    if not text:
        raise SiteFetchError(f"'{site.name}' returned an empty report")
    try:
        report = json.loads(text)
    except ValueError as exc:
        raise SiteFetchError(f"'{site.name}' returned something that is not JSON: {exc}") from None
    if not isinstance(report, dict):
        raise SiteFetchError(
            f"'{site.name}' returned a {type(report).__name__}, not a report object"
        )
    return report


def site_report_token(master: str, name: str) -> str:
    """The token one site pushes its report with: derived from the manager's
    site token (api.site_token_file) and the site's name, so it is good for that
    site's reports only. One shared token let any site that leaked it write the
    reports of every other - a dead site shown as backed up (local review of
    0.2.2). ``vmbackup sites --report-token NAME`` prints it for the site's file.
    """
    import hashlib
    import hmac

    return hmac.new(master.encode("utf-8"), f"site-report:{name}".encode("utf-8"), hashlib.sha256).hexdigest()


def report_problem(report: Dict[str, Any], *, expected: str = "") -> Optional[str]:
    """Why this report must not be stored, or ``None`` if it may be.

    The single definition of what a report has to be, shared by the push
    endpoint, ``sites --ingest`` and ``sites --fetch``: a rule enforced in one
    of three places is a rule the other two do not have.
    """
    declared = str(report.get("site") or "")
    if not declared:
        return "the report does not say which site it is from"
    if expected and declared != expected:
        return (
            f"the report says it is from '{declared}' but was expected from "
            f"'{expected}'"
        )
    if not isinstance(report.get("vms", 0), int) or not isinstance(
        report.get("runs", 0), int
    ):
        return "'vms' and 'runs' must be numbers"
    if report.get("repository") is not None and not isinstance(
        report["repository"], dict
    ):
        return "'repository' must be an object"
    # The registry's blocks, when a report carries them. Their shape is defined
    # once, in the module both halves import, so an agent's own validator and this
    # one cannot disagree about what an identity is. Optional on purpose: every
    # report an agent sent before the registry existed has neither block, and
    # refusing those would turn a field addition into an outage.
    if report.get("identity") is not None:
        problem = identity_problem(report["identity"], expected=declared)
        if problem:
            return problem
    if report.get("capabilities") is not None:
        problem = capabilities_problem(report["capabilities"])
        if problem:
            return problem
    return None


def record_report(database, report: Dict[str, Any], *, expected: str = "") -> str:
    """Validate and store a report; returns the name it was stored under."""
    problem = report_problem(report, expected=expected)
    if problem:
        raise SiteFetchError(problem)
    name = str(report["site"])
    report = dict(report)
    report.setdefault("generated_utc", utcnow_iso())
    database.record_site_report(name, report)
    return name


def fetch_sites(
    sites: Dict[str, SiteConfig],
    database,
    *,
    only: str = "",
    run=None,
    ssh: str = "ssh",
) -> List[FetchResult]:
    """Fetch and record every configured site, or just ``only``.

    One site's failure must not stop another's: they are independent hosts on
    independent links, and the caller reports each outcome.
    """
    if only and only not in sites:
        known = ", ".join(sorted(sites)) or "none"
        raise SiteFetchError(
            f"no site named '{only}' is configured (configured: {known})"
        )

    results: List[FetchResult] = []
    for name in sorted(sites):
        if only and name != only:
            continue
        site = sites[name]
        try:
            report = fetch_report(site, run=run, ssh=ssh)
            record_report(database, report, expected=name)
        except VmbackupError as exc:
            results.append(FetchResult(name, False, exc.message))
            continue
        results.append(
            FetchResult(
                name,
                True,
                f"{int(report.get('vms') or 0)} VM(s), {int(report.get('runs') or 0)} run(s)",
            )
        )
    return results


__all__ = [
    "FetchResult",
    "SiteFetchError",
    "fetch_report",
    "fetch_sites",
    "record_report",
    "report_problem",
    "ssh_command",
]
