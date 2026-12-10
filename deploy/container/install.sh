#!/bin/bash
# Install the Bootfact manager on a Docker host (docs/DOCKER.md), from the
# unpacked release bundle, as root:
#
#   tar xzf bootfact-0.2.2.tgz
#   sudo ./bootfact/deploy/container/install.sh [--dir /opt/bootfact-docker]
#        [--port 8443] [--timezone ZONE] [--hostname NAME] [--unsigned]
#
# It checks the release (its sums and its signature, and shows the key that
# signed it), copies it to DIR/bootfact, writes DIR/compose.yaml, the two
# database passwords (DIR/secrets) and DIR/.env, builds the manager's image from
# the release, starts the manager and its database, and prints the address and
# the first administrator's password. Everything the manager keeps is on Docker
# volumes (bootfact_config, _state, _logs, _db); DIR holds how to run it.
#
#   --dir       where it is kept (default /opt/bootfact-docker)
#   --port      the HTTPS port on this host (default 8443)
#   --timezone  the manager's time zone (default this host's)
#   --hostname  the name in its certificate (default this host's name)
#   --unsigned  install a release that is not signed (a development build)
#   --no-auto-refresh   no weekly refresh (see below)
#
# The image's OS packages are the distribution's as of the day it is built, and
# Docker would keep them: a weekly timer (bootfact-refresh.timer, Sundays at
# 12:00 this host's time) rebuilds it on that day's packages and restarts the
# manager - upgrade.sh --refresh, a backup first, --back to undo. A host without
# systemd gets the same from cron (/etc/cron.d/bootfact-refresh, else root's
# crontab), logged to /var/log/bootfact-refresh.log.
#
# Run once. A newer release is installed with upgrade.sh, from the release
# installed here. Exit status: 0 done, 1 a check or a step failed, 2 usage.
set -euo pipefail
say()  { printf '==> %s\n' "$*"; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

DIR=/opt/bootfact-docker
PORT=8443
TZONE=$(timedatectl show -p Timezone --value 2>/dev/null || cat /etc/timezone 2>/dev/null || echo UTC)
NAME=$(hostname -f 2>/dev/null || hostname)
UNSIGNED=0
AUTO_REFRESH=1
while [ $# -gt 0 ]; do
  case "$1" in
    --dir) DIR=${2%/}; shift 2 ;;
    --port) PORT=$2; shift 2 ;;
    --timezone) TZONE=$2; shift 2 ;;
    --hostname) NAME=$2; shift 2 ;;
    --unsigned) UNSIGNED=1; shift ;;
    --no-auto-refresh) AUTO_REFRESH=0; shift ;;
    -h|--help) sed -n '2,30p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $1 (try --help)" >&2; exit 2 ;;
  esac
done
[[ $PORT =~ ^[0-9]+$ ]] || { echo "--port must be a number" >&2; exit 2; }
[ "$(id -u)" -eq 0 ] || die "run as root (sudo)"
RELEASE=$(cd "$(dirname "$0")/../.." && pwd)
# shellcheck source=../source.sh
. "$RELEASE/deploy/source.sh"

say "checks"
command -v docker >/dev/null || die "docker is not installed here"
docker info >/dev/null 2>&1 || die "the Docker daemon cannot be reached as root"
docker compose version >/dev/null 2>&1 || die "Docker Compose v2 is missing (the docker-compose-plugin package: 'docker compose', not 'docker-compose')"
[ ! -e "$DIR/compose.yaml" ] || die "$DIR already holds an installed manager: a newer release is installed with $DIR/bootfact/deploy/container/upgrade.sh"
if command -v ss >/dev/null && ss -Hltn "sport = :$PORT" | grep -q .; then
  die "port $PORT is in use on this host: choose another with --port"
fi

say "the release"
release_sums "$RELEASE" strict || die "the release's files do not match its checksums: download it again"
signed=0
said=$(release_signature "$RELEASE" "$RELEASE/deploy/release-signers") || signed=$?
case $signed in
  0) echo "  ${said:-signed}"
     echo "  compare that key with the one on https://www.bootfact.org/: if it differs, stop here" ;;
  2) [ "$UNSIGNED" -eq 1 ] || die "the release is not signed: a development build (add --unsigned to install it anyway)"
     echo "  NOT SIGNED: a development build (--unsigned)" ;;
  *) die "the release's signature does not match its files: download it again" ;;
esac
COMMIT=$(sed -n "s/^COMMIT = '\([0-9a-f]\{40\}\)'\$/\1/p" "$RELEASE/backend/vmbackup/_build.py")
[ -n "$COMMIT" ] || die "the release does not say which commit it is"
VERSION=${COMMIT:0:12}

say "$DIR"
install -d -m 0755 "$DIR"
if [ "$RELEASE" != "$DIR/bootfact" ]; then
  rm -rf "$DIR/bootfact.new"
  cp -a "$RELEASE" "$DIR/bootfact.new"
  rm -rf "$DIR/bootfact"
  mv "$DIR/bootfact.new" "$DIR/bootfact"
fi
# A signed release pins the project's keys here: upgrade.sh takes later releases
# only signed by one of them. An unsigned install pins nothing.
[ "$signed" -eq 0 ] && install -m 0444 "$DIR/bootfact/deploy/release-signers" "$DIR/release-signers"
install -m 0644 "$DIR/bootfact/deploy/container/compose.yaml" "$DIR/compose.yaml"
# Readable files in a root-only folder: the database container reads them as its
# own user, through a mount of the file itself; nobody else on this host can.
install -d -m 0700 "$DIR/secrets"
for secret in db-root.pass web-db.pass; do
  [ -s "$DIR/secrets/$secret" ] || openssl rand -hex 24 > "$DIR/secrets/$secret"
  chmod 0644 "$DIR/secrets/$secret"
done
cat > "$DIR/.env" <<ENV
# Written by install.sh; docker compose reads it from this folder.
BOOTFACT_VERSION=$VERSION
BOOTFACT_IMAGE=$VERSION
BOOTFACT_HTTPS_PORT=$PORT
BOOTFACT_HOSTNAME=$NAME
TZ=$TZONE
ENV

say "the manager's image, from the release (a few minutes)"
IMAGE=$(bash "$DIR/bootfact/deploy/container/build-image.sh" "$DIR/bootfact" "$VERSION") || die "the image did not build"
sed -i "s/^BOOTFACT_IMAGE=.*/BOOTFACT_IMAGE=$IMAGE/" "$DIR/.env"

say "starting it"
docker compose --project-directory "$DIR" up -d \
  || die "docker compose up failed (above). To start over: sudo $DIR/bootfact/deploy/container/remove.sh --delete-data --no-backup, then this again"
password=""
for _ in $(seq 1 90); do
  password=$(docker compose --project-directory "$DIR" exec -T manager cat /etc/vmbackup/first-admin.password 2>/dev/null || true)
  [ -n "$password" ] && break
  sleep 2
done
[ -n "$password" ] || die "the manager did not finish its first start: docker compose --project-directory $DIR logs manager"

# The address other machines reach this host by (the route out), for when its name
# does not resolve on them - as on the first real install.
ADDRESS=$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -1)

REFRESH_CMD="$DIR/bootfact/deploy/container/upgrade.sh --refresh"
REFRESH_BY=""
if [ "$AUTO_REFRESH" -eq 1 ] && command -v systemctl >/dev/null && [ -d /run/systemd/system ]; then
  say "the weekly refresh: today's OS fixes, Sundays at 12:00 (a systemd timer)"
  cat > /etc/systemd/system/bootfact-refresh.service <<UNIT
[Unit]
Description=Bootfact manager: rebuild on today's OS packages (upgrade.sh --refresh)
After=docker.service
Requires=docker.service

[Service]
Type=oneshot
ExecStart=$REFRESH_CMD
UNIT
  cat > /etc/systemd/system/bootfact-refresh.timer <<'UNIT'
[Unit]
Description=Bootfact manager: weekly refresh of its OS packages

[Timer]
OnCalendar=Sun *-*-* 12:00:00
RandomizedDelaySec=30min
Persistent=true

[Install]
WantedBy=timers.target
UNIT
  if systemctl daemon-reload && systemctl enable --now bootfact-refresh.timer >/dev/null 2>&1; then
    REFRESH_BY="bootfact-refresh.timer"
  else
    rm -f /etc/systemd/system/bootfact-refresh.service /etc/systemd/system/bootfact-refresh.timer
    echo "  (the timer could not be enabled: cron instead)"
  fi
fi
# No systemd (some NAS systems, minimal hosts): cron, the same week and hour.
if [ "$AUTO_REFRESH" -eq 1 ] && [ -z "$REFRESH_BY" ]; then
  line="0 12 * * 0"
  log=/var/log/bootfact-refresh.log
  if [ -d /etc/cron.d ]; then
    printf '# Bootfact manager: weekly refresh of its OS packages (install.sh)\nSHELL=/bin/bash\nPATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n%s root %s >> %s 2>&1\n' \
      "$line" "$REFRESH_CMD" "$log" > /etc/cron.d/bootfact-refresh
    chmod 0644 /etc/cron.d/bootfact-refresh
    REFRESH_BY="/etc/cron.d/bootfact-refresh"
  elif command -v crontab >/dev/null; then
    { crontab -l 2>/dev/null | grep -v 'bootfact-refresh\|deploy/container/upgrade.sh --refresh' || true
      printf '%s PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin %s >> %s 2>&1 # bootfact-refresh\n' "$line" "$REFRESH_CMD" "$log"
    } | crontab - && REFRESH_BY="root's crontab"
  fi
  if [ -n "$REFRESH_BY" ]; then
    say "the weekly refresh: today's OS fixes, Sundays at 12:00 ($REFRESH_BY)"
    # A cron daemon that is not running runs nothing: said, not assumed.
    pgrep -x 'crond|cron|busybox' >/dev/null 2>&1 || echo "  (no cron daemon seems to run here: start it, or run upgrade.sh --refresh now and then)"
  else
    echo "  (neither systemd nor cron here: run $REFRESH_CMD now and then, for the OS's security fixes)"
  fi
fi

cat <<EOF

The Bootfact manager is running ($VERSION).

  address        https://$NAME:$PORT/   (a self-signed certificate: your browser asks once)
${ADDRESS:+                 https://$ADDRESS:$PORT/  if that name does not resolve where you are
}  administrator  admin
  password       $password
                 (also in the manager: delete it there once you have signed in -
                  docker compose --project-directory $DIR exec manager rm /etc/vmbackup/first-admin.password)

Know this: with only one Docker host, the manager, the agent and possibly the
backups all live on this machine, and losing it could lose everything. Put the
backups on another machine or a NAS (add-site.sh --nas), keep a copy offsite, and
copy the bootfact_config, _state and _db volumes elsewhere (docs/DOCKER.md).

Next, the Docker agent on this host, so the manager has something to back up:

  sudo $DIR/bootfact/deploy/docker/add-site.sh --here SITE-NAME

EOF
