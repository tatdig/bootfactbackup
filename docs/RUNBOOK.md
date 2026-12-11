# Runbook

A VM or a project is dead, or a backup looks wrong. This is what to do, in the
order to do it. Day-to-day use is in the [operator guide](OPERATOR-GUIDE.md);
setting things up, in the [administrator guide](ADMIN-GUIDE.md).

---

## The first five minutes

1. **Do not touch the repository.** Nothing here is on a timer, and every
   recovery below depends on the backups still being where they are. Deleting or
   "tidying" a run folder is the one mistake that cannot be undone.
2. **Find out what still works.** On the manager, as root:

   ```
   vmbackup doctor
   ```

   and in the web interface, **Agents**: has every agent reported in the last 15-30
   minutes, and what did its daily integrity sweep find? That answers "are the
   backups still readable?" without reading anything again. **Do not start a
   verify to get that answer**: see *What a verify costs*, below.
3. **Write down the time and the machine's name.** Jobs and logs are recorded in
   UTC; the web interface shows them in your own time zone.
4. **If a backup of that machine is running, let it finish.** A restore read from
   a chain that is still being written to is not what you want.

## What a verify costs, before you run one

A **verify** job (*Jobs → Send a job → verify*) re-reads one stored backup in full
and compares it with the digests recorded when it was written. That is a whole
read of the backup, from the repository, while the agent might be needed for a
restore. During an incident, read the integrity sweep's verdict on **Agents**
instead: each agent re-reads all its backups once a day, and reports what
it found. Run a verify when you are *checking* a backup, not while *recovering*.

## Where everything is

| What | Where |
|---|---|
| Web interface | the address the install printed (self-signed certificate; the warning is expected) |
| Configuration | on the manager, `/etc/vmbackup/config.yaml`; on an agent, `/etc/vmbackup/site.yaml` |
| History database | on the manager, `/var/lib/vmbackup/vmbackup.db` - **do not edit by hand** |
| A job, and why it failed | **Jobs**, open the job |
| An agent's state and last report | on the agent, `/var/lib/vmbackup/` (`report.json`) |
| The agents' logs, kept three months | on the manager, `/var/lib/vmbackup/journals/<machine>/` ([administrator guide](ADMIN-GUIDE.md), *Monitoring and notifications*) |
| The Operator Desktop's verdicts and state | on the desk, `/var/lib/vmbackup-scan/` (the scans), `/etc/vmbackup-desk/` (its tunnel keys); on the manager, `/var/lib/vmbackup/desks/` |
| The repository | where the agent was installed to keep it: the share or disk named on **Storage** |
| The manager's services | `vmbackup-api`, `vmbackup-sites.timer` (fetches the agents' reports), `vmbackup-collect.timer` (results of jobs in flight), `httpd`, `php-fpm`, MariaDB; in a container, the same under one supervisor |
| An agent's services | `vmbackup-jobs.timer` (runs the jobs the manager sent), `vmbackup-intake.timer` (inventories the host and writes the report), `vmbackup-scrub.timer` (the integrity sweep) |

---

## A VM is dead and must come back

The commonest call. The machine is broken, the backup should be good, and the
goal is the machine running again.

1. **Choose the backup.** *Repository* and *Boot checks* show, per machine, each
   backup and whether it passed its boot check. If the machine was infected,
   encrypted or broken before last night, last night's backup carries that too:
   take the newest one from before the problem began.
2. **Restore it as a new machine**: **Agents → Restore…** on the site's row. Pick
   the machine and the backup; **Check plan** writes nothing; then confirm. A KVM
   VM comes back as a new VM, network disconnected, not started; a Docker project
   comes back beside the running one under a new name, its containers created and
   never started. The [operator guide](OPERATOR-GUIDE.md), *Getting things back*,
   has every field.
3. **On KVM, when it cannot wait:** tick **Start it from the backup**. The newest
   backup that passed its boot check runs as a new VM within seconds and
   moves to the storage pool while it runs.
4. **Check it, then connect it.** The restored machine is a copy, with the same
   name and, if it had one, the same fixed IP: with the original still on the
   network, expect a conflict. Disconnect one of them first.

## A file inside a machine was lost

**On the Operator Desktop**, where the site has one: open the backup from before
the loss, copy the file to scratch, and deliver it to a network share
([FILE-RESTORE.md](FILE-RESTORE.md)). Nothing is restored, and nothing touches the
running machine.

**Without a desk**, restore the machine as a new one (above), take the file from
it, and remove the copy. On Docker the restore puts each bind mount's data and each
database dump in a folder of its own, `/var/lib/vmbackup/restores/<new name>/` on
the Docker host, before any container is created: the file is often there already.

## The Operator Desktop does not work

| You see | Look at |
|---|---|
| The launcher's window closes at once, or says the host key changed | The desk's address or host key is not what the launcher has: a desk rebuilt from scratch has new host keys, and old launchers refuse it, as they should. Issue a new key on **Agents**: its launcher carries the desk as it is now. |
| The tunnel opens, but Remote Desktop gets no answer | The desk's Remote Desktop service. On KVM, `virsh console bootfact-desk` and `systemctl status xrdp`; on Docker, `docker compose --project-directory /opt/bootfact-docker logs desk`. |
| The menu shows no backups | The desk's view of the repository: on KVM, the agent's NFS export and the desk's `/mnt/repo/<site>` (`findmnt`); on Docker, the desk container's read-only volume (`docker compose ... config` shows it). |
| A Docker host's disk is filling | Backups left open on the desk: its menu, *Close backups*. Its copies are in the `bootfact_desk-browse` and `bootfact_desk-work` volumes ([DOCKER.md](DOCKER.md), section 4). |
| Monitoring says a desk is not heard from, or its signatures are old | The desk is down, or its signatures are not arriving: the detail names the manager's freshclam error when that is it (`systemctl status vmbackup-signatures` on the manager; it needs HTTPS to `database.clamav.net`). Its scans, and the verdicts the manager shows, are behind until it is fixed. |

## A backup failed overnight

**1. Read the job, not the summary.** **Jobs**, open the failed one: its detail
says why, in the agent's own words.

**2. The causes that happen**, and what to do:

| What went wrong | What it means | What to do |
|---|---|---|
| the machine or the host cannot be reached | the agent could not reach libvirt on its KVM host, or the Docker daemon | on a KVM host, `virsh list`: is `bootfact-agent` running? On a Docker host, `systemctl status docker` |
| expired | the manager could not hand the job to the agent before its deadline (the slot plus 6 hours) | is the agent reporting on **Agents**? The next night runs as usual |
| a dump failed | a database dump you configured for a Docker project did not run; the job fails rather than keep a backup without it | run the dump's command by hand in its container ([DOCKER.md](DOCKER.md), *Choose what is backed up*) |
| no space left | the repository is full | *The repository is filling up*, below |

Some things look like problems and are not: a VM whose disks are raw or on LVM is
backed up **whole** every time (incrementals need qcow2); a VM whose checkpoint
is broken gets a full instead of an incremental, and says so; a guest without the
QEMU guest agent is backed up crash-consistent rather than frozen.

**3. Run it again by hand**, at once: *Dashboard → Back up* on the machine, or
*Jobs → Send a job → capture*. One backup per machine at a time; a second waits.

## A boot check did not pass

| Verdict | What it means | What to do |
|---|---|---|
| *did not boot* | the copy started and nothing inside it came up | keep that backup, take a fresh one, check it again; tell an administrator |
| *inconclusive* | the copy stayed up and nothing answered - what a KVM guest **without the QEMU guest agent** looks like | install and start the guest agent in the VM; the next check gives a real answer |
| *skipped* (Docker) | the project has no health check, so nothing could be asked | give it one ([DOCKER.md](DOCKER.md), *Proving a backup works*) |

A boot check proves the backup **starts**, not that the machine is healthy. It
needs room: as much memory again as the VM being checked, for a few minutes.

## The appliance itself is dead

The backups survive a dead manager: they are on the agents' repositories. What
does not survive is what the manager knows about them - schedules, accounts,
history. That is what its own backup is for.

* **The manager as a Compose project** (Docker): `backup.sh` writes one file with
  its volumes and its image; `restore.sh` puts it back, on the same host or a new
  one, from an unpacked release. [DOCKER.md](DOCKER.md), *Back up the manager*.
* **The manager as a VM** (the KVM install), either of the two ways
  ([the KVM guide](kvm/INSTALL.md), *Protect the manager*):
  * **a copy of its VM disk**: shut the manager down, copy the disk over
    `/var/lib/libvirt/images/bootfact-manager.qcow2`, start it. It fits only the
    install it was taken from;
  * **its own nightly bundle** on the share (`vmbackup appliance` lists them):
    each carries `README.restore.md`, the steps to put it back on a manager
    installed again - follow that sheet, because it travels with the thing it
    describes. You need the certificate's private key to open its encrypted part.

## The repository is not there

The agent's share is not mounted, or its disk is gone: the site's backups fail,
and **Agents** and **Storage** show what its agent reports about its repository. Nothing else works on that
site until it is back, and nothing is lost - the backups are on the share, not on
the agent. On the agent, `findmnt` on the repository's mount says whether it is
mounted (a share's line is in `/etc/fstab`). The other sites carry on.

## The repository is filling up

**Storage** shows each repository's space and how fast it fills. Two levers, in
order of cost:

1. **Let retention do its job.** The **Retention** page sets how many chains each
   machine keeps (2 unless told otherwise); a change applies with the machine's
   next backup.
2. **Give the agent more room**: a larger share or disk for its repository.

Never delete run folders by hand to make space: deleting a full leaves every
incremental after it unrestorable while it still looks present.

## An image failed verification

The integrity sweep counts each backup it re-read as **ok** or **bad** (on
**Agents**, under the site), and a verify job ends **ok** or **corrupt**. Bad or
corrupt means the stored files no longer match the digests recorded when they were
written.

Do not restore from that backup: restore from an earlier one, and treat that
backup as lost. Keep it where it is - it is evidence - and find out why: a disk or
share that is failing, or something that wrote into the repository. Send a support
bundle (below) if the cause is not plain.

## A site is gone for good: cleaning up after it

Its hosts are decommissioned, or its machines now belong to another site. Deleting
the site on the manager keeps its history and never touches its backups, so the
rest - the agent, the desk, the share, the settings that name it - is yours to
take away. In this order, each step clearing what the next would trip over.

**Some of it needs a root shell on the manager** (marked *manager shell* below). A
Docker manager: you are root on its host. A manager the KVM installer made is a
sealed VM: you can sign in to it only if you installed with `--admin-key`
(`ssh bootfact-admin@...`). Without one, stop after step 3: the site stays on
**Agents** as *frozen*, which already stops everything about it - its reports, jobs
and alarms - and its backups stay where they are, until a release does the rest
from the web console.

1. **Decide about its backups first.** Once the share is gone, so are they: only
   offsite copies are left, until they expire. Restore whatever might still be
   needed now, or keep the share and stop before step 6.
2. **Freeze the site** on the **Agents** page ([the administrator
   guide](ADMIN-GUIDE.md), *Freezing a site*), while its agent is still there:
   the freeze stops the manager's reports, jobs and alarms for it and sends the
   agent a pause. Wait until the page shows the agent *paused*. Taken away first,
   the agent would leave the manager alarming about a silent site, and the pause
   with no one to deliver it to.
3. **Take the agent and its desk off their hosts.** A Docker host:
   `remove-agent.sh --check`, then `remove-agent.sh` ([DOCKER.md](DOCKER.md),
   *Remove it*); it keeps the backups. A desk of its own: `add-desk.sh --remove`
   beside a Docker manager, or, for a desk on the site's own host, `add-desk.sh
   --remove --remote` there and (*manager shell*) `remote-desk.sh remove SITE` on
   the manager ([DOCKER.md](DOCKER.md), *The Operator Desktop*). If the site is the
   KVM host of a KVM install, `bootfact-kvm-install.sh --remove` takes the
   manager, agent and desk away together ([the KVM guide](kvm/INSTALL.md), *Remove
   it*); step 2 is not needed for it, and only steps 6 and 7 are left.
4. **Delete the site** on the **Agents** page ([the administrator
   guide](ADMIN-GUIDE.md), *Deleting a site*). The delete removes its `sites:`,
   `journals.hosts` and `log_forwarding.sites` entries, its schedules and its
   production hours, and keeps a copy of the configuration from before.

   **Known problem in 0.2.2:** on a manager the KVM installer made, **Delete**
   answers *An internal error occurred* and changes nothing - its web service is
   not allowed to write its own configuration. Until a release fixes it, run the
   same delete as root on the manager (*manager shell*), with the site's name and
   your reason:

       sudo /opt/vmbackup-venv/bin/python -c 'from vmbackup import lifecycle; from vmbackup.config import load_config; from vmbackup.db import Database; p = "/etc/vmbackup/config.yaml"; c = load_config(p); print(lifecycle.delete(c, Database(c.api.database, create=False), "SITE", by="admin", reason="REASON", confirm="SITE", config_path=p))'
       sudo systemctl restart vmbackup-api

   A Docker manager is not affected.
5. **Remove the settings the delete leaves** (*manager shell*). In
   `/etc/vmbackup/config.yaml` (keep a copy first; on a Docker manager, edit it
   through the container as [OFFSITE.md](OFFSITE.md) shows), take out:
   * the site's name in `offsite: sites:`, if it copied offsite. Its copies in the
     bucket stay locked and expire by themselves (`expire_days`, 36 unless set);
     nothing can delete them sooner, by design;
   * its dataset in `nas_snapshots: ... datasets:`, if the snapshot check watches
     it - **before** step 6, or the check raises an alarm for a dataset that is
     gone.

   Then restart the API (`sudo systemctl restart vmbackup-api`, or `restart
   manager` on Docker) and check `vmbackup doctor`.
6. **On the NAS**, if the backups are no longer needed: the share's NFS exports
   (the agent's, and a desk's read-only one), its snapshot task, then the dataset
   with its snapshots. This is the step that cannot be undone.
7. **Check.** **Agents** shows the site as *deleted*, with your reason; the
   dashboard, the digest and monitoring raise nothing about it; and the next
   morning's checks pass without it.

---

## Things that will make it worse

- **Deleting or moving files in a repository by hand.** Retention keeps chains
  whole; `rm` does not.
- **Editing `vmbackup.db`.** It is the only record of what the backups are.
- **Turning retention down to make space while a restore runs.** The restore may
  be reading exactly the chain retention would remove.
- **Connecting a restored copy while the original is on the network**, without
  deciding about the conflict first.

## Taking a copy of the history

```
vmbackup db --snapshot /root/vmbackup-history.db
```

Use this rather than `cp /var/lib/vmbackup/vmbackup.db`. The database runs in WAL
mode, so a plain copy of the file is *valid and stale*: it opens cleanly and is
missing everything committed since the last checkpoint. `--snapshot` uses SQLite's
own backup API, so the copy is consistent while the service keeps running.

## What to send when you ask for help

A **support bundle**: the **Support** page (administrators), read it through, then
e-mail it to the support address the *Get support* page shows, your issue's
number in the subject ([SUPPORT-BUNDLE.md](SUPPORT-BUNDLE.md)). On a KVM host, add
the host's side: `bootfact-kvm-install.sh --support` ([the KVM guide](kvm/INSTALL.md),
*Asking for help*).
