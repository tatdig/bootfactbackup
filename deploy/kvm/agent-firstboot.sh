#!/bin/bash
# First boot of the KVM release's agent VM (Ubuntu 24.04 cloud image).
#
# Run once by cloud-init (runcmd), as root, from the extracted release bundle.
# bootfact-kvm-install.sh put everything it needs on the seed disk, which
# cloud-init's runcmd copied to SEED (root-only):
#
#   SEED/bootfact.env       SITE, HOST_IP, AGENT_IP, MANAGER_IP, REPO_MOUNT (where
#                            the backups' share is mounted), BACKUP_SHARE (that
#                            share, SERVER:/EXPORT), AGENT_LAN_IP (the fixed LAN
#                            address it must have, static or reserved; empty
#                            behind NAT)
#   SEED/libvirt.key(.pub)   the agent's key into the host (host-setup.sh has it)
#   SEED/host.pub            the host's SSH host key, pinned for that login
#   SEED/fetch.pub           the manager's report key (a forced `cat`)
#   SEED/dispatch.pub        the manager's job key (forced, jobs only)
#   SEED/journals.pub        the manager's journal key (forced: list and copy the
#                            rotated journal files, from the manager's address only)
#   SEED/update.pub          the manager's update key (forced: take one bundle)
#   SEED/update-signing.pub  the only key whose signed bundles this agent applies
#
# Progress goes to the serial console, which the installer reads on the host:
# one "BOOTFACT agent: ..." line per step, and a last line
# "BOOTFACT-AGENT-READY" or "BOOTFACT-AGENT-FAILED: <why>". Nothing secret is
# written there.
set -uo pipefail

SEED=${SEED:-/var/lib/bootfact-seed}
BUNDLE_DIR=${BUNDLE_DIR:-/root/bootfact}
CONSOLE=${CONSOLE:-/dev/ttyS0}
STAGE=/tmp/vmbackup-stage

say() { echo "BOOTFACT agent: $*" | tee -a "$CONSOLE" >/dev/null 2>&1 || true; echo "$*"; }
# A failed step says why on the console too: the last lines of what it printed
# (STEP_LOG), each prefixed so the installer shows them. A 'Password:' line (the
# web installer prints the admin password it made) is never among them.
STEP_LOG=/var/log/bootfact-step.log
run() { "$@" > "$STEP_LOG" 2>&1; local status=$?; cat "$STEP_LOG"; (( status == 0 )) && : > "$STEP_LOG"; return $status; }
fail() {
  if [[ -s $STEP_LOG ]]; then
    grep -av 'Password:' "$STEP_LOG" | tail -n 15 | sed 's/^/BOOTFACT detail: /' | tee -a "$CONSOLE" >/dev/null 2>&1 || true
  fi
  echo "BOOTFACT-AGENT-FAILED: $*" | tee -a "$CONSOLE" >/dev/null 2>&1 || true; echo "FAILED: $*" >&2; exit 1
}

[[ $EUID -eq 0 ]] || fail "not run as root"
# shellcheck disable=SC1091
. "$SEED/bootfact.env" || fail "no $SEED/bootfact.env"
for name in SITE HOST_IP AGENT_IP MANAGER_IP REPO_MOUNT BACKUP_SHARE; do
  [[ -n ${!name:-} ]] || fail "$name is not set in bootfact.env"
done

# The NAS export names the agent's LAN address. A DHCP lease that gave another one
# (a reservation missing, or made for another MAC) would only fail later, at the
# mount, as "access denied": say it here, with what the LAN gave.
lan_ips() { ip -4 -o addr show scope global | awk '{split($4, a, "/"); print a[1]}' | grep -v "^${HOST_IP%.*}\\." | paste -sd, -; }
if [[ -n ${AGENT_LAN_IP:-} ]]; then
  say "checking the LAN address is $AGENT_LAN_IP"
  for _ in $(seq 60); do
    lan_ips | tr , '\n' | grep -qxF "$AGENT_LAN_IP" && break
    sleep 2
  done
  lan_ips | tr , '\n' | grep -qxF "$AGENT_LAN_IP" \
    || fail "the LAN gave $(got=$(lan_ips); echo "${got:-no address}"), not $AGENT_LAN_IP: check the DHCP reservation is for this VM's MAC address ($(cat /sys/class/net/*/address 2>/dev/null | grep -v '^00:00' | paste -sd' ' -))"
fi

say "checking the bundle"
(cd "$BUNDLE_DIR" && sha256sum --quiet -c SHA256SUMS) || fail "the bundle's checksums do not match"

say "staging the agent"
rm -rf "$STAGE"; mkdir -p "$STAGE"
tar czf "$STAGE/vmbackup-pkg.tgz" -C "$BUNDLE_DIR/backend" vmbackup || fail "could not pack the agent package"
# The libraries' versions and hashes: the agent's venv takes nothing else from PyPI.
cp "$BUNDLE_DIR/deploy/requirements.lock" "$STAGE/" || fail "the bundle lacks deploy/requirements.lock"
for f in site-intake.py site-jobs.py site-bootcheck.py vmbackup-agent-jobs-forced vmbackup-agent-init; do
  cp "$BUNDLE_DIR/deploy/agent/$f" "$STAGE/" || fail "the bundle lacks deploy/agent/$f"
done
# Hyper-V's push schedule is not in the release; a bundle built from the whole
# repository still has it, and the template installs it only when staged.
[ -f "$BUNDLE_DIR/deploy/hyperv/site-schedule.py" ] && cp "$BUNDLE_DIR/deploy/hyperv/site-schedule.py" "$STAGE/"
for u in intake jobs bootcheck schedule scrub; do
  cp "$BUNDLE_DIR/deploy/systemd/vmbackup-$u.service" "$BUNDLE_DIR/deploy/systemd/vmbackup-$u.timer" "$STAGE/" \
    || fail "the bundle lacks the vmbackup-$u units"
done
cp "$BUNDLE_DIR/deploy/restore-workstation/vmbackup-chainview.py" "$STAGE/" \
  || fail "the bundle lacks vmbackup-chainview.py"
cp "$BUNDLE_DIR/deploy/systemd/vmbackup-repository-mount.service" "$STAGE/" \
  || fail "the bundle lacks vmbackup-repository-mount.service"

say "installing packages and the agent (a few minutes)"
run bash "$BUNDLE_DIR/deploy/ubuntu/prepare-agent-guest.sh" --appliance --stage "$STAGE" \
  || fail "prepare-agent-guest.sh --appliance failed (its output is in /var/log/cloud-init-output.log)"

say "the agent's key into the host, and the host's key pinned"
install -d -m 0700 /root/.ssh
install -m 0600 "$SEED/libvirt.key" /root/.ssh/bootfact_libvirt
install -m 0644 "$SEED/libvirt.key.pub" /root/.ssh/bootfact_libvirt.pub
printf '%s %s\n' "$HOST_IP" "$(cut -d' ' -f1,2 "$SEED/host.pub")" > /root/.ssh/known_hosts_libvirt
chmod 0644 /root/.ssh/known_hosts_libvirt

if [ -f "$SEED/trusted-ca.pem" ]; then
  say "trusting the organisation's CAs (--ca-file)"
  run bash "$BUNDLE_DIR/deploy/trust-ca.sh" "$SEED/trusted-ca.pem" || fail "could not trust the given CA file"
fi

say "making this the agent of site $SITE"
# Its scan kit (the weekly system scan, set up below with this appliance's values).
export SYSCAN_KIT="$BUNDLE_DIR/deploy/clamav"
# The backups on the share, never on this VM's disk (vmbackup-agent-init mounts it,
# with an NFS identity of this site's own, and proves it writable as root first).
say "the backups' share: $BACKUP_SHARE at $REPO_MOUNT"
run vmbackup-agent-init --site "$SITE" --hypervisor libvirt --host "$HOST_IP" \
  --nas "$BACKUP_SHARE" --nas-mount "$REPO_MOUNT" \
  --hostname bootfact-agent --appliance-key "$SEED/fetch.pub" --dispatch-key "$SEED/dispatch.pub" \
  --manager-from "$MANAGER_IP" --no-grow --force \
  || fail "vmbackup-agent-init failed; most often the share: $BACKUP_SHARE must be read-write for this agent's address, root not squashed, NFS 4.2 (the lines above say which)"
# The repository folder now, not at the first backup: the desk waits for it during
# the install (found on the 0.2.0 test install, 2026-11-23: dropped with the backup
# disk, and a new install with --desk timed out). Closed to all but root (vmbackup.repoperms).
install -d -m 0700 "$REPO_MOUNT/vmbackup/repository" \
  || fail "could not make $REPO_MOUNT/vmbackup/repository on the share"

say "the manager's journal key: it copies this agent's logs off the machine"
# As every sealed agent has it (Hardening 4a, seal-machine.sh): the key can list and
# copy rotated journal files and nothing else, and only from the manager.
install -m 0755 -o root -g root "$BUNDLE_DIR/deploy/journals/vmbackup-journal-share" /usr/local/bin/vmbackup-journal-share \
  || fail "the bundle lacks deploy/journals/vmbackup-journal-share"
usermod --append --groups systemd-journal operator || fail "could not put operator in systemd-journal"
keys=/home/operator/.ssh/authorized_keys
grep -v -e 'vmbackup-journals-key$' "$keys" > "$keys.new" || true
printf 'restrict,from="%s",command="/usr/local/bin/vmbackup-journal-share" %s vmbackup-journals-key\n' \
  "$MANAGER_IP" "$(cut -d' ' -f1,2 "$SEED/journals.pub")" >> "$keys.new"
install -m 0600 -o operator -g operator "$keys.new" "$keys" && rm -f "$keys.new" || fail "could not install the journal key"
# A closed journal file now, for the manager's first copy at the end of its own
# first boot; from here journald closes one hourly (vmbackup-logging baseline).
journalctl --rotate >/dev/null 2>&1 || true

say "the signed update channel: the manager updates this agent with bundles it signed"
# As enable-signed-updates.sh sets it up on any other agent (Hardening 4b), with the
# keys the installer made; from the manager's address only.
UPDATE_STAGE=$(mktemp -d)
cp "$BUNDLE_DIR/deploy/docker/vmbackup-agent-update-forced" "$BUNDLE_DIR/deploy/docker/vmbackup-agent-update-apply" "$UPDATE_STAGE/" \
  || fail "the bundle lacks the update channel's scripts (deploy/docker)"
run bash "$BUNDLE_DIR/deploy/agent/agent-enable-updates.sh" operator "$(cut -d' ' -f1,2 "$SEED/update.pub")" \
  "$(cut -d' ' -f1,2 "$SEED/update-signing.pub")" "$MANAGER_IP" "$UPDATE_STAGE" \
  || fail "could not set up the update channel"

say "the weekly malware scan of this agent's own system"
# ClamAV's signatures come from the manager over the job key (vmbackup-agent-jobs-forced),
# into a folder that key's account owns; this VM never reaches ClamAV's servers.
# The backups' share is left out. Tried hourly, it starts only when no backup, intake,
# boot check or sweep runs and the next scheduled backup (the agent's schedule copy)
# is further off than a scan takes: the idle hours between the night's backups.
run bash "$BUNDLE_DIR/deploy/clamav/install-syscan.sh" --database /var/lib/vmbackup-syscan/db --owner operator \
  --exclude "$REPO_MOUNT" --freshclam-off \
  --busy "vmbackup-jobs.service vmbackup-intake.service vmbackup-bootcheck.service vmbackup-scrub.service" \
  --next-work "/opt/vmbackup/venv/bin/python /usr/local/bin/vmbackup-site-jobs.py next-slot" \
  || fail "could not set up the system scan (deploy/clamav/install-syscan.sh)"

say "checking the way into the host"
run virsh -c "qemu+ssh://bootfact@$HOST_IP/system?keyfile=/root/.ssh/bootfact_libvirt" list --all \
  || fail "the agent cannot reach libvirt on $HOST_IP: run host-setup.sh --check on the host"

shred -u "$SEED/libvirt.key" 2>/dev/null || rm -f "$SEED/libvirt.key"
echo "BOOTFACT-AGENT-READY" | tee -a "$CONSOLE" >/dev/null 2>&1 || true
echo "agent ready"
