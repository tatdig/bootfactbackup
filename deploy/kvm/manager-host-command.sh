#!/bin/bash
# What the KVM host may ask of its manager VM, and nothing else. Installed on the
# manager as /usr/local/sbin/bootfact-host-command, with its sudo rule, by
# `manager-host-command.sh --install` (manager-firstboot.sh, and every update).
#
# The host's root (bootfact-kvm-install.sh) signs in as 'bootfact-host' with a key
# the installer made and kept root-only on the host. That key is forced to this
# script and accepted only from the host's address on the private network; the
# account has no password and no other sudo. Run as that account, the script
# checks what was asked against the list below and runs it again as root through
# sudo, whose rule names this script with each of these requests exactly.
#
#   reset-admin-password   read a password on standard input and make it the
#                          password of the account 'admin' (made again if it is
#                          gone), with the role admin: the way back in when the
#                          only administrator's password is lost
#   update-check           read a release bundle on standard input, check it with
#                          the release this manager has (its pinned key), and run
#                          its upgrade-manager.sh --check; change nothing
#   update                 the same, then upgrade the manager, update the agent
#                          (and the desk) over the signed channel, and keep the
#                          new release as /root/bootfact (the old one as
#                          /root/bootfact-previous)
#   update-check --unsigned, update --unsigned
#                          the same for a development build, taken only by a
#                          manager installed from one (it pins no release key);
#                          a manager that pins one checks every bundle against it
#   restore-manager        read the private key of the manager's backup on standard
#                          input and put this manager back as its newest backup has
#                          it (vmbackup appliance --restore): taken only by a manager
#                          that bootfact-kvm-install.sh --restore-manager made
#                          (RESTORE_PENDING), never by one already in use
#
# The VMs have no other way in for the host's owner unless --admin-key was given at
# the install: without these, a lost password or an update meant a reinstall.
# The password comes on standard input, never on the command line, and is not
# printed or logged here; the host prints it once.
set -uo pipefail
# Run by sshd as a forced command, whose PATH has no /usr/local/sbin, where the
# install links vmbackup (found on the 0.2.0 test install, 2026-11-24: the restore
# stopped at 'vmbackup: command not found'). Added after, so what comes first wins.
PATH=${PATH:-/usr/bin:/bin}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/sbin

CURRENT=${BUNDLE_DIR:-/root/bootfact}
NEW=${SB_NEW_DIR:-/root/bootfact-new}
PREVIOUS=${SB_PREVIOUS_DIR:-/root/bootfact-previous}
INCOMING=${SB_INCOMING_DIR:-/root/bootfact-incoming}
PINNED=${RELEASE_SIGNERS:-/etc/vmbackup/release-signers}
LOCK=${SB_LOCK:-/run/bootfact-host-command.lock}
SBIN_DIR=${SB_SBIN_DIR:-/usr/local/sbin}
SUDOERS=${SB_SUDOERS:-/etc/sudoers.d/bootfact-host}
SELF=/usr/local/sbin/bootfact-host-command
EUID_NOW=${SB_EUID:-$EUID}   # overridable for tests
MAX_BUNDLE_BYTES=$((2 * 1024 * 1024 * 1024))
# Written by manager-firstboot.sh when the VM was made to be restored, removed once it is.
RESTORE_PENDING=${SB_RESTORE_PENDING:-/etc/vmbackup/restore-pending}

# The requests, exactly as the host sends them and as the sudo rule names them.
REQUESTS=("reset-admin-password" "update-check" "update" "update-check --unsigned" "update --unsigned"
          "restore-manager")

if [[ $EUID_NOW -ne 0 ]]; then
  for request in "${REQUESTS[@]}"; do
    if [[ ${SSH_ORIGINAL_COMMAND:-} == "$request" ]]; then
      read -r -a words <<< "$request"
      exec sudo -n "$SELF" "${words[@]}"
    fi
  done
  echo "bootfact-host-command: not something the host may ask: ${SSH_ORIGINAL_COMMAND:-(nothing)}" >&2
  exit 2
fi

say() { printf '%s\n' "$*"; }
refuse() { printf 'REFUSED: %s\n' "$*" >&2; exit 1; }

# Put this script and its sudo rule in place (as root, from a release folder).
install_self() {
  local rule="" request
  for request in "${REQUESTS[@]}"; do
    rule+="${rule:+, }$SELF $request"
  done
  install -m 0755 "$0" "$SBIN_DIR/bootfact-host-command" || return 1
  printf 'bootfact-host ALL=(root) NOPASSWD: %s\n' "$rule" > "$SUDOERS.new" && chmod 0440 "$SUDOERS.new" || return 1
  if visudo -cqf "$SUDOERS.new"; then
    mv -f "$SUDOERS.new" "$SUDOERS"
  else
    rm -f "$SUDOERS.new"; echo "the sudo rule did not check" >&2; return 1
  fi
}

reset_admin_password() {
  local password
  IFS= read -r password || { echo "bootfact-host-command: no password on standard input" >&2; exit 2; }
  # The installer's own kind: letters and digits, 20 of them.
  [[ $password =~ ^[A-Za-z0-9]{20}$ ]] \
    || { echo "bootfact-host-command: that is not a password the installer makes" >&2; exit 2; }
  # On standard input again (printf is bash's own, no process): an argument is in
  # /proc and in the audit log's execve record.
  printf '%s\n' "$password" | php "$CURRENT/deploy/create-admin.php" --username admin --role admin --reset-password --password-stdin
}

# update-check / update: the bundle on standard input, checked by the release this
# manager already has before anything in it runs (docs/kvm/INSTALL.md, "Update it").
update() {   # update CHECK_ONLY UNSIGNED
  local check_only=$1 unsigned=$2 size status
  rm -rf "$INCOMING" "$NEW" && install -d -m 0700 "$INCOMING" "$NEW" || refuse "could not make $INCOMING and $NEW"
  head -c $((MAX_BUNDLE_BYTES + 1)) > "$INCOMING/bundle.tgz"
  size=$(stat -c %s "$INCOMING/bundle.tgz")
  (( size > 0 )) || refuse "no bundle came"
  (( size <= MAX_BUNDLE_BYTES )) || { rm -rf "$INCOMING" "$NEW"; refuse "the bundle is over 2 GiB: not a release bundle"; }
  say "received the bundle ($((size / 1024 / 1024)) MiB)"
  tar xzf "$INCOMING/bundle.tgz" -C "$NEW" --strip-components=1 --no-same-owner \
    || { rm -rf "$INCOMING" "$NEW"; refuse "the bundle did not unpack: download it again"; }

  if [[ -f $PINNED ]]; then
    # From the release this manager has, never the new one: the new one cannot vouch for itself.
    RELEASE_SIGNERS=$PINNED "$CURRENT/deploy/verify-release.sh" "$NEW" | grep -v '^Next: ' \
      || { rm -rf "$INCOMING" "$NEW"; refuse "the bundle did not pass the check above, so nothing of it ran"; }
  elif [[ $unsigned -eq 1 ]]; then
    # shellcheck source=/dev/null
    ( . "$CURRENT/deploy/source.sh" && release_sums "$NEW" strict ) \
      || { rm -rf "$INCOMING" "$NEW"; refuse "the bundle's files do not match its SHA256SUMS: download it again"; }
    say "NOT SIGNED: a development build, taken by a manager installed from one (--unsigned)"
  else
    rm -rf "$INCOMING" "$NEW"
    refuse "this manager pins no release key (it was installed from a development build): add --unsigned to take a development build"
  fi

  say ""
  say "== what the update would do"
  BOOTFACT_RELEASE_CHECKED=$NEW "$NEW/deploy/upgrade-manager.sh" --check || { rm -rf "$INCOMING" "$NEW"; refuse "the manager's check stopped it: nothing was changed"; }
  if [[ $check_only -eq 1 ]]; then
    rm -rf "$INCOMING" "$NEW"
    say ""
    say "Checked: nothing was changed."
    return 0
  fi

  say ""
  say "== the manager"
  # --manager-only: the agent and the desk are updated below, from the release kept.
  BOOTFACT_RELEASE_CHECKED=$NEW "$NEW/deploy/upgrade-manager.sh" --manager-only || { rm -rf "$INCOMING"; refuse "the manager's upgrade stopped (above, with the command that puts the old one back); the agent was not updated"; }
  # The new release is the one this manager has from now on: the next update is
  # checked by its verify-release.sh, and its create-admin.php is the one used.
  rm -rf "$PREVIOUS"
  mv "$CURRENT" "$PREVIOUS" && mv "$NEW" "$CURRENT" || refuse "could not keep the new release as $CURRENT"
  # Its keys, if it changes them, only now that it runs: checked above by the old pin.
  if [[ -f $PINNED ]]; then
    # shellcheck source=/dev/null
    ( . "$PREVIOUS/deploy/source.sh" && release_repin "$CURRENT/deploy/release-signers" "$PINNED" ) \
      || say "WARN: could not pin the new release's keys in $PINNED; the old ones stay"
  fi
  bash "$CURRENT/deploy/kvm/manager-host-command.sh" --install || say "WARN: could not put the new release's host command in place; the old one stays"
  rm -rf "$INCOMING"
  say "kept the new release as $CURRENT, the previous one as $PREVIOUS"

  say ""
  say "== the agent (and the desk, with --desk)"
  "$CURRENT/deploy/update-agents.sh"; status=$?
  (( status == 0 )) || refuse "an update of the agent or the desk did not finish (above); the manager is updated. Run --update again to retry"
  say ""
  say "Updated."
}

# Each site in the API's list, and whether it has reported since $1 (an ISO time).
SITES_SINCE='
import json, sys
since = sys.argv[1]
for site in json.load(sys.stdin).get("sites", []):
    last = site.get("last_report_utc") or ""
    print("  %s: %s" % (site.get("name"), "reported at " + last if last >= since else
                        "no new report yet: an agent writes one every 15 minutes, and Agents shows it"))
'

# restore-manager: the key on standard input, straight to vmbackup (never a file
# here but the private one it makes on tmpfs and removes); then the web tier's user
# takes the restored password, and everything starts again on the restored state.
restore_manager() {
  local timers token sites since
  since=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  [[ -f $RESTORE_PENDING ]] || refuse "this manager was not made to be restored (it is in use): nothing was changed"
  timers=$(systemctl list-units --type=timer --state=active --plain --no-legend 'vmbackup-*' | awk '{print $1}')
  # shellcheck disable=SC2086  # unit names, one word each
  systemctl stop vmbackup-api $timers
  say "== the manager's backup"
  if ! head -c 65537 | vmbackup appliance --restore --key-file -; then
    # shellcheck disable=SC2086
    systemctl start vmbackup-api $timers
    refuse "the restore stopped (above); this manager is as the install left it"
  fi
  say ""
  say "== the web interface's database account"
  bash "$CURRENT/deploy/setup-database.sh" >/dev/null || refuse "setup-database.sh did not finish: the accounts are restored, the web interface may not reach them"
  rm -f "$RESTORE_PENDING"
  systemctl restart vmbackup-api php-fpm httpd
  # shellcheck disable=SC2086
  systemctl start $timers
  say "started again on the restored state"
  say ""
  say "== the agents (each should report to the restored manager within a few minutes)"
  token=$(cat /etc/vmbackup/api.token)
  # An agent writes its report every 15 minutes (vmbackup-intake.timer): wait past
  # one, not five minutes (found on the 0.2.0 test install, 2026-11-24: it said
  # "not since the restore" and the agent reported minutes later).
  for _ in $(seq 80); do
    systemctl start vmbackup-sites.service 2>/dev/null
    sites=$(curl -s -H "X-API-Token: $token" http://127.0.0.1:8088/api/v1/sites \
      | python3 -c "$SITES_SINCE" "$since" 2>/dev/null)
    [[ -n $sites && $sites != *"no new report yet"* ]] && break
    sleep 15
  done
  say "${sites:-  the agents could not be listed: open Agents in the web interface}"
  say ""
  say "Restored."
}

case "${1:-}" in
  --install) install_self; exit $? ;;
esac

exec 9> "$LOCK"
flock -n 9 || refuse "the host is already asking something of this manager (an update?): wait for it to finish"
case "$*" in
  reset-admin-password) reset_admin_password ;;
  update-check) update 1 0 ;;
  update) update 0 0 ;;
  "update-check --unsigned") update 1 1 ;;
  "update --unsigned") update 0 1 ;;
  restore-manager) restore_manager ;;
  *) echo "bootfact-host-command: unknown request ${*:-(none)}" >&2; exit 2 ;;
esac
