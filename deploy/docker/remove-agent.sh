#!/bin/bash
# Take the Docker agent off this host (docs/DOCKER.md, "Remove it"): everything
# install-agent.sh put here, as root. The backups stay where they are unless
# --delete-backups says otherwise, and then only after you type the site's name.
#
#   sudo /opt/bootfact-docker/bootfact/deploy/docker/remove-agent.sh [--check] [--delete-backups]
#
#   --check            list what would be removed, and change nothing
#   --delete-backups   also delete the repository (every backup of this site)
#
# Removed: the timers and units, the scripts in /usr/local, the update rule in
# sudoers, the manager's keys from the agent account (and the account, when
# nothing else is in its authorized_keys), the audit rules and journald setting
# of the logging baseline and its log-forwarding file (the audit packages stay),
# /etc/vmbackup, /var/lib/vmbackup, /var/log/vmbackup and /opt/vmbackup, and the
# share's line in /etc/fstab (an NFS share it mounted; a --local disk is yours
# and is left mounted). On the manager, the site stays until it is deleted there
# (Agents page, or remove.sh for a manager on this host).
set -uo pipefail
say()  { printf '==> %s\n' "$*"; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

CHECK=0
DELETE_BACKUPS=0
while [ $# -gt 0 ]; do
  case "$1" in
    --check) CHECK=1; shift ;;
    --delete-backups) DELETE_BACKUPS=1; shift ;;
    -h|--help) sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $1 (try --help)" >&2; exit 2 ;;
  esac
done
[ "$CHECK" -eq 1 ] || [ "$(id -u)" -eq 0 ] || die "run as root (sudo), or --check to see what would go"
SITE_YAML=${BOOTFACT_SITE_YAML:-/etc/vmbackup/site.yaml}
ARGS_FILE=${BOOTFACT_AGENT_ARGS:-/etc/vmbackup/docker-agent.args}
[ -f "$SITE_YAML" ] || [ -f "$ARGS_FILE" ] || die "no Docker agent installed here ($SITE_YAML is missing)"

# What it was installed with: the account, the site, where the backups are.
arg() { sed -n "s/.*$1 \([^ ]*\).*/\1/p" "$ARGS_FILE" 2>/dev/null | head -1; }
# site.yaml read as YAML (the agent needs python3-yaml): its writer quotes an empty
# share as '' - read by sed, that was a share named '' and the local disk was
# unmounted (found on the first real Docker host).
read_site() {
  python3 - "$SITE_YAML" <<'PY' 2>/dev/null
import sys, yaml
s = yaml.safe_load(open(sys.argv[1])) or {}
st = s.get("storage") or {}
for key, value in (("SITE", s.get("site")), ("NAS", st.get("nas")), ("MOUNT", st.get("mount")), ("ROOT", st.get("root"))):
    print(f"{key}={str(value or '').strip()}")
PY
}
SITE=""; NAS=""; MOUNT=""; ROOT=""
while IFS='=' read -r key value; do
  case "$key" in SITE|NAS|MOUNT|ROOT) printf -v "$key" '%s' "$value" ;; esac
done < <(read_site)
ACCOUNT=$(arg --user); ACCOUNT=${ACCOUNT:-backupagent}
SITE=${SITE:-$(arg --site)}
MOUNT=${MOUNT:-$(arg --local)}; MOUNT=${MOUNT:-$(arg --mount)}; ROOT=${ROOT:-$MOUNT}
# The share is this agent's only when /etc/fstab holds an NFS line for its mount:
# that, not site.yaml, decides whether anything is unmounted or taken out of fstab.
FSTAB=${BOOTFACT_FSTAB:-/etc/fstab}
NFS_LINE=""
[ -n "$MOUNT" ] && NFS_LINE=$(awk -v m="$MOUNT" '$1 !~ /^#/ && $2 == m && $3 ~ /^nfs/' "$FSTAB" 2>/dev/null | head -1)
HOME_DIR=$(getent passwd "$ACCOUNT" 2>/dev/null | cut -d: -f6)

UNITS="vmbackup-intake.timer vmbackup-jobs.timer vmbackup-scrub.timer vmbackup-bootcheck.timer vmbackup-intake.service vmbackup-jobs.service vmbackup-scrub.service vmbackup-bootcheck.service vmbackup-repository-mount.service"
FILES="/usr/local/bin/vmbackup-site-intake.py /usr/local/bin/vmbackup-site-jobs.py /usr/local/bin/vmbackup-site-bootcheck.py /usr/local/bin/vmbackup-agent-jobs-forced
/usr/local/bin/vmbackup-agent-update-forced /usr/local/bin/vmbackup-journal-share /usr/local/sbin/vmbackup-agent-update-apply
/usr/local/sbin/vmbackup-logging /etc/sudoers.d/vmbackup-agent-update /etc/audit/rules.d/90-forensics.rules
/etc/systemd/journald.conf.d/bootfact-offsite.conf /etc/rsyslog.d/90-bootfact-forward.conf"
DIRS="/etc/vmbackup /var/lib/vmbackup /var/log/vmbackup /opt/vmbackup"

echo "The Docker agent of site ${SITE:-?} (account $ACCOUNT); backups in ${ROOT:-?}${NAS:+ on $NAS}."
echo "Would remove:"
for u in $UNITS; do [ -e "/etc/systemd/system/$u" ] && echo "  unit      /etc/systemd/system/$u"; done
for f in $FILES; do [ -e "$f" ] && echo "  file      $f"; done
for d in $DIRS; do [ -e "$d" ] && echo "  folder    $d"; done
[ -n "$HOME_DIR" ] && echo "  keys      the manager's in $HOME_DIR/.ssh/authorized_keys (and $ACCOUNT, if nothing else is there)"
[ -n "$NFS_LINE" ] && echo "  fstab     the line for ${NAS:-$(echo "$NFS_LINE" | cut -d' ' -f1)} at $MOUNT (unmounted; what is on the share stays)"
if [ "$DELETE_BACKUPS" -eq 1 ]; then
  echo "  BACKUPS   everything under $ROOT - every backup of ${SITE:-this site}"
else
  echo "Kept: the backups in ${ROOT:-?} (--delete-backups to remove them too)."
fi
[ "$CHECK" -eq 0 ] || { echo "check only: nothing changed."; exit 0; }

if [ "$DELETE_BACKUPS" -eq 1 ]; then
  [ -n "$SITE" ] && [ -n "$ROOT" ] && [ "$ROOT" != / ] || die "cannot tell where the backups are: nothing deleted"
  printf 'Type the site name (%s) to delete its backups for good: ' "$SITE"
  read -r answer
  [ "$answer" = "$SITE" ] || die "not confirmed: nothing removed"
fi

say "the timers and units"
systemctl disable --now vmbackup-intake.timer vmbackup-jobs.timer vmbackup-scrub.timer vmbackup-bootcheck.timer >/dev/null 2>&1
systemctl stop vmbackup-jobs.service vmbackup-intake.service vmbackup-scrub.service >/dev/null 2>&1
for u in $UNITS; do rm -f "/etc/systemd/system/$u"; done
systemctl daemon-reload

say "the manager's keys"
if [ -n "$HOME_DIR" ] && [ -f "$HOME_DIR/.ssh/authorized_keys" ]; then
  grep -v -e 'vmbackup-report-key' -e 'vmbackup-dispatch-key' -e 'vmbackup-update-key' -e 'vmbackup-journals-key' \
    "$HOME_DIR/.ssh/authorized_keys" > "$HOME_DIR/.ssh/authorized_keys.new" || true
  if [ -s "$HOME_DIR/.ssh/authorized_keys.new" ]; then
    mv "$HOME_DIR/.ssh/authorized_keys.new" "$HOME_DIR/.ssh/authorized_keys"
    echo "  $ACCOUNT kept: its authorized_keys holds other keys"
  else
    rm -f "$HOME_DIR/.ssh/authorized_keys.new"
    pkill -u "$ACCOUNT" >/dev/null 2>&1
    userdel -r "$ACCOUNT" >/dev/null 2>&1 && echo "  $ACCOUNT removed" || echo "  could not remove $ACCOUNT (userdel)"
  fi
fi

say "the scripts, the update rule and the logging baseline"
for f in $FILES; do rm -f "$f"; done
systemctl restart systemd-journald >/dev/null 2>&1
command -v augenrules >/dev/null && augenrules --load >/dev/null 2>&1
systemctl restart rsyslog >/dev/null 2>&1

# Read before the folders go: they hold site.yaml.
if [ -n "$NFS_LINE" ]; then
  say "the share's line in /etc/fstab"
  if [ "$DELETE_BACKUPS" -eq 1 ] && mountpoint -q "$MOUNT"; then
    say "deleting the backups under $ROOT"
    find "$ROOT" -mindepth 1 -delete 2>/dev/null || echo "  some files could not be deleted under $ROOT"
  fi
  umount "$MOUNT" >/dev/null 2>&1
  cp -a /etc/fstab "/etc/fstab.bak-$(date -u +%Y%m%dT%H%M%SZ)"
  awk -v m="$MOUNT" '!($2 == m && $3 ~ /^nfs/)' /etc/fstab > /etc/fstab.new && cat /etc/fstab.new > /etc/fstab && rm -f /etc/fstab.new
  rmdir "$MOUNT" 2>/dev/null
elif [ "$DELETE_BACKUPS" -eq 1 ] && [ -n "$ROOT" ] && mountpoint -q "$MOUNT"; then
  say "deleting the backups under $ROOT"
  find "$ROOT" -mindepth 1 -delete 2>/dev/null || echo "  some files could not be deleted under $ROOT"
fi

say "the agent's folders"
for d in $DIRS; do rm -rf "$d"; done

echo
echo "The Docker agent is off this host. Its backups are still in ${ROOT:-?}${NAS:+ on $NAS}, unless you deleted them."
echo "On the manager, delete the site ${SITE:-} there when you no longer need its history."
