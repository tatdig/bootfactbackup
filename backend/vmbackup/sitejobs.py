"""What an agent will accept over the dispatch channel, in one place.

The dispatch channel is not the same thing as the site's schedule. A site
captures, prunes and boot-checks on its own timers today — that work is done by
this agent already. What travels from the manager as a *job* is the smaller set
the agent's job runner implements, and the two numbers drifting apart is exactly
how a manager ends up asking for something the far side answers "I cannot do
that" to.

So the implemented set lives here, in the package both halves deploy, and both
sides read it: the agent's job runner refuses any kind outside it, and the
agent's report declares it as a capability. A manager that reads the declaration
therefore learns what *this build* will accept, rather than what some list in a
document claimed.

Deliberately not including all of :data:`vmbackup.protocol.JOB_KINDS`:
``prune`` is a thing this agent does on its own schedule, and until the job
runner implements it, saying it accepts it would be a promise the agent would
break on the first delivery. ``capture`` *is* implemented now — for the
hypervisors whose capture the runner can drive — and like ``bootcheck`` it is
gated per hypervisor below.
"""

from __future__ import annotations

import os

import shutil
from typing import Any, Callable, Dict, Optional, Tuple

from . import sitekinds
from .protocol import (BOOTCHECK, CAPTURE, CLEANUP, OFFSITE, PAUSE, PROBE, RENAME, RESTORE, RESUME, SURVEY,
                       SCHEDULES, STORAGE, VERDICTS, VERIFY)

#: The job kinds the agent's dispatch runner can execute. Ordered, so the
#: report and the UI are stable between runs.
#:
#: ``bootcheck`` was added when the manager's UI grew a site chooser and the
#: button on it was honestly disabled: the agent had a boot check all along — its
#: own timer runs one — but it did not *accept* the job, so nothing could ask it
#: for one. The work moved from "the timer decides" to "the timer or the manager
#: decides", which is the whole point of the split.
#:
#: ``storage`` is the first kind with no VM to name. It re-homes the repository
#: onto the share the operator chose, and it belongs to the agent because only
#: the agent can see that share, mount it and measure it.
#:
#: ``capture`` is the first kind that makes the agent *produce* a backup on
#: demand. For a kvm site that is the node's own ``vzdump`` aimed at an NFS
#: storage the runner already mounts (see :mod:`vmbackup.pvecapture`); for
#: Hyper-V the push is driven by the site's schedule and is not a dispatched job.
#:
#: This is the set the *build* implements. What a particular agent may declare
#: also depends on its hypervisor — see :func:`job_kinds_for`.
#:
#: ``cleanup`` is the datastore orphan scan and its quarantine/purge
#: (:mod:`vmbackup.vmwarecleanup`), moved off the manager: a vmware agent only,
#: with its own vSphere account — gated like its capture.
#:
#: ``verdicts`` stores the operator desktops' scan verdicts for this agent's runs
#: (G3 phase 2, :mod:`vmbackup.chains`): every kind of agent takes it.
#:
#: ``pause`` and ``resume`` carry a site's freeze (:mod:`vmbackup.agentpause`):
#: every kind of agent takes them, so declaring them is how the manager knows
#: an agent will hear a freeze.
IMPLEMENTED_JOB_KINDS: Tuple[str, ...] = (CAPTURE, VERIFY, BOOTCHECK, STORAGE, CLEANUP, RESTORE, VERDICTS,
                                          PAUSE, RESUME, OFFSITE, PROBE, RENAME, SCHEDULES, SURVEY)

#: The S3 key an offsite job uses (vmbackup.offsite): written by an administrator,
#: ``KEY_ID=`` and ``SECRET=`` lines (or B2_KEY_ID / B2_APP_KEY). An agent without
#: it does not declare ``offsite``.
OFFSITE_KEY_FILE = "/etc/vmbackup/offsite/b2.env"
#: The monthly archive bucket's key (TODO 4a); the nightly key is used when absent,
#: for one key made for both buckets.
OFFSITE_ARCHIVE_KEY_FILE = "/etc/vmbackup/offsite/b2-archive.env"


def offsite_ready(key_file: str = OFFSITE_KEY_FILE) -> bool:
    import shutil  # noqa: PLC0415

    return os.path.isfile(key_file) and shutil.which("openssl") is not None

#: The kinds that exist for some hypervisors and not others, and the hypervisors
#: that have them. ``bootcheck`` boots an image and watches the guest: Hyper-V
#: does it by driving the host over WinRM, kvm by restoring the stored archive
#: into a throwaway guest on the node (:mod:`vmbackup.pveboot`), and vmware by
#: writing the stored image into a datastore disk and booting a throwaway over
#: the vSphere API (:mod:`vmbackup.vmwareboot`).
#:
#: Implementing it is not the same as being able to run it: a vmware site also
#: needs its own vSphere account, a scratch datastore and the stack that reads
#: and writes a datastore disk. :func:`bootcheck_readiness` is the second half of
#: the answer, and a site that cannot run one does not declare it.
#: docker: the restore check (vmbackup.dockerrestore.check_docker), on request; a
#: Docker agent has no boot-check timer, so nothing runs one on its own.
BOOTCHECK_HYPERVISORS: Tuple[str, ...] = sitekinds.names(boot_check=True)

#: ``capture`` is driven per hypervisor: a kvm site asks the node's own
#: ``vzdump`` (see :mod:`vmbackup.pvecapture`), a Hyper-V site starts the host
#: push its schedule already uses, and a vmware site runs the appliance's own
#: VDDK engine with its own vSphere account (:mod:`vmbackup.vmwarecapture`) —
#: which is what lets the manager stop backing anything up itself. A docker site
#: archives a project's definition, volumes and unregistered images
#: (:mod:`vmbackup.dockercapture`), and a windows site has each computer image
#: itself onto its own iSCSI LUN (:mod:`vmbackup.windowscapture`). A libvirt
#: site (a plain KVM host) pulls each disk over NBD from a libvirt backup job,
#: incrementally from the guest's checkpoint (:mod:`vmbackup.libvirtcapture`).
#: Like the boot check, a vmware, docker, windows or libvirt site declares it
#: only when :func:`capture_readiness` says it can run one.
CAPTURE_HYPERVISORS: Tuple[str, ...] = sitekinds.names(captures=True)

#: Where a renamed VM can be followed (TODO P28): its runs record an ID the
#: hypervisor keeps through a rename. Proxmox files by VMID already; Docker
#: projects and Windows computers are names in the site's own file.
RENAME_HYPERVISORS: Tuple[str, ...] = sitekinds.names(follows_renames=True)

#: What a libvirt capture runs on the agent: virsh for the host's libvirt, and
#: nbdcopy for a full read (the incremental read is libnbd's Python binding).
#: Its restore and boot check also convert the rebuilt disk to qcow2.
LIBVIRT_CAPTURE_TOOLS: Tuple[str, ...] = ("virsh", "nbdcopy")
LIBVIRT_RESTORE_TOOLS: Tuple[str, ...] = ("virsh", "qemu-img")

#: What a docker capture runs, and so what must be on the host before it is
#: declared: the CLI the inventory already uses, and the two halves of an archive.
DOCKER_CAPTURE_TOOLS: Tuple[str, ...] = ("docker", "tar", "zstd")



#: Kinds of agent a build may leave out (the public release is the manager with
#: the libvirt and Docker agents, the project's design notes). Without its code such a site
#: declares no hypervisor job, and its readiness says why, by name.
PLUGGABLE: Dict[str, str] = sitekinds.PLUGGABLE


def supported(hypervisor: str) -> bool:
    """Whether this build has the code for a kind of agent (libvirt and Docker always)."""
    found = sitekinds.kind(hypervisor)
    return found is None or sitekinds.in_build(found)


def _readiness(which: str, site: Optional[Dict[str, Any]]) -> Tuple[bool, str]:
    """A kind's own answer (vmbackup.sitekinds: capture_ready, bootcheck_ready);
    ready where it declares none, and for a hypervisor nobody declared."""
    found = sitekinds.kind((site or {}).get("hypervisor"))
    if found is None:
        return True, ""
    if not sitekinds.in_build(found):
        return False, f"this build has no {found.title} support"
    ref = getattr(found, f"{which}_ready")
    check: Optional[Callable[[Optional[Dict[str, Any]]], Tuple[bool, str]]] = sitekinds.function(ref) if ref else None
    return check(site) if check is not None else (True, "")


def libvirt_bootcheck_readiness(site: Optional[Dict[str, Any]] = None) -> Tuple[bool, str]:
    # A throwaway is built from the run through libvirt (vmbackup.libvirtrestore):
    # the rebuilt disks are converted to qcow2 here and sent to the host's pool.
    missing = [tool for tool in LIBVIRT_RESTORE_TOOLS if shutil.which(tool) is None]
    if missing:
        return False, (f"{', '.join(missing)} {'is' if len(missing) == 1 else 'are'} not installed "
                       "(apt install libvirt-clients qemu-utils)")
    return True, ""


def libvirt_capture_readiness(site: Optional[Dict[str, Any]] = None) -> Tuple[bool, str]:
    missing = [tool for tool in LIBVIRT_CAPTURE_TOOLS if shutil.which(tool) is None]
    if missing:
        return False, (
            f"{', '.join(missing)} {'is' if len(missing) == 1 else 'are'} not installed "
            "(apt install libvirt-clients libnbd-bin python3-libnbd)"
        )
    try:
        from .libvirtcapture import _nbd_module  # noqa: PLC0415

        _nbd_module()
    except Exception:  # noqa: BLE001 - a missing binding is a reason
        return False, "libnbd's Python binding is not installed (apt install python3-libnbd)"
    return True, ""


def docker_capture_readiness(site: Optional[Dict[str, Any]] = None) -> Tuple[bool, str]:
    missing = [tool for tool in DOCKER_CAPTURE_TOOLS if shutil.which(tool) is None]
    if missing:
        return False, (
            f"{', '.join(missing)} {'is' if len(missing) == 1 else 'are'} not "
            "installed, so a project cannot be archived"
        )
    return True, ""


def bootcheck_readiness(site: Optional[Dict[str, Any]] = None) -> Tuple[bool, str]:
    """Whether *this* site can run a boot check at all, and what is missing.

    Hyper-V and kvm answer yes: their paths need only what every agent already
    has (a host, or a node the runner can reach). A vmware site needs four things
    that are deployment decisions rather than code, and until they exist a boot
    check there can only refuse — so the site must not advertise the kind:

    * a scratch **datastore** for the throwaway's disk;
    * its own **vSphere account** (the manager's belongs to the appliance);
    * nbdkit with its **file** plugin and **extentlist** filter, for hot-add (the
      default, TODO P25); only a site whose ``vmware.reader`` or
      ``vmware.writer`` is ``vddk`` needs the **VDDK stack** instead;
    * ``qemu-img``, which writes the image into that disk.

    Silence is the wrong answer for a capability: this returns the reason, so a
    report can say why a site is not offering something instead of leaving an
    operator to guess.
    """
    return _readiness("bootcheck", site)


def capture_readiness(site: Optional[Dict[str, Any]] = None) -> Tuple[bool, str]:
    """Whether *this* site can capture a VM, and what is missing.

    Hyper-V and kvm answer yes, as for the boot check. A docker site needs the
    ``docker`` CLI, ``tar`` and ``zstd`` on the host. A vmware site needs what
    the boot check needs except the scratch datastore — a capture writes into
    the site's repository, not onto a datastore — plus a pinned vCenter: the
    engine sends the site's vSphere password, and it is not sent to a server
    whose certificate is not the one recorded.
    """
    return _readiness("capture", site)


def job_kinds_for(
    hypervisor: str, *, site: Optional[Dict[str, Any]] = None
) -> Tuple[str, ...]:
    """What *this* agent can actually be asked for, given its hypervisor.

    Kept apart from :data:`IMPLEMENTED_JOB_KINDS` rather than folded into it
    because the two answer different questions: the build's set says what the
    code can do, and this says what this machine can do. An unknown or unstated
    hypervisor advertises only the kinds that need no hypervisor — the honest
    direction to be wrong in is under-claiming, since a manager that is not told
    "yes" does not send the job at all.
    """
    wanted = str(hypervisor or "").strip().lower()
    if not supported(wanted):
        # A kind this build has no code for is answered like an unknown one.
        wanted = ""
    bootcheck_ok = wanted in BOOTCHECK_HYPERVISORS
    if bootcheck_ok and wanted in ("libvirt", "vmware"):
        # No site declaration, no evidence of readiness: a vmware site that has
        # not said it can run a boot check must not claim it. Under-claiming is
        # the direction to be wrong in.
        bootcheck_ok = bootcheck_readiness(site)[0] if site is not None else False

    capture_ok = wanted in CAPTURE_HYPERVISORS
    if capture_ok and wanted in ("docker", "libvirt", "vmware", "windows"):
        # The same rule: no declaration, no claim.
        capture_ok = capture_readiness(site)[0] if site is not None else False

    if wanted == "docker":
        # The restore check is a restore, started in isolation: what capture needs.
        bootcheck_ok = capture_ok

    # Cleanup browses and renames datastore folders through vCenter: a vmware
    # agent that can reach its vCenter with its own pinned account, no other.
    cleanup_ok = wanted == "vmware" and site is not None and capture_readiness(site)[0]

    kinds = []
    for kind in IMPLEMENTED_JOB_KINDS:
        if kind == CLEANUP and not cleanup_ok:
            continue
        # Restore rebuilds a VM from this agent's repository, always as a new one:
        # in vCenter (vmbackup.vmwarerestore) with cleanup's reach and rule, or on
        # the Proxmox node (vmbackup.pverestore) with the boot check's.
        # On a plain KVM host (vmbackup.libvirtrestore) it needs what the boot check needs.
        # A Docker agent that can capture brings a project's data back beside the
        # running one (vmbackup.dockerrestore) with the same tools and socket.
        docker_restore_ok = wanted == "docker" and capture_ok
        if kind == RESTORE and not (cleanup_ok or docker_restore_ok
                                    or (wanted in ("kvm", "libvirt") and bootcheck_ok)):
            continue
        if kind == BOOTCHECK and not bootcheck_ok:
            continue
        if kind == CAPTURE and not capture_ok:
            continue
        if kind == OFFSITE and not offsite_ready():
            continue
        # The hot-add probe (TODO P25) reads through vCenter with capture's account.
        if kind in (PROBE, SURVEY) and not cleanup_ok:
            continue
        # Following a rename (TODO P28) needs a hypervisor whose VMs keep an ID
        # through a rename and a listing that shows it: vSphere, Hyper-V, libvirt.
        if kind == RENAME and wanted not in RENAME_HYPERVISORS:
            continue
        # The schedule copy (TODO P29) is only of use to an agent that captures.
        if kind == SCHEDULES and not capture_ok:
            continue
        kinds.append(kind)
    return tuple(kinds)

