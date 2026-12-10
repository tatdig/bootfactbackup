# Operator guide

For whoever uses Bootfact Backup day to day: checking that last night's backups
ran, starting one by hand, proving backups work, and getting things back. Setting
the system up is in the [administrator guide](ADMIN-GUIDE.md).

Two places to work from:

* **The web interface** (the manager): schedules, jobs, agents, boot checks, the
  repository, restores, alarms. Everything that *starts* or *checks* a backup.
* **The Operator Desktop**, where the site has one: a remote desktop for taking
  single files out of a backup, malware scan results, and offsite copies.
  Everything that *reads* a backup. It sees only its own site's backups, and only
  read-only. You reach it with a tunnel key an administrator issues you
  ([FILE-RESTORE.md](FILE-RESTORE.md)).

## 1. Your role

| You can... | admin | operator | viewer |
|---|:--:|:--:|:--:|
| See every page, backup, job and the audit log | ✓ | ✓ | ✓ |
| Start and cancel backups, checks and restores; edit schedules | ✓ | ✓ | |
| Manage accounts | ✓ | | |

Everything you start is recorded in the *Audit log* under your name. Times are
shown in your own time zone (set on first sign-in from your browser; change it
on your *Profile*, the link with your name).

## 2. The web interface, page by page

| Page | What it is for |
|---|---|
| **Dashboard** | Every machine and its last backup: overdue, never backed up, failed. Start a backup from here. |
| **Schedules** | When each machine is backed up (for example *every day at 02:00, full on Sunday*). |
| **Agents** | Each site's agent: when it last reported, what it holds, errors, its integrity sweep. |
| **Jobs** | Jobs sent to agents (capture, verify, boot check, restore): queued, running, done, failed. Send one by hand here. |
| **Repository** | What is stored, per machine and per site: runs, sizes, chains, boot verdicts. |
| **Restore** (from a VM's page, or *Agents → Restore…*) | Put a whole VM back, always previewed first (section 6). |
| **Boot checks** | Proof that a backup *boots*: the newest verdict per machine; start a check. |
| **Storage** | Space on each repository, and how fast it fills. |
| **Audit log** | Who did what, when. |
| **Settings** | The configuration the manager runs with (read-only here). |

## 3. Every morning (five minutes)

1. **Dashboard:** nothing red, nothing *overdue*. Captures run in the night, at
   the times on *Schedules*.
2. **Jobs:** no *failed* row since yesterday. Open a failed one: its detail says
   why (a machine off, a share full, a credential refused).
3. **Agents:** every agent reported in the last 15–30 minutes; no error; its daily
   sweep found 0 bad backups.
4. **Alarms:** Zabbix or the morning e-mail digest. No news there is good news
   only if the digest itself arrived.

When something is red: *When something is red*, below.

## 4. Backing up

* **Scheduled:** set on *Schedules* — a time, the days, when a full is taken
  (the rest are incrementals where the machine supports them). A run missed while
  a manager or agent was down still happens within a grace window (6 hours), not
  days later.
* **Now, by hand:** *Dashboard → Back up* on the machine; for a machine at a
  site, *Jobs → Send a job*: the agent, job *capture*, the machine's name. One
  backup per machine at a time: a second one waits.
* **What each kind of machine gets** (full, incremental, how consistent):
  [KVM](kvm/README.md), [Docker](DOCKER.md).

## 5. Proving backups work

Three levels, from cheap to convincing:

| Check | What it proves | How |
|---|---|---|
| **Integrity sweep** | the stored bytes are still the bytes written | automatic, daily, on every site; see *Agents* |
| **Verify** | the same, for one backup now | *Jobs → Send a job → verify*; costs a full read — see [RUNBOOK.md](RUNBOOK.md), *What a verify costs* |
| **Boot check** | the backup starts a working machine | *Boot checks → Check a VM now*: it is restored as a throwaway VM with no network, booted, asked whether it is up, and removed |

On a Docker site the boot check is a *restore check*: the project is restored
under a throwaway name on an isolated network, started, and its health checks are
asked. A project with no health check is skipped, and says so.

When you choose what to restore, prefer the newest backup that passed its check.
On KVM, retention keeps it for you: however many backups a machine is set to keep,
the newest one that passed a boot check is never removed.

## 6. Getting things back

**Choose the backup first.** Newest is not always right: if a machine was
infected, encrypted or broken *before* last night, last night's backup carries
that too. Look at the boot verdict (*Repository*, *Boot checks*), and pick the
newest backup from before the problem began.

| You need | Where | How |
|---|---|---|
| **A whole KVM VM** | web UI, **Agents → Restore…** on the site's row (or *Restore → Restore from an agent*) | Pick the VM; optionally the backup (*newest*, or a run name or time), a new name and the storage pool. **Check plan** writes nothing; then type the VM's name to confirm and **Restore into a new VM**. It is always a **new** VM, its network **disconnected** and not started unless you tick those boxes (never both at once). Check it, then connect it deliberately. |
| **A whole plain-KVM VM, running at once** (instant recovery) | the same page, on a KVM site's agent: tick **Start it from the backup** | The newest backup that passed its boot check (or the one you name, if it did) runs as a new VM within seconds, straight from the backup, and moves to the storage pool while it runs; when the result says *moved*, it no longer needs the backup. Its network is disconnected unless you also tick **Connect** - then the agent first checks that the original is not running on the host and its networks exist there, and refuses with the reason if not. If anything fails before the move finishes, the new VM is removed (what it wrote meanwhile is lost); the backup is never changed. |
| **A Docker project** | web UI, **Agents → Restore…** on the Docker site's row | The project comes back **beside** the running one, under a new name: new volumes, its bind-mount data and database dumps in `/var/lib/vmbackup/restores/<new name>/`, and every container recreated as `<new name>-<container>` on new networks, **created and never started**. **Check plan** writes nothing. Start it deliberately: a container that publishes the production's ports cannot start while production runs. |
| **A single file or folder** | the site's **Operator Desktop** | *Bootfact Backup Tool* (desktop icon) → *Open a backup and browse its files* → machine → date: the file manager opens on the backup, read-only. Right-click → *Copy to scratch*, then copy it from the scratch folder to a network share. Step by step: [FILE-RESTORE.md](FILE-RESTORE.md). Without a desk, restore the VM or the project as a new one and take the file from it. |

After a whole-machine restore:

* **The network is your call.** The restored machine is a copy: same name and,
  if it had one, the same fixed IP. With the original still on the network,
  expect an IP or name conflict — disconnect one of them first.
* A Linux machine with SELinux relabels itself on its first start and restarts once.

## 7. When something is red

| You see | What to do |
|---|---|
| A backup **failed** | Open the job: the detail says why. Machine off or asleep: it is retried; start it by hand later. Credentials, certificates, a full share: an administrator. [RUNBOOK.md](RUNBOOK.md), *A backup failed overnight* |
| A machine **overdue** or **never backed up** | Its schedule is not being kept: is the machine there, is its agent reporting? *Back up* it by hand; tell an administrator if it fails. |
| An agent **stale** (not reporting) | The agent VM or its network is down. Nothing is lost — the backups in its repository stay — but nothing new is taken there. An administrator. |
| A **boot check failed** | That backup does not start a machine. Keep it; take a fresh backup and check it again; tell an administrator. |
| The **integrity sweep** found a bad backup | A stored backup no longer matches what was written: do not restore from it; an administrator. [RUNBOOK.md](RUNBOOK.md), *An image failed verification* |
| A repository **filling up** | An administrator: [RUNBOOK.md](RUNBOOK.md), *The repository is filling up*. |
| A backup **infected** (the Operator Desktop's malware scan) | Don't restore from it, or hand on files from it, until it is cleared. The finding names the files, and says *likely false positive* only for an unchanged, validly signed Microsoft file; an administrator decides whether to allow that file. Take what you need from an older clean backup. |
| Monitoring (Zabbix) reports an Operator Desktop **not heard from**, or its **virus signatures out of date** | Its scans are not running or not current. An administrator: the desk VM or container is down, or its signature updates stopped. |

## 8. Never

* **Never delete or "tidy" anything in a repository** by hand. It is the one
  mistake nothing can undo; old backups are removed by retention, which keeps
  chains whole and never removes the last backup proved to boot.
* **Never restore in place over a running production machine** — restore as a new
  machine, check it, then switch.
* **Never connect a restored copy to the network while the original is on it**
  without deciding about the conflict first.
