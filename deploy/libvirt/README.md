# A plain KVM host (libvirt)

A `libvirt` site is a KVM host managed by libvirt alone, with no Proxmox. Its
agent is a VM on that host, the Ubuntu 24.04 agent (`deploy/ubuntu`), and it
reaches the host through libvirt only:

| What | How | Where |
|---|---|---|
| Control | `virsh -c qemu+ssh://bootfact@10.255.77.1/system` | the `bootfact` account, one key, `virt-ssh-helper` only |
| Disk data | NBD from a pull-mode `backup-begin` job | `10.255.77.1:10809-10818`, the private agent network |
| UEFI NVRAM | `vol-download` / `vol-upload` | pool `bootfact-nvram` over `/var/lib/libvirt/qemu/nvram` |

The capture is `vmbackup.libvirtcapture`: a full the first time and every
`full_every` runs, otherwise an incremental from the guest's libvirt checkpoint
(a QEMU persistent dirty bitmap, so qcow2 disks only; a raw disk is a full every
time). A shut-off guest is started paused for the backup and destroyed after.
Runs have the same shape as the Proxmox provider's, so verify, the sweep,
retention and chain rebuilds are shared.

## The host

As root on the host, once the agent VM's key exists:

    host-setup.sh --agent-key "$(cat agent-key.pub)" --agent-ip 10.255.77.2
    host-setup.sh --check

It makes the isolated network `bootfact` (bridge `sb-agent0`, host
10.255.77.1, no forwarding, no DHCP) in its own firewalld zone that lets in SSH
and the NBD ports only; the NVRAM pool; the pool `bootfact-restore`, for
restores and boot checks on a host with no pool `default`; the scratch directory
backup jobs write to; and the account `bootfact` (group `libvirt`, password locked) whose one key
runs `virt-ssh-helper qemu:///system` and works from the agent's address only.
It can be run again; it changes only what differs.

The key opens libvirt and nothing else (a shell command runs virt-ssh-helper
instead), and is refused from any address but the agent's. libvirt itself is a lot:
it manages every VM on the host and can give one the host's own disks, so whoever
holds the agent is as good as root on the host.

## The agent VM

Two network cards: the LAN (a bridge such as `br0`) for the manager and the NAS,
and the `bootfact` network with the static address 10.255.77.2/24 (no gateway).
The template's netplan file matches every card for DHCP, so the private card gets
its own file, sorted before it and matched by MAC
(`/etc/netplan/00-bootfact-agentnet.yaml`, then `netplan apply`):

    network:
      version: 2
      renderer: networkd
      ethernets:
        agentnet:
          match: {macaddress: "52:54:00:5b:10:02"}
          addresses: [10.255.77.2/24]
          dhcp4: false
          dhcp6: false

The LAN card can be made static the same way (its own file, for example
`00-bootfact-lan.yaml`, matched by its MAC, with `addresses`, `routes: [{to:
default, via: <gateway>}]` and `nameservers`). On a running agent, add the new address to the repository's NFS export first, and after
`netplan apply` mount the share afresh (`umount -l /mnt/msshare; mount
/mnt/msshare`): the old mount's TCP connection belongs to the old address and a
hard mount waits minutes for it. Then move the address in the
manager's `config.yaml` (`sites`, `journals.hosts`) and `known_hosts`.

Then, in the agent VM:

    vmbackup-agent-init --site KVM-MYHOST --hypervisor libvirt --host 10.255.77.1 \
        --nas nas.example.org:/export/bootfact-kvm \
        --appliance-key site-fetch.key.pub --dispatch-key dispatch.key.pub \
        --manager-from 10.255.77.10

It pins the host's SSH key (compare the fingerprint it prints with the host's
`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`) and prints the
`host-setup.sh` line with the agent's key. There is no local schedule: the
manager dispatches the captures. `site.yaml`:

    hypervisor: libvirt
    libvirt:
      uri: qemu+ssh://bootfact@10.255.77.1/system?keyfile=/root/.ssh/bootfact_libvirt
      nbd_host: 10.255.77.1
      full_every: 7
      # restore_pool: default   # unset: "default", else host-setup.sh's bootfact-restore
      # not_backed_up: ["DOMAIN:vdb"]

Packages: `libvirt-clients libnbd-bin python3-libnbd qemu-utils`. The capture is declared
only when `virsh`, `nbdcopy` and libnbd's Python binding are there.

## Restore and boot check

`vmbackup.libvirtrestore`. Both rebuild each disk's chain on the agent, convert
it to qcow2 (so the guest can be backed up incrementally again), send it to the
host's storage pool (`vol-create-as` an empty volume, then `vol-upload --sparse`),
put a UEFI guest's NVRAM back into `bootfact-nvram`, and define the run's domain
XML under a new name, with no UUID or MAC and the CD-ROMs left behind.

* **Restore** is never in place: `<name>-restored-<stamp>` unless the job names
  it, never the original's name; every interface `<link state='down'/>` and not
  started unless asked; started *and* connected in one job is refused; `plan`
  writes nothing. `datastore` names the pool (default `libvirt.restore_pool`,
  else `default` where the host has it, else `bootfact-restore`). A failed restore removes what it made.
* **Boot check** builds `<name>-bootcheck` with **no network device**, adds a
  guest agent channel if the definition has none, starts it and judges it:
  the agent answering a ping passes; powering itself off, or reading under 64
  MiB, fails; booted but unanswering is inconclusive. Always removed after; the
  verdict goes beside the run (`bootcheck.json`, check `libvirt-restore`).

Agent packages for these: `qemu-utils` (qemu-img) besides the above; both kinds
are declared only when `virsh` and `qemu-img` are there.

Measured through the restricted key, a test guest's 4-run chain
(two disks, UEFI with Secure Boot): the restore took 55 s, booted from the
NVRAM's own marker entry, link down, files there; the boot check passed in 65 s
and left no domain, volume or NVRAM behind.
