# vmbackup REST API contract (v1)

This document is **normative**. The Python backend implements it; the PHP frontend
consumes it. Do not change a field name or status value on one side only.

**What it covers.** The sections below detail the endpoints the web interface was
first built on. Every endpoint the API serves is listed, with one line each, in
[*Every endpoint*](#every-endpoint) at the end - generated from the code and
checked by a test, so it is never behind. Where an endpoint is only in that list,
its request and response are in its handler in `backend/vmbackup/api.py`.

- Base URL: `http://127.0.0.1:8088/api/v1`
- Bind address: loopback only. The backend is never exposed to the network.
- Encoding: `application/json; charset=utf-8` for every response body.
- Timestamps: RFC 3339 UTC, e.g. `2025-09-12T15:14:07Z`. `null` when not yet known.
- Byte counts: JSON integers. Clients must render them human-readably themselves.

## Authentication

Every endpoint **except** `GET /health` requires the shared token:

```
X-API-Token: <token>
```

The token is read from `api.token_file` in the config. A missing or wrong token
returns `401`:

```json
{"error": {"code": "unauthorized", "message": "Missing or invalid API token"}}
```

The PHP frontend must call the API **server-side** (PHP `curl`) and must never
ship the token to the browser.

## Error envelope

Every non-2xx response uses this shape:

```json
{"error": {"code": "not_found", "message": "No such job", "detail": null}}
```

| HTTP | `code`             | Meaning                                        |
|------|--------------------|------------------------------------------------|
| 400  | `bad_request`      | Malformed body / bad parameter                 |
| 401  | `unauthorized`     | Missing or invalid token                       |
| 404  | `not_found`        | Unknown job / VM / backup                      |
| 409  | `conflict`         | e.g. cancelling a job that already finished    |
| 503  | `unavailable`      | Worker not ready, or config invalid            |
| 500  | `internal_error`   | Unexpected server fault                        |

## Enumerations

**Job status** — `queued` | `running` | `success` | `failed` | `cancelled`

**Disk status** — `pending` | `running` | `success` | `failed` | `skipped`

**Log level** — `debug` | `info` | `warning` | `error`

**Job kind** — `backup` | `restore` | `bootcheck`

Terminal job statuses are `success`, `failed`, `cancelled`. A job in a terminal
status never changes again.

## Endpoints

### `GET /health`

No auth. Liveness plus enough state for the UI header.

```json
{
  "status": "ok",
  "version": "0.1.1",
  "config_ok": true,
  "config_error": null,
  "worker_busy": false,
  "queue_depth": 0,
  "endpoint_host": "198.51.100.77",
  "endpoint_kind": "auto",
  "endpoint_type": "vcenter",
  "endpoint_name": "VMware vCenter Server 7.0.3 build-22837322"
}
```

`worker_busy` and `queue_depth` are always `false` and `0`: the manager has had
no job queue of its own (the agents run every job), and they stay for the clients that read
them. The work it starts is the agents', listed by `GET /dispatches`.

`status` is `ok` or `degraded`. `config_ok` is false when the config file is
unreadable or fails validation; the UI must surface that.

The `endpoint_*` fields describe the manager's own vCenter connection, which
comes with the vSphere support in a later release; in this release they are
`null`, and clients must tolerate that.

### Storage: where backups go

*Where the manager keeps its own backup (the Settings card): an NFS location the
manager mounts (`nfs`), or a share mounted by hand (`path`).*

The repository is a filesystem path, so choosing storage means mounting a share.
Three ways in, in the order the interface offers them:

| Mode | What the appliance does |
|---|---|
| `nfs` | Mounts the location the caller supplies (`server:/export`, or `nfs://server/export`). |
| `path` | Mounts nothing. Proves the path is a mount point, writes a probe file and a marker, and uses it. |

The appliance mounts what it manages under `storage.mount_root`
(`/mnt/vmbackup`), never mounts over a non-empty directory, and only unmounts
what it mounted itself. The mount is made in the **host's** mount namespace
(`nsenter --mount=/proc/1/ns/mnt` when the service has a private one, which it
does under systemd's `ProtectSystem` hardening), so the share is visible to
`mount`, `df`, the CLI and the operator — and propagates into the service so it
can be written to.

#### `GET /storage`

```json
{
  "target": {
    "mode": "nfs",
    "mount_point": "/mnt/vmbackup/10.0.0.5-backups",
    "repository": "/mnt/vmbackup/10.0.0.5-backups/repository",
    "datastore": null,
    "server": "10.0.0.5",
    "export": "/backups",
    "appliance_mounted": true,
    "set_utc": "2025-09-14T22:31:07Z"
  },
  "mode": "nfs",
  "source": "10.0.0.5:/backups",
  "mount_point": "/mnt/vmbackup/10.0.0.5-backups",
  "repository": "/mnt/vmbackup/10.0.0.5-backups/repository",
  "default_repository": "/backup-local/repository",
  "staging": "/mnt/vmbackup/10.0.0.5-backups/staging",
  "appliance_mounted": true,
  "mounted": true,
  "writable": true,
  "free_bytes": 1213456388096,
  "total_bytes": 5453371932672,
  "marker": {"kind": "vmbackup-storage", "appliance": "vmbackup.lab"},
  "problems": [],
  "images_outside": 12
}
```

`target` is `null` when no separate storage is chosen, and then `repository` is
`default_repository` — the path from `config.yaml`. `staging` is where partial
images are written: beside the repository while a target is chosen, so the
engine's final move stays a rename instead of a second copy of every backup
across filesystems. `images_outside` counts
recorded images that are **not** under `repository`: switching storage does not
move data, so this is how much history still lives on another share. `problems`
is what is actually wrong (`not a mount point`, `not writable`, …), and this
endpoint only reports — looking at the page never mounts anything.

#### `POST /storage/target`

```json
{"mode": "nfs", "uri": "10.0.0.5:/backups"}
{"mode": "path", "path": "/mnt/backup"}
```

Mounts it if the appliance has to, proves it by writing the repository directory
and a probe file, then records it. **Nothing is recorded unless the write
succeeds**, so a share that cannot be written to never becomes the record every
later job trusts. Returns the same shape as `GET /storage`.

Refusals:

| Condition | Status |
|---|---|
| Mode `path` and the path is not a mount point | `400` — it is a directory on the appliance's own disk |
| Mode `path` with a relative path | `400` |
| Unknown mode, unknown field, bad `keep_last`-style value | `400` |
| The mount fails or the share is not writable | `503` |
| A backup is running or queued | `409` — the running job is writing to the current storage |

#### `POST /storage/remount`

Mounts the active target again, for after a share or its server came back.
`400` when no target is set, `503` when the mount still fails, `409` when the
queue is busy.

#### `POST /storage/adopt`

```json
{"dry_run": false, "allow_missing_source": false}
```

Re-points history at the repository now in use, after the operator has copied the
files there. Every recorded path is checked first — the image, the parent an
incremental derives from, its extents list, and the captured definition's
directory — including the image's size, because a truncated copy is present but
unusable. **One missing or short file refuses the whole request and changes
nothing** (`503`), naming the first few: adopting half a repository would leave
the originals as the only working copies while history named the new ones.

A path that is *already gone from where it was recorded* is a different thing —
a gap in history rather than a failed copy — and it is reported under
`missing_source`. It cannot be moved anywhere, so adopting refuses on it too
unless `allow_missing_source` is set, which adopts everything else and leaves
those entries naming their old location. `dry_run: true` never refuses: it
reports, so an operator can check a half-finished copy.

```json
{
  "repository": "/mnt/vmbackup/lab_storage/repository",
  "default_repository": "/backup-local/repository",
  "entries": [
    {
      "kind": "image",
      "job_id": "445439ff…",
      "disk_key": "3000",
      "vm": "dc-kvm.lab_",
      "from": "/backup-local/repository/dc-kvm.lab_/2026…/disk3000.raw",
      "to": "/mnt/vmbackup/lab_storage/repository/dc-kvm.lab_/2026…/disk3000.raw",
      "problems": []
    }
  ],
  "pending": 3,
  "ready": 3,
  "broken": [],
  "missing_source": [],
  "adoptable": true,
  "adopted": 3,
  "counts": {"image": 1, "parent_image": 0, "extents_file": 1, "vm_config_dir": 1}
}
```

`dry_run: true` returns the same plan with `adopted: 0`. `409` when a job is
queued or running — that job is writing to the storage history currently names.

#### `POST /storage/target/delete`

Goes back to `storage.repository`, unmounting the share first when the appliance
mounted it. Idempotent. Returns the same shape as `GET /storage`.

## Monitoring

### `POST /sites/{name}/report`

Authenticated with **`X-Site-Token`**, its own token and not either of the others.
A remote *site* backs up its own hypervisor into its own repository and pushes
facts about it here; the bytes never travel, because the site is a WAN away and
its storage is not mounted on this appliance. So what arrives is a claim with a
timestamp, and the age of the last one is the fact this appliance can stand
behind.

```json
{"site": "ACME-DESK", "agent_version": "0.1.1", "hypervisor": "hyperv",
 "generated_utc": "2026-09-21T20:00:00Z", "vms": 1, "runs": 2,
 "repository": {"stored_bytes": 2007482880, "free_bytes": 1200000000000,
                "total_bytes": 7900000000000},
 "vms_detail": [{"name": "linux-hv01", "runs": 2, "newest_utc": "…",
                 "newest_digest": "f833fd62…", "checkpoint_type": "Standard"}],
 "last_error": ""}
```

The body is stored **as sent**, whole, so a new figure never needs a schema
change and the appliance reports the site's own numbers rather than inventing
ones it cannot measure. `site` must match `{name}` in the path (`400` otherwise).
Answers `200 {"status": "recorded", …}`; `401` without the token, `503` when
`api.site_token_file` names no readable file, which is how reporting is switched
off.

### `GET /sites`

Authenticated with the admin token. Every site that has ever reported, newest
report first — the same block `/monitor` carries under `sites`:

```json
{"count": 1, "stale": 0, "errors": 0, "stale_after_seconds": 10800,
 "sites": [{"name": "ACME-DESK", "last_report_utc": "…",
            "last_report_age_seconds": 42, "stale": false,
            "agent_version": "0.1.1", "hypervisor": "hyperv",
            "vms": 1, "runs": 2, "stored_bytes": 2007482880,
            "free_bytes": 1200000000000, "total_bytes": 7900000000000,
            "last_error": ""}]}
```

`sites_reporting`, `sites_stale` and `sites_errors` are in `summary` as one
number per alarm, with `sites_scrub_bad`, `sites_scrub_stalled`,
`sites_share_bad`, `sites_never_reported` and `sites_pending` beside them; each
site row also carries `scrub_stalled` and `share_bad` (0/1) for the per-site
Zabbix discovery. A site is **stale** when it has not reported for 3 hours
(`stale_after_seconds`): agents report every 15 minutes, so that is a dozen
missed reports. It was 36 hours while sites reported once a day.

### `GET /monitor`

One read-only call carrying everything a monitoring system needs, so a poll
costs a single request no matter how many VMs exist.

**It does not accept the API token.** It has its own, from
`api.monitor_token_file` (default `/etc/vmbackup-monitor/token`), sent as
`X-Monitor-Token`. The API token can start and cancel jobs and begin restores;
a monitoring agent should be able to do none of that. The monitor token is
rejected by every other endpoint, and the API token is rejected here.

The endpoint is **off until that file exists** and answers `503` saying so, so
that monitoring is opt-in rather than accidental.

```json
{
  "version": "0.1.1",
  "generated_utc": "2026-09-13T23:50:12Z",
  "service": {"status": "ok", "config_ok": true, "worker_running": true,
              "worker_busy": false, "queue_depth": 0},
  "endpoint": {"host": "198.51.100.77", "kind": "auto", "type": "vCenter",
               "last_contact_utc": "...", "last_contact_age_seconds": 42},
  "repository": {"path": "/backup-local/repository", "total_bytes": 381169958912,
                 "free_bytes": 321948196864, "used_percent": 15.54},
  "growth": {"window_days": 14, "days_observed": 9, "from_utc": "2026-09-12",
             "added_bytes": 591718218711, "freed_bytes": 423063158948,
             "net_bytes": 168655059763, "bytes_per_day": 18739451084,
             "free_bytes": 1034360458694, "readable": 1, "sufficient": 1,
             "days_to_full": 55, "full_by_utc": "2026-11-14T14:12:04Z",
             "series": [{"day": "2026-09-19", "added_bytes": 48944872448,
                         "freed_bytes": 0, "net_bytes": 48944872448}]},
  "orphan_snapshots": {"count": 1, "oldest_age_seconds": 1200,
                       "vms": [{"name": "mail01.lab_",
                                "snapshot": "vmbackup-20260916T130626Z-e97db440",
                                "first_seen_utc": "2026-09-16T13:06:26Z",
                                "last_seen_utc": "2026-09-20T09:00:00Z",
                                "source": "teardown", "age_seconds": 1200}]},
  "leftovers": {"suspects": 0, "jobs": []},
  "held": {"duplicates": {"groups": [], "extra_images": 0, "wasted_bytes": 0},
           "failed_runs": {"jobs": [], "images": 0, "stored_bytes": 0,
                           "removable_bytes": 0, "removable_jobs": 0}},
  "reading": {"images": 21, "mapped": 21, "unmapped": 0,
              "apparent_bytes": 1626241314816, "data_bytes": 168600000000,
              "sources": {"recorded": 21}},
  "bootchecks": {"enabled": 1, "datastore": "bkp_Vol", "folder": "vmbackup-bootcheck",
                 "timeout_seconds": 600, "checked": 1, "passed": 1, "failed": 0,
                 "inconclusive": 0, "cancelled": 0, "kept": 0,
                 "last_check_age_seconds": 412,
                 "vms": [{"name": "dc-kvm.lab_", "status": "passed",
                          "at_job": "9f3c…", "finished_utc": "...",
                          "age_seconds": 412, "seconds": 660.0,
                          "evidence": "VMware Tools running, guest running",
                          "kept_vm": "", "job_id": "ab12…", "error": ""}]},
  "scrub": {"enabled": true, "status": "ok", "running": false,
            "schedule": "03:00 on sun, every image", "images_to_verify": 25,
            "last_started_utc": "...", "last_finished_utc": "...",
            "last_age_seconds": 420, "seconds": 141.2, "checked": 25,
            "counts": {"ok": 24, "removed": 1}, "problems": 0,
            "problem_images": [], "limited": 0, "actor": "schedule",
            "error": null, "next_due_utc": "2026-09-20T03:00:00Z",
            "last_qualifying_utc": "...", "due": false, "overdue": false},
  "notifications": {"configured": true, "enabled": true, "transports": ["smtp"],
                    "events": {"on_failure": true, "on_cancel": false,
                               "on_scrub_problems": true,
                               "on_old_snapshots": true},
                    "since_utc": "...", "pending": 0, "sent": 12, "failed": 0,
                    "last_sent_utc": "...", "last_sent_age_seconds": 3600,
                    "last_error": null, "last_error_utc": null,
                    "digest": {"enabled": true, "schedule": "07:00 on mon,...",
                               "only_when_problems": false,
                               "next_due_utc": "2026-09-15T07:00:00Z"}},
  "old_snapshots": {"enabled": true, "threshold_days": 7, "checked": true,
                    "scanned_utc": "...", "scan_age_seconds": 1200,
                    "vms_scanned": 59, "unreadable": [], "error": null,
                    "error_utc": null, "ignored": 6, "count": 1,
                    "oldest_age_seconds": 2678400,
                    "snapshots": [{"vm": "solr", "snapshot": "before-upgrade",
                                   "created_utc": "2026-09-01T00:00:00Z",
                                   "age_seconds": 2678400, "age_days": 31,
                                   "depth": 0}]},
  "summary": {"vms_total": 4, "vms_scheduled": 1, "vms_overdue": 0,
              "vms_never_backed_up": 1, "vms_awaiting_first_run": 0,
              "vms_last_failed": 0, "vms_skipped_something": 0,
              "vms_definition_missing": 2, "vms_scrub_problems": 0,
              "oldest_success_age_seconds": 93408,
              "scrub_enabled": 1, "scrub_problems": 0, "scrub_overdue": 0,
              "scrub_failed": 0, "notify_enabled": 1, "notify_failed": 0,
              "notify_pending": 0,
              "old_snapshots": 1, "old_snapshots_oldest_days": 31,
              "old_snapshots_unchecked": 0,
              "bootchecks_checked": 1, "bootchecks_passed": 1,
              "bootchecks_failed": 0, "bootchecks_inconclusive": 0,
              "bootchecks_kept": 0,
              "leftovers_suspects": 0,
              "held_duplicate_groups": 0, "held_duplicate_extra_images": 0,
              "held_duplicate_bytes": 0, "held_failed_jobs": 0,
              "held_failed_bytes": 0, "held_failed_removable_bytes": 0,
              "reading_mapped": 21, "reading_unmapped": 0,
              "reading_data_bytes": 168600000000,
              "reading_apparent_bytes": 1626241314816},
  "vms": [
    {"name": "example-vm", "last_backup_utc": "...", "last_status": "success",
     "last_backup_type": "full", "last_error": null,
     "last_age_seconds": 3600, "last_success_utc": "...",
     "last_success_age_seconds": 3600, "vm_config_status": "success",
     "schedule_enabled": true, "max_gap_seconds": 86400,
     "deadline_seconds": 108000, "scrub_problem_images": 0,
     "schedule_created_utc": "...", "first_expected_run_utc": "...",
     "never_backed_up": false, "awaiting_first_run": false, "overdue": false,
     "last_failed": false, "definition_ok": true, "scheduled": true,
     "unprotected": false, "definition_missing": false,
     "skipped_something": false, "last_skipped": [], "last_notes": [],
     "last_capture_job_id": ""}
  ]
}
```

Two things about the shape are deliberate:

* **`last` and `last_success` are separate.** Three consecutive failures give a
  recent `last_backup_utc` and no usable backup at all.
* **The per-VM booleans are booleans, not counts or absent values**, so a
  trigger never has to interpret a missing value. `last_success_age_seconds` is
  `null` for a VM that has never been backed up, and that is the honest answer;
  `never_backed_up` is what a trigger uses.

Four blocks — `repository`, `growth`, `held` and `reading` — are read from the
storage share rather than from the database, and they are served as one **sample**
kept warm by a background thread, with its age reported as
`repository_sample_age_seconds`. Everything else in the payload is answered fresh
on every poll. The reason is not efficiency: `/monitor` is polled once a minute
and has to keep answering while a backup is saturating that share. Measured
2026-09-21, a poll costs 43 ms idle and **9.8 s** during the 06:00 backup window,
against the 3 s item timeout a monitoring agent uses — an unsupported *master*
item stops every dependent item in the template, and an alarm that was open keeps
its last value instead of clearing. Raising the agent's own timeout does not help
(an active check carries the server's), so a request does not read the share at
all. Free space, map coverage and duplicate bytes are storage decisions, not
per-second telemetry; `vmbackup doctor` reports all four uncached when the
question is "what is true right now".

The `held` block is space the repository holds that buys nothing.
`duplicates` groups live images that share a content digest within one VM and disk
— the same bytes stored twice — and `wasted_bytes` is what the *extra* copies
occupy, measured as allocated bytes rather than the guest's apparent disk size.
This happens because retention keeps the newest two chains and every chain begins
with a full, so a VM whose disk does not change stores the same content again each
cycle (measured here: 56.14 GiB, 36% of the repository). `failed_runs` is images a
failed run published before it died: `stored_bytes` is all of it, and
`removable_bytes` is the part **nothing chains onto**, which is the only part that
is spare. Both come from local state — a query and a `stat` per image — and
`doctor` names the VMs and the sizes.

The `leftovers`, `orphan_snapshots` and `bootchecks` blocks, and the `endpoint`
block, report the manager's own vCenter work - its restores, backup snapshots and
boot checks - which comes with the vSphere support in a later release. In this
release they are always present and read zero (`bootchecks.no_known_good` reads
`-1`: no boot checks of its own here); the agents' boot checks, snapshots and
leftovers are in each site's block.

The `reading` block is the cost of reading the repository. Stored images
are sparse raw files and this share's `SEEK_HOLE` reports whole files as data, so
an image with no **data map** beside it is read at its *apparent* size: 1,515 GiB
to touch 157 GiB, measured. `unmapped` is the actionable number — it is how many
images still cost that — `data_bytes` is what the reads become once every image
is mapped, and `sources` says where the maps came from (`recorded` is one this
appliance wrote; `filesystem` only appears where the kernel reports holes
correctly, which is not this share). Build them with `vmbackup extents --scan`.
Readiness is a stat and a small file read per image, not image content.

`overdue` is true when the VM has an enabled schedule and no successful backup
within `max_gap_seconds` plus a grace period (6 hours, so a run still in
progress is not a missed one). `max_gap_seconds` comes from the schedule:
86400 daily, 259200 for Mon/Wed/Fri, 604800 for a single weekday.

`growth` is how fast the repository is filling, and it is the one block
whose *absence* would be a lie: a monitoring item whose JSONPath finds nothing
keeps its previous value, so every field is present and numeric on every poll,
even when there is nothing to report. `bytes_per_day` is net — additions from
runs minus removals — divided by the days of history inside the window, not by
the window itself: a rate averaged over 14 days when only 9 exist would be a
fiction, and `days_observed` says which it was. An image written inside the
window and pruned inside it cancels out; one written before the window and
pruned inside it does not, which is why a retention prune shows up as a negative
rate. `days_to_full` is `free_bytes` divided by that rate and **`-1` means no
projection**: not growing, fewer than two days of history, the filesystem
unreadable (`readable: 0`), or a date more than a century away
(`MAX_PROJECTION_DAYS`) — a rate that small is not a projection, and the bound is
also what keeps the date arithmetic from overflowing. `series` is one row per
day, oldest first, for a chart; it is the only part that can be empty.
See `docs/MONITORING.md` for the items and the trigger built on it.

### A schedule is not late until it has had a chance to run

`never_backed_up` is a statement of fact and is true for a VM whose schedule was
saved a minute ago. It is **not** on its own an alarm, and `overdue` is not
derived from it. Instead:

* `schedule_created_utc` is when the schedule began;
* `first_expected_run_utc` is when its first run is due, computed from that
  instant with the scheduler's own rules and grace window;
* `awaiting_first_run` is true while the first run is still in the future.

A 02:00 daily schedule created at 10:00 is expected to run **tomorrow**, because
the scheduler will not fire a slot eight hours stale — so `awaiting_first_run` is
true and `overdue` is false until then. A VM whose first run has been missed
becomes overdue `OVERDUE_GRACE_SECONDS` after `first_expected_run_utc`, and one
whose schedule began weeks ago is overdue immediately.

`unprotected` and `definition_missing` are the two **conclusions** a trigger would
otherwise have to reach by combining several of the booleans above. Each field
here is a separate item in Zabbix, collected one at a time, so a trigger that
ANDs two of them can be evaluated while one still holds the previous poll's value
and fire on that mixture — which is exactly what happened: a schedule created at
00:58:11 raised *"scheduled but never backed up"* at 00:59:34 and cleared itself
46 seconds later, because `scheduled` had flipped to 1 while `awaiting_first_run`
still read 0 from before the schedule existed. So:

* `unprotected` = `scheduled and never_backed_up and not awaiting_first_run`;
* `definition_missing` = `not never_backed_up and not definition_ok`.

Each trigger reads one of these, and one value cannot disagree with itself.

Triggers should therefore require `awaiting_first_run = 0`, not merely
`never_backed_up = 1`, or every newly scheduled VM raises an alarm for a run that
is not due. `vms_awaiting_first_run` counts them, so the fact stays visible while
nothing is alarmed about.

### The `scrub` block

The scheduled integrity sweep. `status` is one of:

| `status` | Meaning |
|---|---|
| `never` | no sweep has run. Not a fault: a fresh appliance has nothing to verify |
| `running` | in progress |
| `ok` | completed, and every image matched its recorded digest |
| `problems` | completed, and at least one image is unusable |
| `failed` | the sweep itself did not finish. It found nothing because it never looked |

`counts` is per status (`ok`, `removed`, `mismatch`, `missing`, `no_digest`,
`unreadable`). `problems` counts only `mismatch`, `missing` and `unreadable` —
`removed` is a planned prune, and `no_digest` means the image predates digest
recording. `problem_images` carries up to 25 failing images with their VM, disk
key and reason, so an alert can say *which* backup rather than only how many.

`due` means the schedule owes a sweep now; `overdue` means it has been owed for
longer than the grace period **and** there is at least one image to check. The
`images_to_verify` gate is what stops a new appliance alarming about a job with
no work to do.

`last_*` describe the most recent sweep of any size. `last_qualifying_utc` is the
most recent sweep that covered what the schedule asks for, and that — not
`last_*` — is what decides `due`. So a recorded quick check
(`vmbackup verify --record --limit 5`) is visible as `limited: 5` and does not
suppress the full sweep: a partial check quietly standing in for a full one would
make "verified" mean something weaker than the schedule promises.

### The `notifications` block

Whether the appliance can reach anybody, and whether it has. The design is in
`docs/NOTIFICATIONS.md`; the shape is:

| Field | Meaning |
|---|---|
| `configured` | `notify.enabled` in the config file |
| `enabled` | a transport is actually configured and enabled — i.e. a failure *would* be reported |
| `transports` | the enabled names, in a stable order |
| `pending` / `sent` / `failed` | the outbox. `failed` means every retry was exhausted |
| `last_sent_utc` / `last_sent_age_seconds` | the last successful delivery |
| `last_error` / `last_error_utc` | the most recent delivery failure, whatever its state |
| `digest` | schedule, and when the next one is owed |

The webhook URL, the SMTP host and the recipient list are **not** exposed. A hook
URL is as sensitive as the API token, and the settings page has no need for any
of them — only for whether alerting works.

`enabled` deliberately answers "can this appliance reach anybody?", not "is the
feature switched on". A section with `enabled: true` and no transport is rejected
at startup, so that state cannot exist; a transport that is configured and broken
is what `failed` catches.

### Numbers, not nulls

`summary` exists so a trigger never has to iterate or interpret a missing value.
Every one of its members is a number:

* `scrub_problems` is 0 when the last sweep **failed** — that is not a clean
  result, and it is paired with `scrub_failed: 1` precisely so the two cannot be
  confused.
* `oldest_success_age_seconds` is the only one that can be `null`, and only when
  no VM has ever been backed up successfully.

## Deleting a backup

### `GET /removals`

Backups that were deliberately removed, newest first. Each row carries:

| Field | Meaning |
|---|---|
| `size_bytes` | the size of the guest's disk when it was backed up |
| `removed_bytes` | space actually returned to the filesystem |

`removed_bytes` is the allocated size, measured just before the files were
deleted — the only moment it can be known. It is `null` for removals recorded
before this existed, and for `delete_files: false` (where a file this tool never
touched was recorded as removed). It is **not** zero in those cases: "we did not
measure it" and "it freed nothing" are different answers, and a truly sparse
image legitimately reports `0`.

The two differ by a lot. A 120 GiB disk holding 5 GiB is a 120 GiB sparse file
occupying 5 GiB, so deleting it frees 5 GiB. Reporting `size_bytes` as reclaimed
space — which is what the delete message used to do — over-stated it by a factor
of twenty-four, and infinitely for a zero-change incremental.

Backups that were deliberately removed, newest first. Query: `limit` (default
50, max 500).

```json
{
  "removals": [
    {"job_id": "1d1d9eaf...", "vm": "example-vm", "disk_key": "2000",
     "image": "/backup-local/repository/example-vm/.../x-disk2000.raw",
     "name": "x-disk2000.raw", "size_bytes": 1048576,
     "backup_type": "full", "backup_created_utc": "2026-09-12T21:41:58Z",
     "removed_utc": "2026-09-14T10:00:00Z",
     "removed_reason": "retention", "removed_by": "retention"}
  ],
  "count": 1
}
```

A top-level path rather than something under `/repository`, because
`/repository/{vm}` already means "the backups of this VM" and any name beneath
it could belong to a VM.

This is the removal record made visible. An image that vanishes **without** an
entry here is the one worth investigating; `vmbackup verify` reports those as
`missing` and everything with an entry as `removed`.

## Restores and boot checks

The manager restores and boot-checks nothing itself. Each
is a site agent's job, asked for with `POST /dispatches` (kind `restore` or
`bootcheck`) and reported back in the site's report; `GET /sites` carries each
site's boot-check verdicts. The manager's own `/jobs`, `/vms`, `/repository`,
`/restore`, `/backup/plan` and `/bootchecks` routes were removed with it.

## The appliance

### `GET /appliance`

The appliance's own catalogue — E3: its SQLite history, configuration, secrets and
a dump of the web tier's database, written into the repository on a schedule. This
is everything the Settings card shows. Read-only, and it never mounts anything:
the page has to be readable when the share is *not* there, which is exactly when
somebody looks at it.

```json
{
  "enabled": true, "schedule": "03:30 on daily", "keep": 2, "include_secrets": true,
  "destination": "/mnt/vmbackup/lab_storage/repository/backup-appliance",
  "repository": "/mnt/vmbackup/lab_storage/repository",
  "target": {"mode": "nfs", "mount_point": "/mnt/vmbackup/lab_storage"},
  "count": 2, "bytes": 409990,
  "newest": {"name": "20260916T143846Z-229269", "age_seconds": 877, "bytes": 209697, "files": 12},
  "bundles": [{"name": "...", "age_seconds": 877, "bytes": 209697, "files": 12}],
  "last_run": {"status": "success", "due_utc": "...", "error": null},
  "settings_source": "database", "schedule_from_config": "03:30 on daily",
  "verdict": "rotate",
  "folder": {"root": "...", "exists": true, "marker_problem": null,
             "foreign": [], "siblings": []},
  "problems": []
}
```

`verdict` is `create` (nothing there), `rotate` (all of it ours) or `confirm`
(something there is not ours, or the bundles come from a rebuilt appliance) — and
it is what decides whether a write needs consent. `settings_source` says whether
the page's saved settings or `config.yaml` is in force, and `schedule_from_config`
is what the file says, so the card can show the difference rather than quietly
disagreeing with the operator.

### `POST /appliance/settings`

Any of `{"enabled": bool, "time_of_day": "HH:MM", "keep": int, "reset": bool,
"actor": "name"}`. Stored in the database, not written back into `config.yaml`:
the file belongs to the operator, the change has to take effect without a restart,
and every reader — the scheduled tick, `doctor`, `/monitor` — resolves it through
one function so they cannot disagree. `reset` forgets the page's choices. An
unusable time is refused with `400` **before** it is stored, because a schedule
that cannot be parsed would disable the appliance's own backup silently.

```json
{"enabled": true, "time_of_day": "04:00", "keep": 3, "schedule": "04:00 on daily",
 "source": "database", "stored": {"enabled": true, "keep": 3, "time_of_day": "04:00"}}
```

### `POST /appliance/backup`

Body `{"confirm": false, "actor": "name"}`. Writes a bundle now and records it in
the ledger like a scheduled run, so the next tick sees the slot covered and
monitoring reports who asked. **Refused with `409`** when the destination holds
data that is not this appliance's and `confirm` is false: that is the consent
question, and the answer to "what does this folder hold?" has to be read first.

```json
{"path": "/mnt/…/backup-appliance/vmbackup.lab/20260916T145323Z-135361",
 "bytes": 209796, "files": 12, "pruned": ["…/20260916T143133Z-806715"],
 "warnings": [], "count": 2}
```

### Datastore orphans (removed)

`GET /orphans`, `POST /orphans/scan`, `GET/POST /orphans/quarantine` and
`POST /orphans/purge` were removed on 2026-11-01, after the Cleanup page:
cleaning a hypervisor's storage is not a backup system's job.

### `GET /config`

Sanitized view for the settings page. **Never** returns passwords, tokens, or
the raw thumbprint.
```json
{
  "endpoint_kind": "auto",
  "endpoint_host": "198.51.100.77",
  "endpoint_port": 443,
  "endpoint_user": "administrator@vsphere.local",
  "datacenter": null,
  "repository": "/backup-local/repository",
  "repository_configured": "/backup-local/repository",
  "staging": "/backup-local/staging",
  "verify": true,
  "sparse_size": "4k",
  "disk_mode": "all",
  "nbd_mode": "userspace",
  "retention_keep_last": 2,
  "version": "0.1.1"
}
```

`repository` is where backups actually go — the active storage target when one
is chosen — and `repository_configured` is what the file says. The two differ
whenever the Storage page has been used; showing only the file's value would make
the settings page disagree with every job that runs. `staging` follows the same
rule: with a target chosen it is the staging directory on that share, next to the
repository.

## Schedules

Per-VM automatic execution: each schedule names the agent that captures its
machine. This section covers the wire format; what each kind of machine gets is in
the [KVM](kvm/README.md) and [Docker](DOCKER.md) guides.

### `GET /schedules`

```json
{"schedules": [ /* Schedule */ ], "count": 1}
```

### `GET /schedules/{vm}`

A bare `Schedule`. `404 not_found` when the VM has no schedule.

### `POST /schedules/{vm}`

Create or replace a schedule. **POST rather than PUT** because the PHP frontend's
HTTP client only issues GET and POST; the semantics are a full replace, and a
partial body leaves the omitted fields as they were.

Request (every field optional):

```json
{
  "enabled": true,
  "time_of_day": "02:00",
  "days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
  "full_on": ["sun", "thu"],
  "full_every_days": 0,
  "timezone": "",
  "disks": [],
  "verify": true
}
```

- `days` / `full_on` — weekday names from `mon`,`tue`,`wed`,`thu`,`fri`,`sat`,`sun`.
  `days` must name at least one; an empty list is `400 bad_request`.
- `time_of_day` — `"HH:MM"`, 24-hour. Anything else is `400 bad_request`.
- `timezone` — IANA name; `""` means the server's local time. An unknown zone is
  `400 bad_request`.
- `disks` — device keys; `[]` or omitted means every disk. Unknown keys are
  `400 bad_request`. An incremental must cover the same disks as its base, so a
  schedule naming disks should keep naming the same ones.
- `verify` — overrides `backup.verify` for scheduled runs.
- `agent` - the site whose agent captures the VM. An enabled schedule must name
  one (`400` otherwise): the manager backs up nothing itself.

### `POST /schedules/{vm}/delete`

Removes the schedule. Returns `{"deleted": "<vm>"}`, or `404 not_found`.
POST is used rather than DELETE for the same client-capability reason.

### `Schedule`

```json
{
  "vm": "example-vm",
  "enabled": true,
  "time_of_day": "02:00",
  "days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
  "full_on": ["sun", "thu"],
  "full_every_days": 0,
  "timezone": "",
  "disks": [],
  "verify": true,
  "last_run_utc": "2026-09-17T02:00:04Z",
  "last_job_id": "b7c1f0a2e5d34f1e9a8b6c0d2e4f6a8b",
  "last_status": "success",
  "last_full_utc": "2026-09-17T02:00:04Z",
  "next_run_utc": "2026-09-18T02:00:00Z",
  "created_utc": "2026-09-12T00:00:00Z",
  "updated_utc": "2026-09-12T00:00:00Z"
}
```

`next_run_utc` is computed by the backend from the same rules the scheduler uses,
so a client must not recompute it. `last_status` mirrors the outcome of the last
scheduled job. `last_full_utc` is only advanced by a full run, which is what the
`full_every_days` cadence counts from. `next_run_utc` is `null` for a disabled
schedule or one with an invalid stored time.

## Site production hours

`GET /sites/{name}/window` - a site's time zone, production hours per weekday and
its current or next backup window (`window.start_utc`, `window.end_utc`);
`configured: false` when none are set. `POST /sites/{name}/window` with
`{"timezone": "America/New_York", "production": {"mon": "07:00-19:00", ..., "sun": ""}, "actor": "..."}`
sets them (400 with the reason when a zone or range cannot be used; 404 for a site
this manager does not configure). `POST /sites/{name}/window/delete` clears them.
A capture scheduled outside production hours is sent with a `deadline_utc` no later
than the next production start.

## Every endpoint

Generated from `backend/vmbackup/api.py` (`backend/tests/test_api_doc.py` keeps it
so). Every one needs the API token except `GET /health` (none), `GET /monitor`
(the monitor token) and `POST /sites/{name}/report` (the site token).

<!-- endpoints:start -->
| Method | Path | What it does |
|---|---|---|
| `GET` | `/api/v1/appliance` | The catalogue's status, and what its destination folder holds. |
| `POST` | `/api/v1/appliance/backup` | Write a bundle now, on the operator's instruction. |
| `POST` | `/api/v1/appliance/settings` | Change when the appliance backs itself up, and how many it keeps. |
| `GET` | `/api/v1/config` | The appliance's configuration, with the storage in use reported. |
| `GET` | `/api/v1/desks/access` | Each restore desk's operator tunnel keys, their status and last use, and the desk's last exchange (including keys it has that the manager does not). |
| `POST` | `/api/v1/desks/{desk}/access/keys` | A new key for one operator on this desk, sent to the desk at once. |
| `POST` | `/api/v1/desks/{desk}/access/keys/{key_id}/revoke` | Take a key away now: the desk's list without it is sent at once. |
| `POST` | `/api/v1/desks/{desk}/access/keys/{key_id}/rotate` | A replacement for the same operator; the old key keeps working until the new one is first used, or the grace period ends. |
| `GET` | `/api/v1/dispatches` | Work handed to remote agents, and what became of it. |
| `POST` | `/api/v1/dispatches` | Hand one job to one agent. |
| `POST` | `/api/v1/dispatches/collect` | Read what agents have reported, and fold it into the ledger. |
| `POST` | `/api/v1/dispatches/retry` | Re-offer jobs whose delivery never happened. |
| `GET` | `/api/v1/erasures` | The erasure register: each request, and when its data is gone from every copy. |
| `POST` | `/api/v1/erasures` | Record an erasure request: a reference, the machines that held the data, the day it was erased. |
| `GET` | `/api/v1/erasures/warnings` | The requests a restore of this machine could undo (the restore page). |
| `POST` | `/api/v1/erasures/{erasure_id}/delete` | Remove an erasure request from the register (recorded in the audit log). |
| `GET` | `/api/v1/health` | Liveness plus enough state for the UI banner. |
| `GET` | `/api/v1/logging` | The forwarding setting, where it comes from, and each agent's logging. |
| `POST` | `/api/v1/logging/settings` | Save it, and start the push at once rather than at the next timer pass. |
| `GET` | `/api/v1/monitor` | Everything a monitoring system needs, in one read-only call. |
| `GET` | `/api/v1/nas-snapshots` | Every watched backup dataset's NAS snapshots, and the problem with each. |
| `GET` | `/api/v1/notify/recipients` | Who gets the alert e-mail, and whether each address is private or public. |
| `POST` | `/api/v1/notify/recipients` | Save the page's list (validated whole) or go back to config.yaml's. |
| `GET` | `/api/v1/protection` | What the dashboard needs to say "is everything protected?" in one call. |
| `GET` | `/api/v1/release` | This manager's release, read from this machine alone. |
| `GET` | `/api/v1/removals` | Backups that were deliberately removed, newest first. |
| `GET` | `/api/v1/retention` | The Retention page: each site's default and each agent VM's setting, what its agent applies, and what the setting means. |
| `POST` | `/api/v1/retention` | Set a site's default (``vm`` empty) or one VM's retention. |
| `POST` | `/api/v1/retention/delete` | Back to the site's default (a VM) or to the agent's own number (the site). |
| `POST` | `/api/v1/scans/allowlist` | Allow a file a desk flagged. |
| `POST` | `/api/v1/scans/allowlist/{sha256}/delete` | Take an allowance back: the desks flag that file again from their next scan. |
| `GET` | `/api/v1/scans/findings` | Infected verdicts from the restore desks, with each file and its check, and the active allow-list. |
| `GET` | `/api/v1/schedules` | Every backup schedule. |
| `GET` | `/api/v1/schedules/{vm}` | One VM's backup schedule. |
| `POST` | `/api/v1/schedules/{vm}` | Create or replace a VM's schedule. |
| `POST` | `/api/v1/schedules/{vm}/delete` | Delete one VM's backup schedule. |
| `GET` | `/api/v1/sites` | Every site that has reported, with the age of its last report. |
| `POST` | `/api/v1/sites/{name}/delete` | Delete a frozen site's setup, keeping its history; its backups are never touched. |
| `POST` | `/api/v1/sites/{name}/freeze` | Keep the site's setup and stop every check, schedule and round on it. |
| `GET` | `/api/v1/sites/{name}/lifecycle` | The site's state as administrators decided it, and every decision, newest first. |
| `POST` | `/api/v1/sites/{name}/renames/follow` | Send the site's agent a ``rename`` job for a rename its report shows. |
| `POST` | `/api/v1/sites/{name}/report` | A remote site reporting what it has backed up. |
| `GET` | `/api/v1/sites/{name}/storage` | What was declared for this site's storage, and what it is doing. |
| `POST` | `/api/v1/sites/{name}/storage` | Record where a site's backups should live, and send it a storage job. |
| `POST` | `/api/v1/sites/{name}/unfreeze` | Watch the site again from the next round. |
| `GET` | `/api/v1/sites/{name}/window` | A site's production hours, and the backup window they leave (now or next). |
| `POST` | `/api/v1/sites/{name}/window` | Set a site's time zone and production hours. |
| `POST` | `/api/v1/sites/{name}/window/delete` | Forget a site's production hours: captures keep the grace deadline only. |
| `GET` | `/api/v1/storage` | Where backups are stored, and whether it is usable right now. |
| `POST` | `/api/v1/storage/adopt` | Re-point history at the active repository, after proving every file. |
| `POST` | `/api/v1/storage/remount` | Try the active target's mount again, after a share or a server came back. |
| `POST` | `/api/v1/storage/target` | Mount it if the appliance has to, prove it, and use it from now on. |
| `POST` | `/api/v1/storage/target/delete` | Go back to the configured repository, unmounting what we mounted. |
| `GET` | `/api/v1/support-bundles` | The support bundles kept on the manager (the newest five, and those of open cases). |
| `POST` | `/api/v1/support-bundles` | Prepare a support bundle to read through: the manager's checks, configuration and logs, names hidden. |
| `GET` | `/api/v1/support-bundles/{bundle_id}` | The files a prepared bundle holds, to read before packaging. |
| `POST` | `/api/v1/support-bundles/{bundle_id}/delete` | Delete a bundle from the manager. |
| `GET` | `/api/v1/support-bundles/{bundle_id}/download` | A packaged bundle (or its names key), base64-encoded, for the browser to save. |
| `GET` | `/api/v1/support-bundles/{bundle_id}/file` | One file of a prepared bundle, as it would be sent. |
| `POST` | `/api/v1/support-bundles/{bundle_id}/file/delete` | Leave one file out of a prepared bundle. |
| `GET` | `/api/v1/support-bundles/{bundle_id}/key` | The substitutions the bundle made, for the person to copy and keep off the manager. |
| `POST` | `/api/v1/support-bundles/{bundle_id}/package` | Check every file of a prepared bundle once more and pack it, sealed for support. |
| `GET` | `/api/v1/support-cases` | The support cases on the manager. |
| `POST` | `/api/v1/support-cases` | Open a support case under support's case number. |
| `GET` | `/api/v1/support-cases/{number}` | One support case: its bundles, replies and keys. |
| `POST` | `/api/v1/support-cases/{number}/bundles` | Prepare a bundle from the case's key (or add one already prepared). |
| `POST` | `/api/v1/support-cases/{number}/close` | Close a support case, or reopen it. |
| `POST` | `/api/v1/support-cases/{number}/delete` | Delete a support case with its names key, bundles and replies. |
| `POST` | `/api/v1/support-cases/{number}/keys` | A KVM host's own bundle's key (made before the manager was up), kept beside the case's. |
| `POST` | `/api/v1/support-cases/{number}/outgoing` | What the user writes back, in the case's placeholders, to copy out. |
| `POST` | `/api/v1/support-cases/{number}/replies` | Add a reply from support to a case, read back in your own names. |
| `GET` | `/api/v1/support-cases/{number}/replies/{reply_id}` | One reply of a case, as written and in your names. |
<!-- endpoints:end -->
