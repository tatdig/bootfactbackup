#!/bin/bash
# A remote desk's update (build-desk-remote-bundle.sh), run as root by
# vmbackup-agent-update-apply once the bundle's signature and checksums hold: the
# desk is built again from this release with the options add-desk.sh --remote was
# run with (/opt/bootfact-desk/install.args, or $DESK_REMOTE_DIR), and the manager's
# keys it already holds. Its host key, password, verdicts and volumes stay.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
DIR=${DESK_REMOTE_DIR:-/opt/bootfact-desk}
ARGS=$DIR/install.args
[ -f "$ARGS" ] || { echo "refused: $ARGS is missing (a desk added before remote updates: run add-desk.sh --remote once by hand)"; exit 2; }
mapfile -t settings < "$ARGS"
# The fleet's CAs (the manager's /etc/vmbackup/trusted-ca), into the folder the
# desk's container mounts: it trusts exactly these at its next start (desk-setup.sh).
if [ -d "$HERE/trusted-ca" ] && [ -d "$DIR/desk" ]; then
  rm -rf "$DIR/desk/trusted-ca.new"
  cp -r "$HERE/trusted-ca" "$DIR/desk/trusted-ca.new"
  rm -rf "$DIR/desk/trusted-ca" && mv "$DIR/desk/trusted-ca.new" "$DIR/desk/trusted-ca"
fi
echo "building the desk again with: ${settings[*]}"
# The release's own signature is not checked again: the manager's, on this bundle,
# was (vmbackup-agent-update-apply). Its checksums are, by add-desk.sh.
bash "$HERE/deploy/docker/add-desk.sh" "${settings[@]}" --dir "$DIR" --via-update
