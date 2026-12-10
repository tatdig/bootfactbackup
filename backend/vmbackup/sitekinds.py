"""Every kind of site, declared once (TODO P38).

A site's ``hypervisor`` (its site.yaml) names one of these. Most of a site is the
same whatever it protects - the agent's runners, schedules, boot verdicts, the
repository, updates, logging, offsite - and each kind brings only what is its
own: the module that runs its jobs, the one that runs its boot check, and what
it can do. Those used to be listed in six places, and a new kind had to find
all of them; a missed one failed quietly. Now each list is read from here.

A build may leave a kind's modules out (the public release has the libvirt and
Docker agents, the project's design notes): :func:`load` then answers None, and the caller
says "this build has no ... support" by the kind's ``title``.
"""

from __future__ import annotations

import importlib
from dataclasses import dataclass
from types import ModuleType
from typing import Any, Callable, Dict, Optional, Tuple


@dataclass(frozen=True)
class SiteKind:
    #: What site.yaml's ``hypervisor`` says. ``kvm`` is a Proxmox node; ``windows``
    #: is a site of physical computers.
    name: str
    #: In words, for "this build has no ... support".
    title: str
    #: Its jobs: a module with ``bind(core)`` and ``KINDS`` (site-jobs.py).
    jobs: str = ""
    #: Its boot-check timer: a module with ``bind(core)`` and ``RUN`` (site-bootcheck.py).
    check: str = ""
    #: It captures (the site declares ``capture`` when its readiness allows).
    captures: bool = True
    #: A boot check can be asked of it (the docker one is a restore check).
    boot_check: bool = False
    #: Its runs are proved by booting them, so "no known-good backup" is a fault
    #: there; a Docker project or a computer has no boot check to pass.
    boot_proved: bool = False
    #: A renamed VM is followed (TODO P28): its runs record an ID the hypervisor
    #: keeps through a rename.
    follows_renames: bool = False
    #: Its code is in every build. The others plug in where a build has them.
    always: bool = False
    #: Its block in site.yaml (``pve`` for a Proxmox node), where it has one.
    settings: str = ""
    #: The key in that block giving the chains a VM keeps with no policy of its
    #: own (the report's retention_default; 2 where unset).
    keeps: str = ""
    #: What lists its machines for the report: ``module:function``.
    lister: str = ""
    #: Whether this agent can run a capture, or a boot check: ``module:function``
    #: answering (ready, why not). None given: ready.
    capture_ready: str = ""
    bootcheck_ready: str = ""
    #: Report sections only this kind has (site-intake.py): ``cleanup`` (the
    #: vmware agent's datastore orphans), ``proxmox`` (the node's dependencies).
    sections: Tuple[str, ...] = ()


KINDS: Tuple[SiteKind, ...] = (
    SiteKind("libvirt", "libvirt (KVM)", jobs="vmbackup.agentjobs_libvirt", check="vmbackup.agentcheck_libvirt",
             boot_check=True, boot_proved=True, follows_renames=True, always=True, settings="libvirt",
             lister="vmbackup.inventory:libvirt_vms",
             capture_ready="vmbackup.sitejobs:libvirt_capture_readiness",
             bootcheck_ready="vmbackup.sitejobs:libvirt_bootcheck_readiness"),
    SiteKind("docker", "Docker", jobs="vmbackup.agentjobs_docker", check="vmbackup.agentcheck_docker",
             boot_check=True, always=True,
             settings="docker", keeps="keep", lister="vmbackup.inventory:docker_vms",
             capture_ready="vmbackup.sitejobs:docker_capture_readiness"),
    SiteKind("hyperv", "Hyper-V", jobs="vmbackup.agentjobs_hyperv", check="vmbackup.agentcheck_hyperv",
             boot_check=True, boot_proved=True, follows_renames=True,
             lister="vmbackup.inventoryplugins:hyperv_vms"),
    SiteKind("kvm", "Proxmox", jobs="vmbackup.agentjobs_proxmox", check="vmbackup.agentcheck_proxmox",
             boot_check=True, boot_proved=True, settings="pve",
             lister="vmbackup.inventoryplugins:kvm_vms", sections=("proxmox",)),
    SiteKind("vmware", "VMware vSphere", jobs="vmbackup.agentjobs_vmware", check="vmbackup.agentcheck_vmware",
             boot_check=True, boot_proved=True, follows_renames=True, settings="vmware", keeps="keep_chains",
             lister="vmbackup.inventoryplugins:vmware_vms",
             capture_ready="vmbackup.sitejobsplugins:vmware_capture_readiness",
             bootcheck_ready="vmbackup.sitejobsplugins:vmware_bootcheck_readiness", sections=("cleanup",)),
    SiteKind("windows", "physical computer", jobs="vmbackup.agentjobs_computers",
             lister="vmbackup.inventoryplugins:windows_vms",
             capture_ready="vmbackup.sitejobsplugins:windows_capture_readiness"),
)

BY_NAME: Dict[str, SiteKind] = {kind.name: kind for kind in KINDS}


def kind(hypervisor: str) -> Optional[SiteKind]:
    """The kind a site.yaml's ``hypervisor`` names, or None."""
    return BY_NAME.get(str(hypervisor or "").strip().lower())


def names(**wanted: bool) -> Tuple[str, ...]:
    """The kinds whose fields are as given, by name: ``names(boot_check=True)``."""
    return tuple(sorted(k.name for k in KINDS if all(getattr(k, field) == value for field, value in wanted.items())))


def modules(field: str) -> Dict[str, str]:
    """Each kind's module for ``jobs`` or ``check``, where it has one."""
    return {k.name: getattr(k, field) for k in KINDS if getattr(k, field)}


#: Kinds a build may leave out, by name, with their words.
PLUGGABLE: Dict[str, str] = {k.name: k.title for k in KINDS if not k.always}

_LOADED: Dict[str, Optional[ModuleType]] = {}


def load(module: str) -> Optional[ModuleType]:
    """A module a build may leave out, or None when it did. Any other import error
    inside the module is raised: a broken module is not a missing one."""
    if module not in _LOADED:
        try:
            _LOADED[module] = importlib.import_module(module)
        except ModuleNotFoundError as exc:
            if exc.name != module:
                raise
            _LOADED[module] = None
    return _LOADED[module]


def function(ref: str) -> Optional[Callable[..., Any]]:
    """``module:function``, or None when the build left its module out."""
    module, _, name = ref.partition(":")
    found = load(module) if module else None
    return getattr(found, name) if found is not None else None


def in_build(site_kind: SiteKind) -> bool:
    """Whether this build has the kind's code (libvirt and Docker always)."""
    return site_kind.always or load(site_kind.jobs) is not None


__all__ = ["BY_NAME", "KINDS", "PLUGGABLE", "SiteKind", "function", "in_build", "kind", "load", "modules", "names"]
