#!/bin/bash
# Build the bundle an agent is updated with: the vmbackup package and the
# site scripts the agent runs, with checksums and agent-update-install.sh as its
# install.sh. See the project's design notes, "Signed updates". SHA256SUMS covers
# every file, install.sh included, and is signed with
# /etc/vmbackup/update-signing.key: an agent on the signed channel applies
# nothing else (vmbackup-agent-update-apply).
#
#   deploy/agent/build-agent-update.sh [commit|folder] [output.tgz]
#
# From a commit of this checkout, or from an unpacked release (deploy/source.sh);
# with neither, from this checkout's HEAD or the release this script is in. The
# other agents' parts (the Windows and Linux computers', Proxmox's, Hyper-V's push
# schedule) go in when the source has them: the public release has none, and its
# bundle updates a KVM agent all the same.
set -euo pipefail
OUT=${2:-agent-update.tgz}
REPO=$(cd "$(dirname "$0")/../.." && pwd)
# shellcheck source=../source.sh
. "$REPO/deploy/source.sh"
source_init "$REPO" "${1:-}" || exit 1
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
B=$WORK/agent-update
mkdir -p "$B"
# What every agent runs: the bundle is refused without any of it.
EVERY=(deploy/agent/site-intake.py deploy/agent/site-jobs.py deploy/agent/site-bootcheck.py
    deploy/agent/vmbackup-agent-init deploy/agent/vmbackup-agent-jobs-forced
    deploy/systemd/vmbackup-jobs.service deploy/systemd/vmbackup-jobs.timer
    deploy/systemd/vmbackup-scrub.service deploy/systemd/vmbackup-scrub.timer
    deploy/systemd/serial-getty-needs-port.conf
    deploy/systemd/vmbackup-repository-mount.service deploy/systemd/repository-guard.conf
    deploy/systemd/repository-guard-jobs.conf
    deploy/restore-workstation/vmbackup-chainview.py
    deploy/docker/vmbackup-agent-update-forced deploy/docker/vmbackup-agent-update-apply
    deploy/clamav/vmbackup-syscan deploy/clamav/vmbackup-syscan.service deploy/clamav/vmbackup-syscan.timer
    deploy/clamav/install-syscan.sh deploy/trust-ca.sh)
# The other agents' parts, where the source carries them.
OTHERS=(deploy/hyperv/site-schedule.py deploy/hyperv/agent-init-hypervisors.sh deploy/windows/windows-add.py deploy/windows/setup-capture.sh
    deploy/linux/linux-add.py deploy/linux/vmbackup-linux-capture deploy/proxmox/convert-vma-runs.py)
PARTS=("${EVERY[@]}")
for part in "${OTHERS[@]}"; do
    source_has "$part" && PARTS+=("$part")
done
source_extract "$B" backend/vmbackup deploy/agent/agent-update-install.sh "${PARTS[@]}"
mv "$B/backend/vmbackup" "$B/vmbackup"
# Which commit this code is (vmbackup.build): the agent puts it in its report.
printf '"""Written when this code was built; see vmbackup.build."""\nCOMMIT = %s\nBUILT_UTC = %s\n' \
    "'$SRC_COMMIT'" "'$(date -u +%Y-%m-%dT%H:%M:%SZ)'" > "$B/vmbackup/_build.py"
for part in "${PARTS[@]}"; do
    mv "$B/$part" "$B/"
done
mv "$B/deploy/agent/agent-update-install.sh" "$B/install.sh"
rm -rf "$B/backend" "$B/deploy"
chmod 755 "$B/install.sh"
# The fleet's CAs (the manager's /etc/vmbackup/trusted-ca), signed with the rest.
fleet_ca_into "$B"
(cd "$B" && find . -type f ! -name SHA256SUMS ! -name SHA256SUMS.sig | sort | xargs sha256sum > SHA256SUMS)
SIGNING_KEY=${SIGNING_KEY:-/etc/vmbackup/update-signing.key}
if [ -f "$SIGNING_KEY" ]; then
    ssh-keygen -q -Y sign -f "$SIGNING_KEY" -n bootfact-update "$B/SHA256SUMS"
    echo "signed SHA256SUMS with $SIGNING_KEY"
else
    echo "NOT signed (no $SIGNING_KEY): an agent on the signed channel refuses this bundle" >&2
fi
tar czf "$OUT" -C "$WORK" agent-update
echo "built $OUT from $SRC_SHORT ($SRC_KIND)"
