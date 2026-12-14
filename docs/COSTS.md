# What the same backups cost elsewhere

What a KVM and Docker site would pay in licences with three commercial backup
products, and with Bootfact Backup, counting only what both sides do. We make
Bootfact Backup, so read this as our estimate.

**Prices as of December 2026.** They are list prices from marketplace and
third-party listings, not quotes: vendors sell through resellers and discount on
volume and term. Get a quote before deciding. If something here is wrong,
[open an issue](https://github.com/tatdig/bootfactbackup/issues) and we will
correct it.

## In short

For about 10 machines, a commercial licence runs from about **$150-600 a year**
(NAKIVO's Essentials editions) to **$1,550 a year** (Veeam Data Platform
Foundation). Bootfact Backup costs **$0** in licences.

Against Veeam the saving is about $1,500-3,000 a year. Against NAKIVO's
Essentials editions it is only $150-600 a year, so there the choice rests on what
each product checks, not on price. Bootfact Backup is not the only free option
either: see [Free alternatives](#free-alternatives).

## What is compared

Only what both sides offer:

* incremental image backups of virtual machines;
* an automatic test that a backup boots (Veeam's SureBackup, NAKIVO's Instant
  Verification; Bootfact Backup boot-checks every backup);
* malware scanning of backups;
* restores, run from a web console;
* copies kept on immutable NAS snapshots and on S3-compatible object storage.

Two example sites. The commercial products are licensed per protected machine; a
Docker host backed up by an agent counts as one.

* **A, a small site:** 3 KVM guests and 1 Docker host. About 4 licences, 5 with a
  minimum pack.
* **B, a larger site:** 12 KVM guests on 3 hosts and 2 Docker hosts. About 14
  licences, 15 in packs.

## Licence cost

One-year terms at list price; the three-year figure is three times the one-year
price.

| Product | A, per year | B, per year | B, 3 years |
|---|--:|--:|--:|
| Veeam Data Platform Foundation (10-instance packs, about $155 per machine a year) | $1,550 | $3,100 | about $9,300 |
| NAKIVO Enterprise Essentials ($3.20 per machine a month, packs of 5) | $192 | $576 | about $1,730 |
| NAKIVO Pro Essentials ($2.45 per machine a month, packs of 5; less on a 3-year term) | $147 | $441 | about $1,320 |
| Vinchin Backup & Recovery (no public prices; free edition up to 3 VMs) | $0 | quote | quote |
| **Bootfact Backup** (free software, GNU AGPL v3) | **$0** | **$0** | **$0** |

Veeam's editions above Foundation cost more: Advanced is listed at about $1,890
and Premium at about $2,275 per 10-instance pack a year.

## What costs the same

The backup storage and its snapshots, the offsite object storage, and the
hardware the backup software runs on cost about the same whichever product is
chosen. Bootfact Backup's manager and Operator Desktop run as Linux VMs. Veeam's
server runs on Windows Server or, in recent versions, as a Linux appliance, so a
Windows licence may or may not be needed.

## Where the functions differ

These notes reflect the vendors' public documentation as we read it in December
2026. Products change; check each vendor's current documentation.

* **Plain KVM.** Veeam backs up Proxmox VE and oVirt-based platforms (Red Hat
  Virtualization, Oracle Linux Virtualization Manager) at VM level; NAKIVO backs
  up Proxmox VE. Neither lists plain libvirt KVM, so as far as we know a guest
  there is backed up by an agent installed inside it. Bootfact Backup backs up and
  boot-checks libvirt guests at VM level, with no Bootfact software inside the guest.
* **Docker.** We found no project-level Docker backup with a restore check in
  either product; the usual route is an agent backing up the Docker host's files.
  Bootfact Backup restores each Docker project on a network of its own after
  every backup and reports whether it came up.
* **Malware scanning.** Veeam's Foundation edition detects malware during backup
  and can scan a machine as it is restored; signature scanning of stored backups
  (Veeam Threat Hunter) and YARA scans come with the Advanced edition. NAKIVO can
  scan recovery points for malware, including Proxmox VE VMs; check which edition
  includes it. Bootfact Backup scans every backup with ClamAV on its Operator
  Desktop.
* **Support.** Commercial licences include support from the vendor. Bootfact
  Backup has no paid support: questions go to the issue tracker, and running it
  takes your own time. That time is the real cost to set against the licence
  saving.

## Free alternatives

Bootfact Backup is not the only way to pay nothing:

* **virtnbdbackup** takes incremental backups of libvirt guests from the command
  line, one host at a time. Bootfact Backup uses the same mechanism (dirty bitmaps
  read over NBD) and adds the schedule across hosts, the boot checks, the scans,
  the alarms and the web console.
* **Proxmox Backup Server** is free software for Proxmox VE; a paid subscription
  is optional and adds the enterprise update repository and support.

## Sources

* [Veeam Universal License, Microsoft Marketplace](https://marketplace.microsoft.com/en-gb/product/veeamsoftware.veeam_universal_license?tab=PlansAndPrice)
* [Immutable Backup: 4 Platforms, Veeam From $1,550/Year (shattered.io)](https://shattered.io/immutable-backup-veeam-rubrik-cohesity-commvault-compared-2026/)
* [Veeam Backup & Replication Pricing 2026 (vendorbenchmark)](https://vendorbenchmark.com/vendors/veeam-backup-replication-pricing)
* [Veeam supported workloads (Veeam Help Center)](https://helpcenter.veeam.com/docs/vbr/userguide/platform_support.html)
* [Veeam supported hypervisors (Veeam)](https://www.veeam.com/environments/virtual-machines)
* [Veeam Data Platform editions compared (servnetuk)](https://www.servnetuk.com/compare/vs/veeam-data-platform-advanced/veeam-data-platform-foundation)
* [Backing up a Linux Docker host with Veeam (Veeam Community)](https://community.veeam.com/vug-germany-61/backup-linux-docker-host-4715)
* [NAKIVO Backup & Replication pricing (thetechbag)](https://www.thetechbag.com/nakivo/nakivo-backup-replication)
* [NAKIVO pricing 2026 (TrustRadius)](https://www.trustradius.com/products/nakivo-backup-replication/pricing)
* [NAKIVO Instant Verification](https://www.nakivo.com/features/screenshot-verification/)
* [NAKIVO malware scan for backups](https://www.nakivo.com/features/malware-scan-for-backup/)
* [Vinchin Backup & Recovery (Software Advice)](https://www.softwareadvice.com/archiving/vinchin-backup-and-recovery-profile/)

Veeam, NAKIVO, Vinchin and Proxmox are trademarks of their owners. Bootfact
Backup is not affiliated with or endorsed by them.
