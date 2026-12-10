#!/bin/bash
# Update the docker agent from the manager, over the update key (the project's design notes,
# "Updates"). Builds the bundle from a commit and sends it as the key's only input;
# the agent checks every file against SHA256SUMS and runs the bundle's installer
# with the settings it was installed with. Its output comes back here.
#
#     deploy/docker/push-update.sh commit|folder host [account]
#
# The source is a commit of this checkout or an unpacked release (deploy/source.sh);
# the account is the one install-agent.sh made (--user, default backupagent).
set -euo pipefail
[ $# -ge 2 ] || { sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }
SOURCE=$1
HOST=$2
ACCOUNT=${3:-backupagent}
KEY=/etc/vmbackup/docker-update.key
[ -r "$KEY" ] || { echo "no update key at $KEY (see docs/CONTAINERS.md, Updates)" >&2; exit 1; }
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
# Signed when /etc/vmbackup/update-signing.key exists (UNSIGNED=1 passes through).
"$(dirname "$0")/build-bundle.sh" "$SOURCE" "$WORK/docker-agent.tgz"
ssh -i "$KEY" -o BatchMode=yes -o IdentitiesOnly=yes "$ACCOUNT@$HOST" < "$WORK/docker-agent.tgz"
