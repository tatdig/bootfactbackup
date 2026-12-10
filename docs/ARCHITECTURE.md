# Architecture

A map of Bootfact Backup for someone about to read or change its code: the
machines it runs on, what happens in a night, and where each part lives in this
tree. The rules every part is built to are in [DESIGN.md](DESIGN.md); the protocol
between the manager and its agents in [MANAGER-AGENT.md](MANAGER-AGENT.md).

## Three roles

```
                    MANAGER   one per estate: web interface, schedules, catalogue,
                       |      verdicts, alarms and e-mail. Holds no backup data.
                       |
        SSH, the manager always connects; each key runs one fixed command
           |                                     |
   . . . . | . . . . . . . . each site . . . . . | . . . . . . . . . . . . . .
   .     AGENT   the site's worker             DESK   the site's Operator    .
   .       |     captures, boot checks,          |    Desktop, if it has     .
   .       |     retention, offsite copies       |    one: malware scans,    .
   .       |                                     |    restores, by a person  .
   .       +--------> the site's repository <----+                           .
   .                  (an NFS share, or a local     the desk reads it only   .
   .                   filesystem on a Docker host)                          .
   . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
```

* **The manager** decides and records. It never touches a hypervisor or a backup's
  bytes: it sends an agent *jobs* (intents in a closed vocabulary, never
  commands) and reads back what the agent reports.
* **An agent** does the work at its site and owns the site's repository. Which
  kind of agent it is (a plain KVM host, a Docker host, and others) is the site's
  `hypervisor`; each kind is declared once in `backend/vmbackup/sitekinds.py`
  with the modules that run its jobs and its boot check.
* **A desk** belongs to a site, as its agent does: the site's Operator Desktop,
  if the site has one. It is where a person works with that site's backups: it
  mounts the site's repository read-only, scans the newest backup of each machine
  with ClamAV, and opens backups for restores. It writes nothing to the
  repository and reads no other site's.
* **A site's backups stay on that site.** Nothing copies backups between sites or
  through the manager; the only copy that leaves is the encrypted offsite one.

Every connection starts at the manager, and the manager treats every agent as
remote (DESIGN.md, rule 1): nothing it does depends on being on the same host or
network as an agent. Reaching a site in another place is the administrator's to
provide, usually with a site-to-site VPN; what the path must give is in
[NETWORK.md](NETWORK.md) (*Between the manager and its sites*).

## A night, start to finish

```
manager                        agent                              desk
-------                        -----                              ----
schedule due (scheduler.py)
  write a capture job ──SSH──► receive: validate, queue
                               run timer (every minute):
                                 ledger first, then capture
                                 into the repository
dispatch --collect ◄──SSH───── results
(every minute while a job
 is in flight)
                               boot-check timer (30 min):
                                 the newest backup started
                                 with no network, verdict filed
sites --fetch ◄─────SSH─────── report (written every 15 min)
(every 15 min)  ◄───────────────────────────────────────────────  scan summary
                ───────────────────────────────────────────────►  scan window, allow-list
                                                                  scan timer (15 min):
                                                                    inside the backup
                                                                    window, newest
                                                                    backups, cheapest first
pages, digest, alarms
(health.py, notify.py)
```

Two things make the night robust, and both are worth knowing before changing it:

* **The agent keeps a copy of its schedules** (`ownsched.py`). If the manager or
  the link is down at backup time, the agent queues the capture itself, as if the
  job had arrived.
* **Unknown is a state.** A job whose result has not come back is *lost*, never
  *failed*; a verdict that was not reached is absent, never *clean*
  (DESIGN.md, rule 7).

## The manager

| Part | Where |
|---|---|
| Web interface (PHP, sessions, rendering) | `frontend/`; docroot `frontend/public/` |
| The API the web interface calls, on loopback only | `backend/vmbackup/api.py` |
| The command line, the same code as the API | `backend/vmbackup/cli.py` (`vmbackup …`) |
| History, settings, verdicts (SQLite) | `backend/vmbackup/db.py` |
| Configuration (`config.yaml`) | `backend/vmbackup/config.py` |
| Schedules, and sending the due captures | `scheduler.py`, `schedulemath.py` |
| Sending jobs and collecting results | `dispatch.py`, `protocol.py` |
| Agents' reports, fetched and checked | `sites.py` |
| Desks' scan summaries, and what they are sent | `desks.py`, `scanwindow.py`, `signatures.py` |
| "Is this machine protected?", one definition | `health.py` |
| Alarms, the daily digest, e-mail | `notify.py`, `recipients.py`, `proof.py` |
| Retention, offsite copies | `retention.py`, `chains.py`, `offsite.py` |
| Timers | `deploy/systemd/` (`vmbackup-sites`, `-collect`, `-signatures`, `-journals`) |

The web interface is a client of the API, not a second backend: it holds no
token in the browser and never reads the database itself.

## An agent

| Part | Where |
|---|---|
| Receive jobs, run them, hand back results | `deploy/agent/site-jobs.py` |
| What the manager's key may run on the agent | `deploy/agent/vmbackup-agent-jobs-forced` |
| The site's report, every 15 minutes | `deploy/agent/site-intake.py` |
| The boot-check timer | `deploy/agent/site-bootcheck.py` |
| A plain KVM host's jobs and boot check | `agentjobs_libvirt.py`, `libvirtcapture.py`, `libvirtrestore.py`, `agentcheck_libvirt.py` |
| A Docker host's jobs and restore check | `agentjobs_docker.py`, `dockercapture.py`, `dockerrestore.py`, `agentcheck_docker.py` |
| Which backup a verdict proves | `siteboot.py` |
| Reading only the data in a sparse image; proving it unchanged | `holes.py`, `verify.py`, `diskchain.py` |

The agent's scripts in `deploy/agent/` are thin: the work is in the
`backend/vmbackup` package, which every agent carries whole.

## A desk

| Part | Where |
|---|---|
| Install and update | `deploy/restore-workstation/install-desk.sh` |
| Malware scans, and the manager's exchange | `deploy/restore-workstation/vmbackup-scan` |
| Opening a backup read-only, closing it | `deploy/restore-workstation/vmbackup-browse` |
| Offsite copies brought back | `deploy/restore-workstation/vmbackup-offsite` |

## Installing it

| What | Where |
|---|---|
| A KVM host: manager, agent and desk VMs in one command | `deploy/kvm/` ([kvm/INSTALL.md](kvm/INSTALL.md)) |
| A Docker host's agent | `deploy/docker/` ([DOCKER.md](DOCKER.md)) |
| The manager on a machine of its own | `deploy/install.sh` |
| Updates: manager, then agents and desks | `deploy/upgrade-manager.sh`, `deploy/update-agents.sh` |

## The tree

| Folder | What is in it |
|---|---|
| `backend/vmbackup/` | The Python package: the manager, and everything agents and desks share |
| `backend/tests/` | The tests (`pytest`); a test's name says what the system promises |
| `frontend/` | The web interface (PHP); its tests in `frontend/tests/run.php` |
| `deploy/` | What runs on each machine: installers, agent and desk scripts, systemd units |
| `docs/` | Guides for administrators and operators, design rules, this map |

The package is called `vmbackup` for historical reasons: the project began as a
VM backup script. The name is internal and appears in paths and units
(`/opt/vmbackup-venv`, `vmbackup-*.service`).

## Reading the code

* **Comments say why, often with the incident behind them** ("2026-12-01:
  docker-gitlab failed while starting…"). They are there so that the next change
  does not undo a lesson. When code is rewritten, a note about behaviour it no
  longer has goes with it, into the commit message.
* **A module's docstring says what it is responsible for**, and most modules hold
  one responsibility that two callers must not answer differently (`health.py`,
  `siteboot.py`, `sitekinds.py`). When two places need the same answer, it lives
  in one module.
* **Failures are said in words.** A refusal names what was refused and why; an
  operator reads these messages, so they are written for one.

## Where to read next

| To… | Read |
|---|---|
| install and run it | [ADMIN-GUIDE.md](ADMIN-GUIDE.md), [kvm/INSTALL.md](kvm/INSTALL.md) |
| use it day to day | [OPERATOR-GUIDE.md](OPERATOR-GUIDE.md), [FILE-RESTORE.md](FILE-RESTORE.md) |
| know the rules before changing anything | [DESIGN.md](DESIGN.md) |
| change what the manager and agents say to each other | [MANAGER-AGENT.md](MANAGER-AGENT.md) |
| change the API | [API.md](API.md) |
| handle an emergency | [RUNBOOK.md](RUNBOOK.md) |
| know every password, key and token, and which to keep | [AUTHENTICATION.md](AUTHENTICATION.md) |
| know what is encrypted, and which key opens it | [ENCRYPTION.md](ENCRYPTION.md) |
