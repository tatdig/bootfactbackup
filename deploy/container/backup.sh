#!/bin/bash
# Copy everything the manager container keeps into one file (docs/DOCKER.md,
# "Back up the manager"), as root on its Docker host, while it runs:
#
#   sudo /opt/bootfact-docker/bootfact/deploy/container/backup.sh [--to FOLDER] [--dir DIR] [--no-image]
#
# The file holds: the config volume (settings, the keys to the agents, the
# certificate), the state volume (job history - copied with SQLite's own backup,
# so a write in progress cannot tear it - the agents' journals, known_hosts), the
# database as a dump (accounts, sessions, the audit log), and DIR's own files
# (.env, compose.yaml, the database passwords, the pinned release keys). Not the
# release itself: restore.sh is run from one. The logs volume is left out.
# And the manager's image (about 200 MB compressed), so a restore starts from it
# rather than rebuilding - which needs the OS's package mirrors, on the day of the
# disaster (one stalled a restore for ten minutes on the first real host).
# --no-image leaves it out.
#
# It holds the manager's private keys and passwords: it is written root-only,
# and belongs somewhere as safe as the manager itself - on another machine.
# restore.sh puts it back, on this host or another one.
set -euo pipefail
say()  { printf '==> %s\n' "$*"; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

DIR=/opt/bootfact-docker
TO=""
WITH_IMAGE=1
while [ $# -gt 0 ]; do
  case "$1" in
    --to) TO=${2%/}; shift 2 ;;
    --dir) DIR=${2%/}; shift 2 ;;
    --no-image) WITH_IMAGE=0; shift ;;
    -h|--help) sed -n '2,21p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $1 (try --help)" >&2; exit 2 ;;
  esac
done
[ "$(id -u)" -eq 0 ] || die "run as root (sudo)"
[ -f "$DIR/compose.yaml" ] || die "no manager installed in $DIR (or --dir)"
TO=${TO:-$DIR/backups}
compose() { docker compose --project-directory "$DIR" "$@"; }
running=$(compose ps --status running --services 2>/dev/null || true)
grep -qx manager <<<"$running" && grep -qx db <<<"$running" \
  || die "the manager and its database must be running (docker compose --project-directory $DIR up -d)"
VERSION=$(sed -n 's/^BOOTFACT_VERSION=//p' "$DIR/.env" | tail -1)
IMAGE=$(sed -n 's/^BOOTFACT_IMAGE=//p' "$DIR/.env" | tail -1); IMAGE=${IMAGE:-$VERSION}
PROJECT=$(compose config --format json 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin)["name"])' 2>/dev/null || echo bootfact)
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
install -d -m 0700 "$TO"
WORK=$(mktemp -d "$TO/.backup-XXXXXX")
trap 'rm -rf "$WORK"' EXIT

say "the job history, through SQLite's backup"
compose exec -T manager /opt/vmbackup-venv/bin/python -c '
import sqlite3
src = sqlite3.connect("/var/lib/vmbackup/vmbackup.db")
dst = sqlite3.connect("/var/lib/vmbackup/vmbackup.db.backup")
with dst:
    src.backup(dst)
dst.close(); src.close()' || die "could not copy the job history"

say "the database (accounts, sessions, the audit log)"
compose exec -T db sh -c 'mariadb-dump -uroot -p"$(cat /run/secrets/db-root.pass)" --single-transaction --routines --databases vmbackup' \
  > "$WORK/db.sql" || die "the database dump failed"
grep -q "CREATE TABLE \`users\`" "$WORK/db.sql" || die "the database dump has no users table"

say "the config and state volumes"
docker run --rm --entrypoint tar \
  -v "${PROJECT}_config:/v/config:ro" -v "${PROJECT}_state:/v/state:ro" -v "$WORK:/out" \
  "bootfact-manager:$IMAGE" \
  czf /out/volumes.tgz -C /v --exclude=state/vmbackup.db --exclude=state/vmbackup.db-wal \
      --exclude=state/vmbackup.db-shm config state \
  || die "could not copy the volumes"
compose exec -T manager rm -f /var/lib/vmbackup/vmbackup.db.backup

say "$DIR's own files"
own=(./.env ./compose.yaml ./secrets)
[ -f "$DIR/release-signers" ] && own+=(./release-signers)
[ -f "$DIR/compose.desk.yaml" ] && own+=(./compose.desk.yaml ./desk)
tar czf "$WORK/project.tgz" -C "$DIR" --exclude=./bootfact --exclude=./bootfact.previous \
  --exclude=./backups "${own[@]}"

PARTS="BACKUP-INFO db.sql volumes.tgz project.tgz"
# The Operator Desktop's own volumes, where there is one: its SSH host keys above all
# (the manager pinned them; a desk with new ones is refused), its tunnel keys and its
# scan verdicts. Not its scratch, its unpacked copies or its signatures: remade.
DESK_IMAGE=$(sed -n 's/^BOOTFACT_DESK_IMAGE=//p' "$DIR/.env" | tail -1)
if [ -n "$DESK_IMAGE" ] && docker volume inspect "${PROJECT}_desk-ssh" >/dev/null 2>&1; then
  say "the Operator Desktop's keys and verdicts"
  docker run --rm --entrypoint tar -v "${PROJECT}_desk-ssh:/v/ssh:ro" -v "${PROJECT}_desk-access:/v/access:ro" \
    -v "${PROJECT}_desk-scans:/v/scans:ro" -v "$WORK:/out" "bootfact-desk:$DESK_IMAGE" czf /out/desk-volumes.tgz -C /v ssh access scans \
    || die "could not copy the desk's volumes"
  PARTS="$PARTS desk-volumes.tgz"
fi
if [ "$WITH_IMAGE" -eq 1 ]; then
  say "the manager's image (bootfact-manager:$IMAGE)"
  if docker save "bootfact-manager:$IMAGE" | gzip -1 > "$WORK/image.tar.gz"; then
    PARTS="$PARTS image.tar.gz"
  else
    rm -f "$WORK/image.tar.gz"
    echo "  (the image could not be saved: a restore will rebuild it)"
  fi
fi
printf 'Bootfact manager backup\nversion=%s\nimage=%s\nmade=%s\nproject=%s\n' "$VERSION" "$IMAGE" "$STAMP" "$PROJECT" > "$WORK/BACKUP-INFO"
# shellcheck disable=SC2086 # a list of file names
(cd "$WORK" && sha256sum $PARTS > SHA256SUMS)
OUT=$TO/bootfact-manager-$STAMP.tar
# shellcheck disable=SC2086
( umask 077; tar cf "$OUT" -C "$WORK" SHA256SUMS $PARTS )
# In the default folder, the newest four are kept (a weekly refresh makes one each
# time); a folder given with --to is left as it is.
if [ "$TO" = "$DIR/backups" ]; then
  ls -1t "$TO"/bootfact-manager-*.tar 2>/dev/null | tail -n +5 | xargs -r rm -f --
fi
echo
echo "$OUT ($(du -h "$OUT" | cut -f1)), root-only: it holds the manager's keys and passwords."
echo "Copy it to another machine; restore.sh puts it back (docs/DOCKER.md)."
