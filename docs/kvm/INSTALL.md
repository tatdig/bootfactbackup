# How to install the Bootfact KVM agent

Bootfact Backup backs up the virtual machines on a plain KVM host (libvirt, no
Proxmox): incrementally, on the schedule you set, and it proves each backup by **booting a copy
of it** with no network. This guide installs it on the KVM host itself. On our test
host that took 7 minutes, most of it waiting; a slower disk or connection takes longer,
since the install downloads a system image.

The guide goes in the order you work:

1. [What you get](#what-you-get): the VMs the install makes, and what to know first.
2. [Requirements](#requirements): the host, the network and the NAS.
3. [Preparation](#preparation): the addresses, the NAS exports, the bundle, the check.
4. [Installation](#installation): one command, and what it does.
5. [First steps](#first-steps): sign in, back up a VM, restore one.
6. [Keeping it running](#keeping-it-running): updates, a lost password, removing it.
7. [Protect the manager](#protect-the-manager): its own backup, and getting it back.
8. [When something goes wrong](#when-something-goes-wrong), and asking for help.
9. [Reference](#reference): every option, and what is on your host afterwards.

## What you get

Two small VMs on your host, and a third if you want the Operator Desktop, made and
set up by one command:

| VM | System | Does | Memory |
|---|---|---|---|
| `bootfact-manager` | Rocky Linux 9 | the web interface, schedules, alerts; ClamAV's signatures for all three | 2.5 GiB |
| `bootfact-agent` | Ubuntu 24.04 | the backups, restores and boot checks; keeps the backups on your NAS | 2 GiB |
| `bootfact-desk` (with `--desk`) | Ubuntu 24.04 | the Operator Desktop: single files out of any backup, malware scans, offsite copies fetched back | 4 GiB |

The agent reaches your host's libvirt through one SSH key that can do nothing but
talk to libvirt, from one address, on a private network of its own
(`bootfact`, 10.255.77.0/24) that nothing else can use. Talking to libvirt is a
lot, though: it manages every VM on the host and can give one the host's own disks,
so **treat the agent as having root on your host**, and protect it like the host.
The backups go on an NFS export of your NAS, never on this host: every VM Bootfact
makes has a fixed size, and the backups grow where your storage is. The manager keeps a copy of the
agent's logs (its journal, copied hourly, three months), so what the agent did is
still readable if the agent itself is lost or tampered with.

> **Know this before you rely on it:** the backups are as safe as the NAS that holds
> them. Keep it off this host, give it snapshots of its own, and for a disaster
> (a fire, a theft, ransomware on the network) add an offsite copy
> ([OFFSITE.md](../OFFSITE.md)).
>
> **One manager per KVM host, in this release.** Each install makes a manager of its
> own beside the agent; three KVM hosts are three managers, each with its own web
> interface. A KVM host joining a manager elsewhere is planned for a later release.

### The Operator Desktop (optional)

The Operator Desktop (`--desk`) is a third VM, `bootfact-desk`: a Linux
desktop where a person opens any backup read-only and takes files out, has every
newest backup scanned for malware, and fetches offsite copies back. It mounts the
backups from your NAS read-only, and refuses to install if the NAS accepts its
writes. Nobody reaches it from the network directly: Remote Desktop listens
only inside it, and an operator gets there through an SSH tunnel with a key an
administrator issues in the web interface (**Agents → Operator access to the
restore desks**), which comes with a launcher for Windows. The install prints the
desk account's password once. Using it:
[FILE-RESTORE.md](../FILE-RESTORE.md); what is on it:
[the desk's README](../../deploy/restore-workstation/README.md).

## Requirements

### The host

* A KVM host running **libvirt 8.0 or newer and QEMU 6.2 or newer**. Proven on Rocky
  Linux 9.8 (libvirt 11.10, QEMU 10.1) and Debian 13 (libvirt 11.3, QEMU 10.0). A
  RHEL-family host (Rocky, Alma, RHEL, Oracle Linux) is fenced with **firewalld**; a
  host without it (Debian, Ubuntu) with **nftables**, and with **ufw** too when it's
  active. *Ubuntu hosts are built for but not yet proven.*
* **root** on the host.
* **Internet access** from the host and from the VMs (they download their
  packages on first boot).
* These tools on the host (most are there with libvirt):

      dnf install virt-install qemu-img curl openssl xorriso          # RHEL family
      apt install virtinst qemu-utils curl openssl xorriso nftables  # Debian, Ubuntu

* Your VMs' disks in **qcow2** format, for incrementals. A raw or LVM disk is
  backed up too, but whole, every time.
* For the Operator Desktop: **nested virtualisation**, which `--plan` checks.

### Memory and disk

* **4.5 GiB of free memory** for the two VMs (4 GiB more for the desk), **plus room
  for a boot check**: it starts a copy of a backed-up VM for a few minutes, so as
  much again as your largest VM's memory.
* **50 GiB of free disk** in `/var/lib/libvirt/images` (the VMs' fixed disks; the
  backups take none of it). The desk adds its scratch disk (`--desk-scratch`,
  50 GiB by default, thin).

### The network

The VMs' first network card goes on one of two networks:

* **A LAN bridge on the host** (`--bridge br0`): the web interface is reachable from
  your LAN, and the NAS sees each VM at its own address. Then **every VM has a fixed
  LAN address**, which you give: the manager's (where you open the web interface,
  and monitoring and mail reach it), the agent's (the NAS export names it) and the
  desk's (the NAS exports the backups read-only to it alone). Each is either:
  * **static** (`--address`, `--agent-address`, `--desk-address`, with `--gateway`
    and `--dns`): take one outside your DHCP server's range; or
  * **reserved** on your LAN's DHCP server for a MAC address you choose
    (`--manager-reserved` and `--manager-mac`, and the same for the agent and the
    desk); no `--gateway` needed, the lease brings it.

  Each VM's first boot checks it has the address you gave, and stops, saying what it
  got, if not.
* **libvirt's NAT network `default`** (no `--bridge`): only the host reaches the
  VMs, and you open the web interface through it. The NAS sees the host's own
  address for every VM, so the Operator Desktop cannot be used. The network must be
  running.

Either way each VM also gets a second card on the private network `bootfact`
(10.255.77.0/24) that the install adds on the host: the agent reaches libvirt over
it, and the VMs reach each other there.

### The NAS

* **An NFS export for the backups** (NFS 4.2), on a NAS off this host, with room for
  them: about two full copies of every VM you back up, plus the changes between.
  Read-write for the agent's address with root not squashed: with `--bridge`, the
  agent's fixed LAN address, or this host's address behind libvirt's NAT, where the
  export also needs `insecure` (the connections leave from ports above 1024). When
  the backups need more room, grow the export on the NAS: nothing on this host or in
  the VMs changes.
* With the Operator Desktop, the backups' `vmbackup` folder exported **read-only**
  to the desk's address.
* Optional, for the manager's own backup: a second export the manager may write to
  as root (see [Protect the manager](#protect-the-manager)).

Which storage can hold the backups, and what it must support: the knowledge base's
[*What storage can Bootfact keep its backups on?*](https://www.bootfact.org/kb/storage-kinds/).

## Preparation

Do these before the install; `--plan` (step 6) then checks them.

### 1. Choose the addresses

With `--bridge`, write down a fixed LAN address for the manager, the agent and (with
`--desk`) the desk, and your LAN's gateway and DNS servers.

For a static address, take one outside your DHCP server's range. For a
reservation, make it on your DHCP server first, for a MAC address you choose in
libvirt's range (`52:54:00:xx:xx:xx`), and give both to the install. Without the MAC,
`--plan` stops and suggests one to reserve.

How many addresses to set aside:

| | LAN | Storage network (later release) |
|---|---|---|
| The manager | 1 | none |
| The agent | 1 | 1 |
| The desk (`--desk`) | 1 | 1 |
| **This install** | **2, or 3 with the desk** | **2** (with the desk) |

Each further site you add to the same manager needs the same again for its agent
and desk; the manager is one per installation. The VMs a backup or its boot check
starts take none: a boot check runs with no network, and a restored VM starts with
its network unplugged.

**A storage network: plan for it now, use it in a later release.** In this release
the agent and the desk reach the NAS over the LAN, so the backups share it with
your users and services; schedule them for the night. A later release connects
them to a network of their own for the NAS, adding a card to each, and where you
can run one, that is strongly advised. To be ready, keep its two addresses aside
from a range that no DHCP server hands out.

### 2. Export the shares on the NAS

The backups' export, read-write for the agent's address, root not squashed. Linux,
in `/etc/exports`:

    /export/bootfact  192.0.2.51(rw,no_root_squash,sync)

On TrueNAS: an NFS share of the dataset, *Maproot User* root, the agent's address
under *Hosts*.

**With the Operator Desktop**, also export the backups' `vmbackup` folder
(`/export/bootfact/vmbackup`) read-only to the desk's address, root not squashed.
Make `vmbackup` a plain folder inside the backups' export, not a dataset or file
system of its own: the agent's mount of the export doesn't reach into one, so the
agent would write beside it and the desk would find it empty. On TrueNAS, create
it as a folder (or let the agent's first boot create it) before you share it.
On Linux, the agent and the desk on one line, each with its own rights:

    /export/bootfact  192.0.2.51(rw,no_root_squash,sync) 192.0.2.52(ro,no_root_squash)

On TrueNAS, where a share is read-only or not as a whole, a second share of the
`vmbackup` folder, read-only, for the desk's address (the folder appears once the
agent has started; make it beforehand to set the share up first).

**For the manager's own backup** (recommended, see
[Protect the manager](#protect-the-manager)): an export the manager may write to as
root (no root squashing): from the manager's address with `--bridge`, or from this
host's address without it. Behind libvirt's NAT the manager's connections leave from
ports above 1024, so such an export also needs `insecure`.

### 3. Make the manager backup's certificate

For the manager's own backup only. **On your own computer** (not this host), make
the certificate and its key:

    openssl req -x509 -newkey rsa:4096 -nodes -days 3650 \
        -keyout manager-backup.key -out manager-backup.pem -subj "/CN=Bootfact manager backup"

Keep `manager-backup.key` off this host and off the share, like a password: it
is the only way to open the encrypted part. Copy `manager-backup.pem`, the
certificate, to this host.

### 4. Prepare the host

Install the tools (*Requirements*, *The host*). Without `--bridge`, libvirt's NAT
network `default` must be running. Debian and Ubuntu define it but don't start it:

    virsh net-start default && virsh net-autostart default

### 5. Get the bundle

Everything comes in one file, `bootfact-0.2.2.tgz`.

Download it to the KVM host from <https://www.bootfact.org/releases>.

Unpack the installer from it, and run it from where it lands (a copy elsewhere
goes stale when you download a newer bundle):

    mkdir -p /root/bootfact-kvm && cd /root/bootfact-kvm
    tar xzf /path/to/bootfact-0.2.2.tgz bootfact/deploy/kvm/bootfact-kvm-install.sh
    ln -sf bootfact/deploy/kvm/bootfact-kvm-install.sh .

With a newer bundle, run the same `tar` line again: the link follows.

**A release is signed.** The install checks the signature and shows the key
that made it, as `SHA256:...`. Compare that with the release key's fingerprint
on <https://www.bootfact.org/> (and in the README) before you go on: the checksums inside the bundle only
prove it arrived whole, and the signature proves it is ours. Your manager then
keeps that key, and takes later releases only if they are signed by it.

A bundle you build yourself from the source (`deploy/kvm/build-bundle.sh`) is a
development build and not signed: `--plan` and the install take it only with
`--unsigned`, and the manager then keeps no key (see [Update it](#update-it)).

### 6. Write the options down, and check the host

**Many options?** Put them in a file and pass `--config install.conf` instead; the
bundle has an example with every key, `bootfact/deploy/kvm/install.conf.example`.
Each key is the option's name with `_` for `-` (`agent_address: 192.0.2.51/24`).
An option also given on the command line wins over the file, and `--plan` reads
the file the same way. Every option is in [Options](#options).

Then check the host. This changes nothing:

    ./bootfact-kvm-install.sh --plan --bundle /path/to/bootfact-0.2.2.tgz \
        --backup-share nas.example.org:/export/bootfact

or, with the file:

    ./bootfact-kvm-install.sh --config install.conf --plan

Every line says **ok**, **WARN** or **FAIL**:

* **FAIL** stops an install. Each one says what's wrong and, where it can, what
  to install or change. Fix it and run `--plan` again.
* **WARN** is worth reading but doesn't stop anything. The common one: a VM whose
  disk is **raw**. It is backed up whole every time.
* At the end, *An install would:* lists exactly what the install changes on the
  host and creates. Read it.

## Installation

### Run the install

The same options as the check, without `--plan`:

    ./bootfact-kvm-install.sh --bundle /path/to/bootfact-0.2.2.tgz \
        --backup-share nas.example.org:/export/bootfact

or `./bootfact-kvm-install.sh --config install.conf`. On a LAN bridge, with the
manager's backup:

    ./bootfact-kvm-install.sh --bundle /path/to/bootfact-0.2.2.tgz \
        --bridge br0 --address 192.0.2.50/24 --agent-address 192.0.2.51/24 --gateway 192.0.2.1 \
        --backup-share nas.example.org:/export/bootfact \
        --manager-backup-share nas.example.org:/export/bootfact-manager \
        --manager-backup-recipient manager-backup.pem

`--backup-share` is required: the NFS export the agent keeps the backups on
(*Requirements*, *The NAS*). The first boot mounts it and proves the agent can write
there as root before anything else, and stops with what to fix if not.

### What it does

The install runs the same checks first and stops on any FAIL. Then it shows each
step:

1. **the bundle** is checked against its checksums and its signature, and the key
   that signed it is shown (compare it, see [Get the bundle](#5-get-the-bundle));
2. **the cloud images** (Rocky 9 and Ubuntu 24.04) are downloaded once and checked
   against their publishers' checksums;
3. **addresses** on the private network are chosen, never one already in use;
4. **keys** and the first administrator's password are made;
5. **the host** gets the private network, its firewall zone and the libvirt-only
   account;
6. **the VMs** are created and start installing themselves. You'll see each step
   from inside them as it happens (*installing packages*, *installing the
   manager*, *waiting for the agent's first report*...). This is where most of the
   time goes.

With the manager's backup, the install takes the first backup itself and stops if
it is not whole, so a share or certificate that does not work is found now, not on
the day you need it.

### At the end

It prints:

    Web interface   https://<the manager's address>/
    Sign in as      admin
    Password        xxxxxxxxxxxxxxxxxxxx

**Write the password down now.** It is shown once and kept nowhere. With `--desk`,
it prints the desk's address and its account's password too, once.

If a step fails, the install stops and says which VM and where its log is. Remove
what it made and try again ([Remove it](#remove-it); first
[When something goes wrong](#when-something-goes-wrong)).

## First steps

### Sign in

Open the address in a browser. It warns about the certificate: the manager made
its own. That is expected; accept it for this address. To replace it with a
certificate of your own, see `deploy/README-tls.md` in the bundle.

**No LAN bridge?** The VMs are on libvirt's NAT network, which only the host
reaches. From your own computer:

    ssh -L 8443:<the manager's address>:443 root@<your host>

then open `https://localhost:8443/`.

Sign in as `admin` with the password from the install. Then change it: your name,
top right, *Profile*, *Password*.

### Back up your first VM

1. **Agents:** one site, `KVM-<host>`, with a recent *last report*. If it says
   *stale*, wait 15 minutes; the agent reports every 15.
2. **Schedules:** add a schedule for one of your VMs: the agent `KVM-<host>`, a
   time, the days, and which day takes a full backup.
3. Don't wait for the night: **Dashboard → Back up** on that VM starts one now.
4. **Jobs:** the backup appears as *accepted* (the agent has it), then *success*,
   with what it stored. The first one is a full: it reads the whole disk.
   *success* shows within a minute or two of the backup finishing.
5. Within half an hour the agent **boots a copy** of that backup, with no network.
   **Boot checks** shows the verdict:
   * *booted*: the copy started and its guest agent answered;
   * *inconclusive*: it started but nothing inside could answer, the usual case
     for a guest without the QEMU guest agent installed;
   * *did not boot*: it didn't start.
6. Run **Back up** again, or wait for the schedule: from the second backup on, each
   is an **incremental**, reading only what changed, except on the days the schedule
   takes a full.

### Restore a VM

**Agents → Restore…**, choose the VM, then **Check plan** (writes nothing), then
**Restore into a new VM**. The copy gets a new name, new identity and new MAC
addresses, its network unplugged, and it stays powered off: check it, then
connect it deliberately. Your original is never touched.

**A VM that reaches into the host** - a device passed through (a GPU, a USB stick),
a shared host folder, a serial port writing to a file or an address, firmware
from outside `/usr/share`, a console listening beyond this host - is restored with
all of it, as the original had it, and the result lists each one. A backup is read
from the NAS, so look before you start such a VM: the restore will not start it
for you (**Start it** is refused). A boot check and an instant start run without
these parts and say which they left out.

**When you need it back now**, tick **Start it from the backup** (instant
recovery). The newest backup that passed its boot check runs as a new VM within
seconds, straight from the backups on the NAS, and moves to the host's storage pool while
it runs (`virsh blockcopy`); the result says when the move is done, and from then
on it no longer needs the backup. Tick **Connect its network adapters** as well and
the agent first checks that the original is not running on this host and that its
networks exist here - if not, nothing starts and the result says why. If the move
fails, the new VM is removed (what it wrote meanwhile is lost); the backup is only
ever read. An alert goes out if a VM still runs from its backup after 30 minutes.

## Keeping it running

### Update it

Download the new release's bundle to the host, beside the old one, and as root
there:

    ./bootfact-kvm-install.sh --update --bundle bootfact-0.2.2.tgz --plan
    ./bootfact-kvm-install.sh --update --bundle bootfact-0.2.2.tgz

This host and the manager each check it with the release they have **before
anything in it runs**: it must be signed by a key that release trusts and hold
exactly the files that were signed. A changed download cannot talk its
way past that, because the check is the old release's, not the new one's. Stop if
it says REFUSED. With `--plan` the manager also says what the update would do,
and nothing changes.

Without `--plan` it then updates the manager (a backup of what runs first; it
restarts and proves the web interface serves the new version, and says the
command that puts the old one back if a step fails), and the agent over the
channel the installer set up: the manager signs the update and the agent applies
nothing it did not sign. If you installed with `--desk`, the desk is updated the
same way, right after the agent; `--update` needs no `--desk` for it. Last, this host's own setup is made again from the new release:
the agent's network and its fence, the account `bootfact`, the storage pools and
the backup scratch folder, with the settings of your install, so a fix there reaches you too. The new
release is kept on the manager as `/root/bootfact`, the old one as
`/root/bootfact-previous`. What the manager said is kept on the
host, in `/var/lib/bootfact-install/logs/update-<time>.log`.

The **Agents** page then shows the agent's version beside the manager's (within
15 minutes).

If the agent or the desk was not updated (it was off, say), the manager is
already on the new release: run `--update` again, or, on the manager as root,

    /root/bootfact/deploy/update-agents.sh

which updates the agent and the desk again from the release the manager runs.

A manager installed from a development build kept no key: it takes only another
development build, with `--unsigned`. A manager that kept a key checks every
bundle against it, `--unsigned` or not.

### Lost the admin password?

If another administrator can still sign in, they set a new one on **Users**
(*Reset password* on the account). If nobody can, run on the host, as root:

    ./bootfact-kvm-install.sh --reset-admin-password

It gives the account `admin` a new password and shows it once, as the install
did (the account is made again, as an administrator, if it was deleted). The
VMs have no other way in for you unless you installed with `--admin-key`: the
install leaves a key for this on the host, root-only in
`/var/lib/bootfact-install/host-command/`, which the manager accepts only from
the host's private address and only for this and `--update`. Sign in with the new
password and change it (your name, top right, *Profile*, *Password*).

### Remove it

    ./bootfact-kvm-install.sh --remove

removes the VMs (the desk too) and their system disks, the agent's key from
the host, and the host's key into the manager. The backups stay on the NAS, untouched;
a new install with the same `--backup-share` finds them again. The private network
and the account stay, in case another agent uses them; they do nothing on their
own.

What the manager held goes with it: see the next section.

**Starting again from scratch?** `--remove` does not touch your options file:
`install.conf` stays where you wrote it, and the next `--config install.conf`
installs with the same options again (addresses, site name, shares, the desk). To
start completely fresh, delete it (or move it aside) before the next attempt and
write a new one from `bootfact/deploy/kvm/install.conf.example`. What the install
left on the NAS stays too: the backups on `--backup-share`, which a new install
finds again, and the manager's own backups on `--manager-backup-share`, where a new
install is refused until that share is empty.

## Protect the manager

The backups are on the NAS and outlive the manager. Everything else is
kept **only in the manager**, and Bootfact does not back up its own VMs (the
plan lists them as *Bootfact itself (not backed up by itself)*):

* the accounts, their roles and passwords, and the LDAP settings;
* the schedules and retention;
* the alerts (e-mail, webhook) and their passwords and tokens;
* the offsite copy's settings, and the desk's access keys;
* the keys the manager reaches the agent and the desk with;
* your own TLS certificate, if you put one in;
* the job history and the audit log.

Protecting that is the administrator's part. There are two ways, and they cover
different losses; use both if you can. Either copy holds password hashes, keys
and secrets: keep it like any credential archive.

### The manager's own backup, every night

The manager writes a bundle of its settings, history, accounts and keys to an NFS
export off this host every night at 03:30, and keeps the newest seven. The
accounts, passwords and keys in it are encrypted to a certificate whose private
key stays with you, so the share holds nothing it could use.

To set it up: the export ([Preparation](#preparation), step 2), the certificate
(step 3), and the install with both `--manager-backup-share` and
`--manager-backup-recipient` (see [Run the install](#run-the-install)). `--plan`
shows the certificate it will encrypt to and checks that the NAS answers. On the
manager, `vmbackup appliance` shows the newest bundles.

### When the manager's VM is lost

When its disk failed or was deleted and the agent and this host are not, one
command makes the manager again from its newest backup:

    ./bootfact-kvm-install.sh --restore-manager --bundle /path/to/bootfact-0.2.2.tgz \
        --manager-backup-share nas.example.org:/export/bootfact-manager \
        --manager-backup-recipient manager-backup.pem --manager-backup-key manager-backup.key

Give it the same `--bridge`, `--address`, `--gateway` and `--dns` as the install,
or the same `--manager-reserved` and `--manager-mac`, so the reservation still fits
(or the same `--config install.conf`). It checks the bundle with the release this
host installed, makes a new `bootfact-manager` at the old one's private address,
and installs it with the share mounted but nothing else. Then it sends the key to
the new manager over this host's own key into it; the manager opens its backup with
it in memory, puts back its settings, history, accounts and keys, and starts again.
The agent already trusts those keys, so it reports as before; the command waits
for that and says so. The key is never written to this host's disk or the
manager's: bring it for this alone (a USB stick, say), and take it away after.

* It will not write over a manager that is still there: remove the old VM first and
  move its disk aside (it says how), so nothing is lost by a mistake.
* The bundle must be from this release or an earlier one: a newer manager's
  history may hold what older code cannot read.
* What changed on the manager after its newest backup (at most a day's settings
  and history) is not in it. The backups themselves are on the NAS and lose
  nothing.
* The new manager keeps its LAN address: the same `--address`, or, with a
  reservation, the same `--manager-mac`, which the new VM's network card takes.

### When the host is lost

**`--restore-manager` needs this host as it was:** the install's record, its key
into the manager and the release it installed from, and the agent with its keys.
**When the host itself is lost**, the backups are not: they are on the NAS. A new
install on another host with the same `--backup-share` finds them again (the agent
reports the backups it found), with new keys. The manager's backup cannot be put
back onto that install (its keys open the old agent, not the new one), but it is
still the record of what you had: open it as its `README.restore.md` says and set
the accounts, schedules and alerts up again from it. Making a whole host again in one step is planned for a later release.

### A copy of the manager's VM disk

The whole VM, exactly as it was. Back up
`/var/lib/libvirt/images/bootfact-manager.qcow2` with the tools you use for your
other VMs, and keep the copy off this host. Take one after the install and after
each change of accounts, schedules or alerts. By hand, as root:

    virsh shutdown bootfact-manager      # wait until 'virsh domstate' says shut off
    qemu-img convert -O qcow2 /var/lib/libvirt/images/bootfact-manager.qcow2 bootfact-manager-<date>.qcow2
    virsh start bootfact-manager

While the manager is off, the agent keeps backing up on its own schedule copy;
the manager collects the results when it is back.

To put it back, shut the manager down, copy the disk over
`/var/lib/libvirt/images/bootfact-manager.qcow2` and start it. A copy fits only
the install it was taken from: after `--remove` and a new install, the new
manager and agent have new keys, so the old disk cannot talk to the new agent.

### With neither

A new install starts with none of the above; the backups are found again (*the
agent reports the backups it found*), and the rest is set up again by hand.

## When something goes wrong

| You see | Look at |
|---|---|
| A FAIL in `--plan` | its own line says what to do |
| The install stops at *the cloud images* | the host's internet access, or a proxy |
| The install stops waiting for a VM | Its console log shows the first boot's steps: `/var/log/libvirt/qemu/bootfact-agent-console.log` (or `-manager`). With `--admin-key`, sign in with that key (the account has no password, so not on the console): `ssh bootfact-admin@<its address>` (the private address is in `/var/lib/bootfact-install/installed.env`), and read `/var/log/bootfact-firstboot.log` |
| A first boot says *the LAN gave ..., not ...* | the VM did not get the fixed address you gave: check the DHCP reservation is for the MAC address it names |
| The manager's first boot says the export *already holds another installation's manager backups* | an earlier install's manager, or another host's, backed up there; nothing was written over it. Give the install an empty export, or bring that manager back instead (*When the manager's VM is lost*, `--restore-manager`) |
| The page doesn't open | `virsh domifaddr bootfact-manager`; without `--bridge` reach it through the host ([Sign in](#sign-in)) |
| The site is *stale* on **Agents** | `virsh list`: is `bootfact-agent` running? |
| A backup fails | **Jobs**, open the job: it says why |

### Asking for help

Support needs two things: the manager's bundle (**Support** page, top right) and
this host's side:

    ./bootfact-kvm-install.sh --support

It changes nothing. It gathers the host's facts (system, libvirt, your guests'
disks and checkpoints, the firewall, the host checks, libvirt's journal for the
last 3 days, `--days N` for more) into a folder named
`bootfact-support-host-<time>`. Keys and e-mail addresses are removed; VM and
host names and IP addresses are replaced by placeholders (`vmname-1`), and the key
to them is written **beside** the folder, never in it (`--keep-names` keeps the
names). Read the folder, delete or edit what you'd rather not send, then:

    ./bootfact-kvm-install.sh --support-package bootfact-support-host-<time>

It checks again, refuses if a hidden name came back, and writes a `.tar.gz.p7m`
sealed so only Bootfact support can open it. E-mail that file to the support
address (support@bootfact.org, also on the manager's *Get support* page), your
issue's number in the subject; never the `.names.txt`. Keep that file: our answers
use the placeholders, and it tells you which machine `vmname-1` is. After `--remove`, add
`--bundle FILE`: the redaction runs from the bundle.

**When the install itself failed** there is no manager to make its bundle, and
this host's side is all there is - which is enough:

* every run of the installer keeps what it printed in
  `/var/lib/bootfact-install/logs/install-<time>.log` (the administrator's
  password is shown on the screen only, never written there);
* each VM's first boot is copied to its console, which the host keeps, so what
  went wrong inside a VM that never came up is on the host too (lines that could
  hold a password, token or key stay inside the VM);
* `--remove` keeps both VMs' consoles in `logs/removed-<time>/` rather than
  deleting them.

`--support` takes the newest of all of these. So after a failure: `--support`,
then `--remove`, then try again. E-mail the sealed file as above.

**Reading our answer:** we write in the bundle's placeholders.

    ./bootfact-kvm-install.sh --support-read reply.txt

shows a saved reply in your names, with the key `--support` wrote (the newest in
the current folder, or `--key FILE`). Once the manager is up, open a support case
on its **Support** page and paste that key into it (*A bundle made on a KVM host*):
our replies then read back there, the host's names and the manager's together.

## Reference

### Options

| Option | When |
|---|---|
| `--backup-share nas:/export/bootfact` | **Required**: the NFS export the agent keeps the backups on (*Requirements*, *The NAS*) |
| `--bridge br0` | Your host has a LAN bridge and you want the web interface reachable from your LAN. Without it, the VMs use libvirt's NAT network, and you reach the page through the host (the install prints how) |
| `--address 192.0.2.50/24 --gateway 192.0.2.1` | **Required with `--bridge`**, or the reservation below: the manager's fixed LAN address, where you open the web interface and monitoring and mail reach it, so it never moves. Take one outside the DHCP range. `--plan` checks that nothing answers there |
| `--manager-reserved 192.0.2.50 --manager-mac 52:54:00:12:34:50` | **Or, with `--bridge`:** the manager's address reserved on your LAN's DHCP server for that MAC address, as `--agent-reserved` does for the agent |
| `--agent-address 192.0.2.51/24` | **Required with `--bridge`** (with `--gateway`): the agent's fixed LAN address, set on the agent by the install. The NAS export names it, so it must never move: take one outside the DHCP range. The agent goes out through it (its packages at first boot, offsite copies, the NAS) |
| `--agent-reserved 192.0.2.51 --agent-mac 52:54:00:12:34:56` | **Or, with `--bridge`:** the agent takes its address from your LAN's DHCP server, where you have reserved 192.0.2.51 for that MAC address; no `--gateway` needed, the lease brings it. Make the reservation first: without `--agent-mac`, `--plan` suggests a MAC to reserve. The agent's first boot stops, saying what it got, if the lease is not the reserved address |
| `--dns 192.0.2.1,9.9.9.9` | The DNS servers for the fixed addresses (default: the gateway) |
| `--site MYHOST` | The name the site shows in the web interface (default `KVM-<host name>`) |
| `--timezone Europe/London` | The VMs' time zone (default this host's) |
| `--admin-key ~/.ssh/id_ed25519.pub` | An SSH key for an account `bootfact-admin` on the VMs, for troubleshooting (one OpenSSH public key a line, several allowed, without options; anything else is refused before the install starts). Needed too for offsite copies, whose key goes on the agent ([OFFSITE.md](../OFFSITE.md)) |
| `--ca-file ca.pem` | Your organisation's CA certificates, trusted on every VM the install makes, and kept on the manager so updates keep them |
| `--desk --desk-address 192.0.2.52/24` | Also make the Operator Desktop ([What you get](#the-operator-desktop-optional)), at a fixed LAN address: with `--bridge` and `--gateway`. It needs nested virtualisation, which `--plan` checks |
| `--desk --desk-reserved 192.0.2.52 --desk-mac 52:54:00:12:34:57` | Or the desk's address reserved on your LAN's DHCP server for that MAC address, as `--agent-reserved` does for the agent |
| `--desk-scratch 100` | The desk's scratch disk in GiB (default 50, thin): where files copied out of a backup wait to be delivered, and offsite copies are fetched to |
| `--manager-backup-share nas:/export/manager --manager-backup-recipient manager-backup.pem` | The manager backs itself up every night to an NFS export off this host, its accounts and keys encrypted to your certificate. Both together. See [Protect the manager](#protect-the-manager) |
| `--config install.conf` | The options above from a file ([Preparation](#6-write-the-options-down-and-check-the-host), step 6) |
| `--unsigned` | Install a development build you made yourself ([Get the bundle](#5-get-the-bundle)) |

### What's on your host afterwards

* The VMs `bootfact-manager` and `bootfact-agent` (and `bootfact-desk`), with
  their disks in `/var/lib/libvirt/images/`, each of a fixed size
  (`bootfact-desk-scratch.qcow2` is the desk's scratch disk), set to start
  with the host.
* The libvirt network `bootfact` (isolated: no forwarding, no DHCP), fenced so that
  from it only SSH and the backup ports 10809–10818 reach the host: the firewalld
  zone `bootfact`, or on an nftables host the table `inet bootfact`
  (`/etc/bootfact/agent-network.nft`, loaded at boot by
  `bootfact-agent-net.service`) and, with ufw active, two ufw rules on
  `sb-agent0`. The storage pool `bootfact-nvram`, `/var/lib/libvirt/images/bootfact-scratch`.
* The storage pool `bootfact-restore` (`/var/lib/libvirt/images/bootfact-restore`):
  where restored VMs and boot checks put their disks, when your host has no pool
  called `default`. Installing libvirt makes none; virt-install and virt-manager
  make one the first time they are used. Where `default` exists, it is used.
* The account `bootfact` (no password, no shell for people): one key per agent,
  each allowed only to talk to libvirt, only from its agent's address.
* The downloaded cloud images, in `/var/lib/libvirt/images/bootfact-cache/`.
* The host's key into the manager, for `--reset-admin-password` and `--update`, and the manager's
  host key it checks: root-only, in `/var/lib/bootfact-install/host-command/`.
* The VMs' first-boot consoles: `/var/log/libvirt/qemu/bootfact-agent-console.log`, `bootfact-manager-console.log` (and `bootfact-desk-console.log`).
