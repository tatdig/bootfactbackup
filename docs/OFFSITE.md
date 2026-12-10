# Offsite copies

Every night each site's agent copies its VMs' (or Docker projects') newest backup
chain to an S3 bucket in another place, encrypted and locked. When the site's own
backups are gone, or can't be trusted after an attack, the Operator Desktop fetches
a copy back, checks it and opens it like any other backup.

What protects the copies:

* **The agent can't read what it wrote.** Each copy is compressed and encrypted
  (AES-256-CTR, HMAC-SHA256) with a fresh key, and that key is sealed to your
  **secrets certificate** (RSA-OAEP). The private half of that certificate stays
  off the manager, off the agent and off the desk: you bring it when you fetch.
* **Nobody can delete or change a copy while it is locked.** Every object is
  uploaded with an S3 Object Lock in `COMPLIANCE` mode for `lock_days` (30 by
  default). Until that date nobody can remove it or overwrite it: not the agent's
  key, and not the bucket's owner either. An attacker who takes over the agent, or
  the manager, can't remove the copies already made.
* **What comes back is checked.** A fetched copy is authenticated before it is
  decrypted, then checked against the digests recorded when the backup was taken.
  Nothing that fails a check is kept.

## What you need

* **A bucket with Object Lock**, on an S3-compatible store reached over HTTPS.
  Built and proven with **Backblaze B2**; the steps below are B2's. **Amazon S3 and
  other S3 stores are untested**: built for, never yet run against them; their
  steps follow B2's in section 1. Object Lock can
  only be turned on when the bucket is created.
* **Two keys for it:** one the agent uploads with, and a read-only one for
  whoever fetches.
* **The secrets key pair**, made once (step 2).
* **The Operator Desktop**, to fetch copies back: the KVM install's `--desk`, or
  `deploy/docker/add-desk.sh` on a Docker host ([DOCKER.md](DOCKER.md), section 4).
* **On a KVM host, the install's `--admin-key`.** The agent's key file goes on the
  agent VM, and `bootfact-admin` is the only account that can log in to it.
  On a Docker host the agent is the host itself.

## 1. The bucket

In Backblaze B2:

1. **Buckets → Create a Bucket**: private, **Object Lock enabled**. Call it, for
   example, `bootfact-offsite`. Note the bucket's **Endpoint**
   (`s3.<region>.backblazeb2.com`).
2. **Lifecycle Settings → custom rule**: file path empty (the whole bucket),
   **days till hide 35, days till delete 1**. Nothing else deletes old copies, so
   without this rule the bucket only grows. Each copy
   is then removed 36 days after upload: after its 30-day lock, with days to spare.
   The agent itself never deletes anything.
3. **Caps & Alerts**: set the download and the Class B and Class C transaction
   caps to **No Cap** (with alerts if you like). A restore stops at a cap.
4. **Application Keys → Add a New Application Key**, twice, both for this bucket only:
   * the agent's: **Read and Write**. It lists what the bucket already holds,
     uploads, and sets each copy's lock. It can't remove a locked copy: nothing can.
   * the operators': **Read Only**. You can make it short-lived and make a new one
     for each restore test.

### Amazon S3 instead (untested)

**Untested:** built for, but never yet run against Amazon S3. Try it with one small
VM and a restore test (section 6) before you rely on it, and tell us how it went. The agent names the bucket in the request's path
(`https://s3.<region>.amazonaws.com/<bucket>/...`).

1. **Create bucket** in the region you want, with **Block all public access** on
   and **Object Lock enabled** (it turns on versioning, and can't be turned on
   later). Leave the bucket's default retention off: each copy sets its own lock.
   Your endpoint is `https://s3.<region>.amazonaws.com`.
2. **Management → Create lifecycle rule**, for the whole bucket:
   * **Expire current versions of objects** after **35** days;
   * **Permanently delete noncurrent versions of objects** **1** day after they
     become noncurrent;
   * **Delete expired object delete markers or incomplete multipart uploads**:
     incomplete multipart uploads after **1** day.

   As on B2, this is the only thing that removes old copies: 36 days after upload,
   after the 30-day lock.
3. **Two IAM users with access keys**, each with a policy for this bucket only
   (replace `bootfact-offsite`):
   * the agent's: list, upload and lock, and nothing that deletes:

         {"Version": "2012-10-17", "Statement": [
           {"Effect": "Allow", "Action": ["s3:ListBucket", "s3:ListBucketVersions"],
            "Resource": "arn:aws:s3:::bootfact-offsite"},
           {"Effect": "Allow", "Action": ["s3:PutObject", "s3:PutObjectRetention", "s3:GetObject",
                                          "s3:AbortMultipartUpload"],
            "Resource": "arn:aws:s3:::bootfact-offsite/*"}]}

   * the operators': `s3:ListBucket` on the bucket and `s3:GetObject` on its
     objects, nothing else.

   The agent's key goes in the same file as a B2 key, `b2.env` (section 3),
   whatever the store.

Another S3-compatible store works the same way where it has Object Lock and
versioned listings: give its endpoint, and its region if the endpoint's name
doesn't hold one (`region:` in section 4).

**The rule's one condition:** a chain must not live longer than the rule. A copied
incremental needs its full, so the full must be younger than 35 days whenever its
newest incremental is copied. The KVM agent starts a new chain every 7 backups by
default, and every Docker backup stands alone, so a site backed up nightly is well
inside it. A site backed up less often
needs a longer rule, and a `lock_days` below it.

## 2. The secrets key pair

On a computer of your own with OpenSSL (Linux, macOS, or Windows with Git's
OpenSSL), in an empty folder:

    openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:4096 -out secrets.key
    openssl req -new -x509 -key secrets.key -sha256 -days 3650 -subj "/CN=Bootfact offsite copies" -out vmbackup-secrets.crt
    openssl pkcs12 -export -inkey secrets.key -in vmbackup-secrets.crt -out vmbackup-secrets.pfx
    shred -u secrets.key

The third command asks for a passphrase: choose a long one. You now have:

* `vmbackup-secrets.crt`, the certificate. It goes to the manager. It is not secret.
* `vmbackup-secrets.pfx`, the private key under the passphrase. **Keep it in at
  least two places off the manager** (a password manager, and an offline copy in a
  safe), with the passphrase stored apart from it. **If you lose it, the copies
  can't be read, by you or by anyone.** Test it with a fetch now and then
  (section 6).

Put the certificate on the manager as `/etc/vmbackup/secrets-recipient.crt`:

* **KVM:** `scp vmbackup-secrets.crt bootfact-admin@<manager>:` then, on the
  manager, `sudo install -m 0644 vmbackup-secrets.crt /etc/vmbackup/secrets-recipient.crt`.
* **Docker:** on the host,
  `docker compose --project-directory /opt/bootfact-docker exec -T manager sh -c 'cat > /etc/vmbackup/secrets-recipient.crt' < vmbackup-secrets.crt`.

## 3. The agent's key

On the agent, as root, the write key in `/etc/vmbackup/offsite/b2.env`:

    install -d -m 0700 /etc/vmbackup/offsite
    install -m 0600 /dev/null /etc/vmbackup/offsite/b2.env
    printf 'KEY_ID=%s\nSECRET=%s\n' '<keyID>' '<applicationKey>' > /etc/vmbackup/offsite/b2.env

* **KVM:** the agent VM, from the KVM host: `ssh bootfact-admin@<agent>` (the
  agent's address on the `bootfact` network is in the install's output and in
  `virsh domifaddr bootfact-agent`), then `sudo -i`.
* **Docker:** the Docker host itself.

The key stays there and nowhere else: the manager sends the bucket's name, its
endpoint and the certificate with each job. An agent offers offsite copies only
once that file is there; the **Agents** page shows it at the next report (within 15
minutes).

## 4. The manager's settings

In the manager's `/etc/vmbackup/config.yaml`, add:

```yaml
offsite:
  endpoint: "https://s3.us-east-005.backblazeb2.com"   # your bucket's endpoint
  bucket: "bootfact-offsite"
  sites: [KVM-myhost]          # the sites whose agents copy offsite
  time_of_day: "06:00"         # the nightly job, after the night's backups
  timezone: "Europe/Berlin"    # optional: else the manager's
  lock_days: 30                # optional: below the lifecycle rule's 35 days
  # expire_days: 36            # optional: the lifecycle rule's days, for the alarm below
  # alarm_hours: 36            # optional: a VM's newest copy older than this is late
  # region: "eu-west-1"        # optional: where the endpoint's name holds none
  # storage_class: STANDARD_IA # optional, Amazon S3 only (untested): the class copies are put in
```

On Amazon S3 the endpoint is `https://s3.<region>.amazonaws.com`, or the global
`https://s3.amazonaws.com` with `region:`. `storage_class` is checked against the
store and against how long a copy lives: Glacier Instant Retrieval bills 90 days
at least, more than a copy's 36, so it is refused unless `expire_days` is 90 or
more; Glacier Flexible Retrieval and Deep Archive are refused, as a copy there
can't be read back without a separate restore request first. The agents must be
on this release before you set `region` or `storage_class`: an older agent
refuses a job that carries them.

Then restart it:

* **KVM:** on the manager, `sudo systemctl restart vmbackup-api`.
* **Docker:** edit it through the container, then restart:

      C="docker compose --project-directory /opt/bootfact-docker"
      $C exec -T manager cat /etc/vmbackup/config.yaml > config.yaml
      # edit config.yaml
      $C exec -T manager sh -c 'cat > /etc/vmbackup/config.yaml' < config.yaml
      $C restart manager

Then send the first copy by hand rather than waiting for the night:

    vmbackup offsite --send KVM-myhost

(On Docker: `$C exec manager /opt/vmbackup-venv/bin/vmbackup offsite --send <SITE>`.)
The **Jobs** page shows the job, what it copied and how much. A second run copies
only what is new. The first copy of a large site takes a while: it uploads every
VM's whole newest chain.

## 5. Which VMs go offsite, and watching it

**A VM goes offsite when it has an enabled schedule with *Copy offsite* ticked** (on
by default), on the **Schedules** page. A VM backed up once by hand, or whose
schedule is off, stays local. The page's *Offsite* column says, per VM: copied (and
how long ago), late, not copied yet, not copied (unticked), or a dash where the site
doesn't copy offsite.

For a rule in one place, the config can narrow it per site, by the VMs' real names
as the Schedules page shows them (`exclude` wins over `only`):

```yaml
offsite:
  exclude:
    KVM-myhost: ["build-scratch"]
  only:
    DOCKER-myhost: [gitea, nextcloud]
```

A copy already in the bucket is never deleted early. It expires like every copy.

**The alarms** (the alerts, the web interface's problems, and the monitoring
endpoint, [MONITORING.md](MONITORING.md)):

* a VM's newest copy is older than `alarm_hours` (36 by default): the nightly job
  failed or didn't run;
* **the bucket is not deleting old copies**: the oldest copy in it is older than
  `expire_days` + 3. After each job the agent counts what the bucket holds,
  including the hidden versions B2 still bills, so a lifecycle rule that was never
  saved, or was changed, shows up here and not only on the bill.

**A monthly archive (optional).** The nightly copies go back about five weeks. To
keep one full per VM per month for about thirteen months, make a second bucket the
same way (Object Lock on; lifecycle *hide 405, delete 1*) and add:

```yaml
offsite:
  archive:
    bucket: "bootfact-archive"
    lock_days: 400       # optional
    late_day: 8          # optional: after this day, a VM with no copy this month is a problem
```

The agent writes to it with the same `b2.env` key if that key covers both buckets.
Otherwise give it a key of its own in `/etc/vmbackup/offsite/b2-archive.env`, in
the same form. In this release the Operator Desktop fetches from the nightly
bucket only, so an archive copy is kept but can't be fetched yet.

## 6. Getting a copy back

On the Operator Desktop, open the **Bootfact Backup Tool** icon: *Offsite copies →
Fetch a backup from the offsite copies*, then the machine and the date. It asks for:

1. **the read-only key**: its key ID and application key, typed or pasted.
2. **the secrets key** (`vmbackup-secrets.pfx`). Files can't be copied onto the
   desk, so it is pasted as text. On your own Windows computer, in PowerShell, in
   the folder that holds it:

       [Convert]::ToBase64String([IO.File]::ReadAllBytes("$PWD\vmbackup-secrets.pfx"), 'InsertLineBreaks') | Set-Clipboard

   (or `base64 vmbackup-secrets.pfx` on Linux and macOS), then paste when asked.
3. **its passphrase.**

The key is opened in memory and wiped when the fetch ends, whatever happens.
Nothing you give it stays on the desk.

The run is fetched **with its chain** (an incremental brings back the runs down to
its full), and checked against the bucket's index and then against each disk's
digest from the night it was taken. Then *Open a backup* lists it, marked
**OFFSITE**, and you can browse it, take files out, and scan it for malware as
with any other backup. *Remove fetched offsite copies* frees the desk's scratch
disk. On a Docker host the fetched copies are stored on the host's disk, as opened
backups are ([DOCKER.md](DOCKER.md), section 4).

The desk sees only its own site's copies: the manager sends it the bucket's name
and the sites it mounts, with no key, at its next exchange (within 15 minutes of
an operator's tunnel key being issued, or of the settings changing).

**What the desk does not do in this release:** put a whole VM back on the host
from an offsite copy in one step. The fetched disks are on the desk, checked; the
restore of a whole VM from them is not built yet.

## What it costs

On B2 (October 2026): storage about $7 per TB a month; uploads free; downloads free
up to three times what you store. A nightly job's few listings and a restore test
stay within the free daily transactions. So **storage is the only cost**, and with
the lifecycle rule it levels off at about five weeks of copies. Copies are
compressed: measured on real VMs, between a third and four fifths of their data.

On Amazon S3, storage in S3 Standard costs several times B2's, and every download
to the internet is billed by the GB, so a restore of a whole site costs more than
a month's storage. Standard-IA stores for less, bills 30 days at least and charges
for each GB read back. Check AWS's prices for your region.
