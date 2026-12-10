#!/bin/bash
# Replace the manager's generated secrets, and prove everything still works (Hardening 4, 15).
#
#   deploy/rotate-secrets.sh --check                 what it would replace; changes nothing
#   deploy/rotate-secrets.sh --all                   the API token, the monitor token, the web database password
#   deploy/rotate-secrets.sh --api-token | --monitor-token | --web-db   one of them
#
# These three were readable from ACME-VMWARE in the manager's self-backup until
# 2026-10-07 and may still sit in NAS snapshots: replacing them is what makes those
# old copies worthless. Each new value is random (32 bytes), written in place with
# the file's own owner, group and mode, and never printed nor put on a command line
# (any local account reads those in /proc, and the manager's execve audit records
# keep them in the journal): SQL and passwords go on standard input or in a root-only
# file, tokens in curl's -H @file. The old files go to a root-only backup first. Afterwards each one is proved: the API answers with the
# new token (and refuses the old one), /monitor answers the new monitor token (and
# the Zabbix agent's script reads it, where monitoring is set up), and the web tier signs in to MariaDB with the new password.
# The human passwords (vCenter administrator, ESXi root, the manager's root) are a
# runbook, not this script: Hardening.md, item 4.
set -euo pipefail

API_TOKEN=/etc/vmbackup/api.token
MONITOR_TOKEN=/etc/vmbackup-monitor/token
WEB_DB=/etc/vmbackup/web-db.pass
MONITOR_SCRIPT=/usr/local/bin/vmbackup-monitor.sh
API=http://127.0.0.1:8088/api/v1

DO_API=0; DO_MON=0; DO_DB=0; CHECK=0
for arg in "$@"; do
  case "$arg" in
    --all) DO_API=1; DO_MON=1; DO_DB=1 ;;
    --api-token) DO_API=1 ;;
    --monitor-token) DO_MON=1 ;;
    --web-db) DO_DB=1 ;;
    --check) CHECK=1 ;;
    -h|--help) sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $arg (see --help)" >&2; exit 2 ;;
  esac
done
[ $((DO_API + DO_MON + DO_DB + CHECK)) -gt 0 ] || { sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }

say()  { printf '%s\n' "$*"; }
fail() { printf 'STOPPED: %s\n' "$*" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || fail "run as root"

for file in "$API_TOKEN" "$MONITOR_TOKEN" "$WEB_DB"; do
  [ -f "$file" ] || fail "$file does not exist"
done
code() { curl -s -o /dev/null -w '%{http_code}' -m 10 "$@"; }
# A header naming a secret, as a file curl reads (-H @FILE): printf is bash's own.
header() { printf '%s: %s\n' "$1" "$2"; }
[ "$(code "$API/health")" = "200" ] || fail "the API does not answer; fix that first"
if [ "$CHECK" = 1 ]; then
  for file in "$API_TOKEN" "$MONITOR_TOKEN" "$WEB_DB"; do
    say "  $file  $(stat -c '%a %U:%G' "$file"), last changed $(stat -c '%y' "$file" | cut -c1-19)"
  done
  say "check only: nothing changed"
  exit 0
fi

B=/root/secret-rotation-backup-$(date -u +%Y%m%dT%H%M%SZ)
install -d -m 700 "$B"
new_secret() { python3 -c 'import secrets; print(secrets.token_hex(32))'; }
# Replace a file's content, keeping its owner, group and mode; the old one to $B.
replace() {
  local file=$1 value=$2
  cp -a "$file" "$B/$(basename "$file")"
  local tmp
  tmp=$(mktemp "$file.XXXXXX")
  chown --reference="$file" "$tmp"; chmod --reference="$file" "$tmp"
  printf '%s\n' "$value" > "$tmp"
  mv "$tmp" "$file"
}

if [ "$DO_DB" = 1 ]; then
  # The web tier's MariaDB account: every host it is defined for, then the file it reads.
  HOSTS=$(mysql -N -B -e "SELECT Host FROM mysql.user WHERE User='vmbackup'") || fail "cannot ask MariaDB (as root, over its socket)"
  [ -n "$HOSTS" ] || fail "MariaDB has no 'vmbackup' account"
  VALUE=$(new_secret)
  cp -a "$WEB_DB" "$B/"
  while read -r host; do
    mysql <<<"ALTER USER 'vmbackup'@'$host' IDENTIFIED BY '$VALUE'" || fail "could not set the password for vmbackup@$host; the old file is in $B"
  done <<<"$HOSTS"
  replace "$WEB_DB" "$VALUE"
  unset VALUE
  printf '[client]\npassword=%s\n' "$(cat "$WEB_DB")" > "$B/prove.cnf"
  mysql --defaults-extra-file="$B/prove.cnf" -h 127.0.0.1 -u vmbackup vmbackup <<<'SELECT 1' >/dev/null 2>&1 \
    || { rm -f "$B/prove.cnf"; fail "the web tier's account does not sign in with the new password; the old file is in $B"; }
  rm -f "$B/prove.cnf"
  say "web database password replaced and proved"
fi

if [ "$DO_MON" = 1 ]; then
  replace "$MONITOR_TOKEN" "$(new_secret)"
fi
if [ "$DO_API" = 1 ]; then
  OLD=$(cat "$API_TOKEN")
  replace "$API_TOKEN" "$(new_secret)"
fi
if [ "$DO_API" = 1 ] || [ "$DO_MON" = 1 ]; then
  # The API reads both tokens when it starts; the web tier reads its token per request.
  systemctl restart vmbackup-api
  for _ in $(seq 1 30); do [ "$(code "$API/health")" = "200" ] && break; sleep 1; done
  [ "$(code "$API/health")" = "200" ] || fail "the API did not come back; put the old files back from $B and restart it"
  systemctl reload php-fpm
fi
if [ "$DO_API" = 1 ]; then
  [ "$(code -H @<(header X-API-Token "$(cat "$API_TOKEN")") "$API/sites")" = "200" ] || fail "the API refuses the new token"
  [ "$(code -H @<(header X-API-Token "$OLD") "$API/sites")" = "401" ] || fail "the API still accepts the old token"
  unset OLD
  say "API token replaced and proved (the old one is refused)"
fi
if [ "$DO_MON" = 1 ]; then
  [ "$(code -H @<(header X-Monitor-Token "$(cat "$MONITOR_TOKEN")") "$API/monitor")" = "200" ] \
    || fail "/monitor refuses the new monitor token"
  # The Zabbix agent's script is there only where monitoring was set up (MONITORING.md);
  # a KVM install has none, and the token's answer above is the proof.
  if [ -x "$MONITOR_SCRIPT" ] && id -u zabbix >/dev/null 2>&1; then
    # setpriv, not sudo: sudo opens a PAM session whose pam_mkhomedir prints
    # "Creating home directory for zabbix." onto stdout, which breaks the JSON.
    setpriv --reuid zabbix --regid zabbix --init-groups "$MONITOR_SCRIPT" | python3 -c 'import json,sys; assert "summary" in json.load(sys.stdin)' \
      || fail "the Zabbix agent's script cannot read /monitor with the new token"
    say "monitor token replaced and proved (as the zabbix user)"
  else
    say "monitor token replaced and proved (no Zabbix agent script here to try it as)"
  fi
fi
if [ "$DO_API" = 1 ] || [ "$DO_DB" = 1 ]; then
  [ "$(curl -sk -o /dev/null -w '%{http_code}' -m 10 'https://127.0.0.1/index.php?r=login')" = "200" ] \
    || fail "the web sign-in page does not load; see /var/log/php-fpm/www-error.log"
  say "web sign-in page loads"
fi

say ""
say "Done. The old values are in $B (root only); delete that directory once you are satisfied."
say "Then take a fresh manager backup so its sealed bundle holds the new values: vmbackup appliance --backup"
