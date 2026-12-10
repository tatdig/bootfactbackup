#!/bin/bash
# Check a downloaded release before anything in it runs - from the release this
# manager already has, never from the new one:
#
#   /opt/vmbackup/release-check/verify-release.sh /root/bootfact-new
#   /opt/vmbackup/release-check/verify-release.sh /root/bootfact-new --upgrade [--check|...]
#
# --upgrade then runs the new release's deploy/upgrade-manager.sh with the options
# that follow, and only once the check passed: the one way to upgrade a manager that
# pins release keys from an unpacked release (docs/ADMIN-GUIDE.md). install.sh and
# upgrade-manager.sh keep this script in /opt/vmbackup/release-check; a KVM manager's
# host command and a Docker host's upgrade.sh run their own copy the same way.
#
# The new release must be signed by a key this manager pins in
# /etc/vmbackup/release-signers (written at install), match its SHA256SUMS, and
# hold nothing those do not name. A script of the new release cannot vouch for
# itself: whoever changed it could change its checks too, which is why this one
# runs from the old. A release that names other keys than the pin, signed by a
# pinned one, is how the project changes its keys: this says so, and the update
# pins them once it has gone through (release_repin), never this check.
set -euo pipefail
NEW=${1:-}
[ -n "$NEW" ] && [ -d "$NEW" ] || { sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }
NEW=$(cd "$NEW" && pwd)
shift
UPGRADE=0
if [ "${1:-}" = --upgrade ]; then UPGRADE=1; shift; fi
[ $# -eq 0 ] || [ "$UPGRADE" = 1 ] || { echo "unknown option: $1 (options for the upgrade go after --upgrade)" >&2; exit 2; }
. "$(dirname "$0")/source.sh"
PINNED=${RELEASE_SIGNERS:-/etc/vmbackup/release-signers}
[ -f "$PINNED" ] || { echo "this manager pins no release key ($PINNED is missing): it was installed from an unsigned development build, so there is nothing to check a release against" >&2; exit 1; }

release_sums "$NEW" strict
rc=0
said=$(release_signature "$NEW" "$PINNED") || rc=$?
case $rc in
  0) ;;
  2) echo "REFUSED: $NEW is not signed (no SHA256SUMS.sig): it is not a published release" >&2; exit 1 ;;
  *) echo "REFUSED: $NEW is not signed by a key in $PINNED: it is not a release of this project, or it was changed after it was signed" >&2; exit 1 ;;
esac
commit=$(sed -n "s/^COMMIT = '\([0-9a-f]\{40\}\)'\$/\1/p" "$NEW/backend/vmbackup/_build.py" 2>/dev/null)
[ -n "$commit" ] || { echo "REFUSED: $NEW does not say which commit it is" >&2; exit 1; }
echo "${said:-signed}"
echo "the release in $NEW is ${commit:0:7}: signed, and every file is as signed"

# The project's keys as this release names them: pinned only by the update, once it went through.
OFFERED=$NEW/deploy/release-signers
if release_keys_change "$OFFERED" "$PINNED"; then
  echo "this release changes the release keys, signed by a key pinned until now; once it is installed, $PINNED pins:"
  release_fingerprints "$OFFERED" | sed 's/^/  /'
fi
if [ "$UPGRADE" = 1 ]; then
  # The release just checked, by path: upgrade-manager.sh refuses to run otherwise
  # on a manager that pins keys, so following an old note cannot skip this check.
  echo ""
  exec env BOOTFACT_RELEASE_CHECKED="$NEW" "$NEW/deploy/upgrade-manager.sh" "$@"
fi
echo "Next: $0 $NEW --upgrade --check"
