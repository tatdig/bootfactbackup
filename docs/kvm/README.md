# Bootfact Backup for KVM

**Incremental, boot-verified backups for plain KVM hosts.** No Proxmox, no oVirt:
a host with libvirt and QEMU, and two small VMs that Bootfact installs beside your
own. On the schedule you set, it backs your VMs up, only what changed, and then
proves each backup by **booting a copy of it**, with no network, and telling you whether it
came up.

<!-- DRAFT 2026-10-23, private until the launch (the publishing plan, phase 3).
     Numbers below are from acme-kvm (Rocky 9.8, libvirt 11.10, QEMU 10.1); the busy
     guest's incremental is from the 7-night soak on acme-kvm as Debian 13. -->

<!-- SCREENSHOT: the dashboard, one site, its VMs with "booted" -->

## Why

A backup you have never restored is a hope. Most KVM backup scripts stop at "the
file is there". Bootfact goes on:

* **It restores for you, after every backup.** Within half an hour of a backup the agent
  starts a copy of it, cut off from every network, and waits for the guest to
  answer. The verdict (*booted*, *inconclusive*, *did not boot*) is on the page
  and in the alerts.
* **It reads only what changed.** libvirt's dirty bitmaps (checkpoints) track the
  blocks a guest writes; each incremental pulls just those over NBD. A full is a
  copy of the whole disk; after that, a quiet VM costs seconds.
* **It never touches your VM to restore it.** A restore is always a *new* VM:
  new name, new MAC addresses, its network unplugged, powered off. You check it,
  then connect it on purpose.
* **It can run a VM straight from its backup.** *Start it from the backup* has the
  new VM running within seconds from the newest backup that passed its boot check,
  then moves it to your storage pool while it runs - plain libvirt, no licence.
  It connects the network only if the original is not running on the host.
* **It gets single files back, and checks for malware.** With `--desk`, a third VM,
  the Operator Desktop, opens any backup read-only so a person can take files out,
  and scans every newest backup with ClamAV once a day. Nobody reaches it except
  through a tunnel key you issue.
* **It runs itself.** Schedules, retention, alerts by e-mail or webhook, and a web
  interface for the people who have to answer "is it backed up?" without a shell.

## Install

Download `bootfact-0.2.2.tgz` from <https://www.bootfact.org/releases>, then on the KVM host, as root
(7 minutes on our test host, most of it waiting; a slower disk or connection takes
longer):

    tar xzf bootfact-0.2.2.tgz bootfact/deploy/kvm/bootfact-kvm-install.sh
    ./bootfact/deploy/kvm/bootfact-kvm-install.sh --plan --bundle bootfact-0.2.2.tgz \
        --bridge br0 --address 192.0.2.50/24 --agent-address 192.0.2.51/24 --gateway 192.0.2.1 \
        --backup-share nas.example.org:/export/bootfact
    ./bootfact/deploy/kvm/bootfact-kvm-install.sh --bundle bootfact-0.2.2.tgz \
        --bridge br0 --address 192.0.2.50/24 --agent-address 192.0.2.51/24 --gateway 192.0.2.1 \
        --backup-share nas.example.org:/export/bootfact

`--plan` changes nothing: it checks the host and lists, line by line, what an
install would do. `--backup-share` is the NFS export on your NAS where the backups
go (the guide says how to export it); none are kept on the host. The install ends with the web address and the first
administrator's password. Add `--desk --desk-address ADDRESS` for the Operator Desktop. **[The full
guide](INSTALL.md)** walks through it, then through the first backup, boot check and
restore.

<!-- RECORDING: link the screen recording here -->

**What it needs:** libvirt 8.0+ and QEMU 6.2+; 4.5 GiB of free memory for the two
VMs (4 GiB more for the desk) plus room for a boot check's copy; 50 GiB of disk; an NFS
export on a NAS for the backups; internet
access during the install. Proven on Rocky Linux 9 and Debian 13; Ubuntu 24.04
hosts not yet.

## How it works

    your KVM host
    ├── your VMs ............ qcow2 disks with libvirt checkpoints
    ├── bootfact-agent ..... Ubuntu 24.04: backups, boot checks, restores;
    │                         the backups on your NAS (--backup-share)
    ├── bootfact-manager ... Rocky 9: web interface, schedules, alerts
    └── bootfact-desk ...... Ubuntu 24.04, with --desk: the Operator Desktop,
                              reading the backups read-only from the NAS

* **The agent** reaches the host's libvirt through **one SSH key that can run
  nothing but `virt-ssh-helper`**, from one address, on a private network of its
  own (`bootfact`, 10.255.77.0/24) that the host fences: from it, only SSH and the
  NBD ports 10809-10818 reach the host (firewalld, or nftables on hosts without it).
  That key still reaches the host's whole libvirt, which manages every VM and can
  give one the host's own disks: **treat the agent as having root on the host**,
  and protect it like the host.
* **A backup** is a libvirt pull-mode backup job: the host exports the disks over
  NBD at one point in time, the agent reads them (all blocks for a full, the dirty
  bitmap's blocks for an incremental), and files them as a chain with a SHA-256
  digest of every disk. A running guest with the QEMU guest agent is frozen for the
  instant the job starts; a shut-off VM is started paused for the backup and
  stopped after. A UEFI guest's NVRAM is kept with each backup.
* **A boot check** rebuilds the newest backup into a throwaway VM with no network
  card, starts it, waits for its guest agent, and removes it.
* **The manager** talks to the agent the same way it talks to agents at other
  sites: SSH keys each pinned to one command (fetch the report, deliver a job,
  copy the logs), nothing that opens a shell.

## Numbers (acme-kvm: Rocky 9.8, a Xeon E5-2697 v2, local disks)

| What | VM | Result |
|---|---|---|
| Full backup | a1-test, 2 disks (2.7 GiB used), UEFI | 2,722 MiB read in 41 s |
| Incremental, no writes since | a1-test (shut off) | 0 bytes read, ~15 s, mostly starting it paused |
| Incremental, a busy guest | busy-uefi, a 10 GiB disk with 8.4 GiB of data, a few GiB rewritten every night (acme-kvm as Debian 13) | 1.9-2.7 GiB read in 27-40 s, nightly for a week; its full: 8.4 GiB in about 90 s |
| Boot check | a1-test | booted: its guest agent answered, ~3 min |
| Restore into a new VM | a1-test, 2 disks + NVRAM | 120 s |
| Start from the backup (instant recovery) | a1-test, 2 disks (15 GiB) + NVRAM | running in 5 s; moved to the pool while running, 212 s in all |

## Know before you rely on it

* **The backups are as safe as your NAS.** They are off the host, so a dead host
  loses none of them; for a fire, a theft or ransomware on the network, add an
  offsite copy. An offsite copy to
  S3-compatible storage exists ([OFFSITE.md](../OFFSITE.md)): encrypted before it
  leaves and locked against deletion, proven with Backblaze B2 from Bootfact's
  VMware sites and from a KVM site, and a KVM site's copy fetched back on a KVM
  install's Operator Desktop matched the backups disk for disk.
* **One manager per KVM host.** Each install brings its own manager; several KVM
  hosts are several managers in this release. Joining hosts to one manager is
  planned.
* **Incrementals need qcow2.** A raw or LVM disk is backed up whole, every time,
  and the plan says so per VM before you install.
* **Boot checks need memory**: as much again as the VM being checked, for a few
  minutes.
* **A guest without the QEMU guest agent** can be backed up and restored, but its
  boot check can only say *inconclusive*, and its backups are crash-consistent
  rather than frozen.
* **Single files** come back through the Operator Desktop (`--desk`): opened
  read-only, copied out, then delivered to a network share. Without it, restore
  the whole VM as a new one and take the file from there.
* It is young. It has backed up real machines nightly since September 2026, on
  several hypervisors, but a KVM host other than the ones above is new ground:
  `--plan` first, and please report what you find.

## Remove it

    ./bootfact/deploy/kvm/bootfact-kvm-install.sh --remove

takes away the VMs and the agent's key. The backups stay on the NAS, and a new
install with the same `--backup-share` finds them again.

## Licence

AGPL-3.0. This release is Bootfact's KVM and Docker part ([Docker](../DOCKER.md));
VMware, Hyper-V, Proxmox, Windows and Linux computers follow in later releases,
under the same licence.
