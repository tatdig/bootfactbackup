#!/bin/bash
# Build the bundle an Operator Desktop VM is updated with (a KVM release's desk):
# the desk's tools and the manager's modules they use, laid out as the release is,
# with desk-update-install.sh as its install.sh. SHA256SUMS covers every file and is
# signed with /etc/vmbackup/update-signing.key; the desk applies nothing else
# (vmbackup-agent-update-apply, the agents' channel, kind desk-update).
#
#   deploy/restore-workstation/build-desk-update.sh [commit|folder] [output.tgz]
#
# From a commit of this checkout, or from an unpacked release (deploy/source.sh), as
# build-agent-update.sh. deploy/update-agents.sh builds and sends it; a desk in a
# container is updated with its image instead (deploy/container/upgrade.sh).
set -euo pipefail
OUT=${2:-desk-update.tgz}
REPO=$(cd "$(dirname "$0")/../.." && pwd)
# shellcheck source=../source.sh
. "$REPO/deploy/source.sh"
source_init "$REPO" "${1:-}" || exit 1
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
B=$WORK/desk-update
mkdir -p "$B"
# Everything install-desk.sh reads from its source (a test keeps this list whole).
source_extract "$B" deploy/restore-workstation deploy/clamav backend/vmbackup deploy/branding/bootfact-mark.svg \
    deploy/trust-ca.sh
printf '"""Written when this code was built; see vmbackup.build."""\nCOMMIT = %s\nBUILT_UTC = %s\n' \
    "'$SRC_COMMIT'" "'$(date -u +%Y-%m-%dT%H:%M:%SZ)'" > "$B/backend/vmbackup/_build.py"
cp "$B/deploy/restore-workstation/desk-update-install.sh" "$B/install.sh"
chmod 755 "$B/install.sh"
# The fleet's CAs (the manager's /etc/vmbackup/trusted-ca), signed with the rest.
fleet_ca_into "$B"
(cd "$B" && find . -type f ! -name SHA256SUMS ! -name SHA256SUMS.sig | sort | xargs sha256sum > SHA256SUMS)
SIGNING_KEY=${SIGNING_KEY:-/etc/vmbackup/update-signing.key}
if [ -f "$SIGNING_KEY" ]; then
    ssh-keygen -q -Y sign -f "$SIGNING_KEY" -n bootfact-update "$B/SHA256SUMS"
    echo "signed SHA256SUMS with $SIGNING_KEY"
else
    echo "NOT signed (no $SIGNING_KEY): a desk refuses this bundle" >&2
fi
tar czf "$OUT" -C "$WORK" desk-update
echo "built $OUT from $SRC_SHORT ($SRC_KIND)"
