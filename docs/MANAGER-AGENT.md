# How the manager and agents talk

The manager decides; the agents do. The manager holds the schedules, the
accounts, the history and the alarms, and it never touches a backup. Each agent
sits on (or beside) the host it backs up, holds that site's repository, and runs
every backup, check and restore there. What travels between them is small:
decisions one way, reports and results the other, never disk data.

## Who connects to whom

**The manager opens every connection.** It reaches each agent over SSH; an agent
never connects to the manager, and the manager's own API listens on its loopback
only. A site therefore needs no inbound access to the manager, and the manager
needs one thing at each site: SSH to its agent ([NETWORK.md](NETWORK.md) lists
every port).

## Four keys, each for one thing

The manager holds a separate key for each kind of conversation. On the agent each
key is pinned, in `authorized_keys`, to one command and to the manager's address
(`from=`), with no shell, no terminal and no forwarding:

| Key | What it may do on the agent |
|---|---|
| the report key | print the agent's report (`cat /var/lib/vmbackup/report.json`) |
| the dispatch key | three verbs only: take one job document on stdin, print the settled results, take one ClamAV signature file |
| the update key | take one update bundle on stdin; it is applied only if the manager's signature on it verifies |
| the journal key | list and copy the agent's rotated journal files |

What the remote side asks for is compared with those verbs, never handed to a
shell. A stolen report key reads a report; a stolen dispatch key can queue a job
the agent is willing to run, and nothing else. Each can be revoked on its own.

An Operator Desktop is reached the same way, with keys of its own (its report and
the operators' tunnel keys).

## The round

* **Every 15 minutes** the manager fetches each agent's report: what the host
  holds, what the repository holds (each backup, its digest, its boot verdict),
  free space, the agent's version and what it can do. The *Agents* page is that
  report; a site whose report is late is *stale*.
* **When there is work** (a scheduled slot, a button pressed), the manager writes a
  job document to the agent through the dispatch key. The agent answers with an
  acceptance, so the manager knows the job is on the agent's disk rather than
  hoping it arrived.
* **Every minute** the agent's job runner takes the next job from its queue, and
  the manager collects settled results.

## What a job can say

A job is an intent, never a command. It names a kind from a closed list - `capture`,
`verify`, `bootcheck`, `restore`, `prune`, `storage`, `cleanup`, `verdicts`,
`offsite`, `rename`, `schedules`, `pause`, `resume`, `probe`, `survey` - and
parameters from a closed list for that kind. The agent refuses:

* an unknown kind, and an unknown parameter (half-understanding an instruction is
  worse than declining it);
* any field that looks like something to execute (`command`, `script`, `shell`,
  `exec`, `sudo`, `args`, `env` and the like), by name;
* a job addressed to another site;
* a job whose deadline has passed: it is settled *expired*, not run late.

The agent records a job before acting on it, so delivering the same job twice is
harmless: the second copy is answered with the first one's result.

Every result carries evidence (digests, sizes, what was skipped and why), so
"it worked" is never taken on its own.

## When a message goes missing

* **A job the manager could not deliver** is offered again every round until its
  deadline, then shown as *expired*.
* **A job the agent took and never settled** becomes *lost*, not *failed*: the
  manager does not know, and says so. *Lost* and *expired* are kept out of the
  failure counts.
* **The manager down for a night** costs nothing: each agent keeps a copy of its
  schedules and runs a slot itself when no job for it arrives in time. The
  manager collects those results when it is back
  ([ADMIN-GUIDE.md](ADMIN-GUIDE.md), *When a night goes wrong*).

## What each side is trusted with

* **The manager is the authority** for what should exist: schedules, retention,
  accounts, who asked for what.
* **The agent is the authority** for what is really there. The manager compares
  each report with what it expects, and a backup it believed in that is gone is
  an alarm, not a housekeeping note.
* **A compromised manager is bounded** by the job vocabulary: it can ask an agent
  to back up, check, restore as a new machine, or prune by retention's rules, and
  it cannot run anything on it. Retention never removes the newest backup proved
  good.
* **A compromised agent can lie** about its own site. Its claims are recorded as
  its claims; integrity sweeps, verify jobs and boot checks are how they are
  tested.

## Updates

The manager updates its agents over the update key with a bundle it signs; an
agent applies nothing the manager did not sign. The manager itself takes a
release only if it is signed by a release key it already trusts
([kvm/INSTALL.md](kvm/INSTALL.md), *Update it*; [DOCKER.md](DOCKER.md),
*Update it*).
