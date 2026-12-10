#!/bin/bash
# Build the KVM release bundle: everything bootfact-kvm-install.sh puts into the
# two VMs, from one commit of this repository.
#
#   deploy/kvm/build-bundle.sh [commit] [output.tgz]
#
# The bundle is the public release at that commit, with vmbackup/_build.py saying
# which commit it is, and a SHA256SUMS over every file. The installer checks the
# sums before it uses anything. During development the bundle is handed over by
# hand; at the launch it is the published release.
#
# A published release is signed: RELEASE_SIGN=1 signs SHA256SUMS with the release
# key - the first key in deploy/release-signers that your ssh-agent holds (log in
# with ssh -A; the private key never leaves your machine), or RELEASE_KEY=FILE. A
# manager installed from a signed release takes later ones only signed
# (deploy/verify-release.sh). Without it the bundle is an unsigned development
# build, which the installer takes only with --unsigned.
#
# In the private repository the release is made first (deploy/publish/export-
# codeberg.py --release --prove, about two minutes): the other agents' code and
# this estate's names never reach a bundle (found 2026-10-29: bundles built from
# the whole repository carried both). In the public repository, which has no
# deploy/publish/, the tree at that commit is the release already.
set -euo pipefail
COMMIT=${1:-HEAD}
# The file is named for the release's version, for example bootfact-0.2.0.tgz.
VERSION=$(git -C "$(dirname "$0")/../.." show "$COMMIT:backend/pyproject.toml" | sed -n 's/^version = "\(.*\)"$/\1/p')
[[ -n $VERSION ]] || { echo "backend/pyproject.toml at $COMMIT names no version" >&2; exit 1; }
OUT=${2:-bootfact-$VERSION.tgz}
REPO=$(cd "$(dirname "$0")/../.." && pwd)
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
# The release's name, Bootfact, for its folder too.
B=$WORK/bootfact
mkdir -p "$B"
PARTS=(backend frontend deploy docs/ADMIN-GUIDE.md docs/OPERATOR-GUIDE.md README.md)
EXPORT=$REPO/deploy/publish/export-codeberg.py
if [[ -f $EXPORT ]]; then
  PYTHON=${PYTHON:-$REPO/.venv/bin/python}
  [[ -x $PYTHON ]] || PYTHON=python3
  # An unsigned development build may carry unfinished documents (--draft); a signed
  # release passes every gate the export has.
  DRAFT=(--draft)
  [[ ${RELEASE_SIGN:-} == 1 || -n ${RELEASE_KEY:-} ]] && DRAFT=()
  "$PYTHON" "$EXPORT" "$WORK/public" --commit "$COMMIT" --release --prove "${DRAFT[@]}" >"$WORK/export.log" 2>&1 || {
    tail -20 "$WORK/export.log" >&2
    echo "the release export failed: no bundle (full log above, last lines)" >&2
    exit 1
  }
  (cd "$WORK/public" && tar cf - --exclude=__pycache__ --exclude='*.pyc' "${PARTS[@]}") | tar x -C "$B"
else
  git -C "$REPO" archive "$COMMIT" "${PARTS[@]}" | tar x -C "$B"
fi
# Nothing of the other agents, and not the export's own rules (what it hides, and how).
for private in backend/vmbackup/{vmwarecapture,vmwareboot,pvecapture,pveboot,hypervrct,windowspc,linuxcapture}.py \
               deploy/hyperv/host-push.ps1 deploy/proxmox deploy/vmware deploy/windows deploy/publish; do
  if [[ -e $B/$private ]]; then
    echo "refusing to build: $private is in the bundle" >&2
    exit 1
  fi
done
SHA=$(git -C "$REPO" rev-parse "$COMMIT")
printf '"""Written when this code was built; see vmbackup.build."""\nCOMMIT = %s\nBUILT_UTC = %s\n' \
    "'$SHA'" "'$(date -u +%Y-%m-%dT%H:%M:%SZ)'" > "$B/backend/vmbackup/_build.py"
(cd "$B" && find . -type f ! -name SHA256SUMS | sort | xargs -d '\n' sha256sum > SHA256SUMS)
. "$B/deploy/source.sh"
SIGNERS=$B/deploy/release-signers
SIGNED="UNSIGNED: a development build"
if [[ ${RELEASE_SIGN:-} == 1 || -n ${RELEASE_KEY:-} ]]; then
  [[ -f $SIGNERS ]] || { echo "refusing to sign: the release names no keys (deploy/release-signers)" >&2; exit 1; }
  KEY=${RELEASE_KEY:-}
  if [[ -z $KEY ]]; then
    # The release key the agent holds, written out for ssh-keygen -Y sign -f.
    held=$(ssh-add -L 2>/dev/null) || { echo "refusing to sign: no ssh-agent (log in with ssh -A, and keep SSH_AUTH_SOCK through sudo)" >&2; exit 1; }
    while read -r line; do
      key=$(printf '%s\n' "$line" | grep -oE '(sk-)?(ssh|ecdsa)-[^ ]+ [A-Za-z0-9+/=]+' | head -1) || continue
      if [[ -n $key ]] && grep -qF "$key" <<<"$held"; then
        KEY=$WORK/release-key.pub; printf '%s\n' "$key" > "$KEY"; break
      fi
    done < <(grep -v '^#' "$SIGNERS")
    [[ -n $KEY ]] || { echo "refusing to sign: your ssh-agent holds none of the keys in deploy/release-signers" >&2; exit 1; }
  fi
  ssh-keygen -q -Y sign -n "$RELEASE_NAMESPACE" -f "$KEY" "$B/SHA256SUMS" \
    || { echo "refusing to build: the signature failed" >&2; exit 1; }
  release_signature "$B" "$SIGNERS" >/dev/null \
    || { echo "refusing to build: the signature is not by a key the release names (deploy/release-signers)" >&2; exit 1; }
  SIGNED="signed by $(ssh-keygen -lf "$KEY" | cut -d' ' -f2)"
fi
release_sums "$B" strict || { echo "refusing to build: the tree does not match its own sums" >&2; exit 1; }
# The release can update what it installs: both kinds of agent bundle build from
# this tree alone, unsigned and with throwaway keys (found 2026-10-30: the release
# had no agent update builder, so an installed agent could never be updated).
mkdir "$WORK/selfcheck"
ssh-keygen -q -t ed25519 -N "" -C selfcheck -f "$WORK/selfcheck/key"
export RELEASE_SIGNERS=/nonexistent
SIGNING_KEY=/nonexistent bash "$B/deploy/agent/build-agent-update.sh" "$B" "$WORK/selfcheck/agent.tgz" >/dev/null 2>&1 \
  || { echo "refusing to build: the release cannot build a VM agent's update" >&2; exit 1; }
SIGNING_KEY=/nonexistent FETCH_KEY=$WORK/selfcheck/key.pub DISPATCH_KEY=$WORK/selfcheck/key.pub \
  bash "$B/deploy/docker/build-bundle.sh" "$B" "$WORK/selfcheck/docker.tgz" >/dev/null 2>&1 \
  || { echo "refusing to build: the release cannot build a Docker agent's update" >&2; exit 1; }
if tar tzf "$WORK/selfcheck/agent.tgz" | grep -qE '/(windows-add\.py|linux-add\.py|convert-vma-runs\.py|site-schedule\.py|agent-init-hypervisors\.sh|vmwarecapture\.py)$'; then
  echo "refusing to build: the release's agent update carries another agent's parts" >&2; exit 1
fi
tar czf "$OUT" -C "$WORK" bootfact
echo "built $OUT from $(git -C "$REPO" rev-parse --short "$COMMIT") ($(du -h "$OUT" | cut -f1)), the public release, $SIGNED"
