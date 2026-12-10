#!/bin/bash
# Build the bundle the docker agent is installed with (the project's design notes):
# the vmbackup package, the intake and job-runner scripts with the forced
# command, this directory's units, installer and projects.yaml, and the
# manager's two public keys (report fetch, dispatch).
#
#   deploy/docker/build-bundle.sh [commit|folder] [output.tgz]
#
# From a commit of this checkout or an unpacked release (deploy/source.sh).
set -euo pipefail
OUT=${2:-docker-agent.tgz}
REPO=$(cd "$(dirname "$0")/../.." && pwd)
# shellcheck source=../source.sh
. "$REPO/deploy/source.sh"
source_init "$REPO" "${1:-}" || exit 1
FETCH_KEY=${FETCH_KEY:-/etc/vmbackup/site-fetch.key.pub}
DISPATCH_KEY=${DISPATCH_KEY:-/etc/vmbackup/dispatch.key.pub}
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
B=$WORK/docker-agent
mkdir -p "$B"
source_extract "$B" backend/vmbackup deploy/agent/site-intake.py \
    deploy/agent/site-jobs.py deploy/agent/site-bootcheck.py deploy/agent/vmbackup-agent-jobs-forced deploy/docker \
    deploy/journals/vmbackup-journal-share deploy/systemd/vmbackup-repository-mount.service
mv "$B/backend/vmbackup" "$B/vmbackup"
# Which commit this code is (vmbackup.build): the agent puts it in its report.
printf '"""Written when this code was built; see vmbackup.build."""\nCOMMIT = %s\nBUILT_UTC = %s\n' \
    "'$SRC_COMMIT'" "'$(date -u +%Y-%m-%dT%H:%M:%SZ)'" > "$B/vmbackup/_build.py"
mv "$B/deploy/agent/site-intake.py" "$B/deploy/agent/site-jobs.py" "$B/deploy/agent/site-bootcheck.py" \
    "$B/deploy/agent/vmbackup-agent-jobs-forced" "$B/deploy/journals/vmbackup-journal-share" \
    "$B/deploy/systemd/vmbackup-repository-mount.service" "$B/"
mv "$B/deploy/docker/"* "$B/"
rm -rf "$B/backend" "$B/deploy" "$B/build-bundle.sh"
cp "$FETCH_KEY" "$B/site-fetch.key.pub"
cp "$DISPATCH_KEY" "$B/dispatch.key.pub"
# The update key (deploy/docker/README, "Updates"): carried when the manager has
# one, so the installer can authorise it; without it the channel is not set up.
UPDATE_KEY=/etc/vmbackup/docker-update.key.pub
[ -f "$UPDATE_KEY" ] && cp "$UPDATE_KEY" "$B/docker-update.key.pub"
# The journal key (Hardening 4a): carried when the manager has one, so the
# installer pins it to vmbackup-journal-share and the manager keeps this host's
# journal (journals.hosts) - its audit trail off the machine.
JOURNALS_KEY=/etc/vmbackup/journals.key.pub
[ -f "$JOURNALS_KEY" ] && cp "$JOURNALS_KEY" "$B/journals.key.pub"
# The signing key (review item 6): SHA256SUMS is signed, so an agent applies only
# what this manager built - not whatever the update key, or a shell as the agent
# account, delivers. Its public half travels in the bundle for install-agent.sh to
# pin. UNSIGNED=1 builds without the signature, once, for an agent whose apply
# script predates signatures (it refuses any file SHA256SUMS does not list).
SIGNING_KEY=${SIGNING_KEY:-/etc/vmbackup/update-signing.key}
[ -f "$SIGNING_KEY.pub" ] && cp "$SIGNING_KEY.pub" "$B/update-signing.key.pub"
chmod 755 "$B/install-agent.sh"
# Every file, the installer included: it is the one that runs as root.
(cd "$B" && find . -type f ! -name SHA256SUMS ! -name SHA256SUMS.sig | sort | xargs sha256sum > SHA256SUMS)
if [ -f "$SIGNING_KEY" ] && [ "${UNSIGNED:-0}" != 1 ]; then
    ssh-keygen -q -Y sign -f "$SIGNING_KEY" -n bootfact-update "$B/SHA256SUMS"
    echo "signed SHA256SUMS with $SIGNING_KEY"
else
    if [ "${UNSIGNED:-0}" = 1 ]; then why="UNSIGNED=1"; else why="no $SIGNING_KEY"; fi
    echo "NOT signed ($why)" >&2
fi
tar czf "$OUT" -C "$WORK" docker-agent
echo "built $OUT from $SRC_SHORT ($SRC_KIND)"
