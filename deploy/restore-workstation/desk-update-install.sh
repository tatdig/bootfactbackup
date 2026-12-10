#!/bin/bash
# A desk update's install.sh (build-desk-update.sh), run as root by
# vmbackup-agent-update-apply once the bundle's signature and checksums hold: the
# desk is installed again from this bundle with the options it was installed with
# (/etc/vmbackup-desk/install.args, written by install-desk.sh). Its mounts, its
# scratch disk, its keys and its tunnel keys stay as they are.
#
# Not in the middle of a malware scan (the update restarts ClamAV's units): it waits
# up to 30 minutes for a running one to end, then refuses, and the next update-agents.sh
# tries again.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
ARGS=/etc/vmbackup-desk/install.args
[ -f "$ARGS" ] || { echo "refused: $ARGS is missing (a desk installed before desk updates: install it again)"; exit 2; }
for _ in $(seq 1 "${DESK_UPDATE_WAIT_TRIES:-180}"); do
    systemctl is-active --quiet vmbackup-scan.service || break
    sleep 10
done
if systemctl is-active --quiet vmbackup-scan.service; then
    echo "refused: a malware scan is still running (vmbackup-scan.service); nothing changed"; exit 3
fi
mapfile -t settings < "$ARGS"
# The fleet's CAs first (the manager's /etc/vmbackup/trusted-ca, deploy/trust-ca.sh):
# what the install then reaches is checked against them.
if [ -d "$HERE/trusted-ca" ] && [ -f "$HERE/deploy/trust-ca.sh" ]; then
    bash "$HERE/deploy/trust-ca.sh" --sync "$HERE/trusted-ca" || echo "WARNING: the fleet's CAs were not synced (above)"
fi
echo "installing the desk again with: ${settings[*]}"
bash "$HERE/deploy/restore-workstation/install-desk.sh" --source "$HERE" "${settings[@]}"
