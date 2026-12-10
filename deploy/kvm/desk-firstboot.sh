#!/bin/bash
# First boot of the KVM release's Operator Desktop VM (Ubuntu 24.04 cloud image),
# made by bootfact-kvm-install.sh --desk (the project's design notes, step 6c).
#
# Run once by cloud-init (runcmd), as root, from the extracted release bundle.
# The installer put on the seed disk, copied to SEED (root-only):
#
#   SEED/bootfact.env      SITE, AGENT_IP, MANAGER_IP, DESK_IP, DESK_USER,
#                           DESK_SCRATCH_GIB, BACKUP_SHARE, DESK_LAN_IP (its
#                           fixed LAN address, static or reserved)
#   SEED/fetch.pub          the manager's report key: here, root's, pinned to
#                           `vmbackup-scan exchange` (the scan verdicts)
#   SEED/desk-access.pub    the manager's desk-access key (the operators' tunnel keys)
#   SEED/update.pub          the manager's update key (forced: take one bundle), as the agent's
#   SEED/update-signing.pub  the only key whose signed bundles this desk applies
#
# The desk reads the backups read-only from the NAS: BACKUP_SHARE/vmbackup, which the
# NAS exports read-only to this desk's fixed LAN address (--desk-address), as the
# other sites' desks mount their sites' shares. install-desk.sh proves the NAS
# refuses a write before it mounts it.
#
# Progress goes to the serial console, which the installer reads on the host:
# "BOOTFACT desk: ..." per step, and a last line "BOOTFACT-DESK-READY" or
# "BOOTFACT-DESK-FAILED: <why>". Nothing secret is written there.
set -uo pipefail
SEED=${SEED:-/var/lib/bootfact-seed}
BUNDLE_DIR=${BUNDLE_DIR:-/root/bootfact}
CONSOLE=${CONSOLE:-/dev/ttyS0}
AGENT_WAIT_SECONDS=${AGENT_WAIT_SECONDS:-2400}
say() { echo "BOOTFACT desk: $*" | tee -a "$CONSOLE" >/dev/null 2>&1 || true; echo "$*"; }
STEP_LOG=/var/log/bootfact-step.log
run() { "$@" > "$STEP_LOG" 2>&1; local status=$?; cat "$STEP_LOG"; (( status == 0 )) && : > "$STEP_LOG"; return $status; }
fail() {
  if [[ -s $STEP_LOG ]]; then
    grep -av 'Password:' "$STEP_LOG" | tail -n 15 | sed 's/^/BOOTFACT detail: /' | tee -a "$CONSOLE" >/dev/null 2>&1 || true
  fi
  echo "BOOTFACT-DESK-FAILED: $*" | tee -a "$CONSOLE" >/dev/null 2>&1 || true; echo "FAILED: $*" >&2; exit 1
}

[[ $EUID -eq 0 ]] || fail "not run as root"
# shellcheck disable=SC1091
. "$SEED/bootfact.env" || fail "no $SEED/bootfact.env"
for name in SITE AGENT_IP MANAGER_IP DESK_IP DESK_USER DESK_SCRATCH_GIB BACKUP_SHARE; do
  [[ -n ${!name:-} ]] || fail "$name is not set in bootfact.env"
done
SHARE="$BACKUP_SHARE/vmbackup"

# The NAS exports the backups to the desk's LAN address alone. A DHCP lease that gave
# another one (a reservation missing, or made for another MAC) would only fail
# later, at the mount: say it here, with what the LAN gave.
lan_ips() { ip -4 -o addr show scope global | awk '{split($4, a, "/"); print a[1]}' | grep -v "^${DESK_IP%.*}\\." | paste -sd, -; }
if [[ -n ${DESK_LAN_IP:-} ]]; then
  say "checking the LAN address is $DESK_LAN_IP"
  for _ in $(seq 60); do
    lan_ips | tr , '\n' | grep -qxF "$DESK_LAN_IP" && break
    sleep 2
  done
  lan_ips | tr , '\n' | grep -qxF "$DESK_LAN_IP" \
    || fail "the LAN gave $(got=$(lan_ips); echo "${got:-no address}"), not $DESK_LAN_IP: check the DHCP reservation is for this VM's MAC address ($(cat /sys/class/net/*/address 2>/dev/null | grep -v '^00:00' | paste -sd' ' -))"
fi

say "checking the bundle"
(cd "$BUNDLE_DIR" && sha256sum --quiet -c SHA256SUMS) || fail "the bundle's checksums do not match"

say "the desktop: Remote Desktop, and the kernel readable for libguestfs"
# libguestfs builds its small VM from the host's kernel, which Ubuntu makes root-only.
for k in /boot/vmlinuz-*; do dpkg-statoverride --update --add root root 0644 "$k" 2>/dev/null || chmod 0644 "$k"; done
adduser xrdp ssl-cert >/dev/null || fail "could not give xrdp its certificate"
systemctl enable --now xrdp >/dev/null 2>&1 || fail "xrdp did not start"
home=$(getent passwd "$DESK_USER" | cut -d: -f6)
[[ -n $home && -d $home ]] || fail "no account $DESK_USER"
printf 'startxfce4\n' > "$home/.xsession" && chown "$DESK_USER:$DESK_USER" "$home/.xsession"
# ratarmount: a Docker backup's archives browsed as folders.
run sudo -u "$DESK_USER" -H pipx install ratarmount || say "ratarmount did not install (Docker archives open more slowly)"
sudo -u "$DESK_USER" -H pipx ensurepath >/dev/null 2>&1 || true
mkdir -p /mnt/repo /mnt/browse /srv/scratch

say "waiting for the agent's backups at $SHARE (it is still installing; up to $((AGENT_WAIT_SECONDS / 60)) minutes)"
mkdir -p /run/bootfact-probe
deadline=$((SECONDS + AGENT_WAIT_SECONDS))
ready=0
why="nothing was tried"
while (( SECONDS < deadline )); do
  if said=$(mount -t nfs -o ro,vers=4.2,soft,timeo=50,retrans=1 "$SHARE" /run/bootfact-probe 2>&1); then
    if [[ -d /run/bootfact-probe/repository ]]; then
      ready=1
    elif ! ls /run/bootfact-probe >/dev/null 2>&1; then
      # The folders are root's alone: a squashed root sees none of them (found on the
      # 0.2.0 test install, 2026-11-23, when the desk's export squashed root).
      why="it mounts, but this desk's root cannot read it: the export must map root to root (root not squashed)"
    else
      why="it mounts, but holds no repository folder: the agent makes it at its first boot (virsh console bootfact-agent); if it did, vmbackup is a dataset of its own on the NAS, which the agent's mount does not reach into: make it a plain folder"
    fi
    umount /run/bootfact-probe
    (( ready )) && break
  else
    why="the NAS refused it (${said:-no reason given}): it must export it read-only to this desk's address"
  fi
  sleep 20
done
(( ready )) || fail "the backups at $SHARE were not ready in $((AGENT_WAIT_SECONDS / 60)) minutes: $why"

say "the desk's tools: ClamAV, opening and scanning backups, the manager's keys (a few minutes)"
# The organisation's CAs (--ca-file at the install), trusted before anything is reached.
CA_ARGS=()
[ -f "$SEED/trusted-ca.pem" ] && CA_ARGS=(--ca-file "$SEED/trusted-ca.pem")
run bash "$BUNDLE_DIR/deploy/restore-workstation/install-desk.sh" --source "$BUNDLE_DIR" "${CA_ARGS[@]}" --user "$DESK_USER" \
  --scratch-gib "$DESK_SCRATCH_GIB" --repo "$SITE=$SHARE" --manager-from "$MANAGER_IP" \
  --fetch-key "$(cut -d' ' -f1,2 "$SEED/fetch.pub")" --access-key "$(cut -d' ' -f1,2 "$SEED/desk-access.pub")" \
  --operator-address auto \
  || fail "install-desk.sh failed (its output is in /var/log/bootfact-firstboot.log)"

say "the signed update channel: the manager updates this desk with bundles it signed"
# The agents' channel (agent-enable-updates.sh), on an account of its own: not the
# operators' desk account, which could otherwise hand the apply an old signed bundle.
getent passwd sbupdate >/dev/null \
  || useradd --system --create-home --home-dir /var/lib/bootfact-update --shell /bin/bash sbupdate \
  || fail "could not make the update account"
UPDATE_STAGE=$(mktemp -d)
cp "$BUNDLE_DIR/deploy/docker/vmbackup-agent-update-forced" "$BUNDLE_DIR/deploy/docker/vmbackup-agent-update-apply" "$UPDATE_STAGE/" \
  || fail "the bundle lacks the update channel's scripts (deploy/docker)"
run bash "$BUNDLE_DIR/deploy/agent/agent-enable-updates.sh" sbupdate "$(cut -d' ' -f1,2 "$SEED/update.pub")" \
  "$(cut -d' ' -f1,2 "$SEED/update-signing.pub")" "$MANAGER_IP" "$UPDATE_STAGE" \
  || fail "could not set up the update channel"

echo "BOOTFACT-DESK-READY" | tee -a "$CONSOLE" >/dev/null 2>&1 || true
echo "desk ready"
# Into the system cloud-init upgraded, once: after this line reached the installer.
systemd-run --on-active=30 --unit bootfact-desk-reboot systemctl reboot >/dev/null 2>&1 || true
