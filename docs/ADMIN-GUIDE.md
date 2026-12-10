# Administrator guide

For whoever builds Bootfact Backup and keeps it running: the manager, the site
agents, the storage, the Operator Desktops, monitoring and security. Day-to-day use - backing up,
checking, restoring - is in the [operator guide](OPERATOR-GUIDE.md). To install it
on one KVM host or one Docker host, start with [kvm/INSTALL.md](kvm/INSTALL.md) or
[DOCKER.md](DOCKER.md); this guide is for running it, and for more than one host.

This guide is the map. Each section says what to do and links to the document
that holds the detail; it does not repeat it.

## 1. The shape of the system

```
                MANAGER  (schedules, web UI, catalogue, alarms, e-mail)
                   |   jobs out / reports in - never backup data
     +-------------+-------------+-------------------+
     |             |             |                   |
  SITE A        SITE B        SITE C               ...
  agent  ->  the site's own repository (a NAS share)
     ^
  the site's machines: the VMs of a KVM host, or the projects of a Docker host
```

* **One rule above all: a site's backups stay on that site.** An agent writes only
  to its own site's repository, and a restore puts a machine back on the same site.
  Nothing copies backups between sites.
* The **manager** holds no backup data. It sends jobs (capture, verify, boot
  check, restore, prune) to agents over SSH, collects their reports, schedules,
  shows everything in the web UI and raises alarms. It backs up and restores
  nothing itself: every machine belongs to a site and its agent.
* An **agent** is a small Linux VM next to what it backs up (the Docker agent runs
  on its Docker host itself). One kind per agent:

  | Kind | Backs up | Set-up document |
  |---|---|---|
  | `libvirt` | the VMs of a plain KVM host (dirty-bitmap incrementals over NBD) | [kvm/INSTALL.md](kvm/INSTALL.md), [deploy/libvirt/README.md](../deploy/libvirt/README.md) |
  | `docker` | Docker projects (volumes, database dumps, the host's files) | [DOCKER.md](DOCKER.md) |

  In later releases, under the same licence: `vmware` (vSphere VMs, by hot-add or
  VDDK, with changed-block tracking), `hyperv` (Hyper-V VMs, the host pushing
  frozen checkpoints), `kvm` (Proxmox VE, by vzdump or incrementals through a
  backup provider) and `windows` (Windows and Linux computers, recovered whole on
  new hardware).

* An **Operator Desktop** per site, if you want one, is a remote desktop that opens
  that site's backups read-only to take single files out, scans every newest backup
  for malware, and fetches offsite copies back: on a KVM host a third VM (the
  install's `--desk`), on a Docker host a container (`add-desk.sh`). Section 6.

How the pieces talk, and why: [MANAGER-AGENT.md](MANAGER-AGENT.md).

## 2. The manager

**Install** on Rocky Linux, as root, from the repository checkout or an unpacked
release:

```bash
sudo deploy/install.sh        # Python package, config, systemd service, API token
sudo deploy/install-web.sh    # httpd + php-fpm + MariaDB, the web app, TLS, vhost
```

`install-web.sh` prints the first administrator's password **once**. Both scripts
are safe to re-run.
From a release, `install.sh` first checks it against its `SHA256SUMS` and its
signature, says which key signed it (compare it with the one on
https://www.bootfact.org/), and pins the project's keys in
`/etc/vmbackup/release-signers`: every later release is checked against them. An
unsigned development build installs only with `--unsigned`, and pins nothing.
The KVM install builds the manager as a VM of its own
([kvm/INSTALL.md](kvm/INSTALL.md)), and on a Docker host it runs as a Compose
project ([DOCKER.md](DOCKER.md)); both run these two scripts inside.

| What | Where |
|---|---|
| Backend configuration (sites, retention, e-mail, the manager's own backup) | `/etc/vmbackup/config.yaml` (example: `deploy/config.yaml.example`) |
| Web configuration (app name, database, sign-in providers) | `/etc/vmbackup/web-config.php` |
| The API token the web UI uses | `/etc/vmbackup/api.token` |
| Installed backend | `/opt/vmbackup-venv` (a Python package: an update is `pip install`, not a file copy) |
| Installed web files | `/opt/vmbackup/frontend` |
| Services | `vmbackup-api`, `httpd`, `php-fpm`, `mariadb` |

**Health:** `vmbackup doctor` (configuration, connectivity, the integrity
sweep's last verdict) and `vmbackup storage` (repository space). The web UI's
*Settings* page shows the configuration the API runs with.

**Updating the manager** - one command, with the new release unpacked on the
manager, as root (on a Docker host: [DOCKER.md](DOCKER.md), *Update it*; on a KVM
host: [kvm/INSTALL.md](kvm/INSTALL.md), *Update it*):

```bash
/opt/vmbackup/release-check/verify-release.sh /root/bootfact-new --upgrade --check   # changes nothing
/opt/vmbackup/release-check/verify-release.sh /root/bootfact-new --upgrade           # back up, install, restart, prove
```

The check is the installed release's, never the new one's: a release cannot vouch
for itself, since whoever changed it could change its checks too. It takes the new
release only signed by a key the manager pinned at install (`/etc/vmbackup/release-signers`)
and with every file as signed, and only then runs the new release's
`deploy/upgrade-manager.sh` with the options after `--upgrade`; that script refuses
to run any other way. A manager installed from an unsigned development build
(`install.sh --unsigned`) pins no key, and runs `deploy/upgrade-manager.sh` itself.

The upgrade refuses a manager with jobs of its own running; backs up the package,
the web files, the configuration and a consistent copy of the database into
`/root/appliance-upgrade-backup-<UTC>`; installs the backend and the frontend
(`--backend-only`, `--frontend-only`); restarts the API and **waits until
`/api/v1/health` reports the new commit** - the code actually running, not merely
installed - and ends with the command that puts the backup back. **Then it updates
the agents and the desks**, as `deploy/update-agents.sh` below does (frozen sites
skipped): one command takes every machine to the release. One it cannot reach is
named, the others go on, the manager's upgrade stands, and it exits 3; run
`update-agents.sh` again once that machine is back. `--manager-only` leaves the
agents and desks as they are, and so do `--backend-only` and `--frontend-only`. The *Agents* page
shows each agent's commit beside the manager's ("same as the manager" / "differs");
agent bundles carry their commit the same way (`vmbackup.build`).

**Updating the agents** - also one command: `deploy/update-agents.sh` (all agents in
`config.yaml`, or name some). It builds one bundle from the release, signs it, and
sends it to each agent over its signed update channel - an agent applies nothing
the manager did not sign - says each result, and goes on after a failure. It ends
with a fleet overview: each agent and desk, what it last reported running, and what
happened to it (updated, already on it, FAILED, or skipped as frozen). Run
without names, it then updates a KVM host's Operator Desktop the same way (a desk
with `update_user` in its `desks:` entry, which the KVM install writes).

Never update agents (or upgrade the manager, which updates them) while the night's backups run (the window your schedules
set). Update them after, once the night's results have been read.

**NAS snapshots of the backup shares.** Each backup dataset gets a periodic
snapshot task on its NAS (daily, kept 2 weeks, after the night window): an NFS
client - an agent, or a mistake - cannot delete a snapshot, so anything deleted or
encrypted on the share stays recoverable. The manager checks every hour that each
task exists, runs and succeeds, and that the newest snapshot is under
`nas_snapshots.max_age_hours` (26); Zabbix (HIGH), the digest and the *Storage* page
say which dataset and why. Setting one NAS up:

1. On the NAS: *Credentials > Users > Add* `bootfact-ro`, no shell, in a group
   that holds the **Read-Only Administrator** privilege (*Credentials > Groups*;
   the privilege lists its groups); then *API Keys > Add* for that user. Copy the
   key. The manager reads through TrueNAS's WebSocket API: its REST API refuses
   every request from a key that is not a full administrator's (HTTP 403).
2. On the manager: `install -m 600 /dev/null /etc/vmbackup/nas/<label>.key` (after
   `install -d -m 700 /etc/vmbackup/nas`), and paste the key into it.
3. `vmbackup nas-snapshots --fingerprint https://<NAS>` prints its certificate's
   SHA-256; compare it with *System > Certificates* on the NAS. A certificate
   renewed automatically (ACME, certbot) changes at every renewal and breaks a pin:
   give `ca_file` instead, a PEM file of the CA that issues it (its root, so a new
   intermediate is followed too). Only that CA is trusted, never the system's
   list, and the certificate must name the `url`'s host, so use the name, not an
   address.
4. In `/etc/vmbackup/config.yaml`:

   ```yaml
   nas_snapshots:
     max_age_hours: 26
     hosts:
       <label>:
         url: https://<NAS>
         key_file: /etc/vmbackup/nas/<label>.key
         fingerprint: "<sha256 from step 3>"   # or: ca_file: /etc/vmbackup/nas/<ca>.pem
         datasets: [<pool>/<dataset>, ...]
   ```

5. `vmbackup nas-snapshots` asks now and prints each dataset; restart the API
   (`deploy/upgrade-manager.sh --backend-only`, or `systemctl restart vmbackup-api`)
   so the hourly check starts.

**The manager's own backup** - two endorsed ways, which cover different losses;
use both where you can:

* **The built-in backup.** A bundle of the manager's configuration, history,
  accounts and keys, the accounts and keys sealed to a certificate whose private
  key is kept off the manager (`appliance_backup.secrets_recipient`). Daily when
  `appliance_backup.enabled` is on, into the manager's storage target, which must
  be a share off the manager (`vmbackup storage --nfs SERVER:/EXPORT`);
  `vmbackup appliance --backup` writes one now, `vmbackup appliance` lists them.
  A KVM install sets all of this up with `--manager-backup-share` and
  `--manager-backup-recipient` ([kvm/INSTALL.md](kvm/INSTALL.md), *Protect the
  manager*).
* **A copy of the manager's whole VM** (or, on Docker, `backup.sh`): everything,
  put back by copying the disk over, on the install it was taken from.

Rebuilding a dead manager: [RUNBOOK.md](RUNBOOK.md), *The appliance itself is dead*.

## 3. Accounts and sign-in

Three roles: **admin** (everything, including accounts), **operator** (start and
cancel backups, restores, checks), **viewer** (read only). Accounts are local
(password in MariaDB) or from **LDAP / Active Directory**, where directory groups
map onto roles — keep one local administrator for when the directory is down.
Details, and the LDAP settings in `/etc/vmbackup/web-config.php`:
[WEB-AUTH.md](WEB-AUTH.md); `deploy/check-ldap.php` tests a directory without the
web interface.

```bash
sudo php deploy/create-admin.php --list
sudo php deploy/create-admin.php --username admin --reset-password   # a lost admin password
sudo php deploy/check-ldap.php --username alice                       # test LDAP without the UI
```

Every sign-in, backup start and cancel, restore and account change is in the
*Audit log*.

## 4. Storage: one share per site

Each site's agent writes to **its own** repository: an NFS export that no other
site mounts (NFSv4.2, with `root` not squashed for the agent's address).

**An agent deployed as a VM never keeps backups on a disk of its own.** Every VM
Bootfact makes has a fixed size, whatever it protects: how much room the backups
need depends on the machines backed up (a 1 TB VM wants 2-3 TB), a disk inside a
sealed VM cannot be grown without a way into it, and a thin one quietly fills the
host's storage. The backups grow on the NAS instead, where adding room changes
nothing on the site.

**An agent running on hardware directly** (a Docker host, a physical machine) may
keep them on local storage: you have root there and size it yourself. It is lost
with that machine, so add an offsite copy.

Two things to set up on the NAS for every repository dataset:

1. **The agent's export**, writable by that agent's address only.
2. **Periodic snapshots** taken by the NAS itself (a lifetime of two weeks or
   more): an NFS client cannot delete them, so a compromised agent cannot erase
   the history. Schedule them outside the capture window.

## 5. Adding a site

1. **Install the agent**: on a Docker host `deploy/docker/install-agent.sh` installs
   it on the host ([DOCKER.md](DOCKER.md)), and ends by running, on the agent:
   (**A KVM host cannot join an existing manager in this release**: the KVM install
   always makes a manager of its own beside the agent, one manager per KVM host. A
   way for a KVM host to join a manager elsewhere, reached at the agent's own
   routable address, is planned for a later release.)
   ```bash
   sudo vmbackup-agent-init --site SITE-NEW --hypervisor <kind> \
        --nas <nas>:<export> --nas-mount /mnt/<mount> --root /mnt/<mount>/vmbackup \
        --appliance-key /root/site-fetch.key.pub --dispatch-key /root/dispatch.key.pub \
        --manager-from <manager address>
   ```
   The two public keys are the manager's (`/etc/vmbackup/site-fetch.key.pub`,
   `/etc/vmbackup/dispatch.key.pub`); the report key can only print the report and
   the dispatch key only reach the job runner, both from `--manager-from` alone.
2. **Kind-specific set-up**, from the agent's document in the table in section 1
   (a KVM host's key, account and fenced network; Docker projects in `site.yaml`).
3. **Tell the manager**: add the site to `sites:` in `/etc/vmbackup/config.yaml`
   (`host`, `user`, `id_file`, `dispatch_id_file`), check the agent's SSH host
   key against the agent's own `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`,
   restart the API. The site appears on *Agents* once it reports (every 15 min).
4. **Schedules** for its machines (operator guide), and the Zabbix host (section 6).

### Freezing a site

An administrator can freeze a site on the **Agents** page: open *Freeze this site…*
under the site, give the reason, type the site's name again (so the wrong site is
not frozen by mistake), and press **Freeze**. A freeze keeps everything
about the site: its `sites:` entry, keys, storage declaration, production hours and
history. From the next round it stops all of this:

- the report fetch, jobs and retries, and the schedules that name its agent;
- scan lists, journal pulls, log-forwarding pushes, and `deploy/update-agents.sh`,
  unless you name the agent on that command;
- every alarm about it: the dashboard, the digest, `/monitor` and Zabbix. Its
  per-site items read clear, it is left out of the estate totals, and its machines
  are never *overdue*.

The site stays on the page as **frozen**, with who froze it, when and why.
**Unfreeze** brings it back from the next round, with no edit anywhere. Missed
schedule slots are not caught up. Both decisions are in the audit log and in
`GET /sites/{name}/lifecycle`.

The manager also pauses the agent. A freeze closes the jobs the site was never
handed and sends its agent a **pause** job. Under the site, the page shows whether
the agent has paused yet. While paused (`/var/lib/vmbackup/paused.json`, from
`vmbackup.agentpause`), the agent's own schedule, sweep and boot check do nothing,
and its job runner refuses every job but **resume**. An unfreeze sends that resume.

Some of this keeps running while paused, on purpose:
- the job runner, so it can hear the resume;
- the report, which says the agent is paused.

The edge cases:
- **A job the agent already holds** is finished before the pause runs.
- **A pause that cannot be delivered** is offered again every round.
- **An agent older than the pause** isn't sent one. The page says its own timers
  keep running until it is updated (`deploy/update-agents.sh NAME`) or switched off.

### Deleting a site

Only a frozen site can be deleted. Under it on the **Agents** page, open *Delete
this site…*, give the reason, type the site's name and press **Delete**.

**What it removes** (`vmbackup.lifecycle.delete`):
- its entries in `/etc/vmbackup/config.yaml` (`sites:`, `journals.hosts`,
  `log_forwarding.sites`). The edit is done as text, so comments stay. The old file
  is kept as `config.yaml.before-delete-NAME-<time>`, and the edit is undone if
  the result doesn't load;
- its schedules, production hours, log-forwarding override and last report;
- its jobs not yet settled. One it was never handed is *cancelled*; one it held
  becomes *lost*, which isn't counted as a failure.

**What it keeps:**
- every job, result and decision, and the audit log;
- its backups on the NAS, which the manager never touches;

The site shows as **deleted** (state *retired*) from that moment, everywhere. The
running API keeps its own copy of the configuration until its next restart, and
ignores the site meanwhile. A retired name can't be frozen or unfrozen again, so a
new site needs a new name.

### Retention: how much history each machine keeps

The **Retention** page (menu, after Schedules) sets how many backups each agent
machine keeps on its site's repository. A *chain* is a full backup and the
incrementals after it; every agent keeps **2 chains** unless told otherwise.

* **A site's default**, then **a machine's own** setting, each: chains to keep
  (1 or more), and optionally **weekly** and **monthly fulls** - older fulls kept
  on their own as restore points further back (their incrementals still go).
  "4 weekly" means the newest full of each of the four most recent weeks, the
  newest chains counting towards them.
* Beside each machine: how far back it reaches today, about how far and about
  how much space the setting means (worked out from its own fulls and schedule,
  by the same rule the agents prune with), and whether its agent already applies
  it - *in effect*, or *with the next backup*: a setting travels with each
  capture, scheduled or by hand, and the agent keeps it for every later prune.
* Retention never removes the newest backup proved good, and never half a chain.
* **A backup taken by hand does not cost history.** A chain whose full was asked
  for by hand (*Back up now*, the CLI, a re-run) does not count towards the
  number: it is kept beside the scheduled chains and goes with them once it is
  older. It costs one chain's space for a while, never a scheduled night.
* **Offsite is not affected**: the offsite copy is each machine's newest chain
  only, removed by the bucket's lifecycle rule at the age it is set to (36 days in
  the guide's setup; [OFFSITE.md](OFFSITE.md)).
* An agent too old to apply it is shown read-only with its own number; update it
  first. Changes are written to the audit log.

### Erasure requests: the register

A backup is an image of a whole machine, so a person's data can't be cut out of
backups already taken. Instead, record each erasure on the **Erasures** page
(administrators; everyone signed in can read it): a **reference** (your own case
number, never the person's name or data), the machines that held the data, and
the day it was erased on the live systems. Recording and removing are in the audit
log (`erasure.register`).

For each request the page says when the data is gone from every copy, layer by
layer:

* **the site's own backups:** clear once the oldest backup the site holds of the
  machine is newer than the erasure. Until then the date is an estimate (*about*):
  the erasure plus how far back the machine reaches today;
* **the NAS's own snapshots:** that date plus two weeks, their lifetime;
* **the nightly offsite copies** (where the site has them): the erasure plus the
  bucket's lifecycle days (`expire_days`, 36 by default);
* **the monthly archive** (where set up): the erasure plus its lock and lifecycle,
  about 406 days.

While a site still holds a backup of a machine from before an erasure, the
**restore page** names the request: a restore from such a backup brings the data
back, so re-apply the erasure on the restored machine before it is used.

### A VM renamed on its hypervisor

Backups, schedules and retention are kept by name, so a rename used to cost a VM
its schedule, its history and its proof without a word. Now the manager compares
each site's report with the ID the VM's runs recorded (the libvirt UUID). A held VM
that the hypervisor now lists under
another name is **renamed**: a badge under the site on the **Agents** page, a line
in the alert e-mail and the digest.

* **Until it is followed**, the agent still captures it: a capture that cannot
  find the VM by name finds it by the recorded ID and files it under the old name,
  so no night and no chain is lost.
* **Follow the rename** (operator or administrator) sends the agent a rename job.
  The agent checks the hypervisor again and moves the backups to the new name
  with the chain intact, so the next capture carries on from it (an incremental,
  unless the schedule says a full is due). The manager moves
  the schedule and the retention setting only once the agent reports success.
* **Two histories are never joined.** If the new name already holds backups, the
  page says so and offers no button.
* **Offsite:** the newest chain is uploaded again under the new name; the old
  name's copies expire with the bucket's rule.
* An agent too old to follow renames is asked to be updated instead.

### When a night goes wrong: retries, make-ups and the agent's own schedule

A scheduled backup can be missed for reasons that are not the machine's fault: the
manager was down, or the link to the site was. Three rules keep that from costing
more than it must.

* **Delivery is retried until the deadline.** A scheduled capture the manager
  could not hand to its agent is offered again on every 15-minute round until its
  deadline, the slot plus the scheduler's grace (`scheduler.grace_seconds`, 6 hours
  by default), and then closed as **expired**, which its schedule shows. After one
  failed delivery to an agent in a round, that agent's other jobs wait for the
  next round. A job sent by hand gets three tries.
* **A missed weekly full is made up.** A schedule's last full is set only from a
  result that says a full finished (the requested type when the agent does not
  say; Docker never does), not from a full merely sent. A full that failed or was
  never delivered is taken at the machine's next scheduled backup, and every one
  after, until one succeeds. A full that ran up to a day early, inside a site's backup window,
  still counts.
* **Each agent keeps a copy of its schedules.** The manager sends it from the
  site round (job kind `schedules`, on every change and at least daily), and the
  agent keeps it in `/var/lib/vmbackup/schedule-copy.json`. If a slot passes by two
  hours with no capture of that VM sent, waiting, running or filed, the agent
  queues the capture itself (job id `own-<slot>-<hash>`, one per slot, ever) and
  runs it by the same rules as the manager: production hours, full or incremental,
  retention. A manager job for that slot that arrives late is answered with the
  agent's run instead of being run again. The manager records an agent-started
  capture when it next reads the results and settles its schedule. The offsite
  copy is not run from the agent; it catches up on the next night the manager
  reaches the site. A paused agent runs nothing, and a copy over 3 days old still
  runs but says so in every job it makes.

The **schedule copy** badge under each site on the **Agents** page shows where the
copy stands, from the manager's record of the copies it sent. Green means current,
with how many schedules it holds and when it arrived. Pending means sent and not
yet answered, changed and waiting for the next round, or the daily resend not taken
for over a day. Red means the agent holds none, its copy is over 3 days old, or the
newest was not taken. Grey means an agent too old to keep one, or a frozen site.
It also counts the captures the agent started itself in the last 7 days. On a
normal night that count is zero; anything else means the manager missed a slot.

## 6. Operator desktops

One per site, if you want one: a Linux desktop that opens that site's backups
read-only. **Adding one:** `--desk` on the KVM install (a third VM,
[kvm/INSTALL.md](kvm/INSTALL.md)), or `deploy/docker/add-desk.sh --here SITE` on a
Docker host (a container, [DOCKER.md](DOCKER.md) section 4). Each sets up the
desk's read-only access to the backups, the manager's keys to it, and its entry in
the manager's `config.yaml` (`desks:`). What is on it, and how it is kept safe:
[deploy/restore-workstation/README.md](../deploy/restore-workstation/README.md).

**Who may reach it.** Nobody reaches a desk's desktop from the network: Remote
Desktop listens on the desk's 127.0.0.1, behind an SSH tunnel. In the web
interface, **Agents → Operator access to the restore desks**, issue each operator
their own key for a desk; the page gives it once, with a Windows launcher
(`connect-<desk>.bat`) that opens the tunnel and Remote Desktop. Give them the
desk account's password too (`desk`, shown once at install). *Rotate* replaces a
key, *Revoke* ends it; the desk has the new list within 15 minutes, at once when
changed on the page, and the page shows when each key last opened the tunnel.

**Files out.** The desk lets no file out through Remote Desktop. Operators copy
what they took out of a backup to a network share, from the desk's file manager
Decide which share, and who may read it: it receives copies
of people's data. The desk does not filter its own network, and its user has a
terminal, so an operator can send a file anywhere the desk can connect: any share
they have an account on, or over SSH or HTTPS. Where that matters, limit the desk's
outbound traffic at your firewall to the share, DNS and the offsite bucket (on
Docker, the host's `DOCKER-USER` chain), and issue keys only to people you would
trust with every backup of the site. The desk needs no way out to ClamAV: the
manager fetches the malware signatures and sends them on.

**Malware signatures.** The manager runs freshclam, ClamAV's own updater, every two
hours, and sends each desk the signature files newer than its own over its SSH key.
The desk installs a file only when ClamAV's signature on it verifies, so the manager
can delay signatures but not change them. A new desk fetches its own until the first
delivery, then its freshclam stays off. The manager needs HTTPS to
`database.clamav.net` for this ([NETWORK.md](NETWORK.md)); monitoring reports a desk
whose signatures are over 48 hours old, with the manager's freshclam error if that is
the cause. Signatures as new as ClamAV has published are never "old": when ClamAV
itself pauses, nothing is reported until a week has passed, and then it says the
pause is ClamAV's.

**Updates.** On KVM, `update-agents.sh` updates the desk too, with a bundle the
manager signs (section 2, *Updating the agents*). On Docker, `upgrade.sh` rebuilds the desk's
image with the manager's, in an upgrade and in the weekly refresh.

**Watch:** the monitoring endpoint reports a desk the manager hasn't heard from
for 26 hours, and one whose malware signatures stopped updating
([MONITORING.md](MONITORING.md)).

### Malware findings and allowed files

An operator desktop's scan can flag genuine Windows files (ClamAV's generic rules
misfire on large Microsoft binaries). The scan checks every finding by itself
(an operator can run it again with *Check a malware finding* on the operator
desktop); the result comes to the manager. Under **Agents**, *Malware findings
from the operator desktops*, each flagged file shows its rule and its check. A file the check showed to be
**signed by Microsoft and unchanged since** can be allowed by an administrator
(*Allow this file*, with a reason for the audit log).

Any other flagged file can be allowed only as **your own, on purpose**: a
network scanner, a penetration-testing tool, an admin utility antivirus dislikes.
Open *This file is ours…* on its row, say what it is and why it is there (at
least 10 characters), tick the confirmation, and *Allow as ours*. The allowed list
marks it **confirmed as ours**, not as Microsoft's, and the audit log says it was
confirmed. Do this only for a file you can account for: read its rule first (does
its name match what the tool is? anything else deserves a closer look), and if you can,
compare its SHA-256 (in the allowed list) with the one from where you got it. A
signature scan cannot tell your own tool from a trojanised copy of it.

Either way the allowance is for that **exact file** (SHA-256 and size): a new
build, an update or a tampered copy is flagged again. The manager refuses any hash
an operator desktop has not flagged. Within the next fetch (about 15 minutes) the
operator desktops stop flagging that file, and a backup whose every finding is
allowed turns clean, which clears the alarm. *Remove* takes an allowance back; who
allowed and who removed stay recorded.

## 7. Monitoring and notifications

* **Zabbix:** import `deploy/monitoring/zabbix_template.yaml`, link it to the
  manager's host; the agent there runs `vmbackup-monitor.sh` (one JSON snapshot,
  every item and per-site discovery depend on it). What each item and trigger
  means: [MONITORING.md](MONITORING.md). Re-import the template after an update
  that changes it.
* **E-mail:** failures, stale sites and the daily digest: [NOTIFICATIONS.md](NOTIFICATIONS.md).
* **The machines' logs, three months:** every agent keeps at
  most 1 GB of journal; the manager pulls what each one rotates out, hourly,
  into `/var/lib/vmbackup/journals/<machine>/` (compressed) and keeps it 90 days
  (`journals:` in the config; `vmbackup journals` lists what is kept). To read
  one: `zstdcat FILE.journal.zst > /tmp/x.journal && journalctl --file /tmp/x.journal`.
* **Each agent's audit trail, and log forwarding** (Settings, *Log forwarding*):
  every agent records each command run as root and each delete or rename under
  `/mnt` (auditd, `vmbackup-logging baseline`) into its journal, which it closes
  hourly, so the pull above has it off the agent within about two hours - with no
  syslog server at all. Where the site has one, set it on the page (or
  `log_forwarding:` in config.yaml): each agent then sends every line to it as it
  is written. The manager applies the setting itself (`vmbackup-logging.timer`,
  every 15 minutes) with a small bundle signed like a code update, to any agent
  whose report differs - one that was down, one newly sealed, one changed by hand
  (a forwarding file written by hand is set aside under
  `/root/before-bootfact-logging-*`). The page shows, per agent, what it should
  forward to, what it does, whether its logs are off the machine and the last push;
  a site whose root is not audited or whose logs are not leaving it has a
  *logging* problem (e-mail, digest, Zabbix). `vmbackup logging` says the same in
  a terminal; `vmbackup logging --apply --site NAME --force` pushes now. Not
  managed (the default): nothing is pushed and each agent keeps what it has.
  **On the syslog server**, the audit trail arrives as facility `local6`, tag
  `audispd` (one line per record: SYSCALL, EXECVE, CWD, PATH, PROCTITLE, joined
  by the number in `msg=audit(...:N)`), and a seal's or push's test line as tag
  `bootfact-logging`; everything else an agent sends keeps its own facility. To
  keep the trail out of the server's `messages` and in one file per machine
  (rsyslog), `/etc/rsyslog.d/00-bootfact.conf`:

  ```text
  $template BootfactPerHost,"/var/log/bootfact/%HOSTNAME%.log"
  :programname, isequal, "bootfact-logging" ?BootfactPerHost
  & stop
  local6.* ?BootfactPerHost
  & stop
  ```

  then `rsyslogd -N1 && systemctl restart rsyslog`, and prove it with
  `logger -p local6.info -t audispd test`: the line must land in
  `/var/log/bootfact/`, not in `messages`.
  The **weekly proof report** (`notify.proof`, off until enabled) is the one for
  a manager or a client: per site and machine, the last backup, whether it was
  started in a test, the malware scan and the last backup proved good, with
  anything wrong said in words at the top. It can have its own recipients
  (`notify.proof.to`). `vmbackup notify --print-proof` shows it without sending.
* **Proof that backups work:** the integrity sweep (each site re-reads its
  backups daily), verify jobs and boot checks: the [operator guide](OPERATOR-GUIDE.md).

## 8. Security essentials

* Secrets are files readable by root only, under `/etc/vmbackup/`; the keys the
  manager reaches its agents with are each pinned to one command on the agent.
* Every password, key and token, who makes it, where it is kept and what to do
  when it is lost: [AUTHENTICATION.md](AUTHENTICATION.md); what is encrypted, and
  the key pair that opens it: [ENCRYPTION.md](ENCRYPTION.md).
* Every hypervisor API is reached with a **pinned** certificate or host key; a
  mismatch stops before a password is sent.
* Every connection, its port and its direction, for firewall rules:
  [NETWORK.md](NETWORK.md). The manager opens every connection to the sites.
* **The web interface is not for the internet,** whatever its sign-in: an
  administrator's session controls every site, as any central management does.
  Reach it from the administrators' own networks or through your VPN; never
  forward its port from outside.
* Agents are as powerful as the hosts they back up. A KVM agent's key on its host
  can run nothing but `virt-ssh-helper`, from one address, on a network the host
  fences; but that is the host's whole libvirt, which manages every VM and can give
  one the host's own disks, so the agent is as good as root on the host. A Docker
  agent runs on its host as root, because the Docker daemon gives nothing less.
  Protect an agent like its host: no other services on it, and its logs off it.
* Restores always create a **new** machine with its network **disconnected**;
  nothing restores in place unless an operator types the confirmation.
* The repository holds the machines' secrets (a file-level backup contains
  `/etc/shadow`, keys, configuration databases): protect the NAS accordingly.
* **Your organisation's CAs.** A server Bootfact connects to with a certificate
  from your own CA (an SMTP relay, an S3 endpoint, Zabbix, syslog) is trusted by
  adding the CA to the system store, never by turning checking off:
  `deploy/trust-ca.sh FILE` on one machine, `--ca-file FILE` on every installer,
  and the manager's `/etc/vmbackup/trusted-ca/` for the whole fleet (every update
  carries it, signed). Details: [deploy/README-tls.md](../deploy/README-tls.md).
* **Malware scans of the appliances.** The manager, each KVM
  site's agent and each Operator Desktop scan their own system with ClamAV once a
  week (`vmbackup-syscan`, low priority, capped at 1.5 GB, on every core through a
  clamd of its own): every local filesystem, never the backups. It is tried hourly
  and starts in the first idle hour: an agent waits while a backup, restore, boot
  check or sweep runs, and while its next scheduled backup is closer than its last
  scan took (its schedule copy), so the scan lands between the night's backups. Only the manager talks to
  ClamAV's servers: its freshclam (EPEL's `clamav-update`) fetches the signatures
  every two hours, and it sends each desk and agent those newer than its own over
  the keys it already has there; each machine installs only files ClamAV's own
  signature verifies. Malware found, a scan that did not finish or has not run for
  8 days, or signatures over 48 hours old (and older than ClamAV's newest) is an alert, a problem on the dashboard
  and a monitoring item ([MONITORING.md](MONITORING.md)). On a machine:
  `vmbackup-syscan state` shows the last scan, `sudo vmbackup-syscan scan` runs one
  now. A Docker site's agent is the Docker host itself, which Bootfact does not
  scan; the manager's and the desk's containers scan themselves.

## 9. When something is wrong

Start with [RUNBOOK.md](RUNBOOK.md): *the first five minutes*, then the scenario
(a dead VM, a failed night, a missing or full repository, a failed verification,
a dead manager). Its first rule is the most important: **do not touch the
repository** — deleting or "tidying" a run is the one mistake that cannot be
undone.
