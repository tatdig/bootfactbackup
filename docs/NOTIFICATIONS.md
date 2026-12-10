# Notifications

How the appliance tells somebody that something broke, and — more importantly —
how you can tell whether it is still able to.

## The failure this is designed against

There are two ways alerting fails:

1. **A message is not sent.** Annoying, recoverable, and usually obvious.
2. **The appliance believes it is alerting somebody and is not.** This is the
   dangerous one, because it removes the reason to go and look. A backup
   appliance that has been silently failing to send mail for three weeks is
   worse than one with no mail configured at all — the second at least tells you
   the truth about your exposure.

Everything below is shaped by avoiding the second. That is why the appliance
publishes whether it can deliver, why a failed delivery is a monitored number,
and why a misconfigured `notify` section stops the service instead of quietly
doing nothing.

## What gets notified

| Event | Default | Why |
|---|---|---|
| A backup or restore job **failed** | on | The reason the section exists |
| A backup or restore **at a site** failed (one alert per job) | on (`on_failure`) | A site's failed night is announced as it happens, not only in the next digest |
| A guest started **from its backup** (instant recovery) still runs from it after 30 minutes (one alert per job) | on (`on_failure`) | Until its disks have moved to the host's storage the backup share is production for that guest, and a healthy move takes minutes |
| A job was **cancelled** | **off** | A cancel is nearly always the operator who clicked it. Available for setups where something else cancels runs |
| An integrity sweep found **bad images**, or could not finish | on | A backup you are relying on is not restorable |
| The daily **digest** | off | See below |

A failed job at a site is announced within a site round (15 minutes) of its
result reaching the manager: subject *site NAME: backup of VM FAILED* with the
agent's reason for the private addresses, *site NAME: a backup FAILED* for the
public ones. Not announced: a boot check (its failed verdict is a site problem),
an offsite copy (its own alarm), a job that expired or was lost (not failures), a
frozen site, a **refused restore** (declined before it touched anything - a name
taken, no backup seen to boot, a twin of a running original; restores are sent
by hand and the page shows the reason), and a computer that did not answer - it is retried every 30 minutes,
and announcing each try would mail a sleeping laptop's night; the overdue alarm
catches one that never answers. The first time the manager looks it records the
moment (`notify.dispatch_since_utc`), so the failures before it are not replayed.

A site problem built from a count (overdue VMs, failed boot checks) is raised only
for a positive count: an agent that does not report the figure says -1, which is
"unknown", not a problem (on 2026-10-18 ACME-KVM was alerted "-1 VM(s) not captured").

Nothing else. Deliberately: a notification per successful backup trains people
to filter the sender, and the whole point is that these messages get read.

### The digest is a heartbeat

When the digest is on it is sent **every day whether or not anything is wrong**,
and that is the feature rather than a lack of one. With a daily "everything is
protected" message, the *absence* of the message is itself an alarm. Silence is
then never ambiguous: either the digest arrived and told you the state, or
something is wrong with the appliance.

`digest.only_when_problems: true` narrows it to problems only. That is a
reasonable choice, but it costs the heartbeat, and it means nobody notices if
the appliance stops running during a quiet week. `vmbackup doctor` warns about
this configuration for that reason.

The digest names the VMs that need attention rather than only counting them.
"1 VM is overdue" makes the reader open the UI; "example-vm: last success 3d ago,
allowed 1d" does not.

## Transports

Both can be enabled at once.

### SMTP

```yaml
notify:
  enabled: true
  smtp:
    enabled: true
    host: "smtp.example.internal"
    port: 587
    from: "vmbackup@example.internal"
    to: ["ops@example.internal"]
    starttls: true
    user: ""                       # empty for a relay that trusts this host
    password_file: "/etc/vmbackup/smtp.pass"
```

* Use `starttls: true` on port 587, or `implicit_tls: true` on port 465. The two
  are mutually exclusive and the config loader rejects both set together.
* `password_file` must be root-owned mode 0600. The password is never written in
  `config.yaml`, matching every other secret.
* `verify_ssl: false` is available for an internal relay with a self-signed
  certificate. It is a real weakening, not a formality.
* Messages carry `X-VMBackup-Event` and `Auto-Submitted: auto-generated`, so they
  can be filed by rule instead of by subject line.

### Private and public addresses

Each address is **private** or **public**:

* a **private** address (`to`) gets every message whole: machine names, the error
  in the agent's own words, file paths, so an administrator can act before opening
  the web interface;
* a **public** address (`to_short`) - a shared mailbox, a phone, someone outside
  the team - gets a short message: the kind of problem and the site, and "look at
  site X". Nothing in it names a machine, a host, a path or an error. For example
  *[Bootfact Backup] site SITE-A: has backups that are overdue*. The digest's
  short form is its headline (counts only); the proof report's is its subject line.

The Settings page, *Alert e-mails*, replaces both lists with its own, one
**Private** tick per address (a new address starts public); *Use config.yaml*
forgets it. Saving is audited (`notify.recipients`), because making an address
private hands it the details.

The two audiences are two outbox rows per event, `smtp` and `smtp-short`, each
rendered for its readers when it is queued, retried on its own, and counted in
`notify_failed` like any other. The addresses are read when a row is **sent**: an
address made public after a full message was queued is not sent it, and a row
whose audience is now empty fails ("no recipient is listed") rather than going to
someone else. A proof report with its own `notify.proof.to` goes whole to that
list only.

### Webhook

```yaml
notify:
  enabled: true
  webhook:
    enabled: true
    url: ""                                   # or:
    url_file: "/etc/vmbackup/webhook.url"     # a token-bearing URL, kept out of the config
    headers:
      Authorization: "Bearer ..."
```

The POST body is flat and stable, so an integration never has to match the
appliance's internal models:

```json
{
  "appliance": "vmbackup",
  "version": "0.1.1",
  "event": "job_failed",
  "subject": "[Bootfact Backup] backup of example-vm FAILED",
  "text": "The backup job for 'example-vm' ended as 'failed'. ...",
  "created_utc": "2026-09-14T02:10:00Z",
  "vm": "example-vm",
  "subject_id": "445439ff601f4543b447faaa01314a22",
  "notification_id": 7
}
```

`text` repeats the message body verbatim, so a chat webhook can render something
useful without parsing anything. Use `url_file` when the URL itself is a secret —
a Slack or Teams hook URL is as sensitive as the API token, and the appliance
never logs it or reports it over HTTP.

## Why the outbox is a table

One row per **(event, subject, transport)**, written before any delivery is
attempted. Four consequences, all deliberate:

* **Restarts do not lose alerts.** A notification that was already decided on
  survives the process that decided it.
* **The scanner is idempotent.** A unique index on
  `(event, transport, subject_id)` means a scan that runs every minute cannot
  send the same failure every minute.
* **Transports fail independently.** A broken webhook does not cause the mail to
  be sent twice, and each row is retried on its own schedule.
* **"Did we tell anybody?" has an answer.** `vmbackup notify --list` and the
  `notifications` block on `/monitor` read the same rows.

Failures retry with a doubling delay (default: 60 s, then 120, 240 … capped at
one hour). After `max_attempts` the row is left in `failed`, which is what
`/monitor` reports and what the Zabbix trigger watches. Delivered rows are pruned
after 30 days; failures are kept, because they are the evidence.

Notifications are **derived from the `jobs` table**, not fired from hooks in the
code that finishes a job. That way a failure in a path nobody thought to
instrument — a worker crash, or a job marked failed at startup after a reboot —
is still announced. Hooks only cover the paths their author remembered.

## Not replaying history

Switching notifications on records a watermark. Job outcomes that finished before
it are **not** announced, because a backlog of old failures is the fastest way to
teach somebody to ignore the alerts. The backlog is additionally bounded to seven
days, so an appliance that has been in a cupboard does not wake up and mail a
month of news.

## Testing it

```sh
vmbackup notify                 # can this appliance reach anybody?
vmbackup notify --test          # send a test message through every transport
vmbackup notify --print         # render the digest, send nothing
vmbackup notify --list          # recent attempts, including failures
vmbackup notify --flush         # try the outbox now instead of waiting for a poll
```

`vmbackup notify --test` is the only way to tell "nothing has gone wrong yet"
from "the relay has been refusing mail for a week", and it reports the transport
error rather than a bare failure. `vmbackup doctor` includes a Notifications
section with the same information.

## Monitoring it

`/monitor` carries a `notifications` block and three summary numbers:

| Signal | Meaning |
|---|---|
| `summary.notify_enabled` | 1 when a transport is actually configured and enabled |
| `summary.notify_failed` | Notifications that gave up after every retry. **The one that matters** |
| `summary.notify_pending` | Waiting, including ones awaiting a retry |

`notify_enabled` deliberately answers "can this appliance reach anybody?", not
"is the feature switched on". A section with `enabled: true` and no transport is
rejected at startup, so that state cannot exist — but a transport that is
configured and broken is exactly what `notify_failed` catches.

The Zabbix template has a HIGH trigger on `notify_failed > 0` and a WARNING on
the queue backing up. Zabbix is the backstop: if the appliance cannot send mail,
something else has to notice.
