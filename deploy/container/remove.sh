#!/bin/bash
# Take the manager container off this Docker host (docs/DOCKER.md, "Remove it"),
# as root. A last backup is made first, to /root, unless --no-backup; the
# manager's data (its Docker volumes, the passwords in DIR) is kept unless
# --delete-data says otherwise, and then only after you type "delete".
#
#   sudo /opt/bootfact-docker/bootfact/deploy/container/remove.sh [--check] [--delete-data] [--no-backup]
#
#   --check        list what would be removed, and change nothing
#   --delete-data  also the volumes (settings, keys, accounts, history) and DIR
#   --no-backup    no last backup first
#
# Removed always: the containers and the weekly refresh (its systemd timer, or
# its cron line). Kept unless --delete-data: the volumes bootfact_config,
# _state, _logs and _db, DIR with the passwords, and the manager's images, so
# `docker compose --project-directory DIR up -d` brings it back as it was. The agents and
# their backups are not touched: take a Docker agent off with remove-agent.sh.
set -uo pipefail
say()  { printf '==> %s\n' "$*"; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

HERE=$(cd "$(dirname "$0")" && pwd)
DIR=$(cd "$HERE/../../.." && pwd)
CHECK=0
DELETE_DATA=0
BACKUP=1
while [ $# -gt 0 ]; do
  case "$1" in
    --check) CHECK=1; shift ;;
    --delete-data) DELETE_DATA=1; shift ;;
    --no-backup) BACKUP=0; shift ;;
    --dir) DIR=${2%/}; shift 2 ;;
    -h|--help) sed -n '2,18p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $1 (try --help)" >&2; exit 2 ;;
  esac
done
[ "$CHECK" -eq 1 ] || [ "$(id -u)" -eq 0 ] || die "run as root (sudo), or --check to see what would go"
[ -f "$DIR/compose.yaml" ] || die "no manager installed in $DIR (or --dir)"
compose() { docker compose --project-directory "$DIR" "$@"; }
PROJECT=$(sed -n 's/^name: *//p' "$DIR/compose.yaml" | head -1); PROJECT=${PROJECT:-bootfact}

echo "The Bootfact manager in $DIR (Compose project $PROJECT)."
echo "Would remove: its containers and the weekly refresh."
[ "$BACKUP" -eq 1 ] && echo "First: a last backup, to /root (backup.sh)."
if [ "$DELETE_DATA" -eq 1 ]; then
  echo "And its DATA: the volumes ${PROJECT}_config, _state, _logs, _db (and the Operator Desktop's, ${PROJECT}_desk-*, where there is one), $DIR, and its images - settings, keys, accounts, history."
else
  echo "Kept: the volumes ${PROJECT}_config, _state, _logs, _db, $DIR and its images (--delete-data to remove them too)."
fi
echo "Not touched: the agents and their backups."
[ "$CHECK" -eq 0 ] || { echo "check only: nothing changed."; exit 0; }

if [ "$DELETE_DATA" -eq 1 ]; then
  printf 'Type "delete" to remove the manager'"'"'s data for good: '
  read -r answer
  [ "$answer" = delete ] || die "not confirmed: nothing removed"
fi
if [ "$BACKUP" -eq 1 ]; then
  say "a last backup"
  bash "$HERE/backup.sh" --dir "$DIR" --to /root | tail -2 \
    || die "the last backup failed: nothing removed (--no-backup to go on without one)"
fi

say "the weekly refresh"
if [ -f /etc/systemd/system/bootfact-refresh.timer ]; then
  systemctl disable --now bootfact-refresh.timer >/dev/null 2>&1
  rm -f /etc/systemd/system/bootfact-refresh.timer /etc/systemd/system/bootfact-refresh.service
  systemctl daemon-reload
fi
rm -f /etc/cron.d/bootfact-refresh
if command -v crontab >/dev/null && crontab -l 2>/dev/null | grep -q '# bootfact-refresh'; then
  crontab -l 2>/dev/null | grep -v '# bootfact-refresh' | crontab -
fi

say "the containers"
if [ "$DELETE_DATA" -eq 1 ]; then
  compose down --volumes || die "docker compose down failed"
else
  compose down || die "docker compose down failed"
fi

if [ "$DELETE_DATA" -eq 1 ]; then
  say "the images, and $DIR"
  for tag in $(docker image ls --format '{{.Tag}}' bootfact-manager); do
    docker rmi "bootfact-manager:$tag" >/dev/null 2>&1
  done
  rm -rf "$DIR"
  echo
  echo "The manager and its data are gone."
  [ "$BACKUP" -eq 1 ] && echo "The last backup is in /root (restore.sh puts it back, here or on another host)."
else
  echo
  echo "The manager is stopped and removed; its data and image are kept. Back with:"
  echo "  sudo docker compose --project-directory $DIR up -d"
fi
