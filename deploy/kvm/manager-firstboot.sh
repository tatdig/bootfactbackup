#!/bin/bash
# First boot of the KVM release's manager VM (Rocky 9 cloud image).
#
# Run once by cloud-init (runcmd), as root, from the extracted release bundle.
# bootfact-kvm-install.sh put on the seed disk, copied to SEED (root-only):
#
#   SEED/bootfact.env      SITE, AGENT_IP, MANAGER_IP, TIMEZONE, MANAGER_LAN_IP (its
#                           fixed LAN address, static or reserved; empty behind NAT)
#   SEED/fetch.key          the report key (its .pub is on the agent, forced `cat`)
#   SEED/dispatch.key       the job key (its .pub is on the agent, forced jobs)
#   SEED/journals.key       the journal key (its .pub is on the agent, forced to
#                           vmbackup-journal-share): the agent's logs, kept here
#   SEED/agent-host.pub     the agent's SSH host key, pinned (no first-use trust)
#   SEED/update.key         the update key (its .pub is on the agent, forced to take
#                           one bundle): deploy/update-agents.sh hands bundles over
#   SEED/update-signing.key the key bundles are signed with; the agent pins its .pub
#                           and applies nothing else. Every key here is shredded once in place
#   SEED/admin.password     the first administrator's password, chosen by the
#                           installer, which prints it once; shredded here after use
#   SEED/desk-access.key    with --desk (DESK_IP in bootfact.env): the key for the
#                           Operator Desktop's tunnel keys (its .pub is root's on the
#                           desk, forced to vmbackup-desk-access exchange)
#   SEED/desk-host.pub      the desk's SSH host key, pinned
#   SEED/manager-backup.env with --manager-backup-share: MANAGER_BACKUP_SHARE, the NFS
#                           export this manager backs itself up to, daily
#   SEED/manager-backup-recipient.pem
#                           the certificate that backup's accounts and secrets are
#                           sealed to (its private key is the administrator's)
#
# RESTORE=1 in bootfact.env (bootfact-kvm-install.sh --restore-manager): a manager
# made to be put back from that backup. The seed then has no keys and no password -
# they come back with the backup - and this boot installs the software, mounts the
# share and stops there: no backup of its own (rotation would count it among the
# old manager's), no wait for the agent. It leaves /etc/vmbackup/restore-pending,
# the mark the host's restore-manager request asks for.
#
# Progress goes to the serial console, which the installer reads on the host:
# "BOOTFACT manager: ..." per step, and a last line "BOOTFACT-READY" or
# "BOOTFACT-FAILED: <why>". The password never goes there.
set -uo pipefail

SEED=${SEED:-/var/lib/bootfact-seed}
BUNDLE_DIR=${BUNDLE_DIR:-/root/bootfact}
CONSOLE=${CONSOLE:-/dev/ttyS0}
CONFIG=/etc/vmbackup/config.yaml
AGENT_WAIT_SECONDS=${AGENT_WAIT_SECONDS:-2400}

say() { echo "BOOTFACT manager: $*" | tee -a "$CONSOLE" >/dev/null 2>&1 || true; echo "$*"; }
# A failed step says why on the console too: the last lines of what it printed
# (STEP_LOG), each prefixed so the installer shows them. A 'Password:' line (the
# web installer prints the admin password it made) is never among them.
STEP_LOG=/var/log/bootfact-step.log
run() { "$@" > "$STEP_LOG" 2>&1; local status=$?; cat "$STEP_LOG"; (( status == 0 )) && : > "$STEP_LOG"; return $status; }
fail() {
  if [[ -s $STEP_LOG ]]; then
    grep -av 'Password:' "$STEP_LOG" | tail -n 15 | sed 's/^/BOOTFACT detail: /' | tee -a "$CONSOLE" >/dev/null 2>&1 || true
  fi
  echo "BOOTFACT-FAILED: $*" | tee -a "$CONSOLE" >/dev/null 2>&1 || true; echo "FAILED: $*" >&2; exit 1
}

[[ $EUID -eq 0 ]] || fail "not run as root"
# shellcheck disable=SC1091
. "$SEED/bootfact.env" || fail "no $SEED/bootfact.env"
for name in SITE AGENT_IP MANAGER_IP; do
  [[ -n ${!name:-} ]] || fail "$name is not set in bootfact.env"
done
RESTORE=${RESTORE:-0}
MANAGER_BACKUP_SHARE=""
if [[ -f $SEED/manager-backup.env ]]; then
  # shellcheck disable=SC1091
  . "$SEED/manager-backup.env" || fail "can't read $SEED/manager-backup.env"
  [[ -f $SEED/manager-backup-recipient.pem ]] || fail "the manager's backup share came without its certificate"
fi
[[ $RESTORE -eq 0 || -n $MANAGER_BACKUP_SHARE ]] || fail "a manager to be restored came without its backup share"

# The web interface, monitoring and mail reach the manager at its fixed LAN address.
# A DHCP lease that gave another one (a reservation missing, or made for another
# MAC) would leave it where nobody looks: say it here, with what the LAN gave.
lan_ips() { ip -4 -o addr show scope global | awk '{split($4, a, "/"); print a[1]}' | grep -v "^${MANAGER_IP%.*}\\." | paste -sd, -; }
if [[ -n ${MANAGER_LAN_IP:-} ]]; then
  say "checking the LAN address is $MANAGER_LAN_IP"
  for _ in $(seq 60); do
    lan_ips | tr , '\n' | grep -qxF "$MANAGER_LAN_IP" && break
    sleep 2
  done
  lan_ips | tr , '\n' | grep -qxF "$MANAGER_LAN_IP" \
    || fail "the LAN gave $(got=$(lan_ips); echo "${got:-no address}"), not $MANAGER_LAN_IP: check the DHCP reservation is for this VM's MAC address ($(cat /sys/class/net/*/address 2>/dev/null | grep -v '^00:00' | paste -sd' ' -))"
fi

say "checking the bundle"
(cd "$BUNDLE_DIR" && sha256sum --quiet -c SHA256SUMS) || fail "the bundle's checksums do not match"
# A signed release pins the project's keys: later releases are taken only signed
# by one of them (deploy/verify-release.sh). An unsigned build pins nothing.
if [[ -f $BUNDLE_DIR/SHA256SUMS.sig ]]; then
  # shellcheck source=/dev/null
  . "$BUNDLE_DIR/deploy/source.sh"
  release_signature "$BUNDLE_DIR" "$BUNDLE_DIR/deploy/release-signers" >/dev/null \
    || fail "the bundle's signature does not match its files"
  install -D -m 0444 "$BUNDLE_DIR/deploy/release-signers" /etc/vmbackup/release-signers
fi

say "installing packages (a few minutes)"
NFS_PACKAGE=()
[[ -n $MANAGER_BACKUP_SHARE ]] && NFS_PACKAGE=(nfs-utils)
run dnf install -y -q nbdkit qemu-img openssh-clients python3.11 python3.11-pip openssl tar zstd "${NFS_PACKAGE[@]}" \
  || fail "dnf could not install the manager's packages (is the network up?)"
# ClamAV, EPEL's: freshclam for the signatures this manager hands on
# (vmbackup.signatures), clamd for the weekly scan of its own system (deploy/clamav).
run dnf install -y -q epel-release && run dnf install -y -q clamav-update clamav clamd \
  || fail "dnf could not install ClamAV (epel-release, clamav-update, clamav, clamd)"
[[ -n ${TIMEZONE:-} ]] && timedatectl set-timezone "$TIMEZONE" 2>/dev/null

say "the configuration: one site, $SITE, the agent at $AGENT_IP; no vCenter"
install -d -m 0750 /etc/vmbackup /var/lib/vmbackup/staging /var/lib/vmbackup/repository
if [[ ! -f $CONFIG && $RESTORE -eq 1 ]]; then
  # Only enough to install and reach the share: the backup's own configuration
  # replaces it, with the sites and the keys that go with them.
  cat > "$CONFIG" <<YAML
# Written by the Bootfact KVM installer for a restore (deploy/kvm/manager-firstboot.sh);
# replaced by the configuration in the manager's backup.
storage:
  staging: "/var/lib/vmbackup/staging"
  repository: "/var/lib/vmbackup/repository"

appliance_backup:
  enabled: true
  keep: 7
YAML
  chmod 0640 "$CONFIG"
fi
if [[ ! -f $CONFIG ]]; then
  cat > "$CONFIG" <<YAML
# Written by the Bootfact KVM installer (deploy/kvm/manager-firstboot.sh).
# A manager of one plain KVM host: no vsphere section (the project's design notes).
storage:
  # The manager backs up nothing itself; the agent keeps the backups.
  staging: "/var/lib/vmbackup/staging"
  repository: "/var/lib/vmbackup/repository"

sites:
  $SITE:
    host: "$AGENT_IP"
    user: "operator"
    id_file: "/etc/vmbackup/site-fetch.key"
    dispatch_id_file: "/etc/vmbackup/dispatch.key"
    report_path: "/var/lib/vmbackup/report.json"
    port: 22
    timeout_seconds: 30

# The agent's journal, copied here hourly and kept three months (vmbackup.journals),
# so its logs are off the machine: the agent pins this key to vmbackup-journal-share.
journals:
  enabled: true
  key: "/etc/vmbackup/journals.key"
  hosts:
    $SITE: "operator@$AGENT_IP"
YAML
  if [[ -n ${DESK_IP:-} ]]; then
    cat >> "$CONFIG" <<YAML
# The Operator Desktop (--desk): its scan verdicts are fetched with the report key,
# which the desk pins to vmbackup-scan exchange as root; it mounts this site's
# backups at /mnt/repo/$SITE. update-agents.sh updates it, over the agents' signed
# channel, as update_user.
desks:
  $DESK_NAME:
    host: "$DESK_IP"
    user: "root"
    mounts:
      $SITE: "$SITE"
    access_id_file: "/etc/vmbackup/desk-access.key"
    update_user: "sbupdate"
YAML
  fi
  if [[ -n $MANAGER_BACKUP_SHARE ]]; then
    cat >> "$CONFIG" <<YAML

# The manager's own backup (--manager-backup-share): its settings, history,
# accounts and keys, daily into the storage target (the share), the accounts and
# keys sealed to /etc/vmbackup/secrets-recipient.crt (vmbackup.appliance).
appliance_backup:
  enabled: true
  keep: 7
YAML
  fi
  chmod 0640 "$CONFIG"
fi

if [[ $RESTORE -eq 0 ]]; then
  say "the keys to the agent, and its host key pinned"
  install -m 0600 "$SEED/fetch.key" /etc/vmbackup/site-fetch.key
  install -m 0600 "$SEED/dispatch.key" /etc/vmbackup/dispatch.key
  install -m 0600 "$SEED/journals.key" /etc/vmbackup/journals.key
  # The update channel, where update-agents.sh and the bundle builders look for it
  # (the update key's file name is the Docker agent's, the channel's first user).
  install -m 0600 "$SEED/update.key" /etc/vmbackup/docker-update.key
  install -m 0644 "$SEED/update.key.pub" /etc/vmbackup/docker-update.key.pub
  install -m 0600 "$SEED/update-signing.key" /etc/vmbackup/update-signing.key
  install -m 0644 "$SEED/update-signing.key.pub" /etc/vmbackup/update-signing.key.pub
  # Every private key, once in place: the seed copy stayed for good otherwise.
  for key in fetch.key dispatch.key journals.key update.key update-signing.key; do
    shred -u "$SEED/$key" 2>/dev/null || rm -f "$SEED/$key"
  done
  # Where the agent sees this manager connect from (enable-signed-updates.sh, for an
  # agent added later): this address, on the bridge the two VMs share.
  printf '%s\n' "$MANAGER_IP" > /etc/vmbackup/update-from
  install -d -m 0700 /root/.ssh
  touch /root/.ssh/known_hosts
  grep -q "^$AGENT_IP " /root/.ssh/known_hosts || printf '%s %s\n' "$AGENT_IP" "$(cut -d' ' -f1,2 "$SEED/agent-host.pub")" >> /root/.ssh/known_hosts
  if [[ -n ${DESK_IP:-} ]]; then
    install -m 0600 "$SEED/desk-access.key" /etc/vmbackup/desk-access.key
    install -m 0644 "$SEED/desk-access.key.pub" /etc/vmbackup/desk-access.key.pub
    shred -u "$SEED/desk-access.key" 2>/dev/null || rm -f "$SEED/desk-access.key"
    grep -q "^$DESK_IP " /root/.ssh/known_hosts || printf '%s %s\n' "$DESK_IP" "$(cut -d' ' -f1,2 "$SEED/desk-host.pub")" >> /root/.ssh/known_hosts
  fi
  chmod 0644 /root/.ssh/known_hosts
fi

say "installing the manager"
# The organisation's CAs (--ca-file at the install): trusted here, and kept as the
# fleet's, so every update sends them to the agent and the desk.
CA_ARGS=()
[ -f "$SEED/trusted-ca.pem" ] && CA_ARGS=(--ca-file "$SEED/trusted-ca.pem")
# install.sh checks the release too, and takes an unsigned one only when told: the
# host's installer already refused one unless --unsigned was given there.
[[ -f $BUNDLE_DIR/SHA256SUMS.sig ]] || CA_ARGS+=(--unsigned)
run bash "$BUNDLE_DIR/deploy/install.sh" "${CA_ARGS[@]}" || fail "deploy/install.sh failed (see /var/log/cloud-init-output.log)"
if [ -f "$SEED/trusted-ca.pem" ]; then
  install -m 0644 "$SEED/trusted-ca.pem" /etc/vmbackup/trusted-ca/organisation.pem
fi
say "installing the web interface"
run bash "$BUNDLE_DIR/deploy/install-web.sh" >/root/bootfact-install-web.log 2>&1 \
  || fail "deploy/install-web.sh failed (see /root/bootfact-install-web.log)"
# install-web.sh made the first administrator with a password of its own, printed
# into its log; replace it with the one the installer chose and will print. A
# restore brings the accounts back instead.
if [[ $RESTORE -eq 0 ]]; then
  php "$BUNDLE_DIR/deploy/create-admin.php" --username admin --role admin --reset-password \
    --password-stdin < "$SEED/admin.password" >/dev/null || fail "could not set the administrator's password"
  shred -u "$SEED/admin.password" 2>/dev/null || rm -f "$SEED/admin.password"
fi
sed -i 's/^\(  Password: \).*/\1(replaced by the installer)/' /root/bootfact-install-web.log

if [[ -n $MANAGER_BACKUP_SHARE ]]; then
  say "the manager's own backup: $MANAGER_BACKUP_SHARE"
  install -m 0644 "$SEED/manager-backup-recipient.pem" /etc/vmbackup/secrets-recipient.crt
  # The share becomes the storage target (mounted and written to once, as a test),
  # which is where the appliance backup writes; then the API reads the setting.
  run vmbackup storage --nfs "$MANAGER_BACKUP_SHARE" \
    || fail "the manager could not use $MANAGER_BACKUP_SHARE (does the export let this VM's address write as root?)"
  systemctl restart vmbackup-api || fail "vmbackup-api did not restart"
fi
if [[ -n $MANAGER_BACKUP_SHARE && $RESTORE -eq 0 ]]; then
  # The first bundle now, so a share or certificate that does not work is found
  # during the install rather than on the night it is needed.
  # It exits 0 with a WARNING line for a part it left out (the accounts' dump, a
  # secret it could not seal): a failure here, since the install promised all of it.
  vmbackup appliance --backup > "$STEP_LOG" 2>&1
  status=$?
  cat "$STEP_LOG"
  # Another installation's backups there are refused, never mixed or overwritten: an
  # earlier install of this host (removed and made again), or another host's. Said so,
  # with the two ways on (found on the 0.2.0 test install, 2026-11-23).
  if (( status != 0 )) && grep -q "other-identity" "$STEP_LOG"; then
    fail "$MANAGER_BACKUP_SHARE already holds another installation's manager backups (an earlier install, or another host's): give the install an empty export, or bring that manager back with --restore-manager"
  fi
  (( status == 0 )) || fail "the manager's first backup to $MANAGER_BACKUP_SHARE failed"
  ! grep -q "WARNING:" "$STEP_LOG" || fail "the manager's first backup left something out (above)"
  : > "$STEP_LOG"
fi

if command -v firewall-cmd >/dev/null 2>&1 && systemctl is-active --quiet firewalld; then
  firewall-cmd -q --permanent --add-service=https && firewall-cmd -q --permanent --add-service=http && firewall-cmd -q --reload
fi

# What the host may ask of this VM (bootfact-kvm-install.sh --reset-admin-password,
# --update): the account 'bootfact-host' (cloud-init made it, its key forced to the
# host command from the host's private address) may run that command as root for
# the requests it lists, which it writes into its own sudo rule.
if id bootfact-host >/dev/null 2>&1; then
  bash "$BUNDLE_DIR/deploy/kvm/manager-host-command.sh" --install || fail "could not install the host's command"
fi

if [[ $RESTORE -eq 1 ]]; then
  # The share's bundles, said now: the host sends the key only to a manager that sees one.
  vmbackup appliance --list > "$STEP_LOG" 2>&1 || fail "the manager cannot read its backups on $MANAGER_BACKUP_SHARE"
  grep -qE "^(Bundles:|Sibling series)" "$STEP_LOG" || fail "no backup of a manager on $MANAGER_BACKUP_SHARE"
  : > "$STEP_LOG"
  date -u +%Y-%m-%dT%H:%M:%SZ > /etc/vmbackup/restore-pending
  say "installed; waiting for the host to send the backup's key"
  echo "BOOTFACT-READY" | tee -a "$CONSOLE" >/dev/null 2>&1 || true
  echo "manager ready to be restored"
  exit 0
fi

say "waiting for the agent's first report (it is still installing; up to $((AGENT_WAIT_SECONDS / 60)) minutes)"
token=$(cat /etc/vmbackup/api.token)
deadline=$((SECONDS + AGENT_WAIT_SECONDS))
reported=""
while (( SECONDS < deadline )); do
  systemctl start vmbackup-sites.service 2>/dev/null
  reported=$(curl -s -H "X-API-Token: $token" http://127.0.0.1:8088/api/v1/sites \
    | python3 -c 'import json,sys
d=json.load(sys.stdin); print(next((s.get("last_report_utc") or "") for s in d.get("sites", []) if s.get("name") == sys.argv[1]))' "$SITE" 2>/dev/null)
  [[ -n $reported ]] && break
  sleep 30
done
[[ -n $reported ]] || fail "the agent at $AGENT_IP has not reported in $((AGENT_WAIT_SECONDS / 60)) minutes (on the host: virsh console bootfact-agent)"
say "the agent reported at $reported"
# The first copy of its journal now rather than at the hourly timer, so the first
# dashboard does not say its logs were never copied here. The agent reports before
# it takes the journal key and closes its first file (agent-firstboot.sh), so a copy
# straight after the report can find nothing (install recording, 2026-11-10: the
# report at 02:20:01Z, the rotation and the copy both at 02:20:17Z): it is tried
# until a file is here, for five minutes, and after that left to the hourly timer.
for _ in $(seq 15); do
  systemctl start vmbackup-journals.service 2>/dev/null || true
  compgen -G "/var/lib/vmbackup/journals/$SITE/*/*.journal.zst" >/dev/null && break
  sleep 20
done
# The agent's ClamAV signatures soon too, not at the two-hourly round, so its first
# system scan has them. Not now: a round sends only to an agent whose report shows
# its system scan, which the agent sets up after its first report (2026-11-10: a
# round at 02:20:29Z had the report of 02:20:01Z, without one, and sent nothing).
# In 20 minutes, with a report fetched then.
systemd-run --quiet --on-active=20min --unit=bootfact-first-signatures \
  /bin/sh -c 'systemctl start vmbackup-sites.service; systemctl start vmbackup-signatures.service' \
  2>/dev/null || true
echo "BOOTFACT-READY" | tee -a "$CONSOLE" >/dev/null 2>&1 || true
echo "manager ready"
