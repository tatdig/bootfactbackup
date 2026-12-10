#!/bin/bash
# Move the manager container to a newer release, or to today's OS fixes
# (docs/DOCKER.md, "Update it"). Run the INSTALLED copy, never a new one - a
# changed download could change its own checks - as root on the Docker host:
#
#   mkdir /root/bootfact-new && tar xzf bootfact-0.2.2.tgz -C /root/bootfact-new --strip-components=1
#   sudo /opt/bootfact-docker/bootfact/deploy/container/upgrade.sh /root/bootfact-new [--check]
#   sudo /opt/bootfact-docker/bootfact/deploy/container/upgrade.sh --refresh
#   sudo /opt/bootfact-docker/bootfact/deploy/container/upgrade.sh --back
#
# A new release is taken only signed by a key pinned at install (and every file
# as signed). Then: a backup (backup.sh), the image built (with the OS packages
# as they are today), the database schema, the manager restarted on it, and a
# check that it runs that code and its web interface answers.
#
#   --refresh   the same release on today's OS packages, and the database's latest
#               11.4 image: what the weekly timer runs (bootfact-refresh.timer),
#               so the distribution's security fixes arrive without a release
#   --back      the image (and release) the manager ran before the last upgrade or
#               refresh; the database keeps rows written since (the schema only adds)
#   --check     say what it would do; change nothing
#   --unsigned  take an unsigned release (only on a manager installed unsigned)
set -euo pipefail
say()  { printf '==> %s\n' "$*"; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

HERE=$(cd "$(dirname "$0")" && pwd)
DIR=$(cd "$HERE/../../.." && pwd)
NEW=""
CHECK=0
BACK=0
REFRESH=0
UNSIGNED=0
while [ $# -gt 0 ]; do
  case "$1" in
    --check) CHECK=1; shift ;;
    --back) BACK=1; shift ;;
    --refresh) REFRESH=1; shift ;;
    --unsigned) UNSIGNED=1; shift ;;
    -h|--help) sed -n '2,23p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    -*) echo "unknown option: $1 (try --help)" >&2; exit 2 ;;
    *) NEW=$(cd "$1" && pwd); shift ;;
  esac
done
[ "$(id -u)" -eq 0 ] || die "run as root (sudo)"
[ -f "$DIR/compose.yaml" ] && [ -d "$DIR/bootfact" ] \
  || die "run the copy installed in the manager's folder ($DIR has no compose.yaml): /opt/bootfact-docker/bootfact/deploy/container/upgrade.sh"
compose() { docker compose --project-directory "$DIR" "$@"; }
env_value() { sed -n "s/^$1=//p" "$DIR/.env" | tail -1; }
set_env() {
  if grep -q "^$1=" "$DIR/.env"; then sed -i "s/^$1=.*/$1=$2/" "$DIR/.env"; else printf '%s=%s\n' "$1" "$2" >> "$DIR/.env"; fi
}
CURRENT=$(env_value BOOTFACT_VERSION)
CURRENT_IMAGE=$(env_value BOOTFACT_IMAGE); CURRENT_IMAGE=${CURRENT_IMAGE:-$CURRENT}
# The Operator Desktop, where add-desk.sh added one: its image is built with the
# manager's, so a new release or the weekly refresh reaches it too.
CURRENT_DESK_IMAGE=$(env_value BOOTFACT_DESK_IMAGE)
desk_image() {   # desk_image RELEASE VERSION: the desk's new tag, or nothing without a desk
  [ -n "$CURRENT_DESK_IMAGE" ] || return 0
  bash "$HERE/build-desk-image.sh" "$1" "$2"
}
PORT=$(env_value BOOTFACT_HTTPS_PORT); PORT=${PORT:-8443}
running_commit() {
  compose exec -T manager /opt/vmbackup-venv/bin/python -c \
    'from vmbackup import _build; print(_build.COMMIT)' 2>/dev/null | tr -d '\r'
}
wait_until_serving() {   # wait_until_serving VERSION
  local _ seen=""
  for _ in $(seq 1 "${BOOTFACT_WAIT_TRIES:-90}"); do
    seen=$(running_commit || true)
    if [ "${seen:0:12}" = "${1:0:12}" ] && \
       [ "$(curl -sk -o /dev/null -w '%{http_code}' "https://127.0.0.1:$PORT/")" = 303 ]; then
      return 0
    fi
    sleep 2
  done
  echo "  running ${seen:-nothing}, web interface: $(curl -sk -o /dev/null -w '%{http_code}' "https://127.0.0.1:$PORT/")" >&2
  return 1
}
# Tell someone: through the manager's own alerts (its e-mail or webhook), and
# into this host's log either way - the weekly refresh runs with nobody watching.
alert() {   # alert WHAT DETAIL
  logger -t bootfact-refresh -p user.err "$1: $2" 2>/dev/null || true
  compose exec -T manager /opt/vmbackup-venv/bin/vmbackup notify --alert "$1" --detail "$2" >/dev/null 2>&1 \
    || echo "  (the alert could not be sent through the manager: are its notifications set up?)" >&2
}
# What --back returns to: written before every switch.
remember() {   # remember RELEASE_CHANGED(0|1)
  printf 'version=%s\nimage=%s\ndesk_image=%s\nrelease_changed=%s\n' "$CURRENT" "$CURRENT_IMAGE" "$CURRENT_DESK_IMAGE" "$1" \
    > "$DIR/previous"
}

if [ "$BACK" -eq 1 ]; then
  [ -f "$DIR/previous" ] || die "there is nothing to go back to"
  PREVIOUS=$(sed -n 's/^version=//p' "$DIR/previous")
  PREVIOUS_IMAGE=$(sed -n 's/^image=//p' "$DIR/previous")
  CHANGED=$(sed -n 's/^release_changed=//p' "$DIR/previous")
  PREVIOUS_DESK_IMAGE=$(sed -n 's/^desk_image=//p' "$DIR/previous")
  docker image inspect "bootfact-manager:$PREVIOUS_IMAGE" >/dev/null 2>&1 || die "the image bootfact-manager:$PREVIOUS_IMAGE is gone"
  say "back to $PREVIOUS_IMAGE (from $CURRENT_IMAGE)"
  if [ "$CHANGED" = 1 ]; then
    [ -d "$DIR/bootfact.previous" ] || die "the previous release ($DIR/bootfact.previous) is gone"
    mv "$DIR/bootfact" "$DIR/bootfact.undone" && mv "$DIR/bootfact.previous" "$DIR/bootfact"
    [ -f "$DIR/compose.yaml.previous" ] && mv -f "$DIR/compose.yaml.previous" "$DIR/compose.yaml"
    [ -f "$DIR/compose.desk.yaml.previous" ] && mv -f "$DIR/compose.desk.yaml.previous" "$DIR/compose.desk.yaml"
  fi
  set_env BOOTFACT_VERSION "$PREVIOUS"
  set_env BOOTFACT_IMAGE "$PREVIOUS_IMAGE"
  if [ -n "$PREVIOUS_DESK_IMAGE" ] && docker image inspect "bootfact-desk:$PREVIOUS_DESK_IMAGE" >/dev/null 2>&1; then
    set_env BOOTFACT_DESK_IMAGE "$PREVIOUS_DESK_IMAGE"
  fi
  compose up -d
  wait_until_serving "$PREVIOUS" || die "the manager did not come back on $PREVIOUS_IMAGE: docker compose --project-directory $DIR logs manager"
  rm -rf "$DIR/bootfact.undone" "$DIR/previous"
  echo "The manager runs $PREVIOUS_IMAGE again."
  exit 0
fi

if [ "$REFRESH" -eq 1 ]; then
  [ -z "$NEW" ] || die "--refresh rebuilds the installed release; a new one is given without it"
  # shellcheck source=../source.sh
  . "$DIR/bootfact/deploy/source.sh"
  release_sums "$DIR/bootfact" || die "the installed release does not match its checksums: it was changed here"
  [ "$CHECK" -eq 0 ] || { echo "check only: would rebuild $CURRENT on today's OS packages and restart"; exit 0; }
  say "a backup first"
  bash "$HERE/backup.sh" --dir "$DIR" | tail -2
  say "the image, $CURRENT on today's OS packages (a few minutes)"
  if ! IMAGE=$(bash "$HERE/build-image.sh" "$DIR/bootfact" "$CURRENT"); then
    # The manager is untouched, but its OS fixes stop arriving: said, not left to a log.
    alert "the weekly refresh could not build the manager's image" \
      "The manager still runs $CURRENT_IMAGE, without this week's OS fixes. On the host: sudo $HERE/upgrade.sh --refresh shows why."
    die "the image did not build; nothing changed"
  fi
  if docker image inspect -f '{{.Id}}' "bootfact-manager:$IMAGE" | grep -qx "$(docker image inspect -f '{{.Id}}' "bootfact-manager:$CURRENT_IMAGE" 2>/dev/null)"; then
    docker rmi "bootfact-manager:$IMAGE" >/dev/null 2>&1 || true
    echo "Nothing new in the OS since $CURRENT_IMAGE."
  else
    remember 0; REMEMBERED=1
    set_env BOOTFACT_IMAGE "$IMAGE"
  fi
  if [ -n "$CURRENT_DESK_IMAGE" ]; then
    say "the Operator Desktop's image, on today's OS packages"
    if ! DESK_IMAGE=$(desk_image "$DIR/bootfact" "$CURRENT"); then
      alert "the weekly refresh could not build the Operator Desktop's image" \
        "The desk still runs $CURRENT_DESK_IMAGE, without this week's OS fixes. On the host: sudo $HERE/upgrade.sh --refresh shows why."
    elif docker image inspect -f '{{.Id}}' "bootfact-desk:$DESK_IMAGE" | grep -qx "$(docker image inspect -f '{{.Id}}' "bootfact-desk:$CURRENT_DESK_IMAGE" 2>/dev/null)"; then
      docker rmi "bootfact-desk:$DESK_IMAGE" >/dev/null 2>&1 || true
    else
      # A "previous" left by an earlier upgrade is not this refresh's: written
      # over, or --back would undo that upgrade and the cleanup below would
      # remove the desk image running until now.
      [ "${REMEMBERED:-0}" -eq 1 ] || remember 0
      set_env BOOTFACT_DESK_IMAGE "$DESK_IMAGE"
    fi
  fi
  say "the database's image (the latest 11.4)"
  compose pull -q db || echo "  (could not pull the database's image; it keeps the one it has)"
  compose up -d
  if ! wait_until_serving "$CURRENT"; then
    # Nobody is watching: go back at once, then say so.
    NEW_IMAGE=$(env_value BOOTFACT_IMAGE)
    if [ "$NEW_IMAGE" != "$CURRENT_IMAGE" ]; then
      say "the manager does not serve on $NEW_IMAGE: back to $CURRENT_IMAGE"
      set_env BOOTFACT_IMAGE "$CURRENT_IMAGE"
      rm -f "$DIR/previous"
      compose up -d
      if wait_until_serving "$CURRENT"; then
        alert "the weekly refresh failed and was undone" \
          "The manager did not serve on the image with this week's OS packages ($NEW_IMAGE), so it was put back on $CURRENT_IMAGE, which serves. That image is kept for a look: docker compose --project-directory $DIR logs manager. Until this is resolved the manager has no newer OS fixes."
        die "the refresh failed and was undone: the manager runs $CURRENT_IMAGE again"
      fi
    fi
    logger -t bootfact-refresh -p user.crit "the manager does not serve, on $CURRENT_IMAGE either" 2>/dev/null || true
    die "the manager does not serve, on $CURRENT_IMAGE either: docker compose --project-directory $DIR logs manager (the backup made before the refresh: $DIR/backups)"
  fi
  # Images two refreshes old are not needed for --back: removed, the running and previous kept.
  # No "previous" when nothing was new: the file is optional here (a failed sed
  # stopped a quiet Sunday's refresh with status 2, found on a real host).
  keep="$(env_value BOOTFACT_IMAGE) $(if [ -f "$DIR/previous" ]; then sed -n 's/^image=//p' "$DIR/previous"; fi)"
  for old in $(docker image ls --format '{{.Tag}}' bootfact-manager); do
    case " $keep " in *" $old "*) ;; *) docker rmi "bootfact-manager:$old" >/dev/null 2>&1 || true ;; esac
  done
  keep="$(env_value BOOTFACT_DESK_IMAGE) $(if [ -f "$DIR/previous" ]; then sed -n 's/^desk_image=//p' "$DIR/previous"; fi)"
  for old in $(docker image ls --format '{{.Tag}}' bootfact-desk); do
    case " $keep " in *" $old "*) ;; *) docker rmi "bootfact-desk:$old" >/dev/null 2>&1 || true ;; esac
  done
  echo "The manager runs $(env_value BOOTFACT_IMAGE)."
  exit 0
fi

[ -n "$NEW" ] || { sed -n '2,23p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }
# shellcheck source=../source.sh
. "$DIR/bootfact/deploy/source.sh"
say "the new release, checked by the installed one"
if [ -f "$DIR/release-signers" ]; then
  RELEASE_SIGNERS=$DIR/release-signers bash "$DIR/bootfact/deploy/verify-release.sh" "$NEW" | grep -v '^Next:' \
    || die "REFUSED: the new release is not one this manager takes (above)"
else
  release_sums "$NEW" strict || die "the new release's files do not match its checksums"
  rc=0; release_signature "$NEW" "$NEW/deploy/release-signers" >/dev/null || rc=$?
  [ "$rc" -eq 0 ] || [ "$UNSIGNED" -eq 1 ] || die "the new release is not signed (--unsigned on a manager installed from a development build)"
  echo "  this manager pins no release key (it was installed unsigned)"
fi
COMMIT=$(sed -n "s/^COMMIT = '\([0-9a-f]\{40\}\)'\$/\1/p" "$NEW/backend/vmbackup/_build.py")
[ -n "$COMMIT" ] || die "the new release does not say which commit it is"
VERSION=${COMMIT:0:12}
[ "$VERSION" != "$CURRENT" ] || { echo "The manager runs $VERSION already (for today's OS fixes: --refresh)."; exit 0; }
echo "  from $CURRENT to $VERSION"
if [ "$CHECK" -eq 1 ]; then
  echo "check only: nothing changed. Without --check: a backup, the image built, the schema applied, the manager restarted."
  exit 0
fi

say "a backup first"
bash "$HERE/backup.sh" --dir "$DIR" | tail -2

say "the new image (a few minutes)"
rm -rf "$DIR/bootfact.new"
cp -a "$NEW" "$DIR/bootfact.new"
IMAGE=$(bash "$HERE/build-image.sh" "$DIR/bootfact.new" "$VERSION") \
  || die "the new image did not build; nothing changed"
DESK_IMAGE=$(desk_image "$DIR/bootfact.new" "$VERSION") \
  || die "the Operator Desktop's new image did not build; nothing changed"

say "the database schema"
compose exec -T db sh -c 'mariadb -uroot -p"$(cat /run/secrets/db-root.pass)" vmbackup' < "$DIR/bootfact.new/deploy/sql/schema.sql" \
  || die "the schema did not apply; the manager still runs $CURRENT"

say "restarting on $VERSION"
rm -rf "$DIR/bootfact.previous"
mv "$DIR/bootfact" "$DIR/bootfact.previous" && mv "$DIR/bootfact.new" "$DIR/bootfact"
remember 1
cp -a "$DIR/compose.yaml" "$DIR/compose.yaml.previous"
install -m 0644 "$DIR/bootfact/deploy/container/compose.yaml" "$DIR/compose.yaml"
if [ -n "$DESK_IMAGE" ]; then
  cp -a "$DIR/compose.desk.yaml" "$DIR/compose.desk.yaml.previous"
  install -m 0644 "$DIR/bootfact/deploy/container/compose.desk.yaml" "$DIR/compose.desk.yaml"
  set_env BOOTFACT_DESK_IMAGE "$DESK_IMAGE"
fi
set_env BOOTFACT_VERSION "$VERSION"
set_env BOOTFACT_IMAGE "$IMAGE"
compose up -d
if ! wait_until_serving "$COMMIT"; then
  echo "The manager does not serve $VERSION. Back to $CURRENT with:" >&2
  echo "  sudo $DIR/bootfact.previous/deploy/container/upgrade.sh --back" >&2
  exit 1
fi
# Its keys, if it changes them, only now that it runs: checked above by the old pin.
if [ -f "$DIR/release-signers" ]; then
  release_repin "$DIR/bootfact/deploy/release-signers" "$DIR/release-signers" \
    || echo "WARNING: could not pin the new release's keys in $DIR/release-signers; the old ones stay" >&2
fi
cat <<EOF

The manager runs $VERSION (from $CURRENT; back with: sudo $DIR/bootfact/deploy/container/upgrade.sh --back).
Now the agents, over the signed channel:

  sudo docker compose --project-directory $DIR exec manager /opt/bootfact/deploy/update-agents.sh

EOF
