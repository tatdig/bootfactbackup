# Support bundles

When something goes wrong and you want our help, a support bundle gives us what we
need to look at it: the manager's checks, configuration, health, recent jobs and
logs, and each agent's last report and logs. You make it, you look through it, and
you send it. Nothing is ever sent by Bootfact on its own.

## In the web interface

**Support** in the menu (administrators only):

1. **Prepare a bundle**: say in a sentence or two what went wrong, choose how
   many days of logs, whether to keep names, and whether we may keep it as
   learning material (below).
2. **Read through it**: open any file to see exactly what would be sent, and
   **Remove** any you'd rather not send.
3. **Package**: every file is checked once more, then packed.
4. **Download the bundle** and e-mail it to the support address (the *Get support*
   page shows it), your issue's number in the subject.

The newest five bundles stay on the manager; **Delete** one once it's sent. Every
step is in the audit log.

## Support cases

Our answers name your machines the way the bundle did - "`vmname-3` has not been
backed up since ...". The key back to your names stays on the manager, never in the
bundle, and a **support case** uses it so you read our answers in your own names:

1. When we reply with a case number, **Open a case** under it, with the bundle you
   sent.
2. **Paste our reply**: it is shown in your names, with *As we wrote it* beside
   it. A placeholder the case's key does not hold is left as written and named.
3. **Your answer**: write it in your own names and *Put it into the case's
   placeholders*; secrets and every name the case knows are replaced, and the
   same check as packaging runs. Copy the result into your e-mail - read it first:
   a name no bundle of the case held cannot be recognised.
4. **Prepare another bundle for this case** when we ask for one: it uses the
   case's key, so `vmname-3` is the same machine in every bundle of the case.
5. **Close the case** when it is done, and **Delete case** when you no longer
   need it: that deletes its names key, its bundles and its replies from the
   manager (overwritten first). A case's bundles are kept until then, outside the
   newest five.

A bundle made on a KVM host before the manager was up (`--support`, see the KVM
guide) numbers its names on its own: paste its `.names.txt` into the case (*A
bundle made on a KVM host*). It is kept beside the case's key, not merged - where
its `vmname-1` is another machine than the case's, a reply shows both names.

On the command line, `vmbackup support-case` does the same:
`open NUMBER`, `prepare NUMBER`, `reply NUMBER FILE` (or `-` for what you paste),
`read NUMBER REPLY`, `write NUMBER FILE`, `add-key NUMBER FILE`, `close NUMBER`, `delete NUMBER`. To edit lines rather than remove whole files, use the
command line below on the same bundle folder (`/var/lib/vmbackup/support/`).

## Two steps on the command line

On the manager, as root:

    vmbackup support-bundle prepare

writes a folder, `bootfact-support-<time>/`, of plain text files. **Look through
it.** Delete any file, or edit any line, you'd rather not send. Add a `notes.txt`
saying what you saw, if you like. Then:

    vmbackup support-bundle package bootfact-support-<time>

checks the folder again and writes `bootfact-support-<time>.tar.gz.p7m`, sealed
(below). That is the file to send.

Options for `prepare`: `--problem "TEXT"` (what went wrong, in your words),
`--days N` (logs from the last N days, default 3, at most 14), `--keep-names` (see
below), `--learning-ok` (we may keep it as learning material, below), `--out FOLDER`.

What you say went wrong is `reported_problem` in `manifest.json`, its names hidden
as everywhere else. A name the bundle never met elsewhere cannot be recognised,
so read it there before you send. `vmbackup support-case prepare` takes `--problem`
too.

An agent's logs come from the copies of its journal this manager keeps
(`journals.dir`), every copy of the window, read a day at a time. systemd's own
lines about a run that went as it should (*Starting...*, *Finished*, *Deactivated
successfully*) are left out: a unit run every minute made them two thirds of a
log. A failed run keeps its lines. Each log keeps its newest 20,000 lines. Under
`journals`, `manifest.json` gives each log the window it really covers
(`from_utc`, `to_utc`), its lines, how many routine lines were left out and how
many were cut. When a log covers less than the days asked, `not_collected` says
so, and says why: the line limit, or a journal that holds nothing older - and
then whether journald removed older lines (at its size limit, or by age) or never
kept them (stored in memory only, or persistent only since then). The manager's
journal entry gives journald's limits as `journal_limits`.

The manager's log takes its web server (httpd), PHP (php-fpm), database (mariadb)
and other Bootfact services beside vmbackup's own. Their own log files go in
`manager/logs/`, only the lines of the days asked, across rotations: the web
server's error logs, PHP's and the database's. Of the web access logs only the
requests that failed on the server (5xx) go in, not every page anyone opened.
`service_logs` in `manifest.json` names every log looked at and its files, also
those with no line in the window, which have no file in the bundle.

The network, name resolution, shares and kernel are in it too, from the manager
and from every agent:

* each log takes the operating system's network, resolver, time and NFS services
  (NetworkManager, systemd-networkd, systemd-resolved, chronyd, nfs, rpc), and
  `kernel.txt` beside it holds the kernel's own lines (a link going down, *nfs:
  server not responding*, the out-of-memory killer). The kernel only writes when
  something happens, so a short `kernel.txt` is not listed as a gap;
* the manager's `system.txt` adds `resolv.conf`, `resolvectl`, `ip`, `ethtool`
  and its counters per link, `findmnt`, `df -i`, `ss -s`, the firewall's ruleset,
  chrony and the boot list, and `host-facts.json` gives the same as an agent does;
* an agent cannot be asked to run a command (each of the manager's keys there
  runs one fixed command), so it reports these itself: `host.facts` in its
  `report.json` holds each link's state, MTU, speed and error counters, its
  addresses and routes, its name servers and what its shares' servers resolve to,
  each filesystem's mount options and inodes, its socket counts, its firewall's
  chains, its timezone, clock offset and boot time.

For "deleted, and the space did not come back":

* `manager/snapshots.json` lists every VM snapshot the manager knows of, whatever
  its age: vCenter's (from the hourly scan) and each site's hypervisor's. Each one
  says whether Bootfact took it, how old it is, and whether the old-snapshot
  alarm counts it or why not (a template's, or ignored by name);
* for each NAS dataset the snapshot check watches (`nas_snapshots`), every
  snapshot as the last check saw it, newest first, with what it holds (`used`:
  what deleting it gives back; `referenced`), where the NAS sent those;
* `host.facts.deleted_open` on each agent, and in the manager's
  `host-facts.json`: files deleted but still held open, which keep their space
  until the process lets go (what `lsof +L1` lists), with the largest named.

And the other side of what happened:

* `manager/vcenter-history.json`, when the manager has a vCenter: its tasks of
  the days asked (snapshot create and remove, consolidation, reconfiguration,
  migration; who started each, how it ended, its error) and its events that say
  something of a VM: every warning and error, power, migration, reconfiguration
  and alarm changes, and what an operator did to the hosts and permissions
  (maintenance, shutdown, a host removed or added, a logged note, a permission or
  role changed). An event said again and again is kept five times, then
  counted in `repeated` with its first and last time. An event this tool's
  vSphere library cannot read (a type newer than it) is stepped over: the rest is
  kept, and `unreadable` and `not_collected` say between which times it was;
* `manager/notifications.json`: every e-mail and webhook the manager tried to
  send, newest 200 (when, what, how, sent or failed, attempts, the error), and
  its totals. Not the messages' text;
* `manager/appliance-backup.json`: the manager's backup of itself: its settings
  and problems, the bundles it keeps, and its last 30 runs with their result.

## Sealed

`package` seals the bundle to Bootfact support's certificate, which ships with
Bootfact: the file is `bootfact-support-<time>.tar.gz.p7m`, an OpenSSL CMS
envelope (AES-256-GCM, its key wrapped with RSA-OAEP/SHA-256). Wherever it travels
or sits (an e-mail, a ticket, a shared drive) nobody but us can open it, and a
changed byte makes it refuse to open rather than open wrong. What is inside is
exactly the folder you reviewed, which stays with you as your copy. The plain
`.tar.gz` is not kept. `package --no-seal` leaves it unsealed, if you want to.

## What is hidden

**Always:** passwords, keys (private and public), API tokens, webhook URLs,
credentials inside URLs, `password=`/`token:`-style values, and e-mail addresses.
Every secret file your configuration names is read, and its value removed
wherever it appears, in the configuration or in any log.

**Unless you prepare with `--keep-names`:** the names of your VMs, sites, hosts,
datastores, images and shares, the login names in your configuration, and IP
addresses. Each is replaced by a placeholder - `vmname-1`, `sitename-2`,
`hostname-3`, `ipaddr-4` - the same one everywhere, so the logs still read
sensibly. Bootfact's own private agent network (10.255.77.0/24) and loopback
stay as they are. A VM named only with digits (a Proxmox VMID) stays too: hiding
it would hide every such number in every log.

**The key** from placeholders back to your names is written beside the folder,
as `bootfact-support-<time>.names.txt`, and is never in the bundle. It stays:
`package` needs it (below), and a support case reads our answers back with it.
Don't send it.

## The checks

* `prepare` refuses to write the folder if any secret or name survived.
* `package` reads every file left in the folder, including anything you added,
  for a secret (read again from the configuration's secret files) or a name from
  the key, and refuses to pack if one is there, naming the file. It needs the key
  beside the folder to do that, so it refuses without it.
* The bundle's `manifest.json` lists which files you removed, edited or added, so
  we know what we're reading. Its `file_details` give each file as it was sent:
  its size, lines and digest, where it came from (a file, a command, the
  database, an agent's report), when that last changed, whether it was cut, and
  for `system.txt` and `units.txt` each command and how it exited. A command that
  failed or is not installed is also in `not_collected`. `product` says which
  version and commit made the bundle, `format` the manifest's own layout, and
  `clocks` each machine's timezone, clock offset and boot time.

Names are found by **where they sit**, not only from a list of what your
configuration calls things. Whatever is in a place that holds a name is hidden,
unless it is a known word: a VM, host, user, site, share, dataset, snapshot or
image field; the host column of a log line; `user@host`, `scheme://host`, an NFS
`host:/export`, `\\server\share` and `DOMAIN\account`; the folder after `/home/`;
a path's own folders; the files of a malware finding; a resolver's search domains.
A name found there is then hidden everywhere else in the bundle too, in any
capitalisation. So a new VM, share or account is hidden without being taught.
What is never a name: the bundle's own field names, the filesystem's folders,
network interfaces, Bootfact's and the platforms' own words, public images, ids
and timestamps.

A short word in a path (`auth`, `data`) is kept as a word: hiding it would hide
it in every log message, where it means something. Not in a share's own place,
though: in a share, dataset or pool field, a network share's export path and a
network mount's folder, every name but Bootfact's own is hidden, however short
(a pool called `media`, a share called `lab`).

`REVIEW.txt` ends with two short lists to read before you send: **what sits where
a name goes and is not a placeholder**, and **what was kept as a word though it
sits where a name goes**. If one of the second list is yours, edit it out.

No redaction is perfect. A name that only ever appears in a sentence, never in
any of those places, can slip through, and a word can be hidden where it needn't
be. That is why you look before you send.

## What we do with it

* **Who sees it:** only the people who answer Bootfact support. It is opened on
  our own machine, in memory; it is never posted, forwarded or shared.
* **What for:** your case, and nothing else - unless you offer it as learning
  material (next). It is not used for any other purpose unless we ask you first
  and you agree.
* **As learning material, only if you say so:** tick *You may keep it as learning
  material* when you prepare it (on a case's *Prepare another bundle* too;
  `--learning-ok` on the command line), and `manifest.json` says
  `learning_material: true`. We may then keep that bundle, its names hidden, to
  test and improve our analysis - as an example it must explain correctly. It is
  kept on support's own machines, in a private store, after your case is closed
  too, past the 90 days below, until you ask us to delete it. It is never
  published and never shared outside support. Only a bundle whose names are
  hidden can be offered: with names kept, `prepare` refuses. No redaction is
  perfect (*What is hidden*, below), and a name that slipped through stays with
  the bundle: read it before you send it, and if you would rather not offer it
  after all, prepare it again without the tick. Each bundle says it for itself: one
  offered does not offer the others of the case. A bundle prepared without it is
  used for your case alone.
* **How long:** while your case is open, and **90 days after it is closed**; then the
  bundle and the reports made from it are deleted. What we keep after that is our
  own notes and which of our checks fired (for example "a site had not reported"),
  with nothing of yours: no names, addresses, logs or configuration. A bundle you
  offered as learning material is the exception (above).
* **Sooner:** ask, and we delete it when your case is answered.
* **On your manager:** the Support page keeps your newest five bundles, and the key
  to the placeholders, until you delete them there.
