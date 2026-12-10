# Changelog

What changed from one public release to the next. Releases are signed: the install
and every update check the bundle against the release key before anything changes.

## 0.2.2: the first public release

* **No password or token on a command line during install, reset or rotation.** The
  KVM manager's first boot and `--reset-admin-password` passed the administrator's
  password to `create-admin.php` as an argument, and `rotate-secrets.sh` passed the
  new database password and the API tokens the same way: any local account could
  read them while the command ran, and an execve audit rule kept them in the
  journal. They now go on standard input (`create-admin.php --password-stdin`) or
  in a root-only file.
* **A KVM agent's Python libraries are the release's, checked.** Its first boot
  installed PyYAML, pyvmomi and pywinrm from PyPI as root, unpinned and unhashed.
  It now installs PyYAML and pyvmomi at the versions and hashes in the release's
  `requirements.lock`, and no pywinrm, which only a Hyper-V agent uses.
* **The KVM install's smaller fixes.** The manager no longer keeps a second copy of
  the report, job and journal keys in its seed folder after first boot; an
  `--admin-key` file with several keys or a colon in a comment no longer breaks
  every VM's cloud-init (each key is checked first); and `--support` after a
  successful install uses the bundle the host kept instead of stopping.
* **The way back in works for a deactivated `admin`.** `create-admin.php
  --reset-password` (and the KVM host's `--reset-admin-password`) also makes the
  account active and local again; before, a deactivated or directory-owned `admin`
  got a new password it still could not sign in with.
* **`rotate-secrets.sh` works without Zabbix.** It proves the new monitor token
  against `/monitor` itself and tries the Zabbix agent's script only where
  monitoring was set up; on a KVM manager it stopped with an error after the
  secrets were already replaced.
* **A re-run of `install.sh` keeps `/etc/vmbackup` unlistable to the web server**
  (it reset the folder to 0750 over `install-web.sh`'s 0710), and a CA added by
  hand whose name starts with "Fleet" is no longer removed by the next update's
  fleet sync.
* **The manager's report key on a KVM agent can only read the report.** The KVM
  install put it in the agent's `authorized_keys` without its restrictions, so it
  opened a shell as `operator`, from any address. The agent now forces it to the one
  command that prints the report, and accepts it and the job key from the manager's
  address only; updating an agent installed earlier mends both lines (the old file
  is kept with the update's backup).
* **A storage move mounts its share below `/mnt` and nowhere else.** A storage job
  could name any mount point but `/`, so a manager bug or a leaked dispatch key
  could mount an export over `/usr/local/sbin` or `/etc/sudoers.d` as root. The
  mount point and repository must now be plain paths below `/mnt`, the NAS location
  can no longer read as a `mount` option, and every share the agent mounts itself
  is mounted `nosuid,nodev`.
* **Root no longer follows links the agent account or the push account plants.**
  The job runner files jobs into `done/` and `bad/`, writes its own-schedule jobs
  and reads job files without following a symlink in `jobs/`; the push-area guard
  refuses a push folder that is a symlink and changes, empties and mounts over the
  folder it checked, not whatever the name points at by then.
* **A backup read from the share no longer reaches the host when it is started.**
  A boot check and an instant start of a KVM guest go without what its saved
  definition links to the host (passed-through devices, host folders, serial ports
  to files, firmware outside `/usr/share`, an emulator or QEMU arguments of its
  own) and say what they left out; a Docker restore check skips a project whose
  running containers need privileges, devices or the host's namespaces. An
  ordinary restore keeps all of it, as the original had it, lists it, and is
  never started by the restore job. Each image of a KVM chain is checked against
  its recorded digest before it is rebuilt.
* **A WinRM connection through a proxy is pinned too.** With `HTTPS_PROXY` set,
  the certificate pin was checked only on direct connections.
* **A backup cut off by a restart runs once more, and then stops.** A job the
  agent was in the middle of when its runner died started again on every timer
  tick. A capture now gets one more run; anything else, or a capture interrupted
  twice, is reported failed ("interrupted") for the manager to send again.
* **A storage copy stops at its three-hour limit** even when rsync is quiet - one
  large image, or a share that stopped answering - instead of running on until the
  whole job unit was killed with no result.
* **A pushed Hyper-V delta keeps its descriptor until it is filed**, so a delta
  still arriving or waiting to be retried is no longer orphaned.
* **A malformed `site.yaml` no longer stops every agent command**; it declares
  nothing, and the agent says once which file it could not read.
* **A storage job is checked like every other job** (its id stamp and
  idempotency key), and a job whose parameters are not an object is refused with a
  reason instead of an error.
* **Signing in to the web interface, hardened** (a local review of 0.2.2):
  * A directory account never signs in as a local account of the same name. A
    directory user called `Admin` (names compare without case or accents) signed in
    as the local `admin`, with its role, on the directory's password.
  * Without a service account, the directory is asked which account the password
    was checked for, and that must be the account found: `CHILD\admin` signed in as
    this domain's `admin`, with its groups.
  * The name stored for a directory account is its entry's own, never the spelling
    typed: `alice@realm` could make a second, active account beside a deactivated
    `alice`.
  * The lockout counts the account, not the spelling (`a1\alice`, `a2\alice`, ...
    each had a fresh allowance), and attempts sent at once see each other, so no
    more than `max_attempts` are checked.
  * An `ldap://` server under the default `ldaps` encryption is refused; it bound
    every password in clear text.
  * A session revoked while a request was running (a password change, "sign out
    everywhere") is no longer written back by that request.
  * A sign-in with a long or broken name is still recorded in the audit log; the
    database refused the row, and the failure left no trace.
  * A group named in `group_role_map` by its CN alone only counts inside
    `group_base_dn` (else `base_dn`), not a group of that name anywhere.
  * A site pushing its report needs its own token, `vmbackup sites --report-token
    NAME`, good for that site only; the shared `sites.token` itself is no longer
    accepted. Agents that the manager fetches from are unaffected.
  * A directory server that cannot be reached is no longer reported as a wrong
    password: the sign-in page says the directory could not be reached, and the next
    server in `hosts` is tried. `deploy/check-ldap.php` says so too, and says when no
    password was typed instead of sending none.
* **A manager upgrade is checked by the release installed, not by the new one.**
  The documented command ran the new release's own `upgrade-manager.sh`, whose only
  check was the new release's own `source.sh`: a changed download could skip it,
  install as root and be signed for every agent. The command is now the installed
  release's `verify-release.sh NEW --upgrade`, which runs the upgrade only once the
  new release passed; `upgrade-manager.sh` refuses to run from a release any other
  way on a manager that pins release keys.
* **A manager installed with `deploy/install.sh` pins the release keys**, as the KVM
  and Docker installs do. It pinned none, so its upgrades checked a release only
  against the `SHA256SUMS` in the same download. It now checks the release it
  installs from, says which key signed it, and takes an unsigned one only with
  `--unsigned`.
* **A Docker agent takes no unsigned update**, its own bundle included. With no
  signing key pinned, it ran the agent's bundle unsigned as root, and that bundle
  pinned whatever key it carried, so the manager's genuine updates were refused from
  then on. An agent without the pin is updated by hand once, and `install-agent.sh`
  says when the bundle it ran pinned no key.
* **A manager upgraded by hand follows a change of release keys.** Only the KVM host
  and the Docker install moved the pin to the keys a new release names; a manager
  upgraded with `upgrade-manager.sh` kept the old ones and refused the first release
  signed by the new key only. The pin now follows once the new release is serving.
* **Docker's stop waits for the manager and the desk to finish.** Docker killed
  both after 10 seconds: the manager's API in the middle of a restore or boot check,
  and the desk before it had closed open backups and stopped a scan. The compose
  files now give them the time their own shutdown takes (100 and 190 seconds).
* **The weekly refresh of a Docker manager keeps its way back right.** When only
  the Operator Desktop's image was new, the record `upgrade.sh --back` reads was
  still the last upgrade's: going back undid that upgrade, and the clean-up removed
  the desk image that had run until then.
* **A Docker agent moved from its own disk to a share stays on the share.** Installed
  with `--local` and moved by a storage job, the agent's next update put the backups
  back on the old disk.
* **`add-desk.sh` leaves other desks alone.** Moving the local desk's operator
  address removed the operator address of every remote desk too; removing the local
  desk deleted the access key the remote desks use; and a local desk added after a
  remote one took the same launcher port, a config the manager refuses. The local
  desk now gets a free port, and the manager checks the new config before it is
  written, as `remote-desk.sh` does.
* **Malware scans work with ClamAV 1.5.** Ubuntu 24.04's updates now bring ClamAV
  1.5, whose configuration there (`FIPSCryptoHashLimits`) loads a signature database
  only beside its separate `.cvd.sign` file. The manager's own ClamAV fetches none,
  so after its first delivery of new signatures the operator desktop's scans recorded
  every backup as *incomplete*. The manager now fetches each database's `.cvd.sign`
  from ClamAV and delivers it with the database, to the agents' weekly system scan
  too (which runs ClamAV with settings of its own, and was not affected).
* **A scan checks it can scan before it starts.** If the ClamAV daemon cannot scan,
  the operator desktop scans with `clamscan` instead; if neither can, it records
  nothing and the manager reports that the desktop's scans cannot run.
* **Docker projects are checked after every backup.** The agent restore-checks each
  project whose newest backup has no verdict yet, on a timer, as the other agents
  boot-check their VMs. Its containers have 15 minutes to report healthy, and one
  still starting (reporting *unhealthy* meanwhile) is waited for. Before, a Docker project was checked only when one was asked
  for from the manager, so a project whose checked backups had aged out was not
  checked again.
* **An incomplete scan is tried again the next night.** Before, a backup whose scan
  could not read every file kept that *incomplete* verdict until a newer backup came
  or its weekly full scan was due.
* **The operator desktop scans inside the sites' backup windows** where production
  hours are set: after the night's backups and boot checks, stopping when production
  hours begin, and going on from where it stopped the next night. Without
  production hours it still scans at 09:30.
* **A Docker backup is scanned as a stream.** The operator desktop reads each of a
  project's archives once, from start to end, handing every file to ClamAV as it
  passes, instead of opening the archive as a folder; a project with several GB in
  one archive was read at a fraction of a MiB per second and could not finish in a
  night. A scan that is stopped goes on the next night from the archive it reached.
* **An incomplete scan says which files it could not read,** and why.
* **A guest whose `/etc/fstab` names its root by `PARTUUID` is opened and scanned.**
  Debian's cloud images do. The operator desktop's libguestfs (Ubuntu 24.04) could
  not place such a root, so the backup opened with nothing mounted: every scan of it
  was *incomplete*, it never became known-good again, and its files could not be
  browsed. The desktop now places what the guest's `/etc/fstab` mounts and
  libguestfs leaves out itself (by UUID, label, `PARTUUID`, `PARTLABEL` or device
  name). A mount that dies is explained, with libguestfs's own trace on
  `vmbackup-browse open --debug`, and no longer stops every close after it.
* **A backup opened in part is never scanned clean.** When a filesystem the
  guest's `/etc/fstab` mounts could not be found or mounted, the backup still
  opened with the rest, saying nothing, and a scan of what was there could record
  it *clean*. Opening it now says what is not mounted, and the scan records
  *incomplete*, naming it. A disk left out of the backup on purpose (Proxmox's
  `not_backed_up`, `backup=0`) is not held against it: when every filesystem the
  backup holds is mounted, what `/etc/fstab` names beyond them is said to be not in
  this backup, and the scan can still be clean.
* **The manager says why a scan was incomplete.** An Operator Desktop kept the reason
  (the files it could not read, what was not mounted) but sent only the verdict, so
  the manager could say only *incomplete*. The reason now reaches it: on the
  Repository page's scan badge, in the weekly proof report, and the Agents page
  names which machines' scans were incomplete.
* **A Docker project's last good backup is the last one that both restored and
  scanned clean.** Retention never removes a machine's last known-good backup, but
  for a Docker project that meant *scanned clean* alone, so a backup whose restore
  check failed could count, and the count could remove the last one that restored.
  Where a project's restore check decides (it has a health check), a backup now
  counts only when its check passed and it scanned clean, as a VM's must boot and
  scan clean. A project no check can prove keeps *scanned clean*.
* **A clean scan counts for a machine whose name is not its folder's.** The
  operator desktop reports a scan under the machine's name; retention looked it up
  under the backup's folder, so a VM stored under another folder name (one with
  spaces in its name, for example) never had a known-good backup kept, however
  clean its scans.

## 0.2.1 (built 2026-11-27, not published)

* **The Repository page shows how far each machine's backups are proved**, in a new
  *Proved* column: green when every check that applies to it was done on its newest
  backup and passed, yellow when some were, grey when nothing is proved yet, red when
  a check failed. Beside it, one badge per fact: booted, scanned, re-read against its
  digests, sealed offsite and kept as the newest proved good. Booted and kept count
  only where a machine is proved by booting (a VM, not a Docker project); re-read and
  sealed only for the newest backup.
* **A new alert when boot checks stop:** a VM proved once but not since, though newer
  backups came, for more than 3 days, means its checks are refused or not running.
  It reaches the dashboard, the daily digest and the alert e-mail.
* **Malware signatures are "old" only against what ClamAV has published.** When ClamAV
  itself pauses, the manager, the agents and the desk no longer alert after 48 hours;
  past a week the alert says the pause is ClamAV's.
* **Upgrading the manager takes its agents and desks along** (`deploy/upgrade-manager.sh`;
  `--manager-only` leaves them). A KVM host's update already did.
* **The Schedules page** says what an agent-kept schedule's backups show about full
  backups (incrementals with the date of the last full, or a full every time),
  instead of always "each capture is a full".

## 0.2.0 (built 2026-11-24, not published)

Bootfact Backup for plain KVM hosts and Docker projects: the manager, the libvirt
agent and the Docker agent.

* **KVM**: incremental backups from libvirt's dirty bitmaps over pull-mode NBD
  (qcow2 disks; others are backed up whole), the guest frozen through the QEMU guest
  agent, UEFI NVRAM kept; restores as new VMs, network unplugged, from the newest
  backup or one named by its run or a UTC time; a boot check
  of a copy with no network after every backup; *Start it from the backup*, a VM running from
  its backup within seconds and moved to the storage pool while it runs.
* **Docker**: each Compose project (or lone container) with its volumes, bind
  mounts, compose files and images, crash-consistent, paused, stopped or with a
  database dump first; restore checks that start the backup under a throwaway name
  on an isolated network and judge the health checks.
* **Install**: one command on a KVM host (`bootfact-kvm-install.sh`, with a
  `--plan` that changes nothing), or the manager as a Compose project with the agent
  beside it on a Docker host (`deploy/container/install.sh`); both remove
  themselves again and keep the backups unless told otherwise (a KVM reinstall
  reuses them, and its `--plan` says so). On KVM the agent keeps the backups on an
  NFS export on your NAS (`--backup-share`), never on the host, so every VM it
  makes has a size you know before installing; the desk reads them from the same
  export, read-only. Every VM on
  the LAN has a fixed address, static (`--address`, `--agent-address`,
  `--desk-address`, with `--gateway` and `--dns`) or reserved for its MAC on the
  LAN's DHCP server (`--manager-reserved` and `--manager-mac`, and the same for the
  agent and the desk), each checked at the VM's first boot; the options can come from a file (`--config
  install.conf`); a lost administrator password is replaced from the host
  (`--reset-admin-password`), shown once; the manager backs itself up every night
  to an NFS export off the host, its accounts and keys sealed to your certificate
  (`--manager-backup-share`, `--manager-backup-recipient`), the first backup taken
  during the install; a lost manager VM is made again from it with one command
  (`--restore-manager`, the key sent to the new manager and used in memory only),
  and the agent reports to it as before.
* **The manager**: schedules, retention, alerts by e-mail and webhook, accounts
  with roles, LDAP and an audit log (each account changes its own password, and
  can sign out its other sessions), an integrity sweep of the repository, a
  monitoring endpoint with a Zabbix template, support bundles, and a backup of the
  manager itself. Retention never removes a VM's newest backup proved to boot (and,
  with a desk, scanned clean), whatever its count says. The Dashboard, Jobs and Agents pages say what happens in plain
  words: which backup of which VM an agent accepted, and what it reported back.
  A site's repository running short of space (over 90% used or under 20 GiB free,
  both settings) is an alert, a digest line, a mark on the Agents page and a
  Zabbix trigger.
* **The Operator Desktop** (optional; a third VM on KVM, a container on Docker):
  single files out of any backup, opened read-only and delivered to a network
  share; a daily ClamAV scan of every newest backup, each finding checked against
  Microsoft's signatures, with ClamAV's signatures fetched by the manager and checked
  on the desk, so the desk needs no way out to ClamAV; offsite copies fetched back
  and checked. Reached only through operators' own tunnel keys, issued and revoked
  in the web interface. A desk the manager has stopped hearing from, one left on an
  older release, or one not mounting a repository it is configured for is an
  e-mail once a day while it lasts.
* **Malware scans of the appliances**: the manager, a KVM site's agent and the
  desk each scan their own system weekly with ClamAV, with the signatures only the
  manager fetches; findings and overdue scans are alerts and monitoring items.
* **Offsite copies**: each night the agent copies its newest chains to an S3 bucket
  with Object Lock, encrypted to a certificate whose private key stays off every
  machine; a monthly archive to a second bucket; alarms for late copies and for a
  bucket that stopped deleting.
* **Updates**: from the installed copy, the new release checked against the pinned
  release keys, a backup taken first; the manager then updates its agents, and a
  KVM host's desk, over the signed channel. On KVM, one command on the host
  (`bootfact-kvm-install.sh --update --bundle FILE`, `--plan` first). The manager
  shows its release, whether it is signed and how it is updated (*Get support*); it
  never checks for new releases by itself, and neither does pip while it installs
  the Python libraries the release pins by hash. A release signed by a pinned key
  can change the release keys: they are pinned once the manager runs it, never by
  a check (`--plan`, `--check`) or an upgrade that stopped, and a Docker manager
  restored from an older backup with a newer release pins the release's keys, not
  the retired ones the backup had.

**Coming in later releases:** the VMware vSphere, Hyper-V and Proxmox agents, and
Windows and Linux computers, recovered whole on new hardware.
