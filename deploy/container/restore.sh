#!/bin/bash
# Put a manager back from a backup.sh file (docs/DOCKER.md, "Back up the
# manager"): on a new Docker host after losing the old one, or on the same host.
# From an unpacked release (the backup's version or a newer one), as root:
#
#   tar xzf bootfact-0.2.2.tgz
#   sudo ./bootfact/deploy/container/restore.sh bootfact-manager-<when>.tar [--dir DIR] [--unsigned]
#
# It checks the release as install.sh does (against the keys the backup pinned,
# when it pinned any; a release that changed them since is pinned instead, so an
# older backup does not bring back retired keys), refuses a DIR that holds a manager, then puts back DIR's
# files, the config and state volumes and the database, builds the image and
# starts it. Sign in with the accounts the backup had. The agents keep working:
# the manager has its old keys, and their keys still take it from the same
# Compose address. An agent on this host, if the host is new, is added again
# with add-site.sh, under the same site name.
set -euo pipefail
say()  { printf '==> %s\n' "$*"; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

FILE=""
DIR=/opt/bootfact-docker
UNSIGNED=0
while [ $# -gt 0 ]; do
  case "$1" in
    --dir) DIR=${2%/}; shift 2 ;;
    --unsigned) UNSIGNED=1; shift ;;
    -h|--help) sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    -*) echo "unknown option: $1 (try --help)" >&2; exit 2 ;;
    *) FILE=$1; shift ;;
  esac
done
[ -f "$FILE" ] || { echo "name the backup file (made by backup.sh)" >&2; exit 2; }
[ "$(id -u)" -eq 0 ] || die "run as root (sudo)"
RELEASE=$(cd "$(dirname "$0")/../.." && pwd)
# shellcheck source=../source.sh
. "$RELEASE/deploy/source.sh"
command -v docker >/dev/null && docker compose version >/dev/null 2>&1 || die "Docker and Docker Compose v2 are needed"
[ ! -e "$DIR/compose.yaml" ] || die "$DIR already holds a manager: restore into an empty --dir, or remove that one first"

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
say "the backup"
tar xf "$FILE" -C "$WORK" || die "$FILE is not a backup.sh file"
(cd "$WORK" && sha256sum --quiet -c SHA256SUMS) || die "the backup does not match its own checksums: it is damaged"
grep -q '^Bootfact manager backup$' "$WORK/BACKUP-INFO" || die "$FILE is not a backup.sh file"
sed -n 's/^\(version\|made\)=/  \1 /p' "$WORK/BACKUP-INFO"
mkdir "$WORK/project" && tar xzf "$WORK/project.tgz" -C "$WORK/project"

say "the release"
release_sums "$RELEASE" strict || die "the release's files do not match its checksums: download it again"
pinned=$WORK/project/release-signers
if [ -f "$pinned" ]; then
  if ! release_signature "$RELEASE" "$pinned" >/dev/null; then
    if release_keys_change "$RELEASE/deploy/release-signers" "$pinned" \
       && release_signature "$RELEASE" "$RELEASE/deploy/release-signers" >/dev/null; then
      die "the release is signed by keys this backup never pinned. If the project changed its keys after the backup was made, restore with a release the backup's keys signed (its own version, or the release that changed the keys), then upgrade; if not, this is not a release of this project"
    fi
    die "the release is not signed by a key this manager pinned: it is not a release of this project, or it was changed"
  fi
  echo "  signed by a key the manager pinned"
else
  rc=0; release_signature "$RELEASE" "$RELEASE/deploy/release-signers" >/dev/null || rc=$?
  [ "$rc" -eq 0 ] || [ "$UNSIGNED" -eq 1 ] || die "the release is not signed, and the backup pinned no keys (add --unsigned for a development build)"
fi
COMMIT=$(sed -n "s/^COMMIT = '\([0-9a-f]\{40\}\)'\$/\1/p" "$RELEASE/backend/vmbackup/_build.py")
[ -n "$COMMIT" ] || die "the release does not say which commit it is"
VERSION=${COMMIT:0:12}

say "$DIR"
install -d -m 0755 "$DIR"
cp -a "$WORK/project/." "$DIR/"
# The keys as this release names them, when they changed since the backup: a backup
# made before a key change brought back the retired keys (the rotation drill, 2026-11-13).
if [ -f "$pinned" ]; then
  release_repin "$RELEASE/deploy/release-signers" "$DIR/release-signers" | sed 's/^/  /' \
    || die "could not pin the release's keys in $DIR/release-signers"
fi
chmod 0700 "$DIR/secrets"; chmod 0644 "$DIR/secrets/"*.pass
[ "$RELEASE" = "$DIR/bootfact" ] || { rm -rf "$DIR/bootfact"; cp -a "$RELEASE" "$DIR/bootfact"; }
sed -i "s/^BOOTFACT_VERSION=.*/BOOTFACT_VERSION=$VERSION/" "$DIR/.env"
sed -i "/^BOOTFACT_IMAGE=/d" "$DIR/.env"
# The Operator Desktop, when the backup had one: its image is built anew, and its
# COMPOSE_FILE names this folder (absolute paths).
HAD_DESK=$(sed -n 's/^BOOTFACT_DESK_IMAGE=//p' "$DIR/.env" | tail -1)
sed -i "/^BOOTFACT_DESK_IMAGE=/d" "$DIR/.env"
if [ -n "$HAD_DESK" ]; then
  sed -i "s|^COMPOSE_FILE=.*|COMPOSE_FILE=$DIR/compose.yaml:$DIR/compose.desk.yaml|" "$DIR/.env"
fi
compose() { docker compose --project-directory "$DIR" "$@"; }
PROJECT=$(sed -n 's/^project=//p' "$WORK/BACKUP-INFO")
for volume in config state; do
  if docker volume inspect "${PROJECT}_$volume" >/dev/null 2>&1; then
    die "the volume ${PROJECT}_$volume exists already: a manager was here - remove it (docker volume rm) only if it is not needed"
  fi
done

say "the manager's image"
# The backup's own image when it carries one for this very release: no rebuild,
# so no package mirror is needed today. Otherwise (a newer release, an older
# backup, a load that fails) the image is built.
IMAGE=""
SAVED=$(sed -n 's/^image=//p' "$WORK/BACKUP-INFO")
if [ -f "$WORK/image.tar.gz" ] && [ "$(sed -n 's/^version=//p' "$WORK/BACKUP-INFO")" = "$VERSION" ] && [ -n "$SAVED" ]; then
  if gunzip -c "$WORK/image.tar.gz" | docker load -q >/dev/null && docker image inspect "bootfact-manager:$SAVED" >/dev/null 2>&1; then
    IMAGE=$SAVED
    echo "  the backup's own image: bootfact-manager:$IMAGE (no rebuild)"
  else
    echo "  the backup's image did not load: building instead"
  fi
fi
if [ -z "$IMAGE" ]; then
  IMAGE=$(bash "$DIR/bootfact/deploy/container/build-image.sh" "$DIR/bootfact" "$VERSION") || die "the image did not build"
fi
printf 'BOOTFACT_IMAGE=%s\n' "$IMAGE" >> "$DIR/.env"
if [ -n "$HAD_DESK" ]; then
  say "the Operator Desktop's image"
  DESK_IMAGE=$(bash "$DIR/bootfact/deploy/container/build-desk-image.sh" "$DIR/bootfact" "$VERSION") \
    || die "the desk's image did not build"
  printf 'BOOTFACT_DESK_IMAGE=%s\n' "$DESK_IMAGE" >> "$DIR/.env"
fi

say "the volumes"
compose create >/dev/null 2>&1 || die "docker compose create failed"
docker run --rm --entrypoint sh -v "${PROJECT}_config:/v/config" -v "${PROJECT}_state:/v/state" -v "$WORK:/in:ro" \
  "bootfact-manager:$IMAGE" -c 'tar xzf /in/volumes.tgz -C /v && mv /v/state/vmbackup.db.backup /v/state/vmbackup.db' \
  || die "could not put the volumes back"
if [ -n "$HAD_DESK" ] && [ -f "$WORK/desk-volumes.tgz" ]; then
  # Its SSH host keys back, so the manager still knows the desk it pinned.
  docker run --rm --entrypoint sh -v "${PROJECT}_desk-ssh:/v/ssh" -v "${PROJECT}_desk-access:/v/access" \
    -v "${PROJECT}_desk-scans:/v/scans" -v "$WORK:/in:ro" "bootfact-desk:$DESK_IMAGE" -c 'tar xzf /in/desk-volumes.tgz -C /v' \
    || die "could not put the desk's volumes back"
fi

say "the database"
compose up -d db
for _ in $(seq 1 60); do
  compose exec -T db healthcheck.sh --connect --innodb_initialized >/dev/null 2>&1 && break
  sleep 2
done
compose exec -T db sh -c 'mariadb -uroot -p"$(cat /run/secrets/db-root.pass)"' < "$WORK/db.sql" \
  || die "could not load the database"

say "starting the manager"
compose up -d
for _ in $(seq 1 90); do
  compose exec -T manager /opt/vmbackup-venv/bin/vmbackup sites >/dev/null 2>&1 && break
  sleep 2
done
echo
echo "The manager is back ($VERSION, from the backup made $(sed -n 's/^made=//p' "$WORK/BACKUP-INFO"))."
echo "Sign in with the accounts it had. An agent on a new host: add-site.sh --here, under its old name."
