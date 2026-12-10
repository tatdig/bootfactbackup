# Bootfact Backup

*Bootfact: every backup is booted, and whether it came up is a fact, not an assumption.*

**Booted** with no network. **Scanned** for malware (with the Operator Desktop). **Re-read**
against its digests. **Sealed** and **locked** when it goes offsite. **Kept** while it is the
newest one proved good.

**Incremental, boot-verified backups for plain KVM hosts and Docker projects**, run
from one web console. On the schedule you set, it backs up what changed, and then
proves each backup: a KVM guest is **booted from it** with no network, a Docker project is
**started from it** on a network of its own, and you are told whether it came up.

![A backup started from the Dashboard, a change written inside the VM, an incremental backup that reads only that change, and the boot check passing: one minute, with the waits cut and the timer showing the real time](docs/media/backup-and-boot-check.gif)

*A first backup, a change inside the VM, the incremental, and the boot check, on a
fresh install of the release. The waits are cut; the timer shows the real time.*

## Why

A backup you have never restored is a hope. Most backup scripts stop at "the file
is there". Bootfact goes on:

* **It restores for you.** On a schedule the agent starts a copy of a backup, cut
  off from your networks, and waits for the guest's agent (KVM) or the containers'
  health checks (Docker) to answer. The verdict is on the page and in the alerts.
* **It reads only what changed.** On KVM, libvirt's dirty bitmaps track the blocks
  a guest writes and each incremental pulls just those over NBD; a quiet VM costs
  seconds. On Docker, each Compose project's volumes and bind mounts, its compose
  files and the images it ran (by digest), and a dump of its database where you
  ask for one.
* **It never touches the original to restore it.** A restore is a *new* VM (new
  name, new MAC addresses, network unplugged, powered off) or the project under a
  new name, beside the running one. You check it, then put it to work on purpose.
* **It can run a VM straight from its backup.** *Start it from the backup* has a
  KVM guest running within seconds from its newest boot-proved backup, then moves
  it to your storage pool while it runs.
* **It gets single files back, and looks for malware.** The Operator Desktop, a
  remote desktop at the site, opens any backup read-only so a person can take files
  out, and scans every newest backup with ClamAV once a day. Nobody reaches it
  except through a tunnel key you issue them.
* **It keeps a copy elsewhere.** Each night the agent copies the newest backups to
  an S3-compatible bucket with Object Lock (proven with Backblaze B2), encrypted to
  a key that stays off every machine, so neither an attacker on the network nor
  the agent itself can read or delete them.
* **It runs itself.** Schedules, retention, alerts by e-mail or webhook, accounts
  with roles and an audit log, a monitoring endpoint, and a web interface for the
  people who have to answer "is it backed up?" without a shell.

## Install

Both installs come from one signed release bundle, `bootfact-0.2.2.tgz`, from
**<https://www.bootfact.org/releases>**. Each checks the bundle's signature first and shows the key that
signed it: compare it with the release key's fingerprint, here and on
<https://www.bootfact.org/>.

    SHA256:vmCSRBgM3BJPmorUN+VHKAXcc1S1LymMrMHYZCBswyM   the release key
    SHA256:gT1bZntpj7Hqxb1m1shqvH+v2HVSn5IttjFooE4I51g   its backup, kept offline

If it shows any other key, the bundle is not ours: stop, and remove what it installed.

**On a KVM host** (libvirt 8.0+, QEMU 6.2+), as root (7 minutes on our test host;
a slower disk or connection takes longer):

    tar xzf bootfact-0.2.2.tgz bootfact/deploy/kvm/bootfact-kvm-install.sh
    ./bootfact/deploy/kvm/bootfact-kvm-install.sh --plan --bundle bootfact-0.2.2.tgz \
        --bridge br0 --address 192.0.2.50/24 --agent-address 192.0.2.51/24 --gateway 192.0.2.1 \
        --backup-share nas.example.org:/export/bootfact
    ./bootfact/deploy/kvm/bootfact-kvm-install.sh --bundle bootfact-0.2.2.tgz \
        --bridge br0 --address 192.0.2.50/24 --agent-address 192.0.2.51/24 --gateway 192.0.2.1 \
        --backup-share nas.example.org:/export/bootfact

`--plan` changes nothing: it checks the host and lists what an install would do,
including which of your VMs get incrementals. The install makes two small VMs beside
yours (the manager and the agent), each of a fixed size, and a third with `--desk`
(the Operator Desktop). The backups go to the NFS export `--backup-share` names, on
your NAS, never onto the host. The install ends with the web address and the first administrator's password. **[The KVM guide](docs/kvm/INSTALL.md)** walks through
it, then the first backup, boot check and restore.

**On a Docker host** (Docker with Compose v2), as root:

    tar xzf bootfact-0.2.2.tgz
    sudo ./bootfact/deploy/container/install.sh

The manager runs as a Compose project of two containers; the agent is installed on
the host beside it. **[The Docker guide](docs/DOCKER.md)** covers both, choosing
what is backed up, the Operator Desktop as a third container (`add-desk.sh`),
updates, backing up the manager itself, and removal.

<!-- RECORDING: link the screen recording here -->

## How it works

    the manager ..... web interface, schedules, retention, alerts, history
       │  SSH, each key pinned to one command (fetch the report, deliver a job,
       │  copy the logs) - nothing that opens a shell
       ▼
    an agent ........ on (or beside) the host it backs up: the backups, the
                      checks, the restores, the repository

* **On KVM** the agent reaches the host's libvirt through one SSH key that can run
  nothing but `virt-ssh-helper`, on a private network the host fences. That is
  still the host's whole libvirt, which can manage every VM and give one the host's
  own disks: treat the agent as root on the host, and protect it like the host. A
  backup is a libvirt pull-mode backup job; a running guest with the QEMU guest
  agent is frozen for the instant it starts, and a UEFI guest's NVRAM is kept with
  it.
* **On Docker** the agent runs on the host, outside any container (it needs root
  and the Docker daemon). A boot check starts the backup as a project of its own,
  on a network of its own, and waits for the health checks.
* **Every backup** is filed as a chain with a SHA-256 digest of what was stored,
  and a sweep re-reads the repository and compares. Backups go to a disk or an NFS
  share; a copy to S3-compatible storage can be added (proven with Backblaze B2 from
  Bootfact's VMware sites and from a KVM site; new on Docker).
* **The Operator Desktop** reads the agent's repository read-only (on KVM from the
  NAS, exported read-only to its address alone; on Docker, a read-only volume). The manager reaches it with
  two keys, each pinned to one command; people reach its desktop only through an
  SSH tunnel with their own key.

## Know before you rely on it

* **The backups are as safe as where they are.** On KVM they are on your NAS, so a
  dead host loses none of them. On Docker they are on the Docker host unless you put
  them on an NFS share of another machine. Either way, keep a copy away from the
  building.
* **One manager per KVM host, for now.** Each KVM install brings its own manager;
  joining several KVM hosts to one manager is planned. Docker hosts can already
  report to one manager.
* **KVM incrementals need qcow2.** A raw or LVM disk is backed up whole, every
  time; `--plan` says so per VM before you install.
* **Boot checks need room**: as much memory again as the VM being checked, for a
  few minutes.
* **A KVM guest without the QEMU guest agent** is backed up and restored, but its
  boot check can only say *inconclusive*, and its backups are crash-consistent. A
  Docker project with no health check is backed up and restored; its check is
  skipped, and says so.
* **Single files** come back through the Operator Desktop (`--desk` on KVM,
  `add-desk.sh` on Docker). Without it, restore the whole VM or project as a new
  one and take the file from there.
* **It is young.** It has backed up real machines nightly since September 2026, on
  several hypervisors; proven on Rocky Linux 9 and Debian 13 (KVM) and Ubuntu 24.04 with Docker
  29 (Docker). Elsewhere, run `--plan` first, and please report what you find.

## Coming next

This release is the first part of Bootfact, opened in stages. These agents and
tools already run in Bootfact's own production, driven by the same manager, and
they follow in later releases:

* **VMware vSphere**: VMs read by hot-add (no VDDK licence needed) or VDDK,
  incrementals by changed-block tracking, boot checks and restores through vCenter.
* **Hyper-V**: the host pushes each VM's frozen checkpoint disks to its agent;
  boot checks on the host.
* **Proxmox VE**: backups through vzdump, or incrementals through Bootfact's own
  backup provider.
* **Windows and Linux computers**: a Windows computer images itself with Windows'
  own backup onto an iSCSI disk of its own; a Linux computer is read over SSH by a
  read-only script; both come back whole on new hardware.

Tell us which you need first: [open an issue](https://github.com/tatdig/bootfactbackup/issues). That is what decides the order.

## Documentation

* [KVM: install and first backup](docs/kvm/INSTALL.md)
* [Docker: install and first backup](docs/DOCKER.md)
* [Administrator guide](docs/ADMIN-GUIDE.md): running it - the manager, agents,
  storage, monitoring, security
* [Operator guide](docs/OPERATOR-GUIDE.md): using it - the morning check, backing
  up, proving backups work, getting things back
* [Getting files back](docs/FILE-RESTORE.md): single files on the Operator Desktop
* [Offsite copies](docs/OFFSITE.md): the bucket, the keys, and fetching a copy back
* [Runbook](docs/RUNBOOK.md): when something is broken
* [Support bundles](docs/SUPPORT-BUNDLE.md): what one holds, and how to send it
* [REST API](docs/API.md)

## Repository layout

| Path | What it is |
|---|---|
| `backend/vmbackup/` | The manager's Python package (API, scheduler, CLI) and the agents' shared modules |
| `backend/tests/` | The test suite, no hypervisor required |
| `frontend/` | The web interface (PHP, no build step); docroot `frontend/public/` |
| `deploy/kvm/` | The KVM host install |
| `deploy/container/` | The manager as a Compose project |
| `deploy/docker/`, `deploy/libvirt/`, `deploy/agent/` | The agents |
| `deploy/restore-workstation/` | The Operator Desktop's tools and its installer |

Inside, the software is still called `vmbackup` (the package, the command,
`/etc/vmbackup`); those names stay, on purpose.

## Feedback and contributing

Bug reports, feature requests and questions are welcome as
[issues on the GitHub mirror](https://github.com/tatdig/bootfactbackup/issues), the one place they are taken; this repository
takes no pull requests. [CONTRIBUTING.md](CONTRIBUTING.md) says why, and how to send
a support bundle privately. Need a feature sooner? Sponsored development is
possible: write to sponsor@bootfact.org.

## Licence

[AGPL-3.0](LICENSE). The libraries it installs, and their licences:
[THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md). The parts in *Coming next* are
published under the same licence as they follow.
