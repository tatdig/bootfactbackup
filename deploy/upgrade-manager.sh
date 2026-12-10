#!/bin/bash
# Upgrade the manager from this checkout, or from the unpacked release this script
# is in, in one command (docs/ADMIN-GUIDE.md).
#
#   deploy/upgrade-manager.sh            back up, install backend and frontend, restart, check,
#                                        then update the agents and desks (update-agents.sh)
#   deploy/upgrade-manager.sh --check    say what it would do and check the preconditions; change nothing
#   deploy/upgrade-manager.sh --manager-only   the manager alone; the agents and desks wait
#   deploy/upgrade-manager.sh --backend-only | --frontend-only   (the manager alone too)
#   A release has no git history: unpack the newer one beside the installed one and
#   run it through the installed release's check, which runs this script once the
#   release passed (a manager that pins release keys takes no other way):
#     /opt/vmbackup/release-check/verify-release.sh /root/bootfact-new --upgrade [--check]
#
# Replaces the commands that were pasted by hand: on 2026-10-14 two pastes broke
# (a wrapped line skipped the database copy; a broken continuation sent nothing),
# and nothing said so until someone read the output closely. This fails loudly
# instead, at the first step that does not hold, and ends by proving the new code
# is the code that is *running*: /api/v1/health reports the commit it loaded.
#
# What it touches, and nothing else: the Python package in the venv, the timers and
# their units (deploy/install-units.sh, as install.sh), the web files, php-fpm
# (reload) and vmbackup-api (restart). Backups first, into
# /root/appliance-upgrade-backup-<UTC>, with the command that puts them back.
set -euo pipefail
# pip asks PyPI whether it is the newest pip itself: a call home nobody asked for.
export PIP_DISABLE_PIP_VERSION_CHECK=1

VENV=/opt/vmbackup-venv
WEB=/opt/vmbackup/frontend
DB=/var/lib/vmbackup/vmbackup.db
CONFIG=/etc/vmbackup/config.yaml
HEALTH=http://127.0.0.1:8088/api/v1/health
REPO=$(cd "$(dirname "$0")/.." && pwd)

BACKEND=1; FRONTEND=1; CHECK=0; AGENTS=1
for arg in "$@"; do
  case "$arg" in
    --check) CHECK=1 ;;
    --backend-only) FRONTEND=0 ;;
    --frontend-only) BACKEND=0 ;;
    --manager-only) AGENTS=0 ;;
    -h|--help) sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $arg (see --help)" >&2; exit 2 ;;
  esac
done

say()  { printf '%s\n' "$*"; }
fail() { printf 'STOPPED: %s\n' "$*" >&2; exit 1; }

# --- preconditions ---------------------------------------------------------
[ "$(id -u)" -eq 0 ] || fail "run as root"
[ -x "$VENV/bin/python" ] || fail "no venv at $VENV"
[ -d "$REPO/backend/vmbackup" ] && [ -d "$REPO/frontend/src" ] || fail "$REPO is not a checkout or a release of this project"
# shellcheck source=source.sh
. "$REPO/deploy/source.sh"
source_init "$REPO" || fail "cannot tell which code this is (above)"
# Run from an unpacked release, this script is the new release's own: the check above
# is its own source.sh, and a changed release could change both. The installed
# release's verify-release.sh checks it first and says which folder it checked
# (ultrareview of 0.2.2: the documented command ran only the release's own check).
PINNED=${RELEASE_SIGNERS:-/etc/vmbackup/release-signers}
CHECKER=/opt/vmbackup/release-check
if [ "$SRC_KIND" = tree ] && [ -f "$PINNED" ] && [ "${BOOTFACT_RELEASE_CHECKED:-}" != "$REPO" ]; then
  fail "a release is upgraded to through the check of the release installed now, not its own: $CHECKER/verify-release.sh $REPO --upgrade $*"
fi
COMMIT=$SRC_COMMIT
SHORT=$SRC_SHORT
if [ "$SRC_KIND" = git ] && [ -n "$(git -C "$REPO" status --porcelain --untracked-files=no)" ]; then
  fail "the checkout has uncommitted changes: commit them first, so the commit recorded is the code installed"
fi
RUNNING=$(curl -s -m 5 "$HEALTH" | "$VENV/bin/python" -c 'import json,sys; print((json.load(sys.stdin).get("code") or {}).get("commit",""))' 2>/dev/null || true)
# The manager does no backups itself, but a restore or a boot check it runs would be cut off.
ACTIVE=$("$VENV/bin/python" - "$DB" <<'PY'
import sqlite3, sys
try:
    c = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
    print(c.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('running', 'queued')").fetchone()[0])
except Exception:
    print(0)
PY
)

say "Upgrade the manager to $SHORT (${SRC_TITLE:0:70})"
say "  running now: ${RUNNING:0:7}$([ -n "$RUNNING" ] || echo 'unknown (before the code reported its commit)')"
say "  backend: $([ $BACKEND = 1 ] && echo yes || echo no)   frontend: $([ $FRONTEND = 1 ] && echo yes || echo no)"
[ "$ACTIVE" = "0" ] || fail "$ACTIVE job(s) running or queued on the manager itself; wait for them (Dashboard)"
if [ "$CHECK" = 1 ]; then
  if [ "$BACKEND" = 1 ]; then
    # The manager's own: the timers install-units.sh installs (deploy/systemd also
    # holds the agents').
    new=$(grep -o 'vmbackup-[a-z]*\.timer' "$REPO/deploy/install-units.sh" "$REPO/deploy/clamav/install-syscan.sh" \
          | cut -d: -f2 | sort -u | while read -r u; do [ -f "/etc/systemd/system/$u" ] || echo "$u"; done | paste -sd' ' -)
    say "  units this release adds: ${new:-none}"
    if systemctl is-enabled --quiet clamav-freshclam.service clamav-freshclam-once.timer 2>/dev/null; then
      say "  NOTE: this machine's own freshclam is on; the upgrade turns it off and keeps whole signed files in /var/lib/clamav for the desks and agents"
    fi
    for tool in freshclam clamscan clamd; do
      command -v "$tool" >/dev/null 2>&1 \
        || say "  WARNING: no $tool: dnf install epel-release clamav clamav-update clamd first, or the manager fetches no signatures and scans nothing"
    done
  fi
  if [ "$AGENTS" -eq 1 ] && [ "$BACKEND" -eq 1 ] && [ "$FRONTEND" -eq 1 ]; then
    say "  then the agents and desks (deploy/update-agents.sh; frozen sites skipped; --manager-only leaves them)"
  else
    say "  the agents and desks are left as they are"
  fi
  say "check only: nothing changed"
  exit 0
fi

# --- back up what runs -----------------------------------------------------
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
B=/root/appliance-upgrade-backup-$STAMP
mkdir -p "$B"
PKG=$("$VENV/bin/python" -c 'import os, vmbackup; print(os.path.dirname(vmbackup.__file__))')
cp -a "$PKG" "$B/vmbackup-pkg"
cp -a "$WEB" "$B/frontend"
cp -a "$CONFIG" "$B/config.yaml"
"$VENV/bin/pip" freeze --exclude-editable > "$B/libraries.txt" 2>/dev/null || true
# A consistent copy of the live database (WAL included), not a file copy.
"$VENV/bin/python" - "$DB" "$B/vmbackup.db" <<'PY'
import sqlite3, sys
source, target = sqlite3.connect(sys.argv[1]), sqlite3.connect(sys.argv[2])
source.backup(target)
target.close(); source.close()
PY
say "backed up to $B"

# --- install ---------------------------------------------------------------
if [ "$BACKEND" = 1 ]; then
  # The libraries as the release pins them, by hash (deploy/lock-python.py); then the
  # backend with the venv's own setuptools - nothing else from PyPI.
  if [ -f "$REPO/deploy/requirements.lock" ]; then
    "$VENV/bin/pip" install -q --require-hashes --no-deps -r "$REPO/deploy/requirements.lock" \
      || { echo "STOPPED: the pinned libraries did not install (a file that does not match its hash is refused); the backend was not touched (backup: $B)" >&2; exit 1; }
  fi
  "$VENV/bin/pip" install -q --no-deps --no-build-isolation --no-index --upgrade --force-reinstall "$REPO/backend"
  "$VENV/bin/pip" check >/dev/null || { "$VENV/bin/pip" check >&2; echo "STOPPED: the venv lacks a library the backend needs" >&2; exit 1; }
  PKG=$("$VENV/bin/python" -c 'import os, vmbackup; print(os.path.dirname(vmbackup.__file__))')
  printf '"""Written when this code was built; see vmbackup.build."""\nCOMMIT = %s\nBUILT_UTC = %s\n' \
      "'$COMMIT'" "'$(date -u +%Y-%m-%dT%H:%M:%SZ)'" > "$PKG/_build.py"
  say "backend installed"
  # The timers and their units as this release has them, as install.sh installs
  # them: an upgrade that replaced only the code left a release's new units out.
  bash "$REPO/deploy/install-units.sh" "$CONFIG" || fail "the units did not install (deploy/install-units.sh says why)"
  say "units installed"
fi
if [ "$FRONTEND" = 1 ]; then
  rsync -a --delete "$REPO/frontend/" "$WEB/"
  chown -R root:root "$WEB"
  find "$WEB" -type d -exec chmod 0755 {} +
  find "$WEB" -type f -exec chmod 0644 {} +
  systemctl reload php-fpm
  diff -rq "$REPO/frontend" "$WEB" >/dev/null || fail "the web files differ from the checkout after copying"
  say "frontend installed"
  # The vhost is written once, at install; a cipher list added to it later
  # (2026-11-19) is put into an installed one here, checked before the reload.
  VHOST=/etc/httpd/conf.d/vmbackup.conf
  WANT=$(grep -m1 '^ *SSLCipherSuite ' "$REPO/deploy/httpd/vmbackup.conf" || true)
  if [ -f "$VHOST" ] && [ -n "$WANT" ] && ! grep -q '^ *SSLCipherSuite ' "$VHOST"; then
    cp -a "$VHOST" "$B/vmbackup.conf"
    sed -i "/^ *SSLProtocol /a\\$WANT" "$VHOST"
    if apachectl -t >/dev/null 2>&1; then
      systemctl reload httpd
      say "web server: TLS 1.2 limited to forward-secret ciphers"
    else
      cp -a "$B/vmbackup.conf" "$VHOST"
      say "WARNING: the cipher list did not pass apachectl -t; $VHOST is as it was"
    fi
  fi
fi
if [ "$BACKEND" = 1 ]; then
  SINCE=$(date '+%Y-%m-%d %H:%M:%S')
  systemctl restart vmbackup-api
  # Up, serving, and serving *this* commit - or say which of the three is not true.
  for _ in $(seq 1 30); do
    NOW=$(curl -s -m 3 "$HEALTH" | "$VENV/bin/python" -c 'import json,sys; d=json.load(sys.stdin); print(d.get("status",""), (d.get("code") or {}).get("commit",""))' 2>/dev/null || true)
    [ "${NOW#* }" = "$COMMIT" ] && break
    sleep 1
  done
  systemctl is-active --quiet vmbackup-api || fail "vmbackup-api is not running; put back: rsync -a --delete $B/vmbackup-pkg/ $PKG/ && systemctl restart vmbackup-api"
  [ "${NOW#* }" = "$COMMIT" ] || fail "the API answers with ${NOW:-nothing}, not $SHORT; see journalctl -u vmbackup-api"
  [ "${NOW%% *}" = "ok" ] || say "WARNING: the API reports status '${NOW%% *}' (see the Settings page)"
  if journalctl -u vmbackup-api --since "$SINCE" --no-pager | grep -q 'Traceback'; then
    say "WARNING: a traceback in the API log since the restart: journalctl -u vmbackup-api --since '$SINCE'"
  fi
  say "API restarted and serving $SHORT"
fi

# The CLI on root's PATH. Until 2026-10-14 /usr/local/sbin/vmbackup was the first
# prototype (2026-09-12, a one-shot backup script nothing calls any more), which hid
# the real CLI: every documented `vmbackup ...` failed. Anything there that is not the
# link is moved aside, never deleted.
LINK=/usr/local/sbin/vmbackup
if [ "$(readlink "$LINK" 2>/dev/null)" != "$VENV/bin/vmbackup" ]; then
  if [ -e "$LINK" ] || [ -L "$LINK" ]; then
    mv "$LINK" "/root/vmbackup-prototype.$STAMP"
    say "moved the old $LINK aside to /root/vmbackup-prototype.$STAMP"
  fi
  ln -s "$VENV/bin/vmbackup" "$LINK"
  say "$LINK now runs the real CLI (vmbackup doctor, vmbackup nas-snapshots, ...)"
fi

# This release checks the next one from now on (verify-release.sh --upgrade), as the
# KVM host keeps its current release for the same: only once it is proved running.
if [ "$SRC_KIND" = tree ] && [ "$BACKEND" = 1 ] && [ "$FRONTEND" = 1 ]; then
  install -d -m 0755 "$CHECKER"
  install -m 0755 "$REPO/deploy/source.sh" "$REPO/deploy/verify-release.sh" "$CHECKER/"
  say "$CHECKER checks the next release"
  # And against this release's keys: a rotation it names reaches the pin, as on
  # the KVM host and in a container, or the release signed by the new key only is
  # refused (ultrareview of 0.2.2). Checked above by the release that was installed.
  if [ -f "$PINNED" ]; then
    release_repin "$REPO/deploy/release-signers" "$PINNED" | sed 's/^/  /' \
      || say "WARNING: could not pin this release's keys in $PINNED: the next release may be refused"
  fi
fi

say ""
say "Done: the manager runs $SHORT."
say "To put it back: rsync -a --delete $B/vmbackup-pkg/ $PKG/ && rsync -a --delete $B/frontend/ $WEB/ && systemctl reload php-fpm && systemctl restart vmbackup-api"
say "  (then the agents and desks back too: the old release's deploy/update-agents.sh)"

# The agents and desks follow the manager, once it is proved running: one command
# takes the estate to the release, and none is left a release behind for the daily
# "older release" mail to find. A partial upgrade or
# --manager-only leaves them; a machine that cannot be reached is named, the others
# go on, and the manager's upgrade stands (update-agents.sh skips frozen sites).
if [ "$AGENTS" -eq 1 ] && [ "$BACKEND" -eq 1 ] && [ "$FRONTEND" -eq 1 ]; then
  say ""
  say "== the agents and the desks (deploy/update-agents.sh; --manager-only would have left them)"
  if ! "$REPO/deploy/update-agents.sh"; then
    say ""
    say "The manager runs $SHORT; some agents or desks did not take it (above). Run"
    say "  $REPO/deploy/update-agents.sh"
    say "again once they are reachable; the manager mails each one left behind daily."
    exit 3
  fi
fi
