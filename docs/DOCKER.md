# Bootfact on a Docker host

*Run end to end on Ubuntu 24.04 with Docker 29 and Compose 2.40 (2026-10-31):
install, the agent, backups with a database dump, restore checks, an update, a
refresh, going back, a backup of the manager deleted and restored, removal.*

Bootfact backs up your Docker projects: each Compose project (or container on
its own) with its volumes and bind mounts, and a dump of its database where you
ask for one. It proves each backup by starting it on a network of its own and
waiting for the containers' health checks. Two parts do this:

* **the manager**: the web interface, the schedules and the alarms. It runs as a
  Compose project of two containers, the manager and its database;
* **the agent**: it runs on the Docker host itself, outside any container (it
  needs root and the Docker daemon), and does the backups and the checks for the
  manager.

> **Know this before you rely on it.** With only one Docker host, the manager,
> the agent and possibly the backups all live on the same machine, so losing
> that machine could lose everything: your containers, their backups, and the
> manager that knows what was backed up when.
>
> * Put the backups somewhere else: on an NFS share of another machine or a NAS
>   (`--nas`), not only on a disk of this host (`--local`). A second disk in
>   the same host survives a broken system disk, not a dead machine, a fire or a
>   theft.
> * Keep a copy away from the building as well, for the disasters that take the
>   NAS too.
> * The manager's own settings and history are on Docker volumes on this host
>   (`bootfact_config`, `bootfact_state`, `bootfact_db`). Without them the
>   backups are still there and readable, but the schedules, accounts and history
>   are gone: copy those volumes elsewhere too.
>
> On one machine, Bootfact is right for trying it and for recovering from
> mistakes - a deleted file, a broken update, a damaged database - not for losing
> the machine.

## What you need

* A Linux host with **Docker** and **Docker Compose v2** (`docker compose`).
  With Ubuntu's or Debian's own `docker.io`, add `docker-buildx` too: without it
  every build warns that the legacy builder is deprecated (it still works).
* Python 3.9 or newer, `python3-venv`, `python3-yaml` and `zstd` on the host (the
  agent's), and `nfs-common` (or `nfs-utils`) for backups on a share.
* Where the backups go (which storage, and what it must support: the knowledge base's
  [*What storage can Bootfact keep its backups on?*](https://www.bootfact.org/kb/storage-kinds/)):
  an NFS export this host may write to as root, or a disk
  of its own mounted on this host.
* The release bundle, `bootfact-0.2.2.tgz` (it carries both installs).
* Memory for the manager's container, and about **1 GB more once a week**: the
  manager scans its own container with ClamAV (and the desk's container scans
  itself), with the signatures the manager fetches from ClamAV's servers every two
  hours. The Docker host itself is yours: Bootfact does not scan it.

## 1. Install the manager

    tar xzf bootfact-0.2.2.tgz
    sudo ./bootfact/deploy/container/install.sh

It checks the release and shows the key that signed it: compare that with the
release key's fingerprint on <https://www.bootfact.org/> and in the README. Then it builds the manager from
the release, starts it, and prints the address (`https://<this host>:8443/`) and
the first administrator's password. Options: `--port`, `--timezone`, `--hostname`,
`--dir` (default `/opt/bootfact-docker`); `--help` lists them.

**The administrator's password** is shown once, at the end of the install. It is
also kept, readable by root only, inside the manager, until you delete it:

    sudo docker compose --project-directory /opt/bootfact-docker exec manager cat /etc/vmbackup/first-admin.password
    sudo docker compose --project-directory /opt/bootfact-docker exec manager rm /etc/vmbackup/first-admin.password

Sign in as `admin` with it and set a password of your own (your name, top right, *Profile*, *Password*). It is never
written to the container's log. If it is lost, make a new one:

    sudo docker compose --project-directory /opt/bootfact-docker exec manager \
        php /opt/bootfact/deploy/create-admin.php --username admin --reset-password

## 2. Add the agent on this host

    sudo /opt/bootfact-docker/bootfact/deploy/docker/add-site.sh --here MYHOST --nas nas.example:/backups/docker

or, with the backups on a disk of this host's own (read the warning above first):

    sudo /opt/bootfact-docker/bootfact/deploy/docker/add-site.sh --here MYHOST --local /srv/backups

The manager builds the agent's bundle with its keys and signs it; the agent is
installed on this host from it, with an account (`backupagent`, no sudo except to
apply a signed update) whose keys the manager may use from its own address only,
each for one thing: fetch the report, hand over a job, deliver an update, copy the
journal. The manager then has the site, with this host's SSH key pinned, and
fetches the first report: the site appears on the **Agents** page with its
projects.

The manager reaches the agent over SSH from the Compose network (172.30.77.0/24
unless you changed it): a firewall on this host has to let that network reach
port 22. `add-site.sh` says so if the first report cannot be fetched.

**Where the backups are, from then on, is what the agent's `/etc/vmbackup/site.yaml`
says** (its `storage:` block). A storage move from the manager switches it to
another share, and updates and re-runs of the installer keep it: running
`install-agent.sh` again with `--nas` or `--local` does not move a repository that
site.yaml puts on a share - it says "keeping ... from site.yaml" and goes on.

To bring the backups back to a disk of this host's own (read the warning above
first), on this host:

1. Mount the disk at its place (and in `/etc/fstab`) and copy the repository onto
   it, holes kept - the first path is the `mount:` in site.yaml:

       sudo rsync -a --sparse /mnt/SHARE-MOUNT/ /srv/backups/

   Without this copy the backups taken so far stay on the share, and the agent
   starts again from nothing.
2. In `/etc/vmbackup/site.yaml`, empty the share: `nas: ""` under `storage:`.
3. Have the manager build the agent's bundle, and run its installer with `--local`
   and the other settings the agent was installed with (they are in
   `/etc/vmbackup/docker-agent.args`):

       D="sudo docker compose --project-directory /opt/bootfact-docker"
       $D exec manager bash /opt/bootfact/deploy/docker/build-bundle.sh "" /var/lib/vmbackup/agent-bundle.tgz
       $D cp manager:/var/lib/vmbackup/agent-bundle.tgz /root/agent-bundle.tgz
       $D exec manager rm -f /var/lib/vmbackup/agent-bundle.tgz
       mkdir /root/agent-bundle && tar xzf /root/agent-bundle.tgz -C /root/agent-bundle
       cd /root/agent-bundle/docker-agent
       sudo ./install-agent.sh --site MYHOST --user backupagent --manager-from 172.30.77.2 --local /srv/backups

   It writes the new place into site.yaml and `docker-agent.args`, so later updates
   keep it.
4. Once a backup has run on the disk, take the share's line out of `/etc/fstab`,
   unmount it, and delete `/root/agent-bundle*`.

The **Agents** page then shows the site's storage as a mismatch - "writing
somewhere else than declared", with the disk in effect and the share as declared -
and keeps showing it: the manager's last storage move named the share, and a move
from the manager can only name a share. The backups go to the disk all the same.

## 3. Choose what is backed up, and how

**What, and when:** on the manager, **Schedules**. Every Compose project on the
host (and every container started on its own) is listed under the site; give each
the days and time to back up, or run one by hand. A backup holds the project's
volumes and bind mounts, its compose files and the images it ran, by digest.

**How:** in `/etc/vmbackup/site.yaml` on the Docker host, under `docker:`. With
nothing there a project is backed up *crash-consistent*: its data is read while it
runs, as if the power had been pulled. Databases want better:

    docker:
      keep: 2                       # backups kept per project
      projects:
        myapp:                      # the Compose project's name
          mode: dump                # run a dump first, inside its container
          dumps:
            - service: db
              command: 'exec pg_dumpall -U "${POSTGRES_USER:-postgres}"'
              file: all-databases.sql
        registry:
          mode: pause               # or stop: docker pause/stop it while it is read
          exclude: [registry_cache] # volumes not worth keeping

The file the install seeded explains each setting with examples for PostgreSQL
and MariaDB. Your edits survive updates.

**The host's own files** a rebuild needs and no project holds (compose files kept
outside the projects, `/etc/docker`): list them under `docker: host: paths:` and
they appear on Schedules as one more item, `host-files`.

**Proving a backup works:** the boot check, for Docker a *restore check*,
restores the project under a throwaway name on an isolated network with no way
out, starts it, and asks each container whether it works. The agent runs it on a
timer, every half hour, for each project whose newest backup has no verdict yet, so
every new backup is checked soon after it is taken; one can also be asked for from
the manager. Only containers with a
health check are judged: the image's own `HEALTHCHECK`, or one given here for the
check alone:

    docker:
      projects:
        myapp:
          check:
            db: "pg_isready -U postgres"     # a command run inside the container
            web: "http://:8080/health"       # fetched from inside the isolated network

The checked containers have 15 minutes to report healthy. One that reports
*unhealthy* meanwhile is waited for, since Docker keeps checking and a slow starter
(GitLab, say) turns healthy once its setup is done; one that stops fails at once.

A project with no health check at all is *skipped*, not failed: it is kept, but
nothing proves it restores. **Boot checks** and **Repository** show it as *cannot be
checked*, with the reason. Adding a check is how it gets proved.

## 4. The Operator Desktop

A desktop where a person takes single files out of any backup, has every newest
backup scanned for malware (ClamAV), and fetches offsite copies. On a Docker host it
is a container beside the manager, which reads the agent's backups read-only:

    sudo /opt/bootfact-docker/bootfact/deploy/docker/add-desk.sh --here NAME

It is reached like every Operator Desktop: through an operator's tunnel key, never
directly. In the web interface, **Agents**, *Operator access to the restore desks*,
issue a key for whoever needs the desk; it gives them the key and a launcher
(`connect-bootfact-desk.bat`) that opens the tunnel to this host's port 2222
(`--ssh-port`) and Remote Desktop through it. The desk's account is `desk`; its
password is shown once by `add-desk.sh` and kept root-only in
`/opt/bootfact-docker/desk/desk.pass`.

The container runs with Docker's defaults and nothing added - no extra capability,
no device, the default AppArmor and seccomp profiles - because it can read every
backup of the site. So it does not mount backups: it unpacks them.

> **It unpacks backups onto this host's disk.** To open a backup, or to scan one,
> the desk unpacks the project's archives - its whole data, uncompressed - into its
> Docker volumes (`bootfact_desk-browse`, `bootfact_desk-work`; offsite copies it
> fetches go to `bootfact_desk-offsite`), which are on this host's disk where Docker keeps its data (usually `/var/lib/docker`, often the
> system disk). It deletes each copy when the backup is closed, or when its scan
> ends; the nightly scan takes the projects one at a time.
>
> * **Leave room for your largest project, uncompressed, and more**: a backup left
>   open on the desk keeps its copy until it is closed, and a scan may run beside it.
>   A disk that fills stops the scan, and can stop the containers on this host - the
>   projects you back up among them.
> * **Close backups when you are done** (the desk's menu, *Close backups*).
> * Where projects are large, give Docker's data a disk of its own (`data-root` in
>   `/etc/docker/daemon.json`). The agent reports this host's `/` and `/var` and
>   raises a problem under 10% free (the Agents page, the alerts) - which covers
>   `/var/lib/docker`; a data root moved elsewhere is not watched, so watch it.

Files are meant to leave the desk by a network share: operators copy what they took out of
a backup from the desk's file manager to an SMB share on your network
([FILE-RESTORE.md](FILE-RESTORE.md)). The desk reaches your network through
Docker's own address translation, like any container, and filters nothing itself:
an operator can send a file anywhere it can connect. To hold it to the share, add
rules for the desk's address (`172.30.77.3`) to the host's `DOCKER-USER` chain.

**Keeping it.** `upgrade.sh` builds the desk's image with the manager's, for a new
release and in the weekly refresh, and `--back` returns to the one before.
`backup.sh` keeps the desk's SSH host keys, its tunnel keys and its scan verdicts,
and `restore.sh` puts them back, so operators' launchers still work after a restore.
**Taking it away:** `add-desk.sh --remove` takes the desk out of the Compose project
and off the manager. Its volumes and password are kept unless you add
`--delete-data`. The manager, the agent and the backups stay as they were.

### A desk for a Docker host whose manager runs elsewhere

When the manager is on another machine (a KVM host's manager VM, or one manager for
many sites) and this Docker host runs only the agent, the desk is a Compose project
of its own here (`/opt/bootfact-desk`), and the manager is told in two steps:

1. **On the manager**, as root, from its release: the manager's two public keys for
   the desk (the report key, and the desk-access key for the operators' tunnel keys),
   written to `bootfact-desk-SITE.keys`:

       sudo deploy/docker/remote-desk.sh keys SITE

2. **On this host**, with the release unpacked and that file copied here:

       sudo ./bootfact/deploy/docker/add-desk.sh --remote SITE --manager-from MANAGER-ADDRESS \
           --keys bootfact-desk-SITE.keys [--ssh-port 2222]

   `--manager-from` is the address this host sees the manager connect from: the
   desk takes the manager's keys from it only. It checks the release, builds the
   desk, starts it, and prints the command for the manager, with the desk's SSH host
   key read here:

3. **On the manager**: `sudo deploy/docker/remote-desk.sh register SITE --host
   THIS-HOST --port 2222 --host-key '...'`. The desk becomes `desk-SITE` in
   `config.yaml`, its host key is pinned, and the first exchange runs.

Both the manager and the operators' tunnels reach the desk on this host's port 2222,
so that port must be open to them. **Updating it:** `deploy/update-agents.sh` on the
manager updates it with the agents, over this host's own update channel (the one the
agent takes its updates on): a bundle the manager signed, which builds the desk again
with the options step 2 was run with. Its keys, password, verdicts and volumes stay.
Monitoring and the dashboard report a desk still on another release than the
manager's a day after the manager took it. Running step 2 again by hand, with a newer
release, does the same (`--keys` may be left out). **Removing it:**
`add-desk.sh --remove --remote [--delete-data]` here, and `remote-desk.sh remove
SITE` on the manager.

## 5. Update it

Unpack the new release beside the installed one and run the **installed** copy of
the upgrade, never the new one:

    mkdir /root/bootfact-new && tar xzf bootfact-0.2.2.tgz -C /root/bootfact-new --strip-components=1
    sudo /opt/bootfact-docker/bootfact/deploy/container/upgrade.sh /root/bootfact-new --check
    sudo /opt/bootfact-docker/bootfact/deploy/container/upgrade.sh /root/bootfact-new
    sudo docker compose --project-directory /opt/bootfact-docker exec manager /opt/bootfact/deploy/update-agents.sh

The upgrade takes the new release only if it is signed by the key your install
kept, and holds exactly the files that were signed: it stops with REFUSED
otherwise, before anything changes. Then it backs the manager up (section 6),
builds the new image, restarts the manager on it and checks that the new version
runs and the web interface answers. `--check` says what it would do and changes
nothing. If something is wrong afterwards, go back:

    sudo /opt/bootfact-docker/bootfact/deploy/container/upgrade.sh --back

The last line updates the agent the same way: the manager signs the update, and
the agent applies nothing it did not sign.

**The OS inside the manager's image** is Rocky Linux's, with the packages as they
were the day the image was built, and Docker keeps them so. Once a week (Sundays
at 12:00 this host's time, `bootfact-refresh.timer`) the install rebuilds it on
that day's packages, with their security fixes, and restarts the manager - a
backup first. If the manager does not serve on the new image, the refresh puts it
back on the one before at once and sends an alert, through the manager's own
alerts (Settings: e-mail or webhook - set them up, or nobody hears of it) and into
this host's log (`journalctl -t bootfact-refresh`); an image that does not build
is reported the same way. To do it now:

    sudo /opt/bootfact-docker/bootfact/deploy/container/upgrade.sh --refresh

It also takes the database's newest 11.4 image. On a host without systemd (some
NAS systems) the install sets the same week and hour in cron instead
(`/etc/cron.d/bootfact-refresh`, else root's crontab; the output goes to
`/var/log/bootfact-refresh.log`), and says so if no cron daemon seems to run.
`install.sh --no-auto-refresh` installs with neither; then run `--refresh`
yourself. The agent runs on the
host itself: its OS is updated the way the rest of the host is.

## 6. Back up the manager

The backups of your projects are the agent's; the manager's own settings, keys,
accounts and history are on its Docker volumes. Copy them off this host now and
then (the warning at the top):

    sudo /opt/bootfact-docker/bootfact/deploy/container/backup.sh

writes one file to `/opt/bootfact-docker/backups/` while the manager runs (the
newest four are kept there). It carries the manager's image too, about 200 MB, so
a restore of the same release starts from it in seconds and needs no package
mirror on the day; `--no-image` leaves it out, and the restore then builds the
image. It holds the manager's private keys and passwords, so it is readable by
root only:
keep it somewhere as safe as the manager, on another machine. To put it back,
on this host or a new one, from an unpacked release:

    sudo ./bootfact/deploy/container/restore.sh bootfact-manager-<when>.tar

Sign in with the accounts you had. On a new host, add its agent again with
`add-site.sh --here` under the same site name.

Restore with the newest release. The backup holds the release keys pinned when it
was made; a release that changed them since, signed by one of those, is taken and
its keys are pinned instead, so an older backup does not bring retired keys back.
A release signed only by keys the backup never pinned is refused: restore with the
release that changed the keys, then upgrade.

## 7. Remove it

The agent first, then the manager. Each says what it would remove with `--check`,
and keeps the backups and the manager's data unless told otherwise:

    sudo /opt/bootfact-docker/bootfact/deploy/docker/remove-agent.sh --check
    sudo /opt/bootfact-docker/bootfact/deploy/docker/remove-agent.sh
    sudo /opt/bootfact-docker/bootfact/deploy/container/remove.sh --check
    sudo /opt/bootfact-docker/bootfact/deploy/container/remove.sh

`remove-agent.sh` takes off everything the agent's install put on this host - its
timers, scripts, account and keys, its logging settings, its folders, the share's
line in `/etc/fstab` - and leaves the backups where they are; `--delete-backups`
removes them too, after you type the site's name. `remove.sh` makes a last backup
to `/root` first, then removes the manager's containers and its weekly refresh;
its volumes, images and `/opt/bootfact-docker` stay, so `docker compose
--project-directory /opt/bootfact-docker up -d` brings it back as it was.
`--delete-data` removes those too, after you type `delete`.
