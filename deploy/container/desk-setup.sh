#!/bin/bash
# The Docker desk's setup (Containerfile.desk), at every start of the container,
# run by desk-supervise.py before any service:
# the desk account's password from its secret, then install-desk.sh --docker from
# the release in the image, with the manager's keys and the address it connects
# from. At every start, not once: a new image (a new release) installs its own
# tools, and install-desk.sh changes nothing that is already as it should be.
#
# Read from /etc/bootfact-desk (add-desk.sh writes it on the host, mounted
# read-only): desk.env (BOOTFACT_MANAGER_IP, DESK_FETCH_KEY, DESK_ACCESS_KEY) and
# desk.pass (the desktop's password, root-only).
set -euo pipefail
CONF=/etc/bootfact-desk
say() { echo "BOOTFACT desk: $*"; }

if [[ -s $CONF/desk.pass ]]; then
  printf 'desk:%s\n' "$(cat "$CONF/desk.pass")" | chpasswd || { echo "BOOTFACT-DESK-FAILED: the password"; exit 1; }
fi
# The organisation's CAs (any PEM in the mounted folder's trusted-ca/, or the fleet's
# a remote desk's update put there): trusted at every start, the store being the image's.
if [[ -d $CONF/trusted-ca ]]; then
  bash /opt/bootfact/deploy/trust-ca.sh --sync "$CONF/trusted-ca" || say "WARNING: the CAs in $CONF/trusted-ca were not trusted"
fi
args=(--source /opt/bootfact --user desk --docker)
if [[ -n ${DESK_FETCH_KEY:-} || -n ${DESK_ACCESS_KEY:-} ]]; then
  [[ -n ${BOOTFACT_MANAGER_IP:-} ]] || { echo "BOOTFACT-DESK-FAILED: no BOOTFACT_MANAGER_IP in $CONF/desk.env"; exit 1; }
  args+=(--manager-from "$BOOTFACT_MANAGER_IP")
fi
[[ -n ${DESK_FETCH_KEY:-} ]] && args+=(--fetch-key "$DESK_FETCH_KEY")
[[ -n ${DESK_ACCESS_KEY:-} ]] && args+=(--access-key "$DESK_ACCESS_KEY")
say "installing the desk's tools (install-desk.sh --docker)"
if bash /opt/bootfact/deploy/restore-workstation/install-desk.sh "${args[@]}"; then
  echo "BOOTFACT-DESK-READY"
else
  echo "BOOTFACT-DESK-FAILED: install-desk.sh (journalctl -u bootfact-desk-setup in the container)"
  exit 1
fi
