#!/bin/bash
# Build the bundle a remote Operator Desktop is updated with (add-desk.sh --remote:
# a desk on a Docker host whose manager runs elsewhere). Its top folder, desk-remote,
# is the release itself - SHA256SUMS over every file, signed with
# /etc/vmbackup/update-signing.key, and the commit in backend/vmbackup/_build.py -
# with desk-remote-install.sh as its install.sh. The Docker host's update channel
# applies it (vmbackup-agent-update-apply, kind desk-remote; never unsigned), and
# the desk is built again from it with the options it was added with.
#
#   deploy/docker/build-desk-remote-bundle.sh [commit|folder] [output.tgz]
#
# From a commit of this checkout or an unpacked release (deploy/source.sh), as the
# agents' bundles; deploy/update-agents.sh builds and sends it.
set -euo pipefail
OUT=${2:-desk-remote.tgz}
REPO=$(cd "$(dirname "$0")/../.." && pwd)
# shellcheck source=../source.sh
. "$REPO/deploy/source.sh"
source_init "$REPO" "${1:-}" || exit 1
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
B=$WORK/desk-remote
mkdir -p "$B"
# The whole tree: the desk's image is built from it as from a release.
source_extract "$B" .
rm -f "$B/SHA256SUMS" "$B/SHA256SUMS.sig"
printf '"""Written when this code was built; see vmbackup.build."""\nCOMMIT = %s\nBUILT_UTC = %s\n' \
    "'$SRC_COMMIT'" "'$(date -u +%Y-%m-%dT%H:%M:%SZ)'" > "$B/backend/vmbackup/_build.py"
cp "$B/deploy/docker/desk-remote-install.sh" "$B/install.sh"
chmod 755 "$B/install.sh"
# The fleet's CAs (the manager's /etc/vmbackup/trusted-ca), signed with the rest.
fleet_ca_into "$B"
(cd "$B" && find . -type f ! -name SHA256SUMS ! -name SHA256SUMS.sig | LC_ALL=C sort | xargs -d '\n' sha256sum > SHA256SUMS)
SIGNING_KEY=${SIGNING_KEY:-/etc/vmbackup/update-signing.key}
if [ -f "$SIGNING_KEY" ]; then
    ssh-keygen -q -Y sign -f "$SIGNING_KEY" -n bootfact-update "$B/SHA256SUMS"
    echo "signed SHA256SUMS with $SIGNING_KEY"
else
    echo "NOT signed (no $SIGNING_KEY): the Docker host refuses this bundle" >&2
fi
tar czf "$OUT" -C "$WORK" desk-remote
echo "built $OUT from $SRC_SHORT ($SRC_KIND)"
