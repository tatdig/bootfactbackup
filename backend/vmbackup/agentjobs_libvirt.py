"""A plain KVM host's jobs, driven through libvirt (vmbackup.libvirtcapture,
vmbackup.libvirtrestore, vmbackup.instantview).

Moved out of the agent's job runner (``site-jobs.py``) 2026-10-29, carve-out
step 2, no behaviour change. The runner loads this module for its hypervisor and
binds itself as :data:`core`: the log, the site's configuration, the repository
and the defaults are the runner's, read at call time.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

#: The job runner that loaded this module (bound before every call).
core = None


def bind(runner) -> None:
    global core
    core = runner


def libvirt_settings(site_config: Path, args) -> Dict[str, Any]:
    """How a libvirt agent reaches its KVM host, from site.yaml's ``libvirt`` block.

    The connection is libvirt's own RPC over SSH (``uri``) and the disk data is
    NBD from the host's address on the private agent network (``nbd_host``);
    ``deploy/libvirt/host-setup.sh`` makes both on the host.
    """
    from vmbackup import libvirtcapture as lc

    block = core.read_site_config(site_config).get("libvirt")
    block = block if isinstance(block, dict) else {}

    def value(key: str, default: Any) -> Any:
        found = block.get(key)
        return default if found in (None, "") else found

    return {
        "uri": str(value("uri", lc.DEFAULT_URI)),
        "nbd_host": str(value("nbd_host", lc.DEFAULT_NBD_HOST)),
        "nbd_port": int(value("nbd_port", lc.DEFAULT_NBD_PORT)),
        "scratch_dir": str(value("scratch_dir", lc.DEFAULT_SCRATCH_DIR)),
        "nvram_pool": str(value("nvram_pool", lc.DEFAULT_NVRAM_POOL)),
        "full_every": int(value("full_every", lc.DEFAULT_FULL_EVERY)),
        # The storage pool restores and boot-check throwaways put their disks in;
        # '' lets libvirtrestore.choose_pool pick ("default", else host-setup.sh's).
        "restore_pool": str(value("restore_pool", "")),
        # Guest disks left out on purpose ("DOMAIN:target", or "target").
        "not_backed_up": [str(item) for item in (block.get("not_backed_up") or [])
                          if str(item).strip()] if isinstance(block.get("not_backed_up"), list) else [],
    }


def capture_libvirt(vm: str, params: Dict[str, Any], args, progress=None) -> Dict[str, Any]:
    """Back one domain of a plain KVM host up now (vmbackup.libvirtcapture).

    ``vm`` is the domain's name: libvirt addresses it by that, and the run is
    filed under it. A full the first time, when the job asks for one
    (``backup_type: full``, the schedule's full_on days) and every ``full_every``
    runs; an incremental from the guest's checkpoint otherwise. A job without a
    type (one sent by hand) leaves it to the agent.
    """
    from vmbackup import libvirtcapture as lc

    if not str(vm).strip():
        return {"state": "failed", "evidence": "", "detail": "no 'vm' was given", "metrics": {}}
    config = Path(getattr(args, "site_config", "") or core.DEFAULT_SITE_CONFIG)
    settings = libvirt_settings(config, args)

    def note(message: str) -> None:
        core.log(message)
        if progress is not None:
            progress("running", message.strip())

    note(f"capturing domain {vm} via {settings['uri']} (NBD from {settings['nbd_host']})")
    return lc.capture_domain(
        vm,
        root=core.repository_root(config, getattr(args, "root", "")),
        virsh=lc.Virsh(settings["uri"]),
        nbd_host=settings["nbd_host"],
        nbd_port=settings["nbd_port"],
        scratch_dir=settings["scratch_dir"],
        nvram_pool=settings["nvram_pool"],
        keep=int(params.get("keep") or getattr(args, "keep", 2) or 2),
        full_every=settings["full_every"],
        full=str(params.get("backup_type") or "").lower() == "full",
        not_backed_up=settings["not_backed_up"],
        site=core.agent_name(config, getattr(args, "site_name", "")),
        log=note,
    )


def bootcheck_libvirt(vm: str, params: Dict[str, Any], args, progress=None) -> Dict[str, Any]:
    """Prove a stored run of a KVM host's domain boots (vmbackup.libvirtrestore)."""
    from vmbackup import libvirtcapture as lc
    from vmbackup import libvirtrestore as lr

    config = Path(getattr(args, "site_config", "") or core.DEFAULT_SITE_CONFIG)
    settings = libvirt_settings(config, args)
    timeout = (float(params.get("timeout_seconds") or 0)
               or float(getattr(args, "bootcheck_timeout", core.DEFAULT_BOOTCHECK_TIMEOUT) or 0)
               or lr.DEFAULT_TIMEOUT)

    def note(message: str) -> None:
        core.log(message)
        if progress is not None:
            progress("running", message.strip())

    return lr.boot_check(vm, root=core.repository_root(config, getattr(args, "root", "")),
                         virsh=lc.Virsh(settings["uri"]), pool=settings["restore_pool"],
                         nvram_pool=settings["nvram_pool"], timeout=timeout,
                         run=str(params.get("run") or ""), log=note)


def restore_libvirt(vm: str, params: Dict[str, Any], args, progress=None) -> Dict[str, Any]:
    """Rebuild a KVM host's domain from this site's repository, always as a new one."""
    from vmbackup import libvirtcapture as lc
    from vmbackup import libvirtrestore as lr

    config = Path(getattr(args, "site_config", "") or core.DEFAULT_SITE_CONFIG)
    settings = libvirt_settings(config, args)

    def note(message: str) -> None:
        core.log(message)
        if progress is not None:
            progress("running", message.strip())

    params = dict(params, vm=vm)
    if not str(params.get("datastore") or "").strip():
        params["datastore"] = settings["restore_pool"]
    root = Path(core.repository_root(config, getattr(args, "root", "")))
    if lr._truthy(params.get("instant", False)):
        # Instant recovery (TODO P30): started from the backup over NBD, then moved
        # to the pool while it runs. The host reaches this agent on the private
        # network; a disk's live copy may take far longer than one virsh call.
        from vmbackup import instantview

        try:
            address = instantview.own_address(settings["nbd_host"])
        except instantview.InstantViewError as exc:
            return {"state": "failed", "evidence": "", "detail": str(exc), "metrics": {"status": "refused"}}
        return instantview.start_from_backup(
            vm, params, root=root, virsh=lc.Virsh(settings["uri"]),
            copier=lc.Virsh(settings["uri"], timeout=instantview.COPY_TIMEOUT),
            nvram_pool=settings["nvram_pool"], address=address, log=note)
    params.pop("instant", None)
    return lr.restore_domain(vm, params, root=root, virsh=lc.Virsh(settings["uri"]),
                             nvram_pool=settings["nvram_pool"], log=note)


#: What this module does for the runner, by job kind.
KINDS = {"capture": capture_libvirt, "bootcheck": bootcheck_libvirt, "restore": restore_libvirt}
