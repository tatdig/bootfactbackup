#!/bin/bash
# Install the Bootfact Docker agent on an existing Docker host (docs/DOCKER.md):
# it lists the host's projects for the manager, and backs up and restore-checks
# what the manager sends it, into a repository on an NFS share or a disk of its own.
#
# Run from the unpacked bundle, as root, on the Docker host (the manager's
# deploy/docker/add-site.sh builds the bundle and prints this line):
#     sudo ./install-agent.sh --site NAME --manager-from ADDRESS
#                             (--nas HOST:/export [--mount PATH] | --local PATH)
#                             [--user backupagent] [--projects FILE] [--reseed-projects]
#
#   --manager-from   the address this host sees the manager connect from; the
#                    manager's keys are accepted from it only
#   --nas            the repository on an NFS share, mounted at --mount
#                    (default /mnt/bootfact-docker)
#   --local          or: on a disk of this host's own, already mounted at PATH
#                    (not the system disk: it would fill it, and go with it)
#   --projects       the per-project settings to seed (default projects.yaml)
#
# What it installs, and nothing else (the host's own packages, network and
# Docker setup are not touched):
#   /opt/vmbackup/vmbackup            the shared package
#   /opt/vmbackup/venv                a venv using the system's python3-yaml
#   /usr/local/bin/vmbackup-site-intake.py, vmbackup-site-jobs.py,
#   /usr/local/bin/vmbackup-agent-jobs-forced
#   /etc/vmbackup/site.yaml           site, hypervisor docker, storage; a
#                                     `docker:` block it already has is kept
#   an fstab line for the share, mounted at --mount (--nas); the repository is
#   its root, or --local's
#   vmbackup-intake.{service,timer}   the report pass, every 15 minutes, as root
#   vmbackup-jobs.{service,timer}     runs dispatched jobs, every minute, as root
#   an account (default `backupagent`) with two keys, both accepted only from the
#   manager: the fetch key, forced to `cat /var/lib/vmbackup/report.json`, and
#   the dispatch key, forced to queue a job document or print results.
#
# Re-runnable: running it again updates the files and keeps what is there.
set -euo pipefail

SITE=""
ACCOUNT=backupagent
MANAGER_FROM=""
NAS=""
MOUNT=/mnt/bootfact-docker
LOCAL=""
PROJECTS=projects.yaml
RESEED=0
while [ $# -gt 0 ]; do
    case "$1" in
        --site) SITE=$2; shift 2 ;;
        --user) ACCOUNT=$2; shift 2 ;;
        --manager-from) MANAGER_FROM=$2; shift 2 ;;
        --nas) NAS=$2; shift 2 ;;
        --mount) MOUNT=${2%/}; shift 2 ;;
        --local) LOCAL=${2%/}; shift 2 ;;
        --projects) PROJECTS=$2; shift 2 ;;
        --reseed-projects) RESEED=1; shift ;;
        -h|--help) sed -n '2,36p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "unknown option: $1 (try --help)" >&2; exit 2 ;;
    esac
done
[ -n "$SITE" ] || { echo "--site is required: the name the manager knows this host by" >&2; exit 2; }
[ -n "$MANAGER_FROM" ] || { echo "--manager-from is required: the address this host sees the manager connect from" >&2; exit 2; }
[[ "$MANAGER_FROM" =~ ^[0-9a-fA-F.:,/]+$ ]] || { echo "--manager-from: addresses only (comma-separated)" >&2; exit 2; }
if [ -n "$LOCAL" ]; then
    [ -z "$NAS" ] || { echo "--nas and --local are alternatives: name one" >&2; exit 2; }
    [[ "$LOCAL" == /* ]] || { echo "--local must be an absolute path" >&2; exit 2; }
    MOUNT=$LOCAL
else
    [ -n "$NAS" ] || { echo "--nas HOST:/export or --local PATH is required: where the backups go" >&2; exit 2; }
    [[ "$NAS" == *:/* ]] || { echo "--nas must look like host:/export" >&2; exit 2; }
fi

HERE=$(cd "$(dirname "$0")" && pwd)
cd "$HERE"
[ "$(id -u)" = 0 ] || { echo "run as root (sudo)" >&2; exit 1; }
sha256sum --quiet -c SHA256SUMS

# Where the repository is, once there is a site.yaml, is what it declares: a
# storage move switches it, and an update re-runs this script with the settings
# it was installed with - which must not put the old share back, nor the
# local disk of an agent installed with --local and moved to a share since.
if [ -f /etc/vmbackup/site.yaml ] && command -v python3 >/dev/null; then
    declared=$(python3 - <<'PY' 2>/dev/null || true
import yaml
s = (yaml.safe_load(open("/etc/vmbackup/site.yaml")) or {}).get("storage") or {}
if s.get("nas") and s.get("mount"):
    print(s["nas"], str(s["mount"]).rstrip("/"))
PY
)
    if [ -n "$declared" ]; then
        read -r declared_nas declared_mount <<<"$declared"
        if [ -n "$LOCAL" ]; then
            echo "storage: keeping $declared_nas at $declared_mount from site.yaml (given --local $LOCAL; a storage job moved it)"
        elif [ "$declared_nas $declared_mount" != "$NAS $MOUNT" ]; then
            echo "storage: keeping $declared_nas at $declared_mount from site.yaml (given $NAS at $MOUNT; a storage job moves it)"
        fi
        NAS=$declared_nas; MOUNT=$declared_mount; LOCAL=""
    fi
fi
# The repository is the share's root: the dataset is this agent's alone.
ROOT=$MOUNT
MOUNT_OPTIONS=vers=4,hard,timeo=600,retrans=2,nosuid,nodev,_netdev,nofail

echo "== checks"
command -v docker >/dev/null || { echo "docker is not installed here" >&2; exit 1; }
docker version --format 'docker {{.Server.Version}}' \
    || { echo "the docker daemon cannot be reached as root" >&2; exit 1; }
python3 -c 'import sys; assert sys.version_info >= (3, 9), sys.version' \
    || { echo "python 3.9 or newer is required" >&2; exit 1; }
missing=""
python3 -c 'import venv, ensurepip' 2>/dev/null || missing="$missing python3-venv"
python3 -c 'import yaml' 2>/dev/null || missing="$missing python3-yaml"
command -v zstd >/dev/null || missing="$missing zstd"
[ -n "$NAS" ] && ! command -v mount.nfs >/dev/null && missing="$missing nfs-common"
if [ -n "$missing" ]; then
    echo "missing packages:$missing — install them first (apt-get install$missing; on" >&2
    echo "  Fedora/RHEL: dnf install python3-pyyaml zstd nfs-utils)" >&2
    exit 1
fi

if [ -n "$LOCAL" ]; then
echo "== the repository on this host's disk at $LOCAL"
mountpoint -q "$LOCAL" || {
    echo "$LOCAL is not a mount point: the backups would fill the system disk, and be lost with it -" >&2
    echo "  mount a disk of its own there first (and in /etc/fstab), then run this again" >&2
    exit 1
}
echo "   note: the backups are on this host - a dead host takes them with it; keep a copy elsewhere (docs/DOCKER.md)"
else
echo "== the repository's share: $NAS at $MOUNT"
install -d -m 0755 "$MOUNT"
if ! grep -qE "^[^#]*[[:space:]]${MOUNT}[[:space:]]" /etc/fstab; then
    cp -a /etc/fstab "/etc/fstab.bak-$(date -u +%Y%m%dT%H%M%SZ)"
    printf '%s %s nfs %s 0 0\n' "$NAS" "$MOUNT" "$MOUNT_OPTIONS" >> /etc/fstab
    systemctl daemon-reload
fi
mountpoint -q "$MOUNT" || mount "$MOUNT" || {
    echo "could not mount $NAS — is this host's address the one the export allows?" >&2
    echo "  the NAS sees this host as: $(ip route get "${NAS%%:*}" 2>/dev/null | grep -o 'src [0-9.]*')" >&2
    exit 1
}
fi  # the share
findmnt -no SOURCE,FSTYPE,OPTIONS "$MOUNT" | cut -c1-120
probe=$MOUNT/.vmbackup-install-probe
echo probe > "$probe" && rm -f "$probe" || { echo "$MOUNT is not writable as root" >&2; exit 1; }
install -d -m 0755 "$ROOT/repository"

echo "== package and scripts"
install -d -m 0755 /opt/vmbackup /etc/vmbackup /var/log/vmbackup \
    /var/lib/vmbackup /var/lib/vmbackup/incoming
rm -rf /opt/vmbackup/vmbackup.new
cp -a vmbackup /opt/vmbackup/vmbackup.new
chmod -R a+rX /opt/vmbackup/vmbackup.new
rm -rf /opt/vmbackup/vmbackup.old
[ -d /opt/vmbackup/vmbackup ] && mv /opt/vmbackup/vmbackup /opt/vmbackup/vmbackup.old
mv /opt/vmbackup/vmbackup.new /opt/vmbackup/vmbackup
[ -x /opt/vmbackup/venv/bin/python ] || python3 -m venv --system-site-packages /opt/vmbackup/venv
install -m 0755 site-intake.py /usr/local/bin/vmbackup-site-intake.py
install -m 0755 site-jobs.py /usr/local/bin/vmbackup-site-jobs.py
# Each project's newest backup restore-checked on a timer, as the other agents' are.
install -m 0755 site-bootcheck.py /usr/local/bin/vmbackup-site-bootcheck.py
install -m 0755 vmbackup-agent-jobs-forced /usr/local/bin/vmbackup-agent-jobs-forced
# The audit trail (vmbackup-logging baseline; the manager sets forwarding, vmbackup.logforward).
install -m 0755 -o root -g root vmbackup/agentlogging.py /usr/local/sbin/vmbackup-logging
/usr/local/sbin/vmbackup-logging baseline || echo "WARNING: the audit baseline did not complete (the report says why)"
/opt/vmbackup/venv/bin/python -c \
    "import sys; sys.path.insert(0, '/opt/vmbackup'); import vmbackup.inventory, vmbackup.sitejobs, vmbackup.dockercapture, yaml" \
    && echo "modules ok"

echo "== site.yaml"
if [ -f /etc/vmbackup/site.yaml ]; then
    cp -a /etc/vmbackup/site.yaml "/etc/vmbackup/site.yaml.bak-$(date -u +%Y%m%dT%H%M%SZ)"
fi
# Rewritten from what is known, keeping a `docker:` block the operator already
# has (the per-project settings); projects.yaml seeds it the first time.
[ -f "$PROJECTS" ] || { echo "no $PROJECTS: the per-project settings to seed" >&2; exit 1; }
/opt/vmbackup/venv/bin/python - "$SITE" "$NAS" "$MOUNT" "$ROOT" "$RESEED" "$PROJECTS" <<'PY'
import sys
from pathlib import Path

import yaml

site, nas, mount, root, reseed, projects = sys.argv[1:7]
path = Path("/etc/vmbackup/site.yaml")
old = {}
if path.is_file():
    loaded = yaml.safe_load(path.read_text()) or {}
    old = loaded if isinstance(loaded, dict) else {}
docker = old.get("docker")
seeded = not isinstance(docker, dict) or reseed == "1"
if seeded:
    docker = yaml.safe_load(Path(projects).read_text()) or {}
body = yaml.safe_dump({"site": site, "hypervisor": "docker",
                       "storage": {"nas": nas, "mount": mount, "root": root},
                       "docker": docker}, sort_keys=False)
path.write_text("# Bootfact Docker agent (docs/DOCKER.md). Written by install-agent.sh;\n"
                "# the docker: block is yours to edit and a re-install keeps it.\n" + body)
print("docker settings:", f"seeded from {projects}" if seeded else "kept from the previous site.yaml")
for name, entry in sorted((docker.get("projects") or {}).items()):
    print(f"  {name:<28} {entry.get('mode') or 'crash'}"
          + (f", {len(entry.get('dumps') or [])} dump(s)" if entry.get("dumps") else "")
          + (f", excludes {', '.join(entry.get('exclude'))}" if entry.get("exclude") else ""))
PY
chmod 0644 /etc/vmbackup/site.yaml

echo "== account $ACCOUNT (no sudo needed), with the report and dispatch keys"
id "$ACCOUNT" >/dev/null 2>&1 || useradd --system --user-group --create-home --shell /bin/bash "$ACCOUNT"
HOME_DIR=$(getent passwd "$ACCOUNT" | cut -d: -f6)
install -d -m 0700 -o "$ACCOUNT" -g "$ACCOUNT" "$HOME_DIR/.ssh"
keys=$HOME_DIR/.ssh/authorized_keys
touch "$keys"
OPTIONS=no-agent-forwarding,no-port-forwarding,no-pty,no-user-rc,no-X11-forwarding
grep -v -e 'vmbackup-report-key' -e 'vmbackup-dispatch-key' "$keys" > "$keys.new" || true
printf 'from="%s",command="cat /var/lib/vmbackup/report.json",%s %s vmbackup-report-key\n' \
    "$MANAGER_FROM" "$OPTIONS" "$(cut -d' ' -f1-2 site-fetch.key.pub)" >> "$keys.new"
printf 'from="%s",command="/usr/local/bin/vmbackup-agent-jobs-forced",%s %s vmbackup-dispatch-key\n' \
    "$MANAGER_FROM" "$OPTIONS" "$(cut -d' ' -f1-2 dispatch.key.pub)" >> "$keys.new"
# The update key: one bundle on stdin, applied by a root-owned script that is
# the only thing the account may run with sudo (the project's design notes, "Updates").
grep -v -e 'vmbackup-update-key' "$keys.new" > "$keys.tmp" || true
mv "$keys.tmp" "$keys.new"
if [ -f docker-update.key.pub ]; then
    printf 'from="%s",command="/usr/local/bin/vmbackup-agent-update-forced",%s %s vmbackup-update-key\n' \
        "$MANAGER_FROM" "$OPTIONS" "$(cut -d' ' -f1-2 docker-update.key.pub)" >> "$keys.new"
    UPDATE_CHANNEL="the update key"
else
    UPDATE_CHANNEL="none (the manager has no /etc/vmbackup/docker-update.key yet)"
fi
# The journal key (Hardening 4a): lists and copies this host's rotated journal
# files and nothing else (vmbackup-journal-share); the account reads the journal
# through systemd-journal, so it still needs no sudo.
grep -v -e 'vmbackup-journals-key$' "$keys.new" > "$keys.tmp" || true
mv "$keys.tmp" "$keys.new"
if [ -f journals.key.pub ]; then
    install -m 0755 -o root -g root vmbackup-journal-share /usr/local/bin/vmbackup-journal-share
    usermod --append --groups systemd-journal "$ACCOUNT"
    printf 'restrict,from="%s",command="/usr/local/bin/vmbackup-journal-share" %s vmbackup-journals-key\n' \
        "$MANAGER_FROM" "$(cut -d' ' -f1-2 journals.key.pub)" >> "$keys.new"
    JOURNALS="the journal key (add $ACCOUNT@$(hostname -f) to journals.hosts on the manager)"
else
    JOURNALS="none (the manager has no /etc/vmbackup/journals.key yet)"
fi
install -m 0600 -o "$ACCOUNT" -g "$ACCOUNT" "$keys.new" "$keys"
rm -f "$keys.new"
echo "journals: $JOURNALS"
# The manager's update-signing key (review item 6): pinned root-owned, read-only;
# from now on the apply script runs only bundles signed with it.
if [ -f update-signing.key.pub ]; then
    install -d -m 0755 /etc/vmbackup
    printf 'bootfact-update namespaces="bootfact-update" %s\n' "$(cut -d' ' -f1-2 update-signing.key.pub)" \
        > /etc/vmbackup/update-allowed-signers.new
    chown root:root /etc/vmbackup/update-allowed-signers.new
    chmod 0444 /etc/vmbackup/update-allowed-signers.new
    mv -f /etc/vmbackup/update-allowed-signers.new /etc/vmbackup/update-allowed-signers
    echo "update signing: pinned $(ssh-keygen -lf update-signing.key.pub | cut -d' ' -f2)"
elif [ ! -f /etc/vmbackup/update-allowed-signers ]; then
    echo "update signing: NOT pinned (this bundle carries no update-signing.key.pub): the manager's updates are refused until install-agent.sh runs again from a bundle that does"
fi
install -m 0755 vmbackup-agent-update-forced /usr/local/bin/vmbackup-agent-update-forced
install -m 0755 -o root -g root vmbackup-agent-update-apply /usr/local/sbin/vmbackup-agent-update-apply
install -d -m 0750 -o "$ACCOUNT" -g "$ACCOUNT" /var/lib/vmbackup/updates
SUDOERS=/etc/sudoers.d/vmbackup-agent-update
printf '# Written by install-agent.sh: the update key may apply a delivered bundle, nothing else.\n%s ALL=(root) NOPASSWD: /usr/local/sbin/vmbackup-agent-update-apply /var/lib/vmbackup/updates/bundle-*.tgz\n' \
    "$ACCOUNT" > "$SUDOERS.new"
visudo -cqf "$SUDOERS.new" && install -m 0440 "$SUDOERS.new" "$SUDOERS"
rm -f "$SUDOERS.new"
# The settings an update re-applies: what this run was given, never a reseed.
if [ -n "$LOCAL" ]; then where="--local $LOCAL"; else where="--nas $NAS --mount $MOUNT"; fi
printf '# install-agent.sh settings, re-used by vmbackup-agent-update-apply\n--site %s --user %s --manager-from %s %s\n' \
    "$SITE" "$ACCOUNT" "$MANAGER_FROM" "$where" > /etc/vmbackup/docker-agent.args
echo "update channel: $UPDATE_CHANNEL"
if sudo -l -U "$ACCOUNT" 2>/dev/null | grep -q '(ALL'; then
    echo "WARNING: $ACCOUNT has sudo rights on this host; the agent does not need them" >&2
fi
# The dispatch queue: the manager's key runs as the account, so it owns the
# directory it writes into; results are the root runner's, only read back.
install -d -m 0770 -o "$ACCOUNT" -g "$ACCOUNT" /var/lib/vmbackup/jobs
install -d -m 0755 -o root -g root /var/lib/vmbackup/results

echo "== units"
for unit in vmbackup-intake.service vmbackup-jobs.service vmbackup-scrub.service vmbackup-bootcheck.service; do
    sed -e "s#@SITE@#$SITE#g" -e "s#@ROOT@#$ROOT#g" -e "s#@MOUNT@#$MOUNT#g" "$unit" \
        > "/etc/systemd/system/$unit"
done
install -m 0644 vmbackup-intake.timer vmbackup-jobs.timer vmbackup-scrub.timer vmbackup-bootcheck.timer \
    /etc/systemd/system/
# The guard the three units require: it mounts what site.yaml declares, or refuses.
install -m 0644 vmbackup-repository-mount.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable vmbackup-intake.timer vmbackup-jobs.timer vmbackup-scrub.timer vmbackup-bootcheck.timer
# Restarted, not only enabled: a timer already running keeps its old schedule, and one
# that had stalled stays stalled (the job timer did, 2026-10-31); a restart arms each
# from now (OnActiveSec).
systemctl restart vmbackup-intake.timer vmbackup-jobs.timer vmbackup-scrub.timer vmbackup-bootcheck.timer
systemctl start vmbackup-intake.service
chmod 0644 /var/lib/vmbackup/report.json
# Phase 1's local repository folder, if it is still there and empty.
rmdir /var/lib/vmbackup/docker/repository /var/lib/vmbackup/docker 2>/dev/null || true

echo "== what the report says"
/opt/vmbackup/venv/bin/python - <<'PY'
import json
r = json.load(open("/var/lib/vmbackup/report.json"))
inv = r.get("inventory") or {}
caps = r.get("capabilities") or {}
print("site:", r.get("site"), "| hypervisor:", r.get("hypervisor"),
      "| projects:", inv.get("count"), "| error:", inv.get("error") or "none")
print("accepts:", ", ".join(caps.get("job_kinds") or []) or "nothing",
      "| capture blocked by:", caps.get("capture_blocked_by") or "nothing")
print("repository:", (r.get("storage") or {}), "| runs:", r.get("runs"))
PY

echo "== for the manager: account $ACCOUNT, and this host's SSH key fingerprints"
for key in /etc/ssh/ssh_host_*_key.pub; do ssh-keygen -lf "$key"; done
