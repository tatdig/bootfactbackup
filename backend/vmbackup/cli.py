"""The ``vmbackup`` command line.

The original ``/usr/local/sbin/vmbackup`` accepted exactly one form::

    vmbackup backup <vm>

That form still works, so the new package can replace the old script without
breaking anything that already calls it. The additional subcommands exist because
they are what an operator actually needs around a web UI: listing VMs, reading
history, checking the environment, and reading the ESXi thumbprint to put in the
config.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import __version__
from .config import CONFIG_ENV_VAR, Config, load_config, resolve_config_path
from .db import Database
from .errors import VmbackupError
from .logging_setup import NullLogger, StreamLogger
from .notify import notification_state
from .scrub import (
    STATUS_FAILED as SCRUB_STATUS_FAILED,
    STATUS_NEVER as SCRUB_STATUS_NEVER,
    STATUS_OK as SCRUB_STATUS_OK,
    STATUS_PROBLEMS as SCRUB_STATUS_PROBLEMS,
    STATUS_RUNNING as SCRUB_STATUS_RUNNING,
    describe_scrub,
    scrub_state,
)
from . import vcenter
from .util import human_bytes, readable_by, utcnow

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vmbackup",
        description="Bootfact Backup: the manager and its API",
    )
    parser.add_argument("--version", action="version", version=f"vmbackup {__version__}")
    parser.add_argument(
        "--config",
        default=None,
        help=f"Path to the config file (default: ${CONFIG_ENV_VAR} or /etc/vmbackup/config.yaml)",
    )

    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND")

    serve = subparsers.add_parser("serve", help="Run the REST API daemon")
    serve.add_argument("--host", default=None, help="Override the configured bind address")
    serve.add_argument("--port", type=int, default=None, help="Override the configured port")
    serve.add_argument("--log-level", default="info", help="uvicorn log level (default: info)")

    verify = subparsers.add_parser(
        "verify",
        help="Re-hash stored images against their recorded digests",
    )
    verify.add_argument("--vm", default=None, help="Only this VM")
    verify.add_argument(
        "--limit",
        type=int,
        default=None,
        metavar="N",
        help="Only the N newest images (a quick check on a large repository)",
    )
    verify.add_argument("--json", action="store_true", help="Emit JSON")
    verify.add_argument(
        "--no-map",
        action="store_true",
        help=(
            "Ignore the recorded extent maps and read every image at its apparent "
            "size. Slower by an order of magnitude, and it has to agree with the "
            "fast path; use it when you want the dumb check"
        ),
    )
    verify.add_argument(
        "--record",
        action="store_true",
        help=(
            "Record this run as the appliance's repository check, so monitoring "
            "counts it as the scheduled scrub having run"
        ),
    )

    extents = subparsers.add_parser(
        "extents",
        help="Where the data is in each stored image, so reads skip the holes",
        description=(
            "Every stored image is a sparse raw file, and on this NFSv3 share the "
            "kernel cannot say which parts hold data: SEEK_HOLE reports whole files "
            "as data. Verification, restore and the boot check therefore read the "
            "*apparent* size — 1,515 GiB to touch 157 GiB, measured here, and the "
            "reason a 120 GiB disk holding 5 GiB took 35 minutes to boot-check. A "
            "map recorded beside each image says where the data actually is. Run "
            "with no arguments to see what is mapped; --scan builds what is missing."
        ),
    )
    extents.add_argument(
        "--scan",
        action="store_true",
        help="Build the maps that are missing, or rebuild them all with --force",
    )
    extents.add_argument("--force", action="store_true", help="Rebuild every map")
    extents.add_argument("--vm", default=None, help="Only this VM")
    extents.add_argument(
        "--limit",
        type=int,
        default=None,
        metavar="N",
        help="Only the N newest images",
    )
    extents.add_argument("--json", action="store_true", help="Emit JSON")


    sites_parser = subparsers.add_parser(
        "sites",
        help="Remote sites that report to this appliance",
        description=(
            "A remote site backs up its own hypervisor into its own repository and reports "
            "facts about it here; the bytes never travel. The appliance stores the report as "
            "sent and shows the age of the last one, because that age is the only thing it can "
            "verify about a repository it cannot see."
        ),
    )
    sites_parser.add_argument(
        "--ingest",
        metavar="FILE",
        help="Record a report file fetched from a site (the API is loopback-only, so an "
             "appliance that cannot be reached by the site fetches the report instead)",
    )
    sites_parser.add_argument(
        "--fetch",
        nargs="?",
        const="",
        metavar="NAME",
        help="Fetch the configured sites' reports over SSH and record them; without a "
             "name, every site in the 'sites' section of the config",
    )
    sites_parser.add_argument(
        "--no-jobs",
        action="store_true",
        help="With --fetch, fetch only: do not retry undelivered jobs or read results "
             "back. A fetch must still work against an agent that has no job channel",
    )
    sites_parser.add_argument(
        "--report-token",
        metavar="NAME",
        help="Print the token site NAME pushes its report with (its report-token-file): "
             "good for that site's reports only",
    )
    sites_parser.add_argument("--json", action="store_true", help="Emit JSON")

    transfer_parser = subparsers.add_parser(
        "transfer",
        help="Hand the appliance's own backups to a site agent",
        description=(
            "Before the manager/agent split this appliance wrote its backups into its own "
            "repository. A site agent mounts the same share, so handing them over is a rename "
            "inside one filesystem plus a translation of each manifest into the shape a site "
            "reads: bare image names instead of the appliance's absolute paths, created_utc, a "
            "top-level sha256, and the chain a delta belongs to. --dry-run resolves all of that "
            "and moves nothing."
        ),
    )
    transfer_parser.add_argument(
        "--source", required=True,
        help="the appliance's repository, as this machine sees it",
    )
    transfer_parser.add_argument(
        "--target", required=True,
        help="the site's repository *as this machine sees it* — the same export, "
             "mounted at the path this host uses for it",
    )
    transfer_parser.add_argument("--site", required=True, help="the site's name, as it reports it")
    transfer_parser.add_argument(
        "--vm", action="append", default=[], metavar="NAME",
        help="transfer only this VM (repeatable); the default is every VM with runs",
    )
    transfer_parser.add_argument(
        "--dry-run", action="store_true",
        help="resolve the chains, targets and collisions, and write nothing",
    )
    transfer_parser.add_argument(
        "--repair", action="store_true",
        help="recompute the chain and chain digest of runs already in the target, "
             "from the repository itself; use when a manifest's records are wrong",
    )
    transfer_parser.add_argument(
        "--keep-empty-dirs", action="store_true",
        help="leave the empty VM directories behind rather than removing them",
    )
    transfer_parser.add_argument("--json", action="store_true", help="Emit JSON")

    dispatch_parser = subparsers.add_parser(
        "dispatch",
        help="Hand a job to a remote agent, or collect what it reported",
        description=(
            "The manager half of the manager/agent split (docs/MANAGER-AGENT.md): a typed job "
            "document is written into the agent's job directory over the SSH access this "
            "appliance already has, and the agent's results are read back the same way. A job "
            "is an intent, never a command."
        ),
    )
    dispatch_parser.add_argument("--agent", default="",
                                 help="the site to send to, or to collect from")
    dispatch_parser.add_argument("--kind", default="",
                                 help="capture, bootcheck, prune or verify")
    dispatch_parser.add_argument("--vm", default="", help="the VM the job is about")
    dispatch_parser.add_argument("--param", action="append", default=[], metavar="K=V",
                                 help="a job parameter; repeatable (limit=5, keep=2, dry_run=true)")
    dispatch_parser.add_argument("--collect", action="store_true",
                                 help="read results from the agent(s) and record them")
    dispatch_parser.add_argument("--active", action="store_true",
                                 help="with --collect: only the agents holding a job not yet settled, "
                                      "and say nothing when nothing new came (vmbackup-collect.timer)")
    dispatch_parser.add_argument("--limit", type=int, default=50,
                                 help="how many dispatched jobs to list (default 50)")
    dispatch_parser.add_argument("--retry", action="store_true",
                                 help="re-deliver jobs whose delivery failed (bounded, and "
                                      "safe: the agent's ledger makes a repeat a no-op)")
    dispatch_parser.add_argument("--json", action="store_true", help="Emit JSON")

    db_parser = subparsers.add_parser(
        "db",
        help="Write a consistent copy of the history database",
        description=(
            "The history database runs in WAL mode, so commits made since the last "
            "checkpoint live in its -wal file. Copying the .db alone therefore yields "
            "a file that is valid and STALE: it opens cleanly and is missing today's "
            "jobs, schedules and notifications. That is how a copy taken for the E4 "
            "proof turned out not to hold rows written minutes earlier. This writes a "
            "copy with SQLite's own backup API, which is consistent by construction and "
            "needs no downtime."
        ),
    )
    db_parser.add_argument(
        "--snapshot",
        metavar="PATH",
        required=True,
        help="Where to write the copy",
    )
    db_parser.add_argument(
        "--force", action="store_true", help="Replace the file if it is already there"
    )
    db_parser.add_argument("--json", action="store_true", help="Emit JSON")

    rehash = subparsers.add_parser(
        "rehash",
        help="Recompute stored image digests with the extent-aware algorithm",
    )
    rehash.add_argument("--vm", default=None, help="Only this VM")
    rehash.add_argument(
        "--dry-run", action="store_true", help="Report what would change, change nothing"
    )
    rehash.add_argument(
        "--yes", action="store_true", help="Do not prompt before rewriting recorded hashes"
    )

    schedules = subparsers.add_parser("schedules", help="List backup schedules")
    schedules.add_argument("--json", action="store_true", help="Emit JSON")

    storage_parser = subparsers.add_parser(
        "storage",
        help="Show or choose where the appliance keeps its own backup",
        description=(
            "Where the appliance keeps its own backup. Two ways to reach a share: "
            "give an NFS location to mount (--nfs), or point at a share already "
            "mounted (--path). With no options it reports what is in use and how "
            "much room it has."
        ),
    )
    storage_parser.add_argument(
        "--nfs",
        default=None,
        metavar="SERVER:/EXPORT",
        help="Mount this NFS location and use it",
    )
    storage_parser.add_argument(
        "--path",
        default=None,
        metavar="DIR",
        help="Use a share you mounted yourself (it must be a mount point)",
    )
    storage_parser.add_argument(
        "--adopt",
        action="store_true",
        help=(
            "Re-point recorded backups at the chosen storage. The files have to "
            "be there first; every path is checked and one missing file refuses it"
        ),
    )
    storage_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="With --adopt: report what would be re-pointed, and change nothing",
    )
    storage_parser.add_argument(
        "--allow-missing-source",
        action="store_true",
        help=(
            "With --adopt: skip recorded paths that are already gone from where "
            "they were written, instead of refusing. History keeps those gaps"
        ),
    )
    storage_parser.add_argument(
        "--remount",
        action="store_true",
        help="Mount the chosen target again, after a share or server came back",
    )
    storage_parser.add_argument(
        "--clear",
        action="store_true",
        help="Go back to storage.repository from the config file",
    )
    storage_parser.add_argument("--json", action="store_true", help="Emit JSON")

    appliance_parser = subparsers.add_parser(
        "appliance",
        help="Back up the appliance's own configuration and history",
        description=(
            "The images survive a dead appliance, but nothing knows what they "
            "are without the catalogue. This writes the SQLite history, the "
            "configuration, the credentials that make it usable and a dump of the "
            "web tier's database into the repository as "
            "backup-appliance/<appliance>/<timestamp>/, keeping N and removing the "
            "oldest only once the new bundle has verified. With no options it "
            "reports what is there; --check is the read-only report to look at "
            "before writing."
        ),
    )
    appliance_parser.add_argument(
        "--backup", action="store_true", help="Write a bundle now and rotate"
    )
    appliance_parser.add_argument(
        "--list", action="store_true", help="List the bundles and anything else there"
    )
    appliance_parser.add_argument(
        "--check",
        action="store_true",
        help="Report what the destination holds, and whether writing needs confirmation",
    )
    appliance_parser.add_argument(
        "--keep",
        type=int,
        default=None,
        metavar="N",
        help="Bundles to retain (default: appliance_backup.keep)",
    )
    appliance_parser.add_argument(
        "--confirm",
        action="store_true",
        help="Proceed when the destination holds data that is not this appliance's",
    )
    appliance_parser.add_argument("--json", action="store_true", help="Emit JSON")
    appliance_parser.add_argument(
        "--restore", nargs="?", const="", default=None, metavar="BUNDLE",
        help="Put this manager back as a bundle has it: the newest, or BUNDLE "
             "(<stamp> or <manager>/<stamp>, from --list). Stop vmbackup-api first; it "
             "replaces the configuration, the history, the keys and the accounts",
    )
    appliance_parser.add_argument(
        "--key-file", metavar="FILE",
        help="With --restore: the private key the bundle's secrets are sealed to ('-' reads "
             "it from standard input, which is how the KVM host sends it)",
    )
    appliance_parser.add_argument(
        "--recipient", metavar="CERT",
        help="With --restore: that key's certificate (default: appliance_backup.secrets_recipient)",
    )



    notify = subparsers.add_parser(
        "notify",
        help="Test and inspect failure notifications",
    )
    notify.add_argument(
        "--test",
        action="store_true",
        help="Send a test message through every enabled transport",
    )
    notify.add_argument(
        "--alert",
        metavar="WHAT",
        help="Send WHAT now as an alert through every enabled transport (from the "
             "manager's host: the Docker install's weekly refresh)",
    )
    notify.add_argument(
        "--detail",
        default="",
        help="With --alert: more text, for the full alerts only",
    )
    notify.add_argument(
        "--flush",
        action="store_true",
        help="Attempt delivery of everything waiting in the outbox, then stop",
    )
    notify.add_argument(
        "--print",
        dest="render",
        action="store_true",
        help="Render the digest that would be sent, and send nothing",
    )
    notify.add_argument(
        "--print-proof",
        dest="render_proof",
        action="store_true",
        help="Render the weekly proof report that would be sent, and send nothing",
    )
    notify.add_argument(
        "--send-proof",
        action="store_true",
        help="Send the weekly proof report now, whatever its schedule",
    )
    notify.add_argument(
        "--list", action="store_true", help="Show recent notification attempts"
    )
    notify.add_argument("--json", action="store_true", help="Emit JSON")
    notify.add_argument(
        "--limit", type=int, default=20, help="Rows for --list (default 20)"
    )

    journals = subparsers.add_parser(
        "journals",
        help="Keep the agents' and desks' rotated journal files here (journals.hosts)",
    )
    journals.add_argument("--pull", action="store_true",
                          help="Fetch the files not kept yet, then remove those past journals.keep_days")
    journals.add_argument("--json", action="store_true", help="Emit JSON")

    signatures_cmd = subparsers.add_parser(
        "signatures",
        help="Fetch ClamAV's signatures here (freshclam) and send the desks and agents the newer ones",
    )
    signatures_cmd.add_argument("--json", action="store_true", help="Emit JSON")

    logging_cmd = subparsers.add_parser(
        "logging",
        help="Each agent's audit trail and log forwarding, and the push that sets it (vmbackup.logforward)",
    )
    logging_cmd.add_argument("--apply", action="store_true",
                             help="Push a logging bundle to every agent whose report differs from its setting")
    logging_cmd.add_argument("--force", action="store_true",
                             help="With --apply: push even where nothing differs or a retry is not due")
    logging_cmd.add_argument("--site", action="append", default=[], metavar="NAME",
                             help="Only this site (repeatable)")
    logging_cmd.add_argument("--args-for", metavar="NAME",
                             help="Print the vmbackup-logging arguments NAME's setting gives (for a machine set up by hand)")
    logging_cmd.add_argument("--json", action="store_true", help="Emit JSON")

    nas = subparsers.add_parser(
        "nas-snapshots",
        help="Ask every NAS about the snapshots of its backup datasets now (nas_snapshots, G2a)",
    )
    nas.add_argument("--fingerprint", metavar="URL",
                     help="Print the SHA-256 of https://<NAS>'s certificate, to pin in nas_snapshots.hosts")
    nas.add_argument("--json", action="store_true", help="Emit JSON")

    offsite_parser = subparsers.add_parser(
        "offsite",
        help="Send a site's agent an offsite copy job (G1; the 'offsite' section of the config)",
    )
    offsite_parser.add_argument("--send", metavar="SITE", required=True,
                                help="the site whose agent copies its newest chains offsite")
    offsite_parser.add_argument("--vm", default="", help="only this VM (default: all of the site's)")

    subparsers.add_parser("doctor", help="Check the environment and configuration")

    support = subparsers.add_parser(
        "support-bundle",
        help="Prepare a support bundle to review, then package it to send",
    )
    support_steps = support.add_subparsers(dest="support_step", required=True)
    prepare = support_steps.add_parser(
        "prepare", help="Step 1: write the state and logs, secrets removed, as a folder to look through")
    prepare.add_argument("--out", default="",
                         help="the folder to write (default: ./bootfact-support-<time>)")
    prepare.add_argument("--days", type=int, default=3, help="how many days of logs (default 3, at most 14)")
    prepare.add_argument("--keep-names", action="store_true",
                         help="keep VM, site and host names and addresses (default: placeholders, "
                              "with the key written beside the folder)")
    prepare.add_argument("--problem", default="",
                         help="what went wrong, in a sentence or two: the bundle carries it for support")
    prepare.add_argument("--learning-ok", action="store_true",
                         help="support may keep the bundle as learning material (names hidden, to test and "
                              "improve its analysis, also after the issue is closed); not with --keep-names")
    package = support_steps.add_parser(
        "package", help="Step 2: check the reviewed folder again and pack it into the file to send")
    package.add_argument("folder", help="the folder step 1 wrote")
    package.add_argument("--out", default="", help="the file to write (default: <folder>.tar.gz, sealed: .p7m)")
    package.add_argument("--no-seal", action="store_true",
                         help="leave it unsealed (default: sealed so only Bootfact support can open it)")

    case = subparsers.add_parser(
        "support-case",
        help="A support case: its bundles share one names key, and support's replies read back in your names",
    )
    case_steps = case.add_subparsers(dest="case_step", required=True)
    case_steps.add_parser("list", help="The support cases on this manager")
    opened = case_steps.add_parser("open", help="Open a case under support's number for it")
    opened.add_argument("number")
    opened.add_argument("--title", default="")
    for step, what in (("show", "A case: its bundles and replies"),
                       ("delete", "Delete a case with its key, bundles and replies")):
        one = case_steps.add_parser(step, help=what)
        one.add_argument("number")
        if step == "delete":
            one.add_argument("--yes", action="store_true", help="do not ask")
    prepared = case_steps.add_parser("prepare", help="Prepare a bundle for the case, from its names key")
    prepared.add_argument("number")
    prepared.add_argument("--days", type=int, default=3, help="how many days of logs (default 3, at most 14)")
    prepared.add_argument("--problem", default="",
                          help="what went wrong, in a sentence or two: the bundle carries it for support")
    prepared.add_argument("--learning-ok", action="store_true",
                          help="support may keep the bundle as learning material (names hidden, to test and "
                               "improve its analysis, also after the case is closed)")
    reply = case_steps.add_parser("reply", help="Add support's reply (a file, or - for standard input) and "
                                                "show it in your names")
    reply.add_argument("number")
    reply.add_argument("file", nargs="?", default="-")
    read = case_steps.add_parser("read", help="Show a reply in your names")
    read.add_argument("number")
    read.add_argument("reply", type=int)
    read.add_argument("--received", action="store_true", help="as support wrote it")
    write = case_steps.add_parser("write", help="Turn what you write back (a file, or -) into the case's "
                                                "placeholders, to copy into your answer")
    write.add_argument("number")
    write.add_argument("file", nargs="?", default="-")
    added = case_steps.add_parser("add-key", help="Keep a KVM host's bundle's names key (its --support "
                                                  ".names.txt) with the case, so replies about it read back")
    added.add_argument("number")
    added.add_argument("file")
    added.add_argument("--label", default="the host bundle")
    closed = case_steps.add_parser("close", help="Mark a case closed (or --reopen it)")
    closed.add_argument("number")
    closed.add_argument("--reopen", action="store_true")


    tools = vcenter.tools()
    if tools is not None:
        tools.add_commands(subparsers)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.command:
        parser.print_help()
        return EXIT_USAGE

    # Make the chosen config visible to anything that resolves it later.
    if args.config:
        os.environ[CONFIG_ENV_VAR] = args.config

    try:
        if args.command == "serve":
            return _cmd_serve(args)
        if args.command == "doctor":
            return _cmd_doctor(args)
        if args.command == "support-bundle":
            return _cmd_support_bundle(args)
        if args.command == "support-case":
            return _cmd_support_case(args)
        if args.command == "verify":
            return _cmd_verify(args)
        if args.command == "rehash":
            return _cmd_rehash(args)
        if args.command == "transfer":
            return _cmd_transfer(args)
        if args.command == "sites":
            return _cmd_sites(args)
        if args.command == "dispatch":
            return _cmd_dispatch(args)
        if args.command == "offsite":
            return _cmd_offsite(args)
        if args.command == "schedules":
            return _cmd_schedules(args)
        if args.command == "storage":
            return _cmd_storage(args)
        if args.command == "appliance":
            return _cmd_appliance(args)
        if args.command == "extents":
            return _cmd_extents(args)
        if args.command == "db":
            return _cmd_db(args)
        if args.command == "journals":
            return _cmd_journals(args)
        if args.command == "signatures":
            return _cmd_signatures(args)
        if args.command == "logging":
            return _cmd_logging(args)
        if args.command == "nas-snapshots":
            return _cmd_nas_snapshots(args)
        if args.command == "notify":
            return _cmd_notify(args)
        tools = vcenter.tools()
        if tools is not None and args.command in tools.COMMANDS:
            return tools.COMMANDS[args.command](args)
    except VmbackupError as exc:
        print(f"ERROR: {exc.message}", file=sys.stderr)
        return EXIT_FAILURE
    except OSError as exc:
        # An environment failure -- an unreadable repository, a permission
        # problem -- rather than a vmbackup error. Report it the same way
        # instead of dumping a traceback at an operator.
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_FAILURE
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        return EXIT_FAILURE

    parser.print_help()
    return EXIT_USAGE


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------


def _load(args) -> Config:
    return load_config(args.config)


def _cmd_serve(args) -> int:
    # Imported lazily so the other subcommands do not pay for FastAPI/uvicorn.
    import uvicorn

    from .api import create_app

    config_path = resolve_config_path(args.config)
    host = args.host
    port = args.port

    # Read the port/host from the config for the banner, but let the app itself
    # load the config so that a broken file still produces a degraded service.
    try:
        config = load_config(config_path)
        if host is None:
            host = config.api.host
        if port is None:
            port = config.api.port
    except VmbackupError as exc:
        print(f"WARNING: {exc.message}", file=sys.stderr)

    host = host or "127.0.0.1"
    port = port or 8088

    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    )

    application = create_app(config_path)
    print(f"vmbackup API listening on http://{host}:{port}/api/v1")

    uvicorn.run(application, host=host, port=port, log_level=str(args.log_level).lower())
    return EXIT_OK


# ---------------------------------------------------------------------------
# restore
# ---------------------------------------------------------------------------


def _cmd_verify(args) -> int:
    """Re-read stored images and compare them with their recorded digests.

    Answers the question an operator actually has -- "are my backups any good?"
    -- without restoring anything. Integrity was previously only ever checked
    *during* a restore, so the only way to find out was to try to use it.
    """
    import json as json_module

    from .scrub import (
        MAX_RECORDED_PROBLEMS,
        STATUS_FAILED as SCRUB_STATUS_FAILED,
        STATUS_OK as SCRUB_STATUS_OK,
        STATUS_PROBLEMS as SCRUB_STATUS_PROBLEMS,
        problem_detail as scrub_problem_detail,
    )
    from .verify import STATUS_OK, verify_repository
    if args.record and args.vm:
        print(
            "--record cannot be combined with --vm: checking one VM does not tell "
            "the appliance that the repository has been verified.",
            file=sys.stderr,
        )
        return EXIT_FAILURE

    config = _load(args)
    log = StreamLogger()
    database = Database(config.api.database)

    # Written before hashing starts, matching the scheduled scrub: a run that is
    # interrupted then leaves evidence rather than looking like it never happened.
    scrub_id = None
    if args.record:
        scrub_id = database.start_scrub(limited=args.limit or 0, actor="cli")

    # One line per image, so a long verification shows progress rather than
    # appearing to hang.
    def report(check) -> None:
        if args.json:
            return
        mark = "ok" if check.status == STATUS_OK else check.status.upper()
        line = (
            f"  {mark:10} {check.vm or '?':24} disk {check.disk_key:5} "
            f"{Path(check.image).name}  ({check.seconds:.1f}s)"
        )
        # Where the read hint came from and how much was actually read: this is
        # the difference between reading a 120 GiB disk and reading the 5 GiB on
        # it, and an operator should be able to see which one they got.
        if check.ok and check.extent_source != "none":
            line += f"  [{check.extent_source}, {human_bytes(check.read_bytes)} read]"
        elif check.ok:
            line += f"  [whole image, {human_bytes(check.read_bytes)} read]"
        # Flushed: a sweep of a large repository is minutes per image, and an
        # operator tailing a redirected log should see it move.
        print(line, flush=True)
        if check.detail:
            print(f"             {check.detail}")

    started = time.monotonic()
    try:
        result = verify_repository(
            database,
            vm=args.vm,
            limit=args.limit,
            log=log,
            on_result=report,
            use_maps=not getattr(args, "no_map", False),
        )
    except KeyboardInterrupt:
        print("\nAborted.", file=sys.stderr)
        if scrub_id is not None:
            # Leave a record. A scrub that was interrupted must not look like one
            # that never happened, or monitoring keeps reporting the old verdict.
            database.finish_scrub(
                scrub_id,
                status=SCRUB_STATUS_FAILED,
                error="interrupted by the operator",
                seconds=time.monotonic() - started,
            )
        database.close()
        return EXIT_FAILURE
    except BaseException as exc:
        if scrub_id is not None:
            database.finish_scrub(
                scrub_id,
                status=SCRUB_STATUS_FAILED,
                error=f"{type(exc).__name__}: {exc}",
                seconds=time.monotonic() - started,
            )
        database.close()
        raise

    if scrub_id is not None:
        database.finish_scrub(
            scrub_id,
            status=SCRUB_STATUS_PROBLEMS if result.problems else SCRUB_STATUS_OK,
            checked=len(result.checks),
            problems=len(result.problems),
            counts=result.counts,
            problem_images=[
                scrub_problem_detail(check)
                for check in result.problems[:MAX_RECORDED_PROBLEMS]
            ],
            seconds=time.monotonic() - started,
        )

    database.close()

    if args.json:
        print(json_module.dumps(result.as_dict(), indent=2))
        return EXIT_OK if result.ok else EXIT_FAILURE

    counts = result.counts
    print()
    print(f"Checked {len(result.checks)} image(s):")
    for status in ("ok", "removed", "mismatch", "missing", "no_digest", "unreadable"):
        if counts.get(status):
            print(f"  {status:10} {counts[status]}")

    if result.ok:
        # Say what was actually checked. "All images match" is untrue when some
        # were deliberately removed and never read.
        verified = counts.get("ok", 0)
        removed = counts.get("removed", 0)
        undigested = counts.get("no_digest", 0)
        parts = [f"{verified} image(s) verified against their recorded digests"]
        if removed:
            parts.append(f"{removed} removed deliberately and not checked")
        if undigested:
            parts.append(f"{undigested} with no digest recorded to compare")
        print("\n" + "; ".join(parts) + ".")
        if result.mapped:
            print(
                f"Read {human_bytes(result.bytes_hashed)} of data: "
                f"{result.mapped} image(s) used a recorded extent map, so the "
                "holes were skipped."
            )
        if result.maps_discarded:
            print(
                f"{result.maps_discarded} extent map(s) disagreed with their image "
                "and were rewritten; the images themselves are intact."
            )
        return EXIT_OK

    print()
    for check in result.problems:
        print(
            f"  {check.status.upper()}: {check.vm} disk {check.disk_key} "
            f"{check.image}",
            file=sys.stderr,
        )
        if check.detail:
            print(f"      {check.detail}", file=sys.stderr)
    print(
        f"\n{len(result.problems)} image(s) cannot be relied on.",
        file=sys.stderr,
    )
    return EXIT_FAILURE


def _cmd_transfer(args) -> int:
    """Move the appliance's backups into a site's repository, and record why.

    The files are renamed inside one filesystem — this host mounts the share at
    the path it knows, the site mounts the same share at another — and each
    manifest is translated into the shape a site reads. The appliance's own
    manifest is kept beside the translated one and the disk rows are then marked
    removed with the reason ``transfer``, so its history says "moved to ACME-VMWARE"
    rather than showing files that silently vanished.
    """
    from .transfer import prune_empty_source_dirs, rewrite_manifests, transfer
    from .db import Database
    from .config import load_config

    config = load_config(args.config)
    database = Database(config.api.database)
    try:
        if args.repair:
            # A repair rewrites records *inside the site's repository*: it touches
            # no manager history, because nothing moved.
            fixed = rewrite_manifests(
                Path(args.target), site=args.site, vms=args.vm or None,
                dry_run=args.dry_run,
            )
            if args.json:
                print(json.dumps(fixed, indent=2, sort_keys=True))
                return 0
            verb = "would rewrite" if args.dry_run else "rewrote"
            print(f"{verb} {len(fixed['rewritten'])} manifest(s); "
                  f"{fixed['unchanged']} already correct")
            for item in fixed["rewritten"]:
                print(f"  {item['vm']:24} {item['run']:26} chain of {item['chain_length']}")
            for item in fixed["partial_chains"]:
                print(f"  PARTIAL {item['vm']} {item['run']}: its full is not in the repository")
            return 0

        report = transfer(
            Path(args.source), Path(args.target), site=args.site,
            vms=args.vm or None, dry_run=args.dry_run,
        )
        if not args.dry_run and not args.keep_empty_dirs:
            report["emptied"] = prune_empty_source_dirs(Path(args.source))

        if not args.dry_run:
            # Only rows this appliance wrote are touched, and only those not
            # already marked: the first explanation of a removal wins.
            marked = 0
            for item in report["moved"]:
                marked += database.mark_images_removed(
                    directory=item["source"], reason="transfer", actor=args.site,
                )
            report["manager_rows_marked"] = marked

        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
            return 0

        verb = "would move" if args.dry_run else "moved"
        print(f"{verb} {len(report['moved'])} of {report['runs']} run(s) to {args.site}: "
              f"{report['allocated_bytes'] / 2**30:.1f} GiB allocated, "
              f"{report['apparent_bytes'] / 2**30:.1f} GiB of guest disks")
        for item in report["moved"]:
            chain = f", chain of {item['chain_length']}" if item["chain_length"] > 1 else ""
            print(f"  {item['vm']:24} {item['run']:26} -> {item['target']}{chain}")
        for item in report["skipped"]:
            print(f"  SKIPPED {item['vm']} {item['run']}: {item['reason']}")
        for item in report["partial_chains"]:
            print(f"  PARTIAL {item['vm']} {item['run']}: {item['reason']}")
        if not args.dry_run:
            print(f"  manager history: {report['manager_rows_marked']} image row(s) "
                  f"marked transferred")
            if report.get("emptied"):
                print(f"  emptied directories removed: {', '.join(report['emptied'])}")
        return 0
    finally:
        database.close()


def _cmd_sites(args) -> int:
    """List remote sites, fetch their reports, or record one from a file.

    Two directions, one store. A site can push (``POST /api/v1/sites/{name}/report``)
    when the appliance is reachable from it; when it is not — this appliance's API
    listens on loopback by design — its report is read from a file, either one an
    operator fetched by hand (``--ingest``) or one this command fetches itself
    (``--fetch``, the same thing on a timer). Either way the appliance stores what
    the site said and the age of it.
    """
    import json as _json

    from .sites import SiteFetchError, fetch_sites, record_report

    config = _load(args)
    if args.report_token:
        from .sites import site_report_token

        path = Path(config.api.site_token_file or "")
        try:
            master = path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            print(f"ERROR: no site token to derive from ({path}): {exc}", file=sys.stderr)
            return EXIT_FAILURE
        if not master:
            print(f"ERROR: {path} is empty", file=sys.stderr)
            return EXIT_FAILURE
        print(site_report_token(master, args.report_token))
        return EXIT_OK
    database = Database(config.api.database)
    results: list = []
    jobs: dict = {}
    try:
        if args.ingest:
            path = Path(args.ingest)
            try:
                report = _json.loads(path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError) as exc:
                print(f"ERROR: could not read {path}: {exc}", file=sys.stderr)
                return EXIT_FAILURE
            try:
                name = record_report(database, report)
            except SiteFetchError as exc:
                print(f"ERROR: {exc.message}", file=sys.stderr)
                return EXIT_FAILURE
            if not args.json:
                print(f"Recorded the report from '{name}' ({path})")

        if args.fetch is not None:
            if not config.sites:
                # Not an error: the push direction is the design, and an
                # appliance with no sites configured is the normal case. Said
                # out loud so a timer that can never do anything is visible.
                if not args.json:
                    print(
                        "No sites are configured to fetch from; add a 'sites' "
                        "section to the config to use --fetch."
                    )
            else:
                try:
                    from . import lifecycle  # noqa: PLC0415

                    # A frozen site's report is not fetched: it is kept, not watched.
                    results = fetch_sites(
                        lifecycle.watched(config.sites, database), database, only=(args.fetch or "")
                    )
                except SiteFetchError as exc:
                    print(f"ERROR: {exc.message}", file=sys.stderr)
                    return EXIT_FAILURE
                # The restore desks' scan verdicts ride the same timer.
                if getattr(config, "desks", None):
                    from .desks import fetch_desks  # noqa: PLC0415
                    from .scanwindow import for_desks  # noqa: PLC0415

                    # Decision 5: each desk is told when it may scan, from its sites' windows.
                    try:
                        scans = for_desks(config.desks, database)
                    except Exception as exc:  # noqa: BLE001 - a window not worked out must not stop the fetch
                        print(f"WARNING: desks' scan windows not worked out: {exc}", file=sys.stderr)
                        scans = None
                    for outcome in fetch_desks(config.desks, allowed=database.list_scan_allowlist(), scans=scans):
                        if not args.json:
                            print(f"desk {outcome['desk']}: {'ok' if outcome['ok'] else 'FAILED'} - {outcome['detail']}")
                    # Operators' tunnel keys: each desk gets its list again, so a
                    # rotated key's grace period ends on time and a desk that missed
                    # a change made in the web interface catches up.
                    from .deskaccess import deliver_all  # noqa: PLC0415

                    for outcome in deliver_all(config, database):
                        if not args.json:
                            print(f"desk {outcome['desk']} keys: {'ok' if outcome['ok'] else 'FAILED'} - "
                                  f"{outcome['detail']}")
                if not args.no_jobs:
                    # The timer that runs this is already the appliance's regular
                    # conversation with every site, so the job channel rides it
                    # rather than adding a second timer: re-offer anything that
                    # never arrived, then read back what agents have said. Both
                    # are per-site and neither may fail the fetch, which is about
                    # the site being alive.
                    if getattr(config, "desks", None) and not args.fetch:
                        # G3 phase 2: each scanned site's verdicts to its agent's
                        # retention, when they changed.
                        from .desks import send_scan_lists  # noqa: PLC0415

                        for outcome in send_scan_lists(lifecycle.watched(config.sites, database), database):
                            if not args.json:
                                print(f"verdicts to {outcome['site']}: "
                                      f"{'sent' if outcome['sent'] else 'not sent'} - {outcome['detail']}")
                    jobs = _site_job_round(config, database, only=(args.fetch or ""))

        from .health import sites_state

        state = sites_state(database, configured=set(config.sites), config=config)
        # The fetch results ride in the same object rather than replacing it:
        # every key a consumer of `sites --json` already reads stays where it is.
        if results:
            state = dict(state)
            state["fetch"] = [
                {"site": r.site, "ok": r.ok, "detail": r.detail} for r in results
            ]
        if jobs:
            state = dict(state)
            state["jobs"] = jobs
        if args.json:
            print(_json.dumps(state, indent=2))
            # A failed fetch is a non-zero exit so a timer shows it as failed,
            # which is the only place anything watches this appliance's own work.
            return EXIT_FAILURE if any(not r.ok for r in results) else EXIT_OK

        for result in results:
            if result.ok:
                print(f"Fetched '{result.site}': {result.detail}")
            else:
                print(f"FAILED to fetch '{result.site}': {result.detail}", file=sys.stderr)

        for row in jobs.get("retried", []):
            if row["delivered"]:
                print(f"Re-offered job {row['job'][:8]} to '{row['agent']}': "
                      f"delivered (attempt {row['attempts']})")
            else:
                print(f"NOT delivered job {row['job'][:8]} to '{row['agent']}' "
                      f"(attempt {row['attempts']}): {row['error']}", file=sys.stderr)
        for name, got in (jobs.get("collected") or {}).items():
            # Quiet when there is nothing new: this runs every fifteen minutes
            # from a timer, and a line that always says the same thing is a line
            # nobody reads by the time it matters.
            if got["stored"] or got["progress"]:
                print(f"{name}: {got['stored']} result(s), {got['progress']} progress "
                      f"note(s) recorded")
        for message in jobs.get("errors", []):
            # A warning and not a failure: the fetch is about the site being
            # alive, and a job channel that is broken must not make a live site
            # look dead. It is still said out loud, because a channel that stopped
            # working silently is how jobs sit in a queue forever.
            print(f"WARNING: {message}", file=sys.stderr)

        if not state["sites"]:
            print("No remote site has reported yet.")
            return EXIT_FAILURE if any(not r.ok for r in results) else EXIT_OK
        for site in state["sites"]:
            age = site["last_report_age_seconds"]
            age_text = "unknown" if age < 0 else f"{age}s ago"
            # The state is the first thing on the line, because it is the one
            # answer that decides whether anything else on it matters: an agent
            # that is pending or never-heard-from is not a smaller agent, it is a
            # different situation.
            state_text = site["state"]
            if site["state"] == "pending":
                print(
                    f"{site['name']:<20} {state_text:<9} reporting, but not one of "
                    "this manager's configured sites"
                )
                continue
            if not site["reported"]:
                print(
                    f"{site['name']:<20} {state_text:<9} configured, and it has "
                    "never reported"
                )
                continue
            print(
                f"{site['name']:<20} {state_text:<9} {site['vms']:>3} VM(s) "
                f"{site['runs']:>4} run(s) "
                f"{human_bytes(site['stored_bytes']):>10} stored "
                f"{human_bytes(site['free_bytes']):>10} free   reported {age_text}"
                + ("  STALE" if site["stale"] else "")
                + (f"  ERROR: {site['last_error']}" if site["last_error"] else "")
            )
            kinds = site.get("job_kinds") or []
            print(
                f"{'':<20} {'':<9} accepts: "
                + (", ".join(kinds) if kinds else "undeclared")
                + (f"  protocol {site['protocol_version']}" if site["protocol_version"] > 0 else "")
                + ("  (newer than this manager)" if site["protocol_skewed"] else "")
            )
            print(f"{'':<20} {'':<9} {_site_bootcheck_text(site)}")
            print(f"{'':<20} {'':<9} {_site_schedule_text(site)}")
        return EXIT_FAILURE if any(not r.ok for r in results) else EXIT_OK
    finally:
        database.close()


def _site_schedule_text(site) -> str:
    """One line about whether the site's VMs are being captured on schedule."""
    tally = site.get("schedules") or {}
    if int(tally.get("overdue", -1)) < 0:
        return "schedule: not reported by this site's agent"
    scheduled = int(tally.get("scheduled", 0))
    if not scheduled:
        return f"schedule: none ({int(tally.get('unscheduled', 0))} VM(s) pushed by hand)"
    late = tally.get("vms") or []
    never = [v["name"] for v in late if v.get("never")]
    overdue = [v["name"] for v in late if v.get("overdue")]
    if never or overdue:
        parts = []
        if never:
            parts.append(f"NEVER CAPTURED: {', '.join(never)}")
        if overdue:
            parts.append(f"overdue: {', '.join(overdue)}")
        return f"schedule: {scheduled} VM(s), " + "; ".join(parts)
    return f"schedule: {scheduled} VM(s), all captured on time"


def _site_job_round(config, database, *, only: str = "") -> Dict[str, Any]:
    """Re-offer undelivered jobs, then read back what agents have reported.

    This rides the fetch rather than getting a timer of its own, because the
    fetch is already the appliance's regular conversation with every site, and a
    second timer would be a second thing to keep in step with the first.

    Folding it in is only safe because it cannot fail the fetch. A site's report
    is the evidence that it is alive; a job channel that is missing, refused or
    misconfigured must not make a healthy site look dead, so each half reports its
    own outcome and the worst it can do to the exit status is add a warning.

    Results are read from an agent only once this manager has sent it something.
    An agent that has never been given a job has no channel to have, so asking it
    for results every fifteen minutes would be a warning about nothing — and the
    warnings that matter are the ones nobody has learned to ignore.
    """
    from .dispatch import DispatchError, collect_results, record_results, retry_pending

    from . import lifecycle  # noqa: PLC0415

    wanted = {only} if only else set(config.sites)
    # A frozen site only while its pause (or earlier work) is unsettled.
    serviced, _frozen = lifecycle.round_sites(config.sites, database)
    sites = {name: site for name, site in serviced.items() if name in wanted}
    outcome: Dict[str, Any] = {"retried": [], "collected": {}, "errors": []}

    for row in retry_pending(database, sites):
        outcome["retried"].append(row)
        if not row["delivered"]:
            outcome["errors"].append(
                f"'{row['agent']}': job {row['job'][:8]} is still undelivered: {row['error']}"
            )

    for name in sorted(sites):
        if name not in set(database.dispatch_agents()):
            continue
        site = sites[name]
        try:
            results = collect_results(site)
        except DispatchError as exc:
            outcome["errors"].append(
                f"'{name}': could not read job results: {exc.message}"
            )
            continue
        outcome["collected"][name] = record_results(database, site, results)

    # Each agent's copy of its schedules (TODO P29), so it can capture a slot this
    # manager does not send: here, never in the scheduler's tick, so an agent that
    # cannot be reached never holds up a due capture.
    from .dispatch import send_schedule_copies  # noqa: PLC0415

    try:
        outcome["schedule_copies"] = send_schedule_copies(database, config, sites)
    except Exception as exc:  # noqa: BLE001 - the copy must never fail the round
        outcome["errors"].append(f"schedule copies not sent: {type(exc).__name__}: {exc}")
        outcome["schedule_copies"] = []
    for row in outcome["schedule_copies"]:
        if not row["delivered"]:
            outcome["errors"].append(f"'{row['agent']}': its schedule copy is not delivered yet: {row['error']}")
    return outcome


def _cmd_offsite(args) -> int:
    """Send an offsite copy job, its bucket and certificate filled in from the config."""
    from .dispatch import DispatchError, dispatch
    from .offsite import job_params

    config = _load(args)
    site = (config.sites or {}).get(args.send)
    if site is None:
        print(f"ERROR: no site named '{args.send}' is configured", file=sys.stderr)
        return EXIT_FAILURE
    try:
        database = Database(config.api.database)
        params = job_params(resolve_config_path(args.config), args.send, database)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_FAILURE
    if args.vm:
        params["vm"] = args.vm
    try:
        sent = dispatch(database, site, kind="offsite", vm=args.vm, params=params)
    except DispatchError as exc:
        print(f"ERROR: {exc.message}", file=sys.stderr)
        return EXIT_FAILURE
    finally:
        database.close()
    print(f"Sent an offsite copy job to '{args.send}' as {sent['job']} "
          f"({params['bucket']} at {params['endpoint']}, locked {params['lock_days']} days)")
    return EXIT_OK


def _cmd_dispatch(args) -> int:
    """Send a job to an agent, collect its results, or list what was sent."""
    import json as _json

    from .dispatch import DispatchError, collect_results, dispatch, record_results

    config = _load(args)
    database = Database(config.api.database)
    try:
        if args.collect:
            if not config.sites:
                print("No sites are configured; add a 'sites' section to the config.")
                return EXIT_OK
            counts = {"stored": 0, "repeat": 0, "progress": 0, "stale_progress": 0,
                      "unmatched": 0, "unreadable": 0, "foreign": 0}
            failures = []
            wanted = {args.agent} if args.agent else set(config.sites)
            quiet = bool(getattr(args, "active", False))
            if quiet:
                # Every minute, so only where a job is in the agent's hands and
                # unsettled: its result is what somebody is waiting to see. The
                # 15-minute site round still collects from everyone. A frozen
                # site is left alone, as that round leaves it.
                from . import lifecycle  # noqa: PLC0415
                from .protocol import JOB_CLAIMED, JOB_OFFERED, JOB_RUNNING  # noqa: PLC0415

                serviced, _frozen = lifecycle.round_sites(config.sites, database)
                busy = set(database.agents_with_jobs_in((JOB_OFFERED, JOB_CLAIMED, JOB_RUNNING)))
                wanted = {name for name in wanted if name in busy and name in serviced}
            for name in sorted(wanted):
                site = config.sites.get(name)
                if site is None:
                    print(f"ERROR: no site named '{name}' is configured", file=sys.stderr)
                    return EXIT_FAILURE
                try:
                    results = collect_results(site)
                except DispatchError as exc:
                    failures.append((name, exc.message))
                    print(f"FAILED to collect from '{name}': {exc.message}", file=sys.stderr)
                    continue
                got = record_results(database, site, results)
                for key in counts:
                    counts[key] += got[key]
                if quiet and not (got["stored"] or got["progress"]):
                    continue
                if not args.json:
                    # An explicit `--collect` says something even when there is
                    # nothing new, because the operator asked. Silence here would
                    # be indistinguishable from a failed command.
                    if not (got["stored"] or got["progress"]):
                        print(f"{name}: nothing new"
                              + (f" ({got['repeat']} result(s) already recorded)"
                                 if got["repeat"] else ""))
                    else:
                        print(f"{name}: {got['stored']} result(s) recorded"
                              + (f", {got['progress']} progress" if got.get("progress") else "")
                              + (f", {got['unmatched']} not asked for here" if got["unmatched"] else "")
                              + (f", {got['unreadable']} unreadable" if got["unreadable"] else "")
                              + (f", {got['foreign']} from elsewhere" if got["foreign"] else ""))
            if args.json:
                print(_json.dumps({"collected": counts}, indent=2))
            # Every minute, an agent that cannot be reached would fail the unit
            # every minute; the 15-minute round is the one that reports it.
            return EXIT_FAILURE if failures and not quiet else EXIT_OK

        if args.retry:
            from .dispatch import retry_pending

            from . import lifecycle  # noqa: PLC0415

            wanted = {args.agent} if args.agent else set(config.sites)
            active, _frozen = lifecycle.round_sites(config.sites, database)
            rows = retry_pending(
                database,
                {name: active[name] for name in wanted if name in active},
            )
            if args.json:
                print(_json.dumps({"retried": rows}, indent=2))
                return EXIT_OK
            if not rows:
                print("Nothing is waiting to be re-offered: every job either "
                      "arrived, or has used up its attempts.")
                return EXIT_OK
            failed = False
            for row in rows:
                if row["delivered"]:
                    print(f"Re-offered {row['job'][:12]} to '{row['agent']}' "
                          f"(attempt {row['attempts']}): delivered")
                else:
                    failed = True
                    print(f"NOT delivered {row['job'][:12]} to '{row['agent']}' "
                          f"(attempt {row['attempts']}): {row['error']}", file=sys.stderr)
            return EXIT_FAILURE if failed else EXIT_OK

        if args.kind:
            from .protocol import VM_JOB_KINDS

            # storage and cleanup act on the repository and the datastores, not
            # on a machine: they name no VM, and the protocol refuses one.
            if not args.agent or (args.kind in VM_JOB_KINDS and not args.vm):
                print("ERROR: --kind needs --agent, and --vm for a job about a VM",
                      file=sys.stderr)
                return EXIT_FAILURE
            site = config.sites.get(args.agent)
            if site is None:
                known = ", ".join(sorted(config.sites)) or "none"
                print(f"ERROR: no site named '{args.agent}' (configured: {known})",
                      file=sys.stderr)
                return EXIT_FAILURE
            params = _dispatch_params(args.param)
            try:
                sent = dispatch(database, site, kind=args.kind, vm=args.vm, params=params)
            except DispatchError as exc:
                print(f"ERROR: {exc.message}", file=sys.stderr)
                return EXIT_FAILURE
            if args.json:
                print(_json.dumps(sent, indent=2))
            else:
                print(f"Sent {sent['kind']} of '{sent['vm']}' to '{sent['agent']}' "
                      f"as {sent['job']} (accepted {sent['queued_utc']})")
            return EXIT_OK

        rows = database.list_dispatches(limit=args.limit)
        if args.json:
            print(_json.dumps(rows, indent=2))
            return EXIT_OK
        if not rows:
            print("No job has been dispatched yet.")
            return EXIT_OK
        for row in rows:
            line = (f"{row['id'][:12]}  {row['agent']:<14} {row['kind']:<10} "
                    f"{row['vm']:<20} {row['state']:<9} sent {row['created_utc']}")
            if row.get("evidence"):
                line += f"  {row['evidence'][:60]}"
            elif row.get("error"):
                line += f"  ERROR: {row['error'][:60]}"
            elif row.get("progress"):
                # What a job in flight last said, with when it said it: "running"
                # with no detail is a state that has not moved, and the only way
                # to tell that from work in progress is the age.
                line += f"  {row['progress'][:60]}"
                if row.get("progress_utc"):
                    line += f" (at {row['progress_utc']})"
            print(line)
        return EXIT_OK
    finally:
        database.close()


def _dispatch_params(pairs) -> dict:
    """``--param k=v``, with the obvious types.

    Only the types the parameter sets actually use: a count, a flag, or a word.
    Anything richer would be a parameter whose meaning the agent has to guess.
    """
    params: dict = {}
    for pair in pairs:
        key, _, value = str(pair).partition("=")
        key, value = key.strip(), value.strip()
        if not key:
            continue
        if value.lower() in ("true", "false"):
            params[key] = value.lower() == "true"
        elif value.lstrip("-").isdigit():
            params[key] = int(value)
        else:
            params[key] = value
    return params


def _site_bootcheck_text(site) -> str:
    """One line about whether this site's images are known to boot.

    The three states are genuinely different and are printed as such: no agent
    reporting the fact at all, an image that was checked and did not boot, and
    checks that were never run — the last being the normal state of a young
    deployment rather than a fault.
    """
    checks = site.get("bootchecks") or {}
    failed = int(checks.get("failed", -1))
    if failed < 0:
        return "boot: not reported by this site's agent"
    if failed:
        return f"boot: {failed} FAILED — an image on this site does not boot"
    checked = int(checks.get("checked", 0))
    if not checked:
        return f"boot: never checked ({site['vms']} image(s) stored, none proved to boot)"
    return (
        f"boot: last verdict passed ({checked}/{site['vms']} checked, "
        f"{int(checks.get('unproved_newest', 0))} held image(s) unproved)"
    )


def _cmd_db(args) -> int:
    """Write a consistent copy of the history database (E3's defect).

    A copy of the appliance's own catalogue is only worth taking if it is the
    catalogue: the database is in WAL mode, so `cp vmbackup.db` produces a valid,
    stale file — the failure mode that looks like success.
    """
    import json as json_module

    config = _load(args)
    target = Path(args.snapshot)
    if target.exists() and not args.force:
        print(
            f"{target} is already there; pass --force to replace it",
            file=sys.stderr,
        )
        return EXIT_FAILURE

    database = Database(config.api.database)
    try:
        info = database.snapshot(str(target))
    except OSError as exc:
        print(f"Could not write {target}: {exc}", file=sys.stderr)
        return EXIT_FAILURE
    finally:
        database.close()

    if args.json:
        print(json_module.dumps(info, indent=2))
    else:
        print(f"Wrote {human_bytes(info['bytes'])} to {info['path']}")
        print(
            "A consistent copy, taken while the service was running. "
            "'cp vmbackup.db' would have given a valid but stale file."
        )
    return EXIT_OK


def _cmd_extents(args) -> int:
    """Report, or build, the map of where the data is in each stored image.

    Reading an image should cost its data. On NFSv3 the kernel cannot say where
    the data is, so every reader used to read the apparent size — measured here
    at 1,515 GiB to touch 157 GiB, and 53.7x on the VM whose disk is mostly
    empty. The map is a *cache*: a stale or wrong one is ignored, and a wrong one
    that reaches a digest produces a mismatch and a whole-file re-read, never a
    wrong verdict. So building it is always safe to repeat, and always safe to
    skip.
    """
    import json as json_module

    from . import holes

    config = _load(args)
    log = StreamLogger()
    database = Database(config.api.database)

    try:
        rows = database.list_images_for_rehash(
            getattr(args, "vm", None), include_removed=False
        )
        rows = [row for row in rows if row.get("image")]
        rows.sort(key=lambda row: str(row.get("created_utc") or ""), reverse=True)
        limit = getattr(args, "limit", None)
        if limit:
            rows = rows[:limit]
        # A recorded image whose file is gone is a different problem, reported by
        # `verify`; this command is about what is here.
        live = [Path(str(row["image"])) for row in rows if Path(str(row["image"])).is_file()]

        # Human progress goes to stderr when JSON was asked for, so the document
        # on stdout stays a document and a person watching still sees progress.
        def emit(*parts) -> None:
            # Flushed: a scan of a 100 GiB image is minutes of work, and an
            # operator watching a redirected log must not think it has hung.
            print(*parts, file=sys.stderr if args.json else sys.stdout, flush=True)

        if not getattr(args, "scan", False):
            report = holes.coverage(live, log=log)
            payload = report.as_dict()
            if args.json:
                print(json_module.dumps(payload, indent=2))
            else:
                print(f"Stored images      : {report.images}")
                print(f"With a recorded map: {report.sources.get('recorded', 0)}")
                if report.sources.get("filesystem"):
                    print(
                        f"From the kernel    : {report.sources['filesystem']} "
                        "(this filesystem reports its holes)"
                    )
                print(f"Unmapped           : {payload['missing']}")
                print(f"Apparent size      : {human_bytes(report.apparent_bytes)}")
                if report.mapped:
                    print(
                        f"Data behind them   : {human_bytes(report.data_bytes)} - "
                        "what verification, restore and the boot check have to read"
                    )
                if payload["missing"]:
                    print(
                        "\nRun 'vmbackup extents --scan' to build the missing maps. "
                        "That reads each image once at its apparent size: it is the "
                        "slow pass, and the last one."
                    )
            return EXIT_OK if not payload["missing"] else EXIT_FAILURE

        if getattr(args, "force", False):
            todo = live
        else:
            todo = [image for image in live if holes.read_map(image, log=log) is None]

        emit(f"Scanning {len(todo)} image(s) for their data extents")
        started = time.monotonic()
        records = []
        built = 0
        read_bytes = 0
        for index, image in enumerate(todo, start=1):
            try:
                apparent = image.stat().st_size
            except OSError:
                continue
            reported = [0]
            milestone = 20 * 1024**3

            def progress(done: int, *, image=image, reported=reported, milestone=milestone) -> None:
                # A 100 GiB scan is minutes of silence otherwise.
                if done - reported[0] >= milestone:
                    reported[0] = done
                    emit(f"    ... {human_bytes(done)} of {human_bytes(apparent)} read")

            image_started = time.monotonic()
            runs = holes.scan_runs(image, on_bytes=progress)
            read_bytes += apparent
            written = holes.write_map(image, runs, log=log)
            data = sum(end - start for start, end in runs)
            seconds = time.monotonic() - image_started
            records.append(
                {
                    "image": str(image),
                    "apparent_bytes": apparent,
                    "data_bytes": data,
                    "runs": len(runs),
                    "mapped": written is not None,
                    "seconds": round(seconds, 1),
                }
            )
            if written is None:
                emit(f"  {index}/{len(todo)} {image.name}: could not write the map")
                continue
            built += 1
            emit(
                f"  {index}/{len(todo)} {image.name}: "
                f"{human_bytes(data)} of data in {len(runs)} extent(s), "
                f"from {human_bytes(apparent)} apparent ({seconds:.0f}s)"
            )

        elapsed = (time.monotonic() - started) / 60
        payload = {
            "scanned": len(records),
            "mapped": built,
            "read_bytes": read_bytes,
            "minutes": round(elapsed, 2),
            "images": records,
        }
        if args.json:
            print(json_module.dumps(payload, indent=2))
        else:
            emit()
            emit(
                f"Mapped {built} of {len(records)} image(s); read "
                f"{human_bytes(read_bytes)} to do it, in {elapsed:.1f} minutes."
            )
            emit(
                "From here on, verification, restore and the boot check read the "
                "data rather than the apparent size."
            )
        return EXIT_OK if built == len(records) else EXIT_FAILURE
    except KeyboardInterrupt:
        print("\nAborted. Maps already written are valid; re-run to continue.", file=sys.stderr)
        return EXIT_FAILURE
    finally:
        database.close()


def _cmd_rehash(args) -> int:
    """Recompute stored digests with the extent-aware algorithm.

    Images hashed before that algorithm existed carry a digest over the whole
    apparent size, so verifying one means reading every hole — the better part
    of a minute for a nearly empty 120 GiB disk. Recomputing is cheap because the
    new digest reads only the data.

    This re-establishes the baseline from the bytes on disk *now*. It detects
    nothing: if an image is already corrupt, the corrupt bytes simply become the
    new reference. That is why it asks for confirmation.
    """
    from .db import Database
    from .digest import (
        DIGEST_KIND_CURRENT,
        DIGEST_KIND_FILE,
        DigestError,
        factory_for_kind,
        sparse_digest,
    )

    config = load_config(args.config)
    database = Database(config.api.database)
    rows = database.list_images_for_rehash(args.vm)

    if not rows:
        print("No stored images to re-hash.")
        return EXIT_OK

    pending = [
        row
        for row in rows
        if (row.get("hash_kind") or DIGEST_KIND_FILE) != DIGEST_KIND_CURRENT
    ]

    if not pending:
        print(f"All {len(rows)} stored image(s) already use the {DIGEST_KIND_CURRENT} digest.")
        return EXIT_OK

    print(f"{len(pending)} of {len(rows)} stored image(s) use the older whole-file digest.")
    print("Re-hashing rewrites the recorded reference from the bytes on disk now;")
    print("it cannot detect corruption that is already present.")
    print()

    if args.dry_run:
        for row in pending[:20]:
            print(f"  would re-hash {row['vm']}/{row['disk_key']}: {row['image']}")
        if len(pending) > 20:
            print(f"  ... and {len(pending) - 20} more")
        return EXIT_OK

    if not args.yes:
        try:
            answer = input("Re-hash these images? [y/N] ").strip().lower()
        except EOFError:
            answer = ""
        if answer not in ("y", "yes"):
            print("Aborted.")
            return EXIT_FAILURE

    changed = 0
    missing = 0
    failed = 0

    from . import holes

    mapped = 0
    for row in pending:
        image = Path(row["image"])
        if not image.is_file():
            missing += 1
            print(f"  missing   {image}")
            continue
        # The re-hash reads the image anyway, so it is the moment to record (or
        # correct) the map of where its data is: E21's slow pass, for free.
        collector = holes.RunCollector()
        try:
            new_digest = sparse_digest(
                image,
                factory=factory_for_kind(DIGEST_KIND_CURRENT),
                on_block=collector,
            )
        except DigestError as exc:
            failed += 1
            print(f"  FAILED    {image}: {exc}")
            continue
        if holes.write_map(image, collector.runs, log=StreamLogger()) is not None:
            mapped += 1

        database.update_disk(
            row["job_id"], row["disk_key"], sha256=new_digest, hash_kind=DIGEST_KIND_CURRENT
        )
        changed += 1
        print(f"  re-hashed {row['vm']}/{row['disk_key']} -> {new_digest[:16]}...")

    print()
    print(
        f"Re-hashed {changed} image(s); {missing} missing; {failed} unreadable; "
        f"{mapped} extent map(s) recorded."
    )

    return EXIT_OK if failed == 0 else EXIT_FAILURE


def _cmd_schedules(args) -> int:
    import json as _json

    from .scheduler import describe, next_instant

    config = _load(args)
    database = Database(config.api.database)

    try:
        rows = database.list_schedules()
        if args.json:
            print(_json.dumps(rows, indent=2))
            return EXIT_OK

        if not rows:
            print("No schedules defined")
            return EXIT_OK

        from .schedulemath import agent_chooses_full  # noqa: PLC0415

        print(f"{'VM':<28} {'ENABLED':<8} {'SCHEDULE':<34} NEXT RUN")
        for row in rows:
            agent = str(row.get("agent") or "")
            if agent and agent_chooses_full((database.get_site(agent) or {}).get("hypervisor")):
                row = dict(row, agent_chooses_full=True)
            nxt = next_instant(row, utcnow())
            print(
                f"{row['vm']:<28} "
                f"{('yes' if int(row.get('enabled', 1) or 0) else 'no'):<8} "
                f"{describe(row):<34} "
                f"{nxt.strftime('%Y-%m-%d %H:%M UTC') if nxt else '-'}"
            )
    finally:
        database.close()

    return EXIT_OK


def _cmd_storage(args) -> int:
    """Show or choose where backups are stored.

    The two ways in are the two ways an operator has a share available, and the
    appliance behaves differently for each: it mounts an NFS location itself, and
    for a path it only proves what is already mounted. A
    directory that is merely on the appliance's own disk is refused — that is
    ``storage.repository`` in the config file, which is where a local path
    belongs.
    """
    import json as _json

    from . import storage

    config = _load(args)
    log = StreamLogger()
    database = Database(config.api.database)

    try:
        if args.adopt:
            result = storage.adopt(
                config,
                database,
                dry_run=args.dry_run,
                allow_missing_source=args.allow_missing_source,
                log=log,
            )
            if args.json:
                print(_json.dumps(result, indent=2))
                return EXIT_OK

            if not result["entries"]:
                print(
                    f"Nothing to adopt: every recorded path is already under "
                    f"{result['repository']}"
                )
                return EXIT_OK

            if result.get("dry_run"):
                print(
                    f"{result['ready']} of {result['pending']} recorded path(s) would "
                    f"be re-pointed into {result['repository']}"
                )
                for entry in result["entries"][:20]:
                    print(f"  {entry['kind']:<10} {entry['from']}")
                    print(f"  {'':<10} -> {entry['to']}")
                if len(result["entries"]) > 20:
                    print(f"  ... and {len(result['entries']) - 20} more")
                for entry in result["broken"]:
                    print(
                        f"  NOT COPIED {entry['from']}: "
                        + "; ".join(entry["problems"]),
                        file=sys.stderr,
                    )
                for entry in result["missing_source"]:
                    print(
                        f"  ALREADY GONE {entry['from']} (nothing to move)",
                        file=sys.stderr,
                    )
                if result["broken"]:
                    print(
                        "A dry run changes nothing. Copy the missing files across, "
                        "then adopt for real.",
                        file=sys.stderr,
                    )
                return EXIT_OK

            print(
                f"Adopted {result['adopted']} path(s) into {result['repository']}"
            )
            for column, count in (result.get("counts") or {}).items():
                if count:
                    print(f"  {column}: {count}")
            print(
                "History points at the new repository now. Keep the old copy until "
                "a restore from it has worked, then remove it."
            )
            if result["missing_source"]:
                print(
                    f"{len(result['missing_source'])} recorded path(s) were already "
                    "gone and left alone; they still name the old storage.",
                    file=sys.stderr,
                )
            return EXIT_OK

        if args.clear:
            if storage.clear(config, database, log=log):
                print(f"Storage target cleared; backups go to {config.storage.repository}")
            else:
                print(f"No storage target was set; backups already go to {config.storage.repository}")
            return EXIT_OK

        if args.remount:
            target = storage.active_target(database)
            if target is None:
                print(
                    "No storage target is set, so there is nothing to mount; "
                    f"backups go to {config.storage.repository}",
                    file=sys.stderr,
                )
                return EXIT_FAILURE
            storage.ensure_mounted(config, target, log=log)
            print(f"Mounted {target.source} at {target.mount_point}")
            return EXIT_OK

        chosen = [name for name in ("nfs", "path") if getattr(args, name)]
        if len(chosen) > 1:
            print(
                "Choose one of --nfs or --path: they say where the storage comes "
                "from, and only one can be true.",
                file=sys.stderr,
            )
            return EXIT_FAILURE

        if chosen:
            target = storage.build_target(
                config, mode=chosen[0], uri=args.nfs, path=args.path
            )

            storage.apply_target(config, target, log=log)
            database.set_storage_target(target.as_dict())
            print(
                f"Backups now go to {target.repository} "
                f"({target.source} mounted at {target.mount_point})"
            )
            return EXIT_OK

        state = storage.status(config, database)
        if args.json:
            print(_json.dumps(state, indent=2))
            return EXIT_OK

        print(f"Repository : {state['repository']}")
        if state["target"] is None:
            print("Target     : none — using storage.repository from the config file")
        else:
            print(f"Target     : {state['source']} ({state['mode']})")
            print(f"Mount point: {state['mount_point']}")
            print(f"Mounted by : {'the appliance' if state['appliance_mounted'] else 'you'}")
        print(f"Mounted    : {'yes' if state['mounted'] else 'NO'}")
        print(f"Writable   : {'yes' if state['writable'] else 'NO'}")
        if state["free_bytes"] is not None and state["total_bytes"]:
            percent = 100.0 * state["free_bytes"] / state["total_bytes"]
            print(
                f"Free space : {state['free_bytes'] / 2**30:.1f} GiB of "
                f"{state['total_bytes'] / 2**30:.1f} GiB ({percent:.0f}% free)"
            )
        if state["images_outside"]:
            print(
                f"Elsewhere  : {state['images_outside']} recorded image(s) are not "
                "under this repository; they stay where they were written"
            )
        for problem in state["problems"]:
            print(f"PROBLEM    : {problem}", file=sys.stderr)
    finally:
        database.close()

    return EXIT_OK


def _appliance_restore(args, config) -> int:
    """``appliance --restore``: the manager put back from its own backup."""
    import sys as _sys

    from . import appliance, appliancerestore

    if not args.key_file:
        print("--restore needs --key-file FILE (or - for standard input)", file=_sys.stderr)
        return EXIT_USAGE
    if args.key_file == "-":
        key = _sys.stdin.buffer.read(appliancerestore.MAX_KEY_BYTES + 1)
    else:
        key = Path(args.key_file).read_bytes()
    database = Database(config.api.database)
    try:
        root = appliance.destination_root(config, database, mount=True)
    finally:
        database.close()
    bundle = appliancerestore.find_bundle(root, args.restore)
    result = appliancerestore.restore(
        bundle, key, args.recipient or config.appliance_backup.secrets_recipient,
        config_path=config.path, running=config.version)
    for warning in result["warnings"]:
        print(f"  the bundle noted: {warning}")
    print(f"Restored from {result['bundle']} ({result['created_utc']}).")
    return EXIT_OK


def _cmd_appliance(args) -> int:
    """The appliance's own catalogue, kept beside the images.

    Read-only unless ``--backup`` is given, and looking never mounts anything: a
    run that is about to write is the only one that asks for the share to be
    there.
    """
    import json as _json

    from . import appliance

    config = _load(args)
    if args.restore is not None:
        return _appliance_restore(args, config)
    log = StreamLogger()
    database = Database(config.api.database)
    try:
        if args.backup:
            result = appliance.build_bundle(
                config, database, keep=args.keep, confirm=args.confirm, log=log
            )
            if args.json:
                print(_json.dumps(result.as_dict(), indent=2))
                return EXIT_OK
            print(f"Bundle written to {result.path}")
            print(f"  {result.files} file(s), {result.bytes} bytes")
            for warning in result.warnings:
                print(f"  WARNING: {warning}")
            for path in result.pruned:
                print(f"  removed the oldest bundle: {path}")
            return EXIT_OK

        if args.check or args.list:
            report = appliance.inventory(config, database)
            if args.json:
                print(_json.dumps(report, indent=2))
                return EXIT_OK
            print(f"Destination  : {report['root']}")
            print(f"Appliance    : {report['appliance']}")
            print(f"Verdict      : {report['verdict']}")
            if report["marker_problem"]:
                print(f"Marker       : {report['marker_problem']}")
            if report["entries"]:
                print("Bundles:")
                for item in report["entries"]:
                    print(
                        f"  {item['name']:<30} {item['class']:<16} "
                        f"{item['bytes']:>9} bytes  {item['created_utc'] or 'unknown'}"
                    )
            else:
                print("Bundles      : none")
            for item in report.get("siblings") or []:
                print(f"Sibling series (never touched): {item['name']}")
            for item in report.get("foreign") or []:
                print(f"NOT OURS     : {item['name']}")
            if report["verdict"] == "confirm":
                print("Writing here needs --confirm: the folder holds something not ours.")
            return EXIT_OK

        state = appliance.status(config, database)
        if args.json:
            print(_json.dumps(state, indent=2))
            return EXIT_OK
        print(f"Enabled      : {'yes' if state['enabled'] else 'no'}")
        print(f"Appliance    : {state['appliance']}")
        print(f"Destination  : {state['root']}")
        print(f"Repository   : {state['repository']}")
        if state["target"]:
            print(f"Target       : {state['target'].get('source') or state['target'].get('mode')}")
        print(f"Bundles      : {state['count']} kept (limit {state['keep']})")
        if state["newest"]:
            age = state["newest_age_seconds"] or 0
            print(
                f"Newest       : {state['newest']['name']} "
                f"({age // 3600}h ago, {state['newest']['bytes']} bytes)"
            )
        else:
            print("Newest       : none")
        print(f"Secrets      : {'included' if state['include_secrets'] else 'excluded'}")
        for problem in state["problems"]:
            print(f"  WARNING: {problem}")
        return EXIT_OK
    finally:
        database.close()


def _cmd_logging(args) -> int:
    """Show, or push, the agents' logging (vmbackup.logforward)."""
    import json as json_module

    from . import logforward  # noqa: PLC0415

    config = _load(args)
    database = Database(config.api.database)
    if args.args_for:
        want = logforward.desired(logforward.effective(config, database), args.args_for)
        if not want["managed"]:
            print("unmanaged")
            return EXIT_OK
        print(" ".join(logforward.forward_args(want["forward"])))
        return EXIT_OK
    if args.apply:
        outcomes = logforward.reconcile(config, database, only=args.site or None, force=args.force,
                                        log=(lambda m: None) if args.json else print)
        if args.json:
            print(json_module.dumps(outcomes, indent=2))
        elif not outcomes:
            print("logging: every agent is as its setting says (or none is managed, or a retry is not due)")
        return EXIT_FAILURE if any(not o["ok"] for o in outcomes) else EXIT_OK
    state = logforward.status_payload(config, database)
    if args.site:
        state["agents"] = [a for a in state["agents"] if a["name"] in args.site]
    if args.json:
        print(json_module.dumps(state, indent=2))
        return EXIT_OK
    print(f"managed: {state['managed']} (from {state['source']}); "
          f"default: {logforward.describe(state['default'])}")
    for agent in state["agents"]:
        want = agent["desired"]
        have = (agent["reported"] or {}).get("forward")
        offsite = {True: "off the machine", False: "NOT off the machine", None: "unknown"}[agent["offsite"]]
        print(f"  {agent['name']:16} wants {logforward.describe(want['forward']) if want['managed'] else '(unmanaged)'}; "
              f"has {logforward.describe(have) if agent['reported'] else '(not reported)'}; logs {offsite}")
        if agent["problem"]:
            print(f"  {'':16} {agent['problem']}")
    return EXIT_OK


def _cmd_nas_snapshots(args) -> int:
    """Check every NAS's backup-dataset snapshots now, or read a NAS's certificate to pin."""
    import json as json_module

    from .nassnaps import nas_snapshot_state, run_check  # noqa: PLC0415

    if args.fingerprint:
        from urllib.parse import urlparse  # noqa: PLC0415

        from .tlspin import peer_fingerprint  # noqa: PLC0415

        where = urlparse(args.fingerprint if "://" in args.fingerprint else f"https://{args.fingerprint}")
        print(peer_fingerprint(where.hostname or "", where.port or 443))
        print("Compare it with the certificate the NAS shows under System > Certificates before pinning it.",
              file=sys.stderr)
        return EXIT_OK
    config = _load(args)
    if not config.nas_snapshots.hosts:
        print("nas-snapshots: no NAS configured (nas_snapshots.hosts in the config).", file=sys.stderr)
        return EXIT_FAILURE
    database = Database(config.api.database)
    run_check(config, database)
    state = nas_snapshot_state(config, database)
    if args.json:
        print(json_module.dumps(state, indent=2))
    else:
        for row in state["datasets"]:
            tasks = ", ".join(f"{t['schedule']} keep {t['lifetime']}"
                              + ("" if t["enabled"] else " (disabled)") for t in row["tasks"]) or "no task"
            print(f"  {row['nas']:14} {row['dataset']:34} {row['snapshots']:3} snapshot(s), newest "
                  f"{row['newest_utc'] or '-'}  [{tasks}]  {row['problem'] or 'ok'}")
    return EXIT_FAILURE if state["problems"] or state["unchecked"] else EXIT_OK


def _cmd_journals(args) -> int:
    """Pull and list the machines' journals (vmbackup.journals)."""
    import json as json_module

    from .journals import pull_all  # noqa: PLC0415

    config = _load(args)
    settings = config.journals
    out = Path(settings.dir)
    if args.pull:
        if not (settings.enabled and settings.hosts):
            print("journals: not enabled, or no hosts configured (journals: in the config).", file=sys.stderr)
            return EXIT_FAILURE
        from . import lifecycle  # noqa: PLC0415

        # A frozen site's journal is not pulled; what was kept stays until keep_days.
        database = Database(config.api.database)
        try:
            hosts = lifecycle.watched(settings.hosts, database)
        finally:
            database.close()
        outcomes = pull_all(hosts, settings.key, out, settings.keep_days,
                            log=(lambda m: None) if args.json else print)
        if args.json:
            print(json_module.dumps(outcomes, indent=2))
        return EXIT_FAILURE if any(o["problems"] for o in outcomes) else EXIT_OK
    kept = {}
    for name in sorted(set(settings.hosts) | {p.name for p in out.glob("*") if p.is_dir()}):
        files = sorted(out.glob(f"{name}/*/*.journal.zst"), key=lambda f: f.stat().st_mtime)
        kept[name] = {"files": len(files), "bytes": sum(f.stat().st_size for f in files),
                      "oldest_utc": (datetime.fromtimestamp(files[0].stat().st_mtime, timezone.utc)
                                     .strftime("%Y-%m-%dT%H:%M:%SZ") if files else "")}
    if args.json:
        print(json_module.dumps(kept, indent=2))
        return EXIT_OK
    for name, info in kept.items():
        print(f"  {name:16} {info['files']:5} file(s) {info['bytes'] / 2**20:9.1f} MiB  "
              f"oldest {info['oldest_utc'] or '-'}")
    return EXIT_OK


def _cmd_signatures(args) -> int:
    """ClamAV's signatures for this manager, its desks and agents (vmbackup.signatures)."""
    import json as json_module

    from .signatures import run_round  # noqa: PLC0415

    config = _load(args)
    from . import lifecycle  # noqa: PLC0415

    # The agents' versions come from their last reports; a frozen site gets nothing.
    database = Database(config.api.database)
    try:
        sites = lifecycle.watched(config.sites, database)
        reports = {}
        for row in database.list_sites():
            try:
                reports[str(row.get("name"))] = json_module.loads(row.get("payload") or "{}")
            except ValueError:
                continue
    finally:
        database.close()
    state = run_round(config.desks or {}, sites=sites, reports=reports)
    if args.json:
        print(json_module.dumps(state, indent=2))
    else:
        print(f"freshclam: {'ok' if state['ok'] else 'FAILED'} - {state['detail']}")
        for outcome in state["desks"]:
            print(f"desk {outcome['desk']}: {'ok' if outcome['ok'] else 'FAILED'} - {outcome['detail']}")
        for outcome in state["agents"]:
            print(f"agent {outcome['agent']}: {'ok' if outcome['ok'] else 'FAILED'} - {outcome['detail']}")
    every = state["desks"] + state["agents"]
    return EXIT_OK if state["ok"] and all(o["ok"] for o in every) else EXIT_FAILURE


def _cmd_notify(args) -> int:
    """Test and inspect the notification pipeline.

    This exists because the failure mode that matters is not "a message was not
    sent" but "the appliance believes it is alerting somebody and is not". The
    only way to tell the two apart from outside is to make it send something on
    demand.
    """
    import json as json_module

    from .notify import (
        enqueue_alert,
        enqueue_test,
        flush_outbox,
        notification_state,
        render_digest,
    )

    config = _load(args)
    log = StreamLogger()
    database = Database(config.api.database)

    try:
        state = notification_state(config, database)

        if args.render:
            subject, body, worrying = render_digest(config, database)
            print(f"Subject: {subject}")
            print(f"Would be a problem digest: {'yes' if worrying else 'no'}")
            print()
            print(body)
            return EXIT_OK

        if getattr(args, "render_proof", False):
            from .proof import build, render  # noqa: PLC0415

            subject, body = render(build(config, database))
            print(f"Subject: {subject}\n\n{body}")
            return EXIT_OK

        if getattr(args, "send_proof", False):
            from .notify import enqueue_proof  # noqa: PLC0415

            if not enqueue_proof(config, database, log=log, force=True):
                print("Could not queue the proof report (is notify.smtp on?).", file=sys.stderr)
                return EXIT_FAILURE
            results = flush_outbox(config, database, log=log)
            print(f"sent {results['sent']}, retrying {results['retrying']}, gave up {results['failed']}")
            return EXIT_OK if results["sent"] else EXIT_FAILURE

        if args.list:
            rows = database.recent_notifications(args.limit)
            if args.json:
                print(json_module.dumps(rows, indent=2))
                return EXIT_OK
            if not rows:
                print("No notifications have been created yet.")
                return EXIT_OK
            for row in rows:
                print(
                    f"  {row['created_utc']}  {row['status']:8} {row['transport']:8} "
                    f"{row['event']:16} {row['subject']}"
                )
                if row.get("last_error"):
                    print(f"      error: {row['last_error']}")
            return EXIT_OK

        if args.test:
            if not config.notify.usable():
                print(
                    "Notifications are not enabled, or no transport is configured.",
                    file=sys.stderr,
                )
                print(
                    "Set notify.enabled and enable notify.smtp or notify.webhook "
                    "in the config file.",
                    file=sys.stderr,
                )
                return EXIT_FAILURE

            created = enqueue_test(config, database, log=log)
            if not created:
                print("Could not queue a test message.", file=sys.stderr)
                return EXIT_FAILURE

            results = flush_outbox(config, database, log=log)
            # Report what actually happened rather than what was queued.
            for row in database.recent_notifications(len(created)):
                marker = "PASS" if row["status"] == "sent" else "FAIL"
                print(f"  {marker}  {row['transport']}: {row['status']}")
                if row.get("last_error"):
                    print(f"        {row['last_error']}")

            return EXIT_OK if results["sent"] == len(created) else EXIT_FAILURE

        if args.alert:
            if not config.notify.usable():
                print("Notifications are not enabled, or no transport is configured: "
                      f"nobody is told \"{args.alert}\".", file=sys.stderr)
                return EXIT_FAILURE
            if not enqueue_alert(config, database, args.alert, args.detail):
                print("Could not queue the alert.", file=sys.stderr)
                return EXIT_FAILURE
            results = flush_outbox(config, database, log=log)
            print(f"alert sent {results['sent']}, retrying {results['retrying']}")
            return EXIT_OK

        if args.flush:
            results = flush_outbox(config, database, log=log)
            print(
                f"sent {results['sent']}, retrying {results['retrying']}, "
                f"gave up {results['failed']}"
            )
            return EXIT_OK if not results["failed"] else EXIT_FAILURE

        # No flag: report the state, which is what an operator wants by default.
        if args.json:
            print(json_module.dumps(state, indent=2))
            return EXIT_OK
        print("Notifications")
        print(f"  configured      {state['configured']}")
        print(f"  able to send    {state['enabled']}")
        print(f"  transports      {', '.join(state['transports']) or 'none'}")
        print(f"  sent / pending / failed  {state['sent']} / {state['pending']} / {state['failed']}")
        print(f"  last sent       {state['last_sent_utc'] or 'never'}")
        if state["last_error"]:
            print(f"  last error      {state['last_error']}")
        print(f"  digest          {state['digest']['schedule']}")
        if state["digest"]["enabled"]:
            print(f"  digest due      {state['digest']['next_due_utc']}")
        if not state["enabled"]:
            print()
            print("  Nothing will be sent. Enable a transport in the config file.")
            return EXIT_FAILURE
        return EXIT_OK
    finally:
        database.close()


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------


class _Doctor:
    def __init__(self) -> None:
        self.failures = 0
        self.warnings = 0

    def ok(self, message: str) -> None:
        print(f"  PASS  {message}")

    def warn(self, message: str) -> None:
        self.warnings += 1
        print(f"  WARN  {message}")

    def fail(self, message: str) -> None:
        self.failures += 1
        print(f"  FAIL  {message}")


def _secret_facts(path: Path) -> tuple:
    """Mode and group of a credential file. One place, so a test can state them."""
    stat = path.stat()
    return stat.st_mode & 0o777, stat.st_gid


def _group_name(gid: int) -> str:
    import grp

    try:
        return grp.getgrgid(gid).gr_name
    except KeyError:  # a group removed from /etc/group while its files remain
        return f"gid {gid}"


def _web_tier_group(token: Path):
    """The group the PHP frontend runs as, or None when it is not installed.

    Its own configuration sits beside the token and is installed 0640
    root:<web group>, and the frontend reads that file's neighbour
    (`ApiClient::readToken`) on every request — so the group that owns the web
    configuration is the group that has to be able to read the token.
    """
    try:
        return (token.parent / "web-config.php").stat().st_gid
    except OSError:
        return None


def _doctor_secrets(doctor, config) -> None:
    """Can the users that need the credential files read them?

    Not one mode for every file, which is what the first version of this check
    said (0600 everywhere) and why it warned on every run about a state the
    installer creates on purpose. The vSphere password *is* read by the backend
    as root, so 0600 is right for it. The API token is read directly by the PHP
    frontend as the web group, so `deploy/install.sh` sets 0640
    root:<web group> deliberately — with a comment recording the time this
    check's advice was followed: forcing 0600 silently revoked the frontend's
    access and every page reported "Could not load ... the API token file". A
    warning that fires on the designed state, whose remedy is an outage, is
    worse than no check at all.

    So the question here is who can read it and whether that is who needs it. The
    three states that matter are all reported: world-readable (a real exposure —
    this token can delete every backup), unreadable by the web interface while
    one is installed (the outage above, caught before a user reports it), and
    readable by exactly the group that reads it.
    """
    path = Path(config.vsphere.password_file)
    if not path.exists():
        doctor.fail(f"vSphere password file missing: {path}")
    elif not os.access(path, os.R_OK):
        doctor.fail(f"vSphere password file not readable: {path}")
    else:
        mode, _gid = _secret_facts(path)
        if mode & 0o077:
            doctor.warn(
                f"vSphere password file {path} is group/world accessible "
                f"(mode {mode:o}); the backend reads it as root, so 0600 is enough"
            )
        else:
            doctor.ok(f"vSphere password file is readable and restricted ({path})")

    token = Path(config.api.token_file)
    if not token.exists():
        doctor.fail(f"API token file missing: {token}")
        return
    if not os.access(token, os.R_OK):
        doctor.fail(f"API token file not readable: {token}")
        return

    mode, gid = _secret_facts(token)
    web_gid = _web_tier_group(token)
    group = _group_name(gid)

    if mode & 0o007:
        doctor.fail(
            f"API token file {token} is world-readable (mode {mode:o}): any user "
            "on this appliance could read a token that can delete every backup"
        )
        return
    if web_gid is not None and not (mode & 0o040 and gid == web_gid):
        doctor.fail(
            f"the web interface cannot read {token}: it is mode {mode:o} owned by "
            f"group '{group}', and the web tier runs as group "
            f"'{_group_name(web_gid)}'. Every page will report 'Could not load "
            "the API token file' until the mode is 0640 and the group is the "
            "web group"
        )
        return
    if mode & 0o070:
        if gid == 0:
            doctor.ok(
                f"API token file is root-only in practice (mode {mode:o}, group "
                f"root) ({token})"
            )
        elif web_gid is not None and gid == web_gid:
            if mode & 0o020:
                doctor.warn(
                    f"API token file {token} is group-writable as well as "
                    f"readable (mode {mode:o}, group '{group}'); the web tier only "
                    "needs to read it, so 0640 is the tightest mode that keeps the "
                    "interface working"
                )
            else:
                doctor.ok(
                    f"API token file is readable by group '{group}', the web tier "
                    f"that reads it on every request (mode {mode:o}) ({token})"
                )
        else:
            doctor.warn(
                f"API token file {token} is readable by group '{group}' (mode "
                f"{mode:o}) and no web interface is installed here; if nothing "
                "else needs it as a non-root user, 0600 is tighter"
            )
        return
    doctor.ok(f"API token file is readable and restricted ({token})")


def _doctor_leftovers(doctor, config, database_path: str) -> None:
    """The waste report, and where a build has it the vCenter leftovers."""
    _doctor_waste(doctor, config, str(database_path))
    tools = vcenter.tools()
    if tools is not None:
        tools.doctor_leftovers(doctor, config, database_path)


def _doctor_sites(doctor, config, database_path: str) -> None:
    """What the remote sites last said about themselves, and how long ago.

    Every figure is the site's own report. This appliance cannot see those
    repositories, so the line always carries the age of the report it came from —
    a site's figures without their age would read as if they had just been
    measured here. A site that has gone quiet is the failure worth naming.
    """
    from .health import sites_state

    print("Remote sites")

    database = None
    state = None
    try:
        database = Database(str(database_path))
        state = sites_state(database, configured=set(config.sites), config=config)
    except VmbackupError as exc:
        doctor.warn(f"could not read the site reports: {exc.message}")
        return
    finally:
        if database is not None:
            database.close()

    if not state["sites"]:
        # Not a problem: an appliance with no remote sites is the normal case.
        doctor.ok("no remote site has reported")
    else:
        for site in state["sites"]:
            name = site["name"]

            # The registry first, because an agent that is not admitted or that
            # has never reported has no figures worth reading — and "0 VM(s), 0
            # runs" printed about it would read as an agent that is merely empty
            # rather than one nobody has heard from.
            if site["state"] == "pending":
                doctor.fail(
                    f"'{name}' is reporting but is not one of this manager's "
                    "configured sites; it is given no work until it is added to "
                    "the config (or its credential is revoked, if it should not "
                    "be talking to this appliance at all)"
                )
                continue
            if not site["reported"]:
                doctor.warn(
                    f"'{name}' is configured but has never reported: expected, "
                    "and silent"
                )
                continue

            age = site["last_report_age_seconds"]
            # Two forms, because one sentence reads "reported 2h ago" and the other
            # "has not reported for 2h" — and "for 2h ago" is what one form of them
            # produced until this was read on a live report.
            if age < 0:
                ago = duration = "unknown"
            elif age < 3600:
                ago, duration = "just now", "under an hour"
            elif age < 48 * 3600:
                ago, duration = f"{age // 3600}h ago", f"{age // 3600}h"
            else:
                ago, duration = f"{age // 86400}d ago", f"{age // 86400}d"
            summary = (
                f"{site['vms']} VM(s), {site['runs']} run(s), "
                f"{human_bytes(site['stored_bytes'])} stored, "
                f"{human_bytes(site['free_bytes'])} free at the site"
            )
            if site["last_error"]:
                doctor.fail(f"'{name}' last reported an error: {site['last_error']}")
            elif site["stale"]:
                doctor.warn(
                    f"'{name}' has not reported for {duration} (stale after "
                    f"{state['stale_after_seconds'] // 3600}h): {summary}"
                )
            else:
                doctor.ok(f"'{name}' reported {ago}: {summary}")

            # What the agent says it is and what it will accept, kept apart from
            # the figures above because these are claims about the *agent* — and a
            # claim is exactly as good as the credential that carried it, which is
            # why an agent this manager did not configure is refused above.
            kinds = site.get("job_kinds") or []
            if site["protocol_skewed"]:
                doctor.warn(f"'{name}' {site['protocol_note']}")
            if kinds:
                doctor.ok(f"'{name}' accepts these jobs: {', '.join(kinds)}")
            else:
                # Not a fault: an agent older than the capability block declares
                # nothing, and unknown is not the same as unable.
                doctor.ok(
                    f"'{name}' declares no job kinds, so what it accepts is "
                    "unknown rather than nothing"
                )
            if site.get("unknown_job_kinds"):
                doctor.warn(
                    f"'{name}' names job kind(s) this manager has no vocabulary "
                    f"for: {', '.join(site['unknown_job_kinds'])}"
                )

            # The site's boot checks, said separately from its figures: storing an
            # image and proving it boots are different claims, and only the site can
            # make the second one. A failed check is a fault; never having run one is
            # the normal state on a young deployment and is stated, not alarmed.
            checks = site.get("bootchecks") or {}
            failed_checks = int(checks.get("failed", -1))
            checked = int(checks.get("checked", -1))
            vms = int(site.get("vms") or 0)
            if failed_checks > 0:
                doctor.fail(
                    f"'{site['name']}' has {failed_checks} image(s) that were checked "
                    "and did not boot"
                )
            elif checked > 0:
                unproved = int(checks.get("unproved_newest", 0))
                doctor.ok(
                    f"'{site['name']}' boot checks pass: {checked - unproved} of {vms} "
                    f"image(s) proved to boot"
                    + (f" ({unproved} captured since the last check)" if unproved else "")
                )
            elif checked == 0:
                doctor.ok(
                    f"'{site['name']}' has no boot check recorded: nothing there has "
                    "been proved to boot"
                )
            else:
                doctor.ok(
                    f"'{site['name']}' does not report boot checks (its agent predates "
                    "them), so whether its images boot is unknown"
                )

            # The site's capture schedule, which is the difference between "this
            # site has images" and "this site is protecting its VMs". Named per
            # VM: a count would send an operator into the site's own logs to find
            # out which one.
            tally = site.get("schedules") or {}
            overdue = int(tally.get("overdue", -1))
            never = int(tally.get("never", -1))
            if overdue < 0:
                doctor.ok(
                    f"'{site['name']}' does not report a capture schedule (its agent "
                    "predates one), so whether its VMs are protected is unknown"
                )
            else:
                scheduled = int(tally.get("scheduled", 0))
                late = tally.get("vms") or []
                failed = int(tally.get("failed_attempts", 0))
                if never:
                    names = ", ".join(v["name"] for v in late if v.get("never"))
                    doctor.fail(
                        f"'{site['name']}' has {never} scheduled VM(s) with no capture "
                        f"at all: {names}"
                    )
                if overdue:
                    names = ", ".join(v["name"] for v in late if v.get("overdue"))
                    doctor.warn(
                        f"'{site['name']}' has {overdue} VM(s) past their schedule: {names}"
                    )
                if failed:
                    doctor.warn(
                        f"'{site['name']}' has {failed} VM(s) whose last push failed"
                    )
                if not (never or overdue or failed):
                    doctor.ok(
                        f"'{site['name']}' schedules {scheduled} VM(s) and all are "
                        "being captured on time"
                    )

    # The keys this appliance reads those reports with, checked whether or not a
    # report has arrived yet — a configured site whose key is missing is a
    # configuration that lies about what the appliance does. Root-only for the
    # same reason the API token is: a private key another account can read is an
    # account that can fetch as root.
    for name, site in sorted(config.sites.items()):
        key = Path(site.id_file)
        if not key.exists():
            doctor.fail(
                f"'{name}' is configured but its fetch key is missing: {key}"
            )
            continue
        mode, _gid = _secret_facts(key)
        if mode & 0o077:
            doctor.fail(
                f"the fetch key for '{name}' is readable beyond root "
                f"(mode {mode:o}): {key}"
            )
        else:
            doctor.ok(f"fetch key for '{name}' is root-only (mode {mode:o})")


def _doctor_staging(doctor, config, database_path: str) -> None:
    """Report rebuilt images a killed boot check left on the appliance.

    A check removes its own scaffolding in a `finally`, so this is empty after
    every check that got to finish — but a check killed with SIGKILL, or by the
    power going off, never reaches it. Measured live: one killed check had left
    120 GiB apparent / 5.2 GiB on disk under the staging root, which is also the
    filesystem a backup refuses to fill. Nothing reported it, and a directory
    nobody reports is a directory nobody deletes until something refuses to
    start.

    The next check for the same VM removes it before it writes anything (see
    `bootcheck.run_bootcheck`), so this is not an alarm about space that is lost
    forever — it is a number that was previously invisible.

    It reads the *configured* `config.storage.staging`, not the storage target's,
    because a boot check stages beside the appliance on purpose: a check rebuilds
    images to write them to a datastore, exactly as a restore does, and both stage
    locally (`jobs._run_bootcheck` says so where it chooses). On this appliance
    the two paths differ — the Storage section above reports the engine's, which
    is the target's — so reading the wrong one would report an empty directory and
    call it clean.
    """
    from .util import safe_slug

    print("Rebuilt images from boot checks")

    root = Path(str(config.storage.staging)) / "bootcheck"
    if not root.is_dir():
        doctor.ok("nothing staged")
        return

    database = None
    running: set = set()
    try:
        database = Database(str(database_path))
        running = {
            safe_slug(str(row.get("vm") or ""))
            for row in database.latest_bootchecks()
            if row.get("status") == "running"
        }
    except Exception as exc:  # noqa: BLE001 - reported, and never fatal
        doctor.warn(f"could not read which boot checks are running: {exc}")
    finally:
        if database is not None:
            database.close()

    stale = []
    for child in sorted(root.iterdir()):
        # A check in flight owns its directory and is writing into it right now.
        if not child.is_dir() or child.name in running:
            continue
        on_disk = 0
        apparent = 0
        for path in child.rglob("*"):
            try:
                stat = path.stat()
            except OSError:  # pragma: no cover - a file removed mid-walk
                continue
            apparent += stat.st_size
            on_disk += stat.st_blocks * 512
        stale.append((child, on_disk, apparent))

    if not stale:
        doctor.ok("no rebuilt images were left behind")
        return

    for path, on_disk, apparent in stale:
        doctor.warn(
            f"{path} holds {human_bytes(on_disk)} on disk "
            f"({human_bytes(apparent)} apparent) from a boot check that did not "
            "finish; the next check for that VM removes it, or delete the "
            "directory by hand"
        )


def _doctor_waste(doctor, config, database_path: str) -> None:
    """Report bytes the repository holds that buy nothing.

    Two kinds, and they are different questions: images a failed run left behind
    (some of them load-bearing, because a later backup can chain onto an image
    whose own run failed afterwards), and content stored twice because retention
    keeps two chains that each begin with a full. Both are local reads — a query
    and a stat per image — so this costs nothing and never touches vSphere.
    """
    from . import waste as waste_module

    print("Space held in the repository")

    database = None
    held = None
    try:
        database = Database(str(database_path))
        held = waste_module.report(database)
        waste_module.summary(held)  # cheap, and it is what a broken query breaks
    except VmbackupError as exc:
        doctor.warn(f"could not work out what the repository is holding: {exc.message}")
        held = None
    finally:
        if database is not None:
            database.close()

    if held is None:
        return

    duplicates = held["duplicates"]
    failures = held["failed_runs"]
    if not duplicates["groups"] and not failures["jobs"]:
        doctor.ok("nothing held that is not doing work")

    for group in duplicates["groups"]:
        doctor.warn(
            f"'{group['vm']}' disk {group['disk_key']} is stored "
            f"{len(group['images'])} times with the same content: "
            f"{human_bytes(group['wasted_bytes'])} is a second copy. Retention "
            "keeps two chains and every chain starts with a full, so an unchanged "
            "VM stores it again each cycle"
        )
    for run in failures["jobs"]:
        if run["removable"]:
            doctor.warn(
                f"failed run {run['job_id'][:8]} ('{run['vm']}') is holding "
                f"{human_bytes(run['stored_bytes'])} that nothing depends on; "
                f"remove it with 'vmbackup delete --job {run['job_id']}'"
            )
        else:
            doctor.ok(
                f"failed run {run['job_id'][:8]} ('{run['vm']}') is holding "
                f"{human_bytes(run['stored_bytes'])}, and {run['dependents']} later "
                "image(s) build on it, so it is doing work rather than waiting to "
                "be tidied"
            )


def _read_text_arg(name: str) -> str:
    return sys.stdin.read() if name == "-" else Path(name).read_text(encoding="utf-8")


def _cmd_support_case(args) -> int:
    """Support cases (P32, vmbackup.supportcases)."""
    from . import supportbundle, supportcases  # noqa: PLC0415

    store = Path(supportbundle.STORE)
    step = args.case_step
    try:
        if step == "list":
            cases = supportcases.list_cases(store)
            if not cases:
                print("No support cases.")
            for case in cases:
                state = f"closed {case['closed_utc']}" if case.get("closed_utc") else "open"
                print(f"  {case['number']:<14} {state:<28} {len(case['bundles'])} bundle(s), "
                      f"{len(case['replies'])} reply(ies), {case['names']} name(s)  {case.get('title', '')}")
            return EXIT_OK
        if step == "open":
            case = supportcases.open_case(store, args.number, args.title)
            print(f"Opened support case {case['number']}. Prepare its bundle with:")
            print(f"  vmbackup support-case prepare {case['number']}")
            return EXIT_OK
        if step == "show":
            case = supportcases.read_case(store, args.number)
            print(f"Support case {case['number']}: {case.get('title') or '(no title)'}")
            print(f"  opened {case['opened_utc']}" + (f", closed {case['closed_utc']}" if case.get("closed_utc") else ""))
            print(f"  names key: {case['names']} name(s), kept on this manager until the case is deleted")
            for bundle_id in case["bundles"]:
                print(f"  bundle {bundle_id}  ({store / bundle_id})")
            for reply in case["replies"]:
                print(f"  reply {reply['id']}  {reply['received_utc']}  {reply['bytes']} bytes  "
                      f"(vmbackup support-case read {case['number']} {reply['id']})")
            return EXIT_OK
        if step == "prepare":
            config = _load(args)
            database = Database(config.api.database)
            try:
                files, redactor, problems = supportbundle.collect(
                    config, database, days=max(1, min(14, args.days)),
                    seed=supportcases.case_key(store, args.number), problem=args.problem,
                    learning=bool(args.learning_ok))
            finally:
                database.close()
            bundle_id = supportbundle.store_prepare(store, files, redactor)
            supportcases.add_bundle(store, args.number, bundle_id)
            for problem in problems:
                print(f"  not collected: {redactor.text(problem)}")
            print(f"Prepared {store / bundle_id} for case {args.number}, in the case's names. Read it, then:")
            print(f"  vmbackup support-bundle package {store / bundle_id}")
            return EXIT_OK
        if step == "reply":
            entry = supportcases.add_reply(store, args.number, _read_text_arg(args.file),
                                           source="file" if args.file != "-" else "stdin")
            args.reply, args.received = entry["id"], False
            step = "read"
        if step == "read":
            shown = supportcases.read_reply(store, args.number, args.reply)
            print(shown["received"] if args.received else shown["translated"], end="")
            if not (shown["received"] if args.received else shown["translated"]).endswith("\n"):
                print()
            if shown["unknown"] and not args.received:
                print(f"\n(not in this case's key, left as written: {', '.join(shown['unknown'])})")
            return EXIT_OK
        if step == "write":
            out = supportcases.outgoing(store, args.number, _read_text_arg(args.file), _load(args))
            print(out["text"], end="" if out["text"].endswith("\n") else "\n")
            return EXIT_OK
        if step == "add-key":
            added = supportcases.add_key(store, args.number, _read_text_arg(args.file), label=args.label)
            print(f"Kept {added['names']} name(s) from {added['label']} with case {added['number']}: replies "
                  "naming its placeholders now read back (both names shown where they differ).")
            return EXIT_OK
        if step == "close":
            case = supportcases.close_case(store, args.number, reopen=args.reopen)
            print(f"Support case {case['number']} is " + ("open again." if args.reopen else "closed."))
            return EXIT_OK
        if step == "delete":
            case = supportcases.read_case(store, args.number)
            if not args.yes:
                answer = input(f"Delete case {case['number']}, its names key, {len(case['bundles'])} bundle(s) and "
                               f"{len(case['replies'])} reply(ies)? [y/N] ").strip().lower()
                if answer not in ("y", "yes"):
                    print("Nothing deleted.")
                    return EXIT_OK
            gone = supportcases.delete_case(store, args.number)
            print(f"Deleted support case {gone['number']}: its names key, {gone['bundles']} bundle(s) and "
                  f"{gone['replies']} reply(ies).")
            return EXIT_OK
    except (supportcases.CaseError, supportbundle.StoreError, supportbundle.BundleLeak, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_FAILURE
    return EXIT_FAILURE


def _cmd_support_bundle(args) -> int:
    """Prepare a support bundle as a folder to review, or package a reviewed one
    (vmbackup.supportbundle)."""
    from . import supportbundle  # noqa: PLC0415

    config = _load(args)
    if args.support_step == "package":
        folder = Path(args.folder)
        try:
            bundle, changes = supportbundle.package(folder, config, out=Path(args.out) if args.out else None,
                                                    sealed=not args.no_seal)
        except (supportbundle.BundleLeak, FileNotFoundError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return EXIT_FAILURE
        print(f"Wrote {bundle} ({bundle.stat().st_size / 2**20:.1f} MiB"
              + (", sealed: only Bootfact support can open it)." if bundle.name.endswith(".p7m")
                 else ", not sealed: anyone who gets the file can read it)."))
        for what in ("removed", "edited", "added"):
            if changes[what]:
                print(f"  you {what}: {', '.join(changes[what])}")
        print("Send this file to support - not the names key.")
        for line in supportbundle.key_handover(supportbundle.key_file(folder)):
            print(line)
        return EXIT_OK

    database = Database(config.api.database)
    try:
        files, redactor, problems = supportbundle.collect(
            config, database, days=max(1, min(14, int(args.days))), keep_names=bool(args.keep_names),
            problem=args.problem, learning=bool(args.learning_ok))
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_FAILURE
    finally:
        database.close()
    folder = Path(args.out) if args.out else Path.cwd() / supportbundle.default_name()
    try:
        folder, key = supportbundle.prepare(files, redactor, folder)
    except (supportbundle.BundleLeak, FileExistsError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_FAILURE
    print(f"Prepared {folder} ({len(files)} files, plain text).")
    if key is not None:
        print(f"Names were replaced; the key to them is {key} (not in the folder, never sent). It stays: "
              "it reads support's answers back in your names.")
    for problem in problems:
        print(f"  not collected: {problem}")
    if not args.problem.strip():
        print("  no problem given: say what went wrong with --problem, or in notes.txt in the folder")
    print("Look through the folder; delete or edit anything you would rather not send. Then:")
    print(f"  vmbackup support-bundle package {folder}")
    return EXIT_OK


def _cmd_doctor(args) -> int:
    doctor = _Doctor()

    print("Configuration")
    try:
        config = load_config(args.config)
        doctor.ok(f"Loaded {config.path}")
    except VmbackupError as exc:
        doctor.fail(exc.message)
        _doctor_summary(doctor)
        return EXIT_FAILURE

    _doctor_secrets(doctor, config)
    vcenter_tools = vcenter.tools()

    print("Tools")
    for tool, required in (("nbdkit", True), ("qemu-img", True)):
        path = shutil.which(tool)
        if path:
            doctor.ok(f"{tool} found at {path}")
        elif required:
            doctor.fail(f"{tool} not found in PATH")
        else:
            doctor.warn(f"{tool} not found in PATH")

    if config.nbd.mode == "kernel":
        qemu_nbd = shutil.which("qemu-nbd")
        if qemu_nbd:
            doctor.ok(f"qemu-nbd found at {qemu_nbd}")
        else:
            doctor.fail("nbd.mode is 'kernel' but qemu-nbd was not found")

        device = Path(config.nbd.device)
        if device.exists():
            doctor.ok(f"NBD device present: {device}")
        else:
            doctor.fail(
                f"nbd.mode is 'kernel' but {device} does not exist; "
                "switch to nbd.mode: userspace"
            )
    else:
        doctor.ok(
            "nbd.mode is 'userspace': no kernel NBD module or /dev/nbdN device is required"
        )

    if vcenter_tools is not None:
        vcenter_tools.doctor_vddk(doctor, config)


    print("History")
    # The database path is the one setting whose mistake is silent: point it at
    # a new file and the appliance starts cleanly with no history at all. So
    # doctor reports the path it actually resolved, and how much is in it.
    database_path = Path(config.api.database)
    if not database_path.parent.is_dir():
        doctor.fail(
            f"history directory does not exist: {database_path.parent} "
            "(the installer creates it; a missing one usually means the path is wrong)"
        )
    elif not database_path.exists():
        doctor.warn(
            f"history database does not exist yet: {database_path} "
            "(it will be created empty on first start)"
        )
    else:
        try:
            database = Database(str(database_path))
            try:
                jobs = len(database.list_jobs(limit=100000))
            finally:
                database.close()
            doctor.ok(
                f"history database: {database_path} ({jobs} job(s) recorded)"
            )
            if jobs == 0:
                doctor.warn(
                    "the history database holds no jobs at all; if this appliance "
                    "has taken backups, api.database is pointing somewhere else"
                )
        except VmbackupError as exc:
            doctor.fail(f"history database unusable: {exc.message}")

    print("Integrity scrub")
    # Whether the repository is being checked on a schedule. This is the
    # section an operator looks at to answer "is anything verifying my backups,
    # and did it last pass?".
    if not config.scrub.enabled:
        doctor.warn(
            "scheduled integrity verification is switched off (scrub.enabled: false); "
            "the repository is only checked when somebody runs 'vmbackup verify'"
        )
    else:
        doctor.ok(f"scheduled: {describe_scrub(config.scrub)}")

    try:
        scrub_database = Database(str(database_path))
        try:
            state = scrub_state(config, scrub_database)
        finally:
            scrub_database.close()
    except VmbackupError as exc:
        doctor.fail(f"integrity scrub state unavailable: {exc.message}")
    else:
        status = state["status"]
        if status == SCRUB_STATUS_NEVER:
            if state["images_to_verify"]:
                doctor.warn(
                    f"no integrity scrub has ever run, and {state['images_to_verify']} "
                    "image(s) are waiting to be checked"
                )
            else:
                doctor.ok("no integrity scrub has run yet, and nothing is stored to check")
        else:
            age = state.get("last_age_seconds")
            when = f"{age // 3600}h ago" if age is not None else "unknown"
            if status == SCRUB_STATUS_OK:
                doctor.ok(
                    f"last scrub passed: {state['checked']} image(s) checked ({when})"
                )
            elif status == SCRUB_STATUS_PROBLEMS:
                doctor.fail(
                    f"last scrub found {state['problems']} bad image(s) ({when}); "
                    "run 'vmbackup verify' for the detail"
                )
            elif status == SCRUB_STATUS_FAILED:
                doctor.fail(
                    f"last scrub did not finish ({when}): {state.get('error') or 'no reason recorded'}"
                )
            elif status == SCRUB_STATUS_RUNNING:
                doctor.ok(f"a scrub is running now ({state['checked']} checked so far)")

            if state["overdue"]:
                doctor.fail(
                    "the integrity scrub is overdue: it should have run by "
                    f"{state['next_due_utc']}. Check that the API service is running."
                )

    _doctor_monitoring(doctor, config)

    print("Reading stored images")
    # How much of each image has to be read to verify, restore or boot-check
    # it. On this share the kernel cannot report holes, so an unmapped image costs
    # its *apparent* size — 1,515 GiB of reads to touch 157 GiB, measured. This is
    # the number that decides whether the nightly sweep still fits in a night.
    extent_database = None
    try:
        extent_database = Database(str(database_path))
        from . import holes as holes_module

        rows = [
            row
            for row in extent_database.list_images_for_rehash(None, include_removed=False)
            if row.get("image") and Path(str(row["image"])).is_file()
        ]
        images = [Path(str(row["image"])) for row in rows]
        report = holes_module.coverage(images, log=NullLogger())
        if not report.images:
            doctor.ok("no stored images to read")
        elif report.mapped == report.images:
            doctor.ok(
                f"all {report.images} stored image(s) have a data map: "
                f"{human_bytes(report.data_bytes)} of data behind "
                f"{human_bytes(report.apparent_bytes)} of apparent size"
            )
        else:
            missing = report.images - report.mapped
            doctor.warn(
                f"{missing} of {report.images} stored image(s) have no data map, "
                "so reading them costs their apparent size "
                f"({human_bytes(report.apparent_bytes - report.data_bytes)} of "
                "holes). Build the missing maps with 'vmbackup extents --scan'"
            )
    except VmbackupError as exc:
        doctor.warn(f"could not check the stored image maps: {exc.message}")
    finally:
        if extent_database is not None:
            extent_database.close()

    _doctor_leftovers(doctor, config, str(database_path))

    _doctor_staging(doctor, config, str(database_path))

    _doctor_sites(doctor, config, str(database_path))

    if vcenter_tools is not None:
        vcenter_tools.doctor_snapshots(doctor, config, database_path)


    print("Boot verification")
    # Integrity verification proves the bytes are the bytes; it cannot say
    # the machine comes up. This reports whether anybody has ever asked, which is
    # the honest form of the question — a check that has never run is not a pass.
    if not (config.bootcheck.datastore or "").strip() and not vcenter.available():
        # Nothing to set up: the boot check is the old engine's, and an agent
        # checks its own backups.
        doctor.ok("boot checks run on the agents; this build has none of its own")
    elif not (config.bootcheck.datastore or "").strip():
        doctor.warn(
            "no scratch datastore is configured, so backups cannot be "
            "boot-checked; set bootcheck.datastore (a datastore with room for a "
            "full copy, never the one the original runs from)"
        )
    else:
        bootcheck_database = None
        try:
            bootcheck_database = Database(str(database_path))
            from .vcenter import (  # noqa: PLC0415
                CANCELLED,
                FAILED,
                INCONCLUSIVE,
                PASSED,
                bootcheck_state,
            )

            checks = bootcheck_state(config, bootcheck_database)
        except VmbackupError as exc:
            doctor.fail(f"boot check state unavailable: {exc.message}")
            checks = None
        finally:
            if bootcheck_database is not None:
                bootcheck_database.close()

        if checks is not None:
            doctor.ok(
                f"scratch datastore [{checks['datastore']}], waiting up to "
                f"{checks['timeout_seconds']}s for the guest"
            )
            if not checks["checked"]:
                doctor.warn(
                    "no VM has ever been boot-checked, so it is not known that "
                    "any backup boots. Start with a machine whose guest runs "
                    "VMware Tools ('vmbackup bootcheck <vm>')"
                )
            else:
                for row in checks["vms"]:
                    label = f"'{row['name']}'"
                    if row["status"] == FAILED:
                        doctor.fail(
                            f"{label} was boot-checked and did not come up: "
                            f"{row['error'] or row['evidence']}"
                        )
                    elif row["status"] == INCONCLUSIVE:
                        doctor.warn(
                            f"{label} powered on but nothing inside answered "
                            f"({row['evidence']}); install VMware Tools in the "
                            "guest to make this check able to tell a boot from a "
                            "hang"
                        )
                    elif row["status"] == PASSED:
                        age = int(row["age_seconds"] or 0)
                        when = (
                            "just now"
                            if age < 3600
                            else f"{age // 3600}h ago"
                        )
                        doctor.ok(
                            f"{label} booted successfully {when} ({row['evidence']})"
                        )
                    elif row["status"] == CANCELLED:
                        doctor.warn(
                            f"the boot check of {label} did not finish "
                            f"({row['error'] or 'no reason recorded'}), so nothing "
                            "was proved; run it again"
                        )
                    if row["kept_vm"]:
                        doctor.warn(
                            f"{label} left the throwaway VM '{row['kept_vm']}' "
                            "powered off for inspection; delete it when finished"
                        )

    print("Appliance backup")
    # The images surviving a dead appliance is only half a backup. Without
    # the catalogue nothing knows what they are, so "is this switched on?" is a
    # question worth answering out loud rather than leaving to be noticed.
    from . import appliance as appliance_module

    if not config.appliance_backup.enabled:
        doctor.warn(
            "the appliance does not back up its own history and configuration; "
            "if it dies the images survive and nothing knows what they are"
        )
    else:
        appliance_database = None
        try:
            appliance_database = Database(config.api.database)
            state = appliance_module.status(config, appliance_database)
            live = appliance_module.monitor_state(config, appliance_database)
        except VmbackupError as exc:
            doctor.fail(f"appliance backup state unavailable: {exc.message}")
            state = None
            live = None
        finally:
            if appliance_database is not None:
                appliance_database.close()

        if state is not None and live is not None:
            doctor.ok(f"scheduled: {appliance_module.describe_schedule(config)}")
            if state["count"] == 0:
                doctor.fail("no appliance bundle exists yet")
            else:
                age = (state["newest_age_seconds"] or 0) // 3600
                doctor.ok(
                    f"{state['count']} bundle(s) kept, newest {age}h old, "
                    f"{state['bytes']} bytes"
                )
            if live["failed"]:
                doctor.warn(
                    "the last appliance backup failed; run `vmbackup appliance` "
                    "to see why"
                )
            if live["overdue"]:
                doctor.fail(
                    "the appliance backup is overdue: it should have run by "
                    f"{live['next_due_utc']}. Check that the API service is running."
                )
            for problem in live["problems"]:
                doctor.warn(f"appliance backup: {problem}")

    print("Notifications")
    # The question this section answers is not "is the feature on?" but "if
    # something breaks tonight, will anybody find out?".
    if not config.notify.enabled:
        doctor.warn(
            "failure notifications are switched off (notify.enabled: false); a "
            "failed backup is visible only in the UI and to monitoring"
        )
    elif not config.notify.usable():
        doctor.fail(
            "notify.enabled is true but no transport is enabled, so nothing can "
            "be sent; enable notify.smtp or notify.webhook"
        )
    else:
        doctor.ok(
            f"transports: {', '.join(config.notify.transports())}"
            + ("" if config.notify.on_failure else " (job failures are NOT notified)")
        )
        if not config.notify.on_failure:
            doctor.warn("notify.on_failure is false: job failures will not be sent")

        try:
            notify_database = Database(str(database_path))
            try:
                state = notification_state(config, notify_database)
            finally:
                notify_database.close()
        except VmbackupError as exc:
            doctor.fail(f"notification state unavailable: {exc.message}")
        else:
            if state["failed"]:
                doctor.fail(
                    f"{state['failed']} notification(s) could not be delivered: "
                    f"{state['last_error'] or 'no reason recorded'}"
                )
            elif state["pending"]:
                doctor.warn(
                    f"{state['pending']} notification(s) are waiting to be delivered"
                )
            else:
                doctor.ok(
                    "no undelivered notifications"
                    + (
                        f" (last sent {state['last_sent_utc']})"
                        if state["last_sent_utc"]
                        else " (nothing has been sent yet)"
                    )
                )

            digest = state["digest"]
            if digest["enabled"]:
                doctor.ok(
                    f"daily digest scheduled: {digest['schedule']}"
                    + (" (only when there are problems)" if digest["only_when_problems"] else "")
                )
            elif config.notify.digest.enabled:
                doctor.fail(
                    "notify.digest.enabled is true but the digest has nowhere to go"
                )
            else:
                doctor.warn(
                    "the daily digest is off, so a quiet appliance and a dead one "
                    "look the same from the outside"
                )

    print("Storage")
    # Where the backups actually go: the chosen storage target when there is one,
    # and the configured repository otherwise. Checking only the config would let
    # doctor pass while every backup failed on a share that is no longer mounted.
    from . import storage

    state = None
    try:
        database = Database(config.api.database)
        try:
            state = storage.status(config, database)
        finally:
            database.close()
    except VmbackupError as exc:
        doctor.warn(f"could not read the storage target: {exc.message}")

    # Staging is reported as the engine resolves it, not as the config spells it:
    # with a target chosen it sits beside the repository on the share, so the move
    # into the repository stays a rename instead of a second copy. A directory
    # that is not there yet is not a failure — the engine creates it on first use.
    staging = Path(state["staging"]) if state else Path(config.storage.staging)
    if staging.is_dir() and os.access(staging, os.W_OK):
        usage = shutil.disk_usage(staging)
        doctor.ok(
            f"staging writable: {staging} ({usage.free // (1024 ** 3)} GiB free)"
        )
    elif not staging.exists() and staging.parent.is_dir() and os.access(
        staging.parent, os.W_OK
    ):
        usage = shutil.disk_usage(staging.parent)
        doctor.ok(
            f"staging will be created on first use: {staging} "
            f"({usage.free // (1024 ** 3)} GiB free)"
        )
    elif staging.is_dir():
        doctor.fail(f"staging is not writable: {staging}")
    else:
        doctor.fail(f"staging does not exist: {staging}")

    if state is None:
        repository = Path(config.storage.repository)
        if repository.is_dir() and os.access(repository, os.W_OK):
            doctor.ok(f"repository writable: {repository}")
        else:
            doctor.fail(f"repository is not usable: {repository}")
    elif state["target"] is None:
        repository = Path(state["repository"])
        if repository.is_dir() and os.access(repository, os.W_OK):
            usage = shutil.disk_usage(repository)
            doctor.ok(
                f"repository writable: {repository} "
                f"({usage.free // (1024 ** 3)} GiB free)"
            )
        else:
            doctor.fail(f"repository is not usable: {repository}")
    elif state["mounted"] and state["writable"] and not state["problems"]:
        free = (state["free_bytes"] or 0) // (1024 ** 3)
        doctor.ok(
            f"storage target mounted: {state['source']} at {state['mount_point']}"
        )
        doctor.ok(f"repository writable: {state['repository']} ({free} GiB free)")
    else:
        for problem in state["problems"] or ["the storage target is not usable"]:
            doctor.fail(f"storage target: {problem}")

    if state is not None and state["images_outside"]:
        doctor.ok(
            f"{state['images_outside']} recorded image(s) are outside the active "
            "repository; they stay where they were written"
        )

    if vcenter_tools is not None:
        vcenter_tools.doctor_vsphere(doctor, config)


    _doctor_summary(doctor)
    return EXIT_FAILURE if doctor.failures else EXIT_OK


def _doctor_monitoring(doctor: _Doctor, config: Config) -> None:
    """Can the monitoring *agent* actually read the monitoring token?

    This check exists because a whole class of monitoring failure is invisible
    from root. The token was made group-readable for the Zabbix agent while the
    directory holding it was mode 0710 owned by the web tier, so the agent could
    not traverse into it: the item went unsupported, every trigger based on it
    held its last value, and an alarm that should have cleared stayed open. Running
    the UserParameter by hand as root, which is how it was "verified", reported
    the file as perfectly readable.

    So the question asked here is not "can root read it?" but "can the account
    that has to read it read it, all the way down the path?".
    """
    print("Monitoring")

    path = (config.api.monitor_token_file or "").strip()
    if not path:
        doctor.warn("no api.monitor_token_file is configured (/monitor is switched off)")
        return

    if not Path(path).exists():
        doctor.warn(
            f"monitor token does not exist yet: {path} "
            "(the /monitor endpoint is off until it does)"
        )
        return

    # The account the agent actually runs as. Zabbix is the documented consumer;
    # nagios is accepted because the installer's docs mention it as an option.
    consumer = None
    for name in ("zabbix", "nagios"):
        try:
            import pwd

            record = pwd.getpwnam(name)
        except (ImportError, KeyError):
            continue
        consumer = (name, record.pw_uid, record.pw_gid)
        break

    if consumer is None:
        doctor.ok(f"monitor token present: {path}")
        return

    name, uid, gid = consumer
    try:
        import grp

        groups = [
            entry.gr_gid
            for entry in grp.getgrall()
            if name in entry.gr_mem
        ] + [gid]
    except ImportError:  # pragma: no cover - non-POSIX
        groups = [gid]

    readable, reason = readable_by(path, uid=uid, gid=gid, groups=groups)
    if readable:
        doctor.ok(f"monitor token is readable by the {name} user ({path})")
    else:
        doctor.fail(
            f"the {name} user CANNOT read the monitor token: {reason}. "
            "Monitoring is silently broken: the agent's item will be unsupported, "
            "and any trigger based on it keeps its last value instead of clearing. "
            "Move the token to a directory the agent can traverse (see "
            "docs/MONITORING.md) rather than widening the permissions on a "
            "directory that holds the API token."
        )


def _doctor_summary(doctor: _Doctor) -> None:
    print()
    if doctor.failures:
        print(f"{doctor.failures} check(s) failed, {doctor.warnings} warning(s)")
    elif doctor.warnings:
        print(f"All checks passed with {doctor.warnings} warning(s)")
    else:
        print("All checks passed")


if __name__ == "__main__":
    sys.exit(main())
