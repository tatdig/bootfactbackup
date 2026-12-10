# Bootfact Operator Desktop

One per site: a Linux desktop (Ubuntu 24.04, Xfce) where a person opens the site's
backups **read-only**, takes out the files they need, has every newest backup
scanned for malware, and fetches offsite copies back. It runs no backup work and
changes no backup.

It can read every backup at its site, so it is the most sensitive machine there:

* **The backups are read-only twice.** The repository reaches the desk read-only
  (on KVM the agent exports it over NFS to the desk's address alone, and the desk
  refuses to mount an export that accepts a write; on Docker it is a read-only
  volume), and every backup is opened read-only on top of that.
* **Nobody reaches its desktop from the network.** Remote Desktop listens on the
  desk's own 127.0.0.1. An operator gets there only through an SSH tunnel opened
  with their own key, which an administrator issues on the manager and can revoke.
  The key opens that one tunnel and nothing else: no shell, no other port.
* **No files out through Remote Desktop.** It brings no drives onto the desk, and
  copy-paste carries text and images both ways but files only *into* it. The way
  meant for files is a network share (*Getting files out*, below). **The desk does
  not filter its network, though:** it reaches what its network reaches, and its
  user has a terminal. Anyone with a key and the desk's password can send a file
  anywhere the desk can connect. If that matters, limit the desk's outbound traffic
  at your firewall, to the share you deliver to, your DNS and the offsite bucket.
  The desk needs no way out to ClamAV: the manager sends it the signatures.

## Installing one

* **On a KVM host:** add `--desk` to the install
  ([docs/kvm/INSTALL.md](../../docs/kvm/INSTALL.md)). It makes a third VM,
  `bootfact-desk`, with a thin scratch disk (`--desk-scratch`, 50 GiB by default),
  and sets everything up: the agent's export to the desk, the manager's keys to the
  desk, and the desk's entry on the manager.
* **On a Docker host:** `deploy/docker/add-desk.sh --here SITE`, a container beside
  the manager ([docs/DOCKER.md](../../docs/DOCKER.md), section 4); where the manager
  runs elsewhere, `add-desk.sh --remote SITE` on the Docker host and
  `remote-desk.sh` on the manager (the same section).

Both print the desk account's password once (the account is `desk`). On KVM it is
in the install's output; on Docker it is also kept root-only in
`/opt/bootfact-docker/desk/desk.pass`.

## Reaching it: an operator's tunnel key

In the web interface, **Agents → Operator access to the restore desks**, an
administrator issues a key for one operator and one desk. The page hands over the
key once, with a Windows launcher, `connect-<desk>.bat`. The launcher opens the
tunnel with the desk's host key pinned, starts Remote Desktop through it to
`127.0.0.1`, and closes the tunnel when Remote Desktop exits. The operator signs in
as `desk` with its password.

The manager keeps only the public half and sends each desk its complete list every
15 minutes, so a revoked key is gone from the desk within 15 minutes (a key issued
or revoked on the page is sent at once). A lost key is replaced, never recovered:
*Rotate* issues the new one, and the old one stops working once the new one has
been used, or after a grace period. The page shows when each key last opened the
tunnel.

From a computer that isn't Windows, the same tunnel by hand (Remote Desktop to
`localhost:13389` afterwards):

    ssh -N -L 13389:127.0.0.1:3389 -i <key> tunnel@<desk address>     # -p 2222 for a Docker host's desk

## Using it: the "Bootfact Backup Tool" icon

On the desktop, **Bootfact Backup Tool** opens a keyboard menu (arrows, Enter, Esc
to go back):

* **Open a backup and browse its files.** Pick the machine, then the date (newest
  first, each marked full or incremental). The backup opens read-only and the file
  manager opens on it, laid out as the machine saw it. A KVM guest's disks are read
  through libguestfs, NTFS, ext4, XFS and LVM included; a Docker project's archives
  are browsed as folders. The last five backups opened are at the top of the menu.
* **Copy to scratch.** In the file manager, right-click a file or folder in an open
  backup: it is copied to `/srv/scratch/restored/<backup>/`, never over an earlier
  copy. *Open the scratch folder* shows what was copied.
* **Close backups.** Close what you opened when you are done.
* **Scan a backup for malware**, and **Scan results**. See *Malware scans* below.
* **Offsite copies**: fetch a backup back from the bucket, or remove fetched ones.
  See *Offsite copies* below.

On a Docker host the desk can't mount anything, so it **unpacks** a backup to open
or scan it, into its own volumes on the host's disk, and deletes the copy when the
backup is closed. Leave room for it ([docs/DOCKER.md](../../docs/DOCKER.md),
section 4).

## Getting files out

Files leave the desk by a network share. In the file manager,
press **Ctrl+L**, type the share as `smb://server/share` and Enter, sign in with an
account that may write there, and copy from the scratch folder onto it. Use a
share meant for this, readable only by the people the files are for.

When you are done, clear `/srv/scratch/restored`: what is there is a copy of
someone's data.

## Malware scans

Every night the desk scans the newest backup of every machine that has no verdict
yet, with ClamAV and the day's signatures, inside the sites' backup windows: once
the night's backups and boot checks are done (an hour into the window at the
earliest, halfway through it at the latest), and stopping when production hours
begin; a machine not finished by then goes on from where it stopped the next
night, if its newest backup is still the same one, and is reported if that keeps
happening. The manager tells
the desk when, from the production hours set for each site. Where none are set, the
scan runs at 09:30 in the desk's time zone. The
manager fetches the signatures (freshclam, every two hours) and sends the desk those
newer than its own; the desk installs only files ClamAV's signature verifies. Until
the first delivery a new desk fetches its own. After
the first full scan of a machine, a nightly scan reads only the files that are new
or changed since its last verdict. Each machine still gets a full scan once a week,
so malware identified only since is found in files that didn't change. The
manager fetches the verdicts: an **infected** backup is a problem of its site (the
alerts, the **Agents** page, the monitoring endpoint). The monitoring endpoint also
reports a desk the manager hasn't heard from, and one whose signatures stopped
updating ([docs/MONITORING.md](../../docs/MONITORING.md)).

ClamAV's generic rules misfire on some large Microsoft binaries. So every finding
is checked at once: the file's Microsoft signature must be valid and the file
unchanged since it was signed, judged at its signing time. Only then is it marked a
*likely false positive*; anything else stays *treat as real*. An administrator may
then **allow that exact file** on the manager (**Agents**, *Malware findings from
the operator desktops*, by its SHA-256 and size, audited). Every rule stays on for everything else.

**The desk's own system** is scanned too, once a week (`vmbackup-syscan`, tried
hourly, not while a scan of the backups runs): every local filesystem, never the
backups. Its findings reach the manager like every appliance's
([docs/ADMIN-GUIDE.md](../../docs/ADMIN-GUIDE.md), *Security essentials*).

## Offsite copies

When the site's own backups are gone or can't be trusted, *Offsite copies → Fetch a
backup from the offsite copies* brings one back from the bucket. The operator brings
a read-only key for the bucket and the secrets key (`.pfx`, pasted as text) each
time, and neither stays on the desk. The copy is checked, then opened like any
other backup, marked **OFFSITE**. Setting up the copies, and the fetch step by
step: [docs/OFFSITE.md](../../docs/OFFSITE.md).

## Keeping it up to date

* **KVM:** `deploy/update-agents.sh`, run on the manager after an upgrade, updates
  the desk too. It sends the desk a bundle signed by the manager's update key, and
  the desk applies nothing else. The desk is installed again from it with the
  options it was installed with, and keeps its mounts, keys and verdicts. A running
  malware scan is waited for first.
* **Docker:** `upgrade.sh` builds the desk's image with the manager's, for a new
  release and in the weekly refresh, and `upgrade.sh --back` returns to it. A desk on
  a Docker host of its own (`add-desk.sh --remote`) is updated by
  `deploy/update-agents.sh`, over that host's update channel, as a KVM desk is.
* **Any desk** reports the release it runs; monitoring and the dashboard flag one
  still on another release than the manager's a day after the manager took it.
  `backup.sh` keeps the desk's SSH host keys, tunnel keys and verdicts, and
  `restore.sh` puts them back.

## Removing it

* **KVM:** `--remove` takes away all the VMs, the desk included.
* **Docker:** `deploy/docker/add-desk.sh --remove` takes the desk out of the project
  and off the manager. Its volumes are kept unless you add `--delete-data`.

## What is installed

The tools on the desk, all from this folder: `vmbackup-browse` opens and closes
backups (and is the only way they are opened). `vmbackup-browse-menu` is the menu,
and `vmbackup-copy-to-scratch` the file manager's action. `vmbackup-scan` runs the
malware scans and their check, `vmbackup-offsite` the offsite fetches, and
`vmbackup-desk-access` takes the manager's key list, and `vmbackup-syscan` (from
`deploy/clamav`) scans the desk's own system weekly. `install-desk.sh` installs all
of them (the KVM and Docker installs run it).

The desk account runs the tools that need root only through
`/etc/sudoers.d/50-vmbackup-desk`, and each confines itself: it opens backups only
from `/mnt/repo`, into `/mnt/browse` or the scanner's own folder. The manager logs
in to the desk with two keys, each forced to one command: `vmbackup-scan exchange`
(its allow-list in, the verdicts out) and `vmbackup-desk-access exchange` (the key
list in, the desk's state out). On KVM a third key, on an account of its own, only
hands over a signed update.
