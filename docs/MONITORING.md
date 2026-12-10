# Monitoring

The appliance is monitored by a **Zabbix agent on the appliance**, using
**active checks**. It does not expose anything new to the network, and the
monitoring system cannot change anything on the appliance.

```
  the manager                                   your Zabbix server
  ┌───────────────────────────────┐             ┌──────────────────────────┐
  │ vmbackup-api  127.0.0.1:8088  │             │ Zabbix server   :10051   │
  │        ▲                      │             │        ▲                 │
  │        │ X-Monitor-Token      │   active    │        │                 │
  │ zabbix_agent2 ────────────────┼─────────────┼────────┘                 │
  │        UserParameter:         │   :10051    │  template + host         │
  │        vmbackup.monitor       │  (outbound) │  "Bootfact Backup"      │
  └───────────────────────────────┘             └──────────────────────────┘
```

## Two design decisions

**Active checks, not passive.** The agent connects *out* to `zabbix.lab:10051`.
The server never connects in, so no firewall rule is opened on the appliance
(port 10050 is listening but not allowed through `firewalld`). If you ever want
passive checks, add `zabbix.lab` to `Server=` in
`/etc/zabbix/zabbix_agent2.conf` and open 10050/tcp.

**A separate read-only token.** Everything under `/api/v1` accepts the API token
in `/etc/vmbackup/api.token`, and that token can **start and cancel jobs and
begin restores** — it can overwrite a VM. Monitoring gets its own token instead:

| File | Who reads it | Can do |
|---|---|---|
| `/etc/vmbackup/api.token` | the web frontend | everything |
| `/etc/vmbackup-monitor/token` | the zabbix user | read one endpoint |

`GET /api/v1/monitor` accepts **only** the monitor token; the API token is
rejected there, and the monitor token is rejected everywhere else. Both are
tested. The endpoint is off until `api.monitor_token_file` exists, and says so
rather than pretending to be healthy.

### Why the token has its own directory

The monitor token lives in `/etc/vmbackup-monitor/`, **not** in `/etc/vmbackup/`
with everything else, and that is not tidiness — it is the difference between
monitoring working and monitoring failing invisibly.

Being group-readable is not sufficient. The reader also needs **traverse** on
every directory above the file. `/etc/vmbackup` is shared with the web tier:
`install-web.sh` sets it to `root:apache 0710`, deliberately, because the API
token and the database credentials live there. A monitoring agent running as
`zabbix` is in neither the owner nor the group class, so it cannot enter that
directory at all — no matter how the token inside it is permissioned.

When that happens the failure is silent in the worst way:

* the UserParameter exits non-zero, so the Zabbix item becomes **unsupported**;
* every trigger based on that item **keeps its last value** instead of clearing;
* an alarm that should have resolved stays open indefinitely;
* checking the file by hand **as root** reports it as perfectly readable.

That is not hypothetical. It happened here: the token was `root:zabbix 0640`
inside a `0710 root:apache` directory, the Zabbix item went unsupported, and an
overdue-backup alarm stayed open for thirteen hours after the backup had
succeeded. Running `zabbix_agent2 -t vmbackup.monitor` as root "verified" it the
whole time, because root bypasses every check that mattered.

`vmbackup doctor` now answers the question that actually matters — *can the
account that has to read it read it, all the way down the path?* — and names the
directory that blocks it:

```
Monitoring
  FAIL  the zabbix user CANNOT read the monitor token: /etc/vmbackup is mode
        0710 owned by uid 0, gid 48, and the reader (uid 979, groups [978])
        falls in the other class, which does not allow traverse. ...
```

If you see that, move the token to a directory the agent can traverse. **Do not
fix it by widening the permissions on `/etc/vmbackup`** — that directory holds
the API token, which can start and cancel jobs and begin restores.

### Why the share is sampled off the request path

The master item carries the whole payload, and four of its blocks —
`repository`, `growth`, `held` and `reading` — live on the **storage share**, so
answering them means statvfs on it, opening a sidecar per image and statting
every stored image. That is fine when the appliance is idle and wrong when it is
not, because `/monitor` is the one endpoint that has to answer *while* a backup
is saturating that share.

Measured here on 2026-09-21, polling once every five seconds across the 06:00
window:

| appliance | `/monitor` latency |
|---|---|
| idle | 43–63 ms |
| 06:00:54, three backups running | **9.8 s** |
| 06:01:09 | 5.7 s |

The agent's item timeout is **3 s**, so that poll is abandoned, the master item
goes unsupported, and all 35 dependent items inherit it. It is the same silent
failure as the token-permission problem above: an alarm that was already open
**keeps its last value instead of clearing**, and running the UserParameter by
hand reports everything as fine, because by then the appliance is idle. Eleven
such failures were in the agent log, every one of them in a backup window.

**Raising the agent's `Timeout` does not fix this**, which was measured rather
than assumed: with `Timeout=15` in `/etc/zabbix/zabbix_agent2.d/vmbackup.conf`
the item failed again at 06:00:37, because an *active* check carries the timeout
the Zabbix server sends with the item — the agent's own setting is not what
governs it. (It is left in place for passive checks and for `zabbix_agent2 -t`.)

What fixes it is not reading the share in a request at all: the API keeps the
four blocks in a **background sample**, refreshed every 4 minutes and served with
its age as `repository_sample_age_seconds`. A poll that never waits for the share
cannot time out, whatever timeout the server is using. `doctor` is not sampled —
it is the "what is true right now" view, and it reads the share directly.

The residual case is the first poll after startup, before the thread has taken
its first sample: that one request may still build it. The appliance is normally
idle at that moment, but if a startup ever coincides with a running backup and
the item flaps once, the age field and a second poll a minute later tell the
story.

## What is monitored

One request per poll, whatever the number of VMs. Everything below is derived
from `GET /api/v1/monitor` by dependent items and low-level discovery.

| Item | Meaning |
|---|---|
| `vmbackup.monitor` | the whole JSON snapshot (master item) |
| `vmbackup.service.status` | `ok` or `degraded` |
| `vmbackup.worker.running` | the scheduler's thread is alive (it sends the agents their work; the manager has no job worker of its own) |
| `vmbackup.queue.depth` | always 0: the queues are the agents', per site |
| `vmbackup.repo.free` / `.used.percent` | repository filesystem |
| `vmbackup.repo.growth.per.day` / `.full.in.days` | which way the repository is going, and when it gets there |
| `vmbackup.snapshots.orphan` | VMs carrying a temporary snapshot that was never removed, which will block their next backup |
| `vmbackup.vms.overdue` | how many VMs are overdue — the headline number |
| `vmbackup.scrub.problems` / `.failed` / `.overdue` | scheduled integrity verification |
| `vmbackup.scrub.checked` / `.age` / `.images` | what the last scrub read, and when |
| `vmbackup.scrub.seconds` | how long the last sweep took, against `{$VMBACKUP.SCRUB.SECONDS.MAX}` |
| `vmbackup.notify.failed` / `.pending` / `.enabled` | whether the appliance can reach anybody |
| `vmbackup.notify.last_sent` | when a message last went out |
| `vmbackup.appliance_backup.enabled` / `.schedule` | whether, and when, the appliance backs up its own catalogue |
| `vmbackup.appliance_backup.count` / `.age_seconds` | how many of its own bundles are on the share, and how old the newest is |
| `vmbackup.appliance_backup.failed` / `.overdue` / `.unprotected` | the last run failed, a slot was missed, or there is no bundle at all |
| `vmbackup.bootchecks.enabled` / `.checked` | whether a scratch datastore is configured, and how many VMs have a recorded boot check |
| `vmbackup.bootchecks.passed` / `.failed` / `.inconclusive` | the newest verdict per VM: it booted, it did not, or nothing inside could be asked |
| `vmbackup.reading.unmapped` | stored images with no data map beside them, so reading them costs their apparent size |
| `vmbackup.sites.reporting` / `.stale` / `.errors` | remote sites that have reported, have gone quiet (3 h; agents report every 15 minutes), or last reported an error — the site's own figures, with the age of the report they came from |
| `vmbackup.sites.bootcheck_failed` / `.bootcheck_unproved` / `.bootcheck_unprovable` | remote VMs whose last boot check ran and failed, whose held image has never been checked, and whose held image *cannot* be checked because the capture recorded a guest with no working agent |
| `vmbackup.sites.bootcheck_stale` / `.bootcheck_stale_late` | remote VMs whose held image was last proved to boot more than `scheduler.bootcheck_renew_days` (30) ago, and more than that plus a week. The manager renews the oldest proof per site each day outside production hours (P2, `vmbackup.renewal`), so the first is normal in small numbers; the second has a WARNING trigger: the renewal is not keeping up |
| `sites_bootcheck_stalled` (in `/monitor`'s summary) | remote VMs proved to boot once but not since, though newer backups came, for more than 3 days: the site's boot checks are refused or not running. Each such site is a site problem (`bootcheck_stalled`), so it reaches the dashboard, the digest and the alert e-mail |
| `vmbackup.sites.offsite_late` | VMs at the sites in `offsite.sites` whose newest offsite copy is older than `offsite.alarm_hours` (36) or missing, from each agent's report; -1 when a watched site's agent does not report copies. WARNING trigger on anything but 0; frozen sites count 0 |
| `vmbackup.sites.vms_overdue` / `.vms_never` | remote VMs whose capture schedule is being missed, and ones a schedule promises and has never captured — the site's own schedule, read through its report |
| `vmbackup.leftovers.suspects` | interrupted restores or boot checks that registered a VM and have not been looked at since |
| `vmbackup.repository.duplicate.bytes` | repository bytes held as a second copy of content it already has |
| `vmbackup.sites.scrub_bad` / `.scrub_stalled` / `.share_bad` / `.proxmox_bad` | totals over the sites: stored runs a site's own sweep found damaged, sweeps failing or stopped, shares misbehaving, Proxmox nodes with a problem — **informational**; the alarms are per site, below |
| `vmbackup.sites.logging_bad` | agents whose root is not audited, whose logs are not leaving the machine, or whose forwarding is not what the manager set — **informational**; the alarm is per site |
| `vmbackup.sites.host_bad` | agent machines in trouble themselves: a filesystem under 10% free, under 5% of memory available, a failed systemd unit, an unsynchronised clock (P11, `vmbackup.hosthealth`) — **informational**; the alarm is per site |
| `vmbackup.sites.repository_bad` | sites whose repository is fuller than `notify.site_repository_used_max_percent` (90 by default) or has less than `notify.site_repository_free_min_gib` (20 by default) free, from the space each agent reports — **informational**; the alarm is per site (HIGH) |
| `vmbackup.sites.inventory_bad` | agents whose hypervisor shows them no machines at all, or whose listing failed, while the site holds backups: every capture there will fail as "not found" — **informational**; the alarm is per site (HIGH) |
| `vmbackup.sites.offsite_not_deleting` | watched sites whose offsite bucket still holds a copy older than its lifecycle rule allows (`offsite.expire_days`, 36, plus 3 days of grace): the rule is not deleting and storage only grows (G1, counted by the agent after each offsite job, every version including hidden ones) — **informational**; the alarm is per site (AVERAGE), beside `offsite_bucket_gib`, `offsite_oldest_days` and `offsite_bucket_problem` |
| `vmbackup.sites.scan_infected` | machines whose newest backup the Operator Desktop's malware scan found infected (the alarm is per site) |
| `vmbackup.desks.configured` / `.stale` | Operator Desktops configured, and ones whose scan verdicts the manager has not fetched, or the desk has not renewed, for 26 hours. The manager also e-mails each one once a day while it lasts, saying which: it cannot be reached, or its nightly scan stopped |
| `vmbackup.desks.freshclam_problem` / `.freshclam_detail` | desks whose malware signatures stopped updating: signatures older than 48 hours (with the manager's freshclam error, when the manager supplies the desk), or the desk's own freshclam not running or not started at boot |
| `vmbackup.system_scan_problem` / `.system_scan_infected` / `.system_scan_detail` | the manager and the Operator Desktops whose weekly ClamAV scan of their own system (`vmbackup-syscan`) found malware (HIGH), did not finish, has not run for 8 days, or (the manager) has signatures over 48 hours old (WARNING); an agent's own scan is per site, `vmbackup.site.syscan_bad[{#SITE}]` and its text (AVERAGE), totalled in `sites_syscan_bad`. Agents with no scan by decision (removed, refused for memory, not set up: `system_scan_off` in their report) are counted in `sites_syscan_off`, which is information, not an alarm |
| `vmbackup.desks.outdated` / `.outdated_detail` | Operator Desktops on another release than the manager's (or not reporting theirs) a day after the manager took its own; WARNING trigger. `deploy/update-agents.sh` updates a KVM desk and a remote Docker desk; a desk beside a Docker manager comes with `upgrade.sh` |
| `vmbackup.desks.unmounted` / `.unmounted_detail` | Operator Desktops that do not really mount a repository their configuration (`desks.<desk>.mounts`) gives them: that site's backups are not being scanned, whatever its older verdicts say; WARNING trigger. Read from the `mounts` the desk's scan summary reports; a desk too old to report them is not judged. A desk VM's share is added with `enable-desk-updates.sh --add-repo` |
| `vmbackup.sites.never_reported` / `.pending` | agents configured here that have never reported, and agents reporting that are not configured |
| `vmbackup.vms.unrestorable` | scheduled VMs with nothing restorable held at all |
| `vmbackup.snapshots.old` | VMs carrying a snapshot older than the limit |
| `vmbackup.site.*[{#SITE}]` | per agent: report age, gone quiet, runs failing its sweep, sweep failing or stopped, share misbehaving, Proxmox node problem, and the manager's sentence about the sweep, the share and the node |
| `vmbackup.vm.*[{#VM}]` | per VM: overdue, never backed up, awaiting first run, last failed, definition captured, last success age, scheduled, images failing verification, leftover backup snapshot |

**Items for what follows in later releases.** The template carries a few items for
the manager's own vCenter work, which comes with the vSphere support in a later
release: `vmbackup.snapshots.orphan`, `vmbackup.leftovers.suspects`,
`vmbackup.bootchecks.*` and the per-VM leftover-snapshot item. In this release
they read 0 (`bootchecks.no_known_good` reads -1) and their triggers never fire.
The same goes for
each site's `proxmox_bad`, which a KVM or Docker site always reports as 0. The
agents' own boot checks are the `vmbackup.sites.bootcheck_*` items.

The notification items answer a question that would otherwise be invisible:
not "did the backup fail?" but "would anybody have found out?". `notify.failed`
counts messages the appliance gave up delivering, which is the state that hides
every other alarm. See `docs/NOTIFICATIONS.md`.

The scrub items answer a question none of the others can: not "did the backup
run?" but "is what it wrote still readable?". `scrub.problems` counts stored
images that failed the last completed verification, `scrub.failed` means the
verification itself did not finish, and `scrub.overdue` means it has not run when
it should have.

The appliance backup items answer the question the VM items cannot: not "did this
VM get backed up?" but "could the appliance rebuild *itself*?". The job history,
the configuration, the secrets and a dump of the web tier's database are not on
the images — the appliance writes them into the repository as its own bundle.
`count` is how many bundles are on the share and `age_seconds` is the age of the
newest one. Age is `0` when count is `0`, so the two are always read together: a
threshold on age alone cannot fire before the first bundle exists, and "there is
nothing there at all" is `unprotected`, which also knows whether the backup is
enabled. Run `vmbackup appliance --check` on the appliance for the destination
detail, and `--list` for the bundles and anything else on the share.

The duplicate-bytes item is the repository's own waste, measured: 56.14 GiB — 36%
of it — is the same content stored twice, because retention keeps two chains and
every chain begins with a full, so a VM whose disk does not change between fulls
writes the same bytes again each cycle. It carries no trigger on purpose: those
copies are valid backups of the newest chain, they are simply not needed twice,
and what to do about it is a storage decision (compression halves both; not
writing the second copy removes one) rather than a fault. It is the figure that
decision needs, and `doctor` names the VMs and sizes.

The sweep-duration item is the one that watches a cost rather than a fault, and
it exists because E21 changed it by an order of magnitude: the nightly sweep took
**9,733 s (2h42m)** while reads of holes dominated it and **904 s (15 min)** once
every image carried a data map. It is a WARNING above an hour — six times the
normal sweep, a third of the old one — so it fires when the maps are lost (a
repository copied without them, an appliance rebuilt from a bundle), which is
exactly the regression the maps fixed, without ever firing on a healthy night.

The read-cost item answers a question none of the others can: not "is the
backup intact?" but "what does checking it cost?". Stored images are sparse raw
files and this share's `SEEK_HOLE` reports whole files as data, so an image with
no **data map** beside it is read at its *apparent* size — measured here at
1,515 GiB of reads to touch 157 GiB, which is the nightly sweep and, until it is
mapped, every restore and boot check. `reading.unmapped` is how many images still
cost that; the fix is `vmbackup extents --scan` on the appliance. It carries **no
trigger** on purpose: the repository verifies correctly either way, so this is a
speed number, and an alarm about speed trains people to ignore alarms. `doctor`
reports the same figure, and `GET /monitor` also carries `reading.data_bytes` and
`reading.apparent_bytes` for a graph.

The growth items answer the question free space cannot: not "how full is it?" but
"which way is it going?". A repository 30% full can be a week from failing while
one 80% full sits there for a year. `growth.per.day` is the net bytes per day,
averaged over the days of history inside the window (14 by default), and it goes
**negative** when removals outweighed new images — which is what a retention
prune looks like from the outside. `full.in.days` is free space divided by that
rate, and **`-1` means no projection**: not growing, fewer than two days of
history to average, the filesystem unreadable, or a date more than a century out.
The trigger ignores the negative value explicitly, so a shrinking repository
cannot fire "filling up". Both are computed from stored history on each poll
rather than sampled over time, so a restart or a lapse in polling changes
nothing.

### Triggers

| Severity | Trigger |
|---|---|
| DISASTER | the scheduler is not running — no site is sent its scheduled captures |
| DISASTER | stored images failed integrity verification |
| DISASTER | a VM has an image that failed integrity verification |
| HIGH | a VM has no successful backup within its schedule gap |
| HIGH | a VM is scheduled but has never been backed up |
| HIGH | the repository is running out of space |
| WARNING | the repository will fill soon at the current rate |
| HIGH | the appliance has not reported for 10 minutes |
| HIGH | the appliance's own backup is stale |
| HIGH | the last appliance backup failed |
| HIGH | the appliance has never backed up its own catalogue |
| AVERAGE | the last backup of a VM failed |
| AVERAGE | the service reports `degraded` |
| AVERAGE | integrity verification is not completing |
| HIGH | notifications are not being delivered |
| WARNING | notification delivery is backing up |
| WARNING | the queue is backing up |
| WARNING | integrity verification has not run |
| WARNING | the integrity sweep is taking too long (lost data maps, or real growth) |
| WARNING | the appliance backup schedule came due and did not run |
| WARNING | a backup exists without the VM definition, so only a similar VM can be rebuilt |
| HIGH | a leftover backup snapshot is blocking a VM |
| WARNING | a VM has a leftover backup snapshot, so its next backup will refuse to start |
| HIGH | a restored machine did not boot |
| DISASTER | **site {#SITE}**: stored backups no longer match what was written (its own sweep) |
| AVERAGE | **site {#SITE}**: integrity sweep failing or stopped |
| AVERAGE | **site {#SITE}**: its backup share is misbehaving |
| AVERAGE | **site {#SITE}**: Proxmox node problem threatens its backups |
| HIGH | a scheduled VM has no restorable backup |
| WARNING | an agent is configured and has never reported |
| WARNING | an unknown agent is reporting |
| WARNING | a VM carries an old snapshot |

Four of these watch what this release does not have yet - a leftover backup
snapshot (two), a restored machine of the manager's own that did not boot, and a
site's Proxmox node - and never fire here.

**A site's sweep and share alarm per site, named.** The per-site discovery
(`vmbackup.sites.discovery`, over `$.sites.sites`) gives each agent its own items,
so the alarm says *which* site's backups no longer match, rather than "a site".
The estate-wide totals for the same three conditions carry no trigger, so nothing
fires twice for one fault. The older estate-wide site alarms (gone quiet, errors,
overdue, never captured, boot checks) are unchanged. As everywhere else, each
trigger reads one item: `scrub_stalled` and `share_bad` are decided by the
manager (`health.sites_state`), so a trigger never ANDs "the sweep is stale" with
"it found no damage" across two polls.

**The integrity triggers are DISASTER on purpose.** An overdue backup (HIGH)
means you have no *fresh* copy; a failed verification means the copy you are
relying on is not restorable. Those are different problems and the second is
worse. Note that `no_digest` and `removed` are **not** problems: the first is an
image written before digests existed, the second is one deliberately pruned or
deleted. Only `mismatch`, `missing` and `unreadable` count.

**"Never backed up" waits for the schedule's first run.** A VM given a 02:00
daily schedule at 10:00 has never been backed up, but nothing is late until the
next morning — the scheduler itself will not fire a slot eight hours stale. So
`overdue` is measured from `first_expected_run_utc` rather than from the
beginning of time, and the "scheduled but never backed up" alarm waits for the
same instant. Without that, every newly scheduled VM raised two HIGH alarms
before its first run was due, and the first thing an operator learned about the
monitoring was that it cried wolf.

**One item per alarm, never a combination.** The appliance decides those two
conclusions itself and reports them as `unprotected` and `definition_missing`, and
each trigger reads exactly one of them. That is not tidiness: every per-VM field
is its own *dependent* item in Zabbix, collected one at a time from the same
snapshot, so a trigger that ANDs two of them can be evaluated while one still
holds the previous poll's value. It was, and it fired — a schedule created at
00:58:11 raised *"scheduled but never backed up"* at 00:59:34, and the alarm
cleared itself 46 seconds later when `awaiting_first_run` was finally collected.
`tests/test_zabbix_template.py` now fails if any trigger names more than one
`vmbackup.vm.*` item, so the race cannot come back by accident. The individual
booleans are still reported, so the reason a VM is quiet stays visible rather
than suspicious.

**The appliance's own backup obeys the same rule, and the count/age pair is why.**
`enabled` and `count` are two dependent items, so the obvious alarm — *enabled,
and no bundle on the share* — cannot be a trigger: one trigger would AND two
values that are collected one at a time, which is the race described above. It is
one item instead, `vmbackup.appliance_backup.unprotected`, derived in a single
pass over a single snapshot. For the same reason the stale alarm is a plain
threshold on `age_seconds`: age is `0` when count is `0`, and `0` never exceeds
the threshold, so the `count > 0` half of *"stale and non-empty"* is not needed
and the trigger stays on one item. `count` itself is reported but not alarmed on
— a bare `count = 0` trigger would fire on an appliance whose own backup is
deliberately switched off, and on one whose schedule has not had its first run.

The appliance reaches the same verdict itself: with the backup enabled and no
bundle on the share it reports *"no appliance bundle exists yet"* in the block's
`problems` list, which is what `unprotected` mirrors. `overdue` is the different
question — the schedule came due and no run covered the slot — and it is the one
that catches a share that has stopped accepting writes while an older bundle is
still readable.

**`overdue` is the one that matters.** A VM is overdue when it has an enabled
schedule and no *successful* backup within its own schedule gap plus a grace
period. The gap comes from the schedule: daily is 24 h, Mon/Wed/Fri is 72 h, a
single weekday is 168 h. So a Friday-to-Monday gap is not an alarm, and a
fortnight-old failure is.

Two subtleties worth knowing, because both are easy to get wrong:

* A VM's *last run* and its *last successful run* are different questions. Three
  consecutive failures give a recent timestamp and no usable backup.
* `never_backed_up` is true for any VM without a successful backup, including
  one that was never meant to have one. The trigger therefore also requires an
  enabled schedule.

## On the manager

```sh
rpm -Uvh https://repo.zabbix.com/zabbix/7.4/release/rhel/9/noarch/zabbix-release-latest-7.4.el9.noarch.rpm
dnf install -y zabbix-agent2
install -m 0755 deploy/monitoring/vmbackup-monitor.sh /usr/local/bin/
install -m 0644 /dev/stdin /etc/zabbix/zabbix_agent2.d/vmbackup.conf <<'CONF'
UserParameter=vmbackup.monitor,/usr/local/bin/vmbackup-monitor.sh
UserParameter=vmbackup.api.up,/usr/bin/curl -fsS -o /dev/null --max-time 5 http://127.0.0.1:8088/api/v1/health && echo 1 || echo 0
# Applies to passive checks and to `zabbix_agent2 -t`. It does NOT govern the
# active master item: an active check carries the timeout the server sends with
# it, so the fix for a slow /monitor is that the share is read off the request
# path - see "Why the share is sampled off the request path" below.
Timeout=15
CONF
# ServerActive=zabbix.lab, Hostname=vmbackup.lab  (the name must match the Zabbix host exactly)
systemctl enable --now zabbix-agent2
```

The token is `/etc/vmbackup-monitor/token`, `root:zabbix 0640` inside a
`root:zabbix 0750` directory, so the agent can read it and nothing else can.
`install.sh` creates it and skips the chown to `zabbix` when that account does
not exist yet — install the agent first if you want the group set automatically,
or re-run `install.sh` afterwards. Re-running it also migrates a token left at
the old path, keeping the same value so nothing has to be restarted in step.

Verify it the way the agent sees it, not the way root sees it:

```sh
runuser -u zabbix -- /usr/local/bin/vmbackup-monitor.sh | head -c 80
vmbackup doctor            # the Monitoring section fails loudly if it cannot
```

`runuser`, not `sudo -u`: sudo runs a PAM session and may print its own messages
on stdout, which corrupts the item's JSON. The agent itself does not use either —
it changes user directly.

## In Zabbix (one-off)

1. **Import the template.** *Data collection → Templates → Import*, choose
   `deploy/monitoring/zabbix_template.yaml`. It creates
   *Bootfact Backup by Zabbix agent* in `Templates/Applications`.

   The template links nothing on purpose. Linking a stock template by name
   makes the whole import fail on an instance that does not have exactly that
   name, so host metrics are attached at the host instead — see below.

   Re-import it after an upgrade: the trigger UUIDs are stable, so an existing
   installation is updated in place and a problem that is already open resolves
   against the new expression instead of lingering. New per-VM items reach the
   host on the next poll, because the discovery rule is dependent on the
   monitoring snapshot.

2. **Create the host.** *Data collection → Hosts → Create host*:
   * **Host name:** must match `Hostname=` in `/etc/zabbix/zabbix_agent2.conf`
     **exactly**, case included.

     This is the trap, and it cost an hour. The *Host name* field and the
     *Agent interface address* look interchangeable on Zabbix's host form, and
     for a passively-checked host they very nearly are. But this agent does
     **active** checks only, so it identifies itself to the server by name and
     nothing else — the address on the interface is never used. Name the host
     `192.0.2.170` and leave `Hostname=vmbackup.lab` in the agent, and the
     server answers `host [vmbackup.lab] not found` while the agent collects
     nothing, with **no error in the agent log**, because "no such host" is a
     normal reply to an active-check request.

     The appliance is configured as `Hostname=192.0.2.170` to match the host
     name in the Zabbix instance it reports to. **Renaming that host in Zabbix
     means editing this line and restarting the agent** — it is one identity
     held in two places.
   * **Host group:** any, e.g. `Backup appliances`.
   * **Interfaces:** one Agent interface. The address is unused for active
     checks but Zabbix wants one; `192.0.2.170`, port `10050`, DNS
     `vmbackup.lab`.
   * **Templates:** *Bootfact Backup by Zabbix agent*, plus whichever
     Linux template you use — *Linux by Zabbix agent active* is the right choice
     here, because this agent only does active checks.
3. Wait about a minute. *Monitoring → Latest data*, filter `vmbackup.`, and the
   values appear. *Monitoring → Problems* should be quiet.

   If the appliance's `scrub:` section is enabled, the three `vmbackup.scrub.*`
   triggers are live from the first poll. *Latest data* shows
   `vmbackup.scrub.checked` and `vmbackup.scrub.age` as the quickest way to
   confirm the sweep is actually running.

### Tuning

| Macro | Default | Effect |
|---|---|---|
| `{$VMBACKUP.REPO.FREE.MIN}` | `20G` | warn below this much free space |
| `{$VMBACKUP.REPO.FULL.WITHIN.DAYS}` | `30` | warn when the projection says the repository fills within this many days |
| `{$VMBACKUP.REPO.USED.MAX.PCT}` | `90` | warn above this fullness |
| `{$VMBACKUP.QUEUE.MAX}` | `5` | warn above this queue depth |
| `{$VMBACKUP.NOTIFY.PENDING.MAX}` | `10` | warn above this many undelivered notifications |
| `{$VMBACKUP.APPLIANCE.AGE.MAX}` | `2d` | warn when the newest bundle of the appliance's own backup is older than this |

The grace period past a schedule is not a macro; it is
`OVERDUE_GRACE_SECONDS` in `backend/vmbackup/health.py`, currently 6 hours. It
exists so that a backup still running does not read as a missed one.

The scrub has its own grace, `OVERDUE_GRACE_SECONDS` in
`backend/vmbackup/scrub.py`, also 6 hours. It exists for the same reason: a scrub
that is waiting for a backup to finish is late, not missing. Its schedule comes
from the appliance's `scrub:` config section, not from a macro, so the alarm
follows whatever the appliance was configured to do rather than a second copy of
it in the template.

The appliance's own backup works the same way: `overdue` follows the
`appliance_backup:` schedule and its `grace_seconds` on the appliance, not a
macro. `{$VMBACKUP.APPLIANCE.AGE.MAX}` is only the staleness ceiling, and it is
deliberately looser than the schedule — a daily run that is a few minutes late is
not stale, a whole missed day is.

## Why the template file looks the way it does

The YAML is generated to match the Zabbix 7.4 export format exactly, because the
import validator is strict about **which tags may appear where and in what
order**. Two traps cost a failed import while building it:

* **There is no template-level `triggers` in the 7.x schema.** A trigger is
  nested inside the item it belongs to — `items[].triggers` — and a trigger
  *prototype* lives in its discovery rule. A file that puts `triggers` at the
  template level is rejected with
  `unexpected tag "triggers"`.
* **`groups` is required inside the template**, separately from the top-level
  `template_groups` that defines the group.
* **The export constant is `BOOL_TO_DECIMAL`, not the API's
  `BOOLEAN_TO_DECIMAL`.** The export format abbreviates the name, so a file that
  is valid against the API is rejected by the import. A JSON `true`/`false` also
  needs this step to become a usable 0/1 for an `UNSIGNED` item; without it the
  item is simply unsupported.
* **`DISCARD_VALUE` takes no `error_handler_params`** — only the custom handlers
  do, and an empty one is rejected as an unexpected tag.

Element order is taken from a real 7.x export (the bundled *Veeam* and *Linux*
templates) rather than from the documentation, which describes fields but not
their order.

## Troubleshooting

**Items go unsupported.** The agent returns nothing when the probe fails, so
Zabbix marks the item unsupported rather than storing a partial document. Run
the probe as the agent would:

```sh
sudo -u zabbix /usr/local/bin/vmbackup-monitor.sh
```

A `401` means the token is wrong or unreadable; `503` means
`api.monitor_token_file` does not exist; a connection error means the API is
down. `systemctl status vmbackup-api` and
`journalctl -u vmbackup-api -n 50` are the next step.

**The host shows no data at all.** Almost always the name mismatch above, and
the agent log will *not* tell you: it records nothing when a host is unknown.
Ask the server directly instead. This is the exact request the agent makes, so
whatever it answers is what the agent is being told:

```sh
printf 'ZBXD\x01' > /tmp/req
python3 - <<'EOF'
import json, socket, struct, uuid
payload = {"request": "active checks", "host": "192.0.2.170",
           "host_metadata": "vmbackup", "version": "7.4.14",
           "session": uuid.uuid4().hex, "interface": "192.0.2.170",
           "config_revision": 0}
body = json.dumps(payload).encode()
with socket.create_connection(("zabbix.lab", 10051), timeout=8) as s:
    s.sendall(b"ZBXD\x01" + struct.pack("<Q", len(body)) + body)
    header = s.recv(13)
    (n,) = struct.unpack("<Q", header[5:13])
    data = b""
    while len(data) < n:
        data += s.recv(n - len(data))
    reply = json.loads(data)
print(reply.get("info") or f"{len(reply.get('data') or [])} active checks")
EOF
```

`host [...] not found` means the names differ. A list of keys means the server
knows the host and the problem is elsewhere.

**`unsupported` on the per-VM age item** is expected for a VM that has never had
a successful backup: the value genuinely does not exist, and the
`never_backed_up` item covers that case instead.

## Not monitored

* **The hypervisor's own storage**, only the repositories. A KVM host's or a
  Docker host's disks are the host's monitoring to watch.

* **Restore jobs.** They share the job table and appear in the UI, but no
  monitoring item watches them; a failed restore is visible to whoever started
  it rather than to the on-call rota.

### Old snapshots, every site

The digest's *Snapshots older than 7 days* covers every site, one line per source:
a KVM host's libvirt snapshots (not the checkpoints an incremental capture builds
on), listed by its agent with its inventory. A site whose agent cannot list them
says *could not check* or *not checked - update it*, never "none"; Docker has none
to check. Old ones count in `old_snapshots`, which the Zabbix trigger watches.
