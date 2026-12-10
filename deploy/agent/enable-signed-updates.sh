#!/bin/bash
# Put a VM agent on the signed update channel (Hardening 4, step 4b), once, from
# the manager. Afterwards deploy/update-agents.sh updates it the way the Docker
# agent is updated: the update key delivers one bundle, and the agent applies it
# only if this manager's update-signing key signed it - not whatever someone
# holding the key, or a shell as the agent account, sends.
#
#   deploy/agent/enable-signed-updates.sh                 every agent in config.yaml
#   deploy/agent/enable-signed-updates.sh ACME-PVE ACME-DESK  only these
#
# On the agent, as root:
#   /usr/local/bin/vmbackup-agent-update-forced    the key's one command
#   /usr/local/sbin/vmbackup-agent-update-apply    checks the signature, runs install.sh
#   /etc/vmbackup/update-allowed-signers           the signing key, pinned (0444)
#   /etc/sudoers.d/vmbackup-agent-update           the account may run the apply, nothing else
#   the account's authorized_keys                  the update key, from the manager only,
#                                                  forced to the first script
# Bundles keep the two scripts current; the pin, the rule and the key line are
# set here only. It logs in with LOGIN_KEY as LOGIN_USER: an administrator and
# their key (a private key file, or its .pub with the private half in your
# ssh-agent), or a new machine's build key (seal-machine.sh). The site's own
# account has had no sudo since step 4e. Running it again changes nothing.
set -uo pipefail

REPO=$(cd "$(dirname "$0")/../.." && pwd)
VENV=/opt/vmbackup-venv
LOGIN_KEY=${LOGIN_KEY:-}
LOGIN_USER=${LOGIN_USER:-}
[ -n "$LOGIN_KEY" ] && [ -n "$LOGIN_USER" ] \
  || { echo "set LOGIN_USER and LOGIN_KEY (an administrator, e.g. LOGIN_USER=localadmin LOGIN_KEY=~/.ssh/bootfact-localadmin.pub)" >&2; exit 1; }
# The update key: made for the Docker agent (the project's design notes, "Updates"), the
# channel's first user; on every agent it can only hand over a bundle.
UPDATE_KEY=/etc/vmbackup/docker-update.key.pub
SIGNING_KEY=/etc/vmbackup/update-signing.key.pub
# The addresses the agents see this manager connect from: MANAGER_FROM, else the
# list kept in /etc/vmbackup/update-from (one line, comma-separated; the KVM
# installer writes it), else this machine's own addresses - wrong behind NAT or a
# VPN, where the agent sees another one, so set the file once there.
FROM_FILE=/etc/vmbackup/update-from
if [ -z "${MANAGER_FROM:-}" ] && [ -r "$FROM_FILE" ]; then MANAGER_FROM=$(tr -d ' \n' < "$FROM_FILE"); fi
if [ -z "${MANAGER_FROM:-}" ]; then MANAGER_FROM=$(hostname -I | tr ' ' '\n' | grep -E '^[0-9.]+$' | paste -sd,); fi
[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 1; }
for f in "$UPDATE_KEY" "$SIGNING_KEY" "$LOGIN_KEY"; do
  [ -r "$f" ] || { echo "missing $f" >&2; exit 1; }
done
[[ "$MANAGER_FROM" =~ ^[0-9.,]+$ ]] || { echo "MANAGER_FROM: addresses only" >&2; exit 1; }

mapfile -t AGENTS < <("$VENV/bin/python" - "$@" <<'PY'
import sys
from vmbackup.config import load_config
wanted = set(sys.argv[1:])
for name, site in load_config("/etc/vmbackup/config.yaml").sites.items():
    if (not wanted or name in wanted) and site.user != "backupagent":
        print(name, site.user, site.host)
PY
)
[ "${#AGENTS[@]}" -gt 0 ] || { echo "no VM agent matched: $*" >&2; exit 1; }

UPDATE_PUB=$(cut -d' ' -f1-2 "$UPDATE_KEY")
SIGNING_PUB=$(cut -d' ' -f1-2 "$SIGNING_KEY")
echo "update key $(ssh-keygen -lf "$UPDATE_KEY" | cut -d' ' -f2), signing key $(ssh-keygen -lf "$SIGNING_KEY" | cut -d' ' -f2)"

# Runs as root on the agent: ACCOUNT, then the two public keys, MANAGER_FROM and STAGE.
REMOTE=$(cat "$REPO/deploy/agent/agent-enable-updates.sh")

FAILED=()
for line in "${AGENTS[@]}"; do
  read -r NAME ACCOUNT HOST <<<"$line"
  LOGIN=$LOGIN_USER
  echo "== $NAME ($LOGIN@$HOST, channel account $ACCOUNT)"
  SSH=(ssh -i "$LOGIN_KEY" -o BatchMode=yes -o IdentitiesOnly=yes -o ConnectTimeout=15 "$LOGIN@$HOST")
  STAGE=/tmp/bootfact-update-$$
  if "${SSH[@]}" "mkdir -m 0700 $STAGE" \
     && scp -q -i "$LOGIN_KEY" -o BatchMode=yes -o IdentitiesOnly=yes \
          "$REPO/deploy/docker/vmbackup-agent-update-forced" "$REPO/deploy/docker/vmbackup-agent-update-apply" \
          "$LOGIN@$HOST:$STAGE/" \
     && "${SSH[@]}" "sudo -n bash -c $(printf '%q' "$REMOTE") enable $(printf '%q ' "$ACCOUNT" "$UPDATE_PUB" "$SIGNING_PUB" "$MANAGER_FROM" "$STAGE")"; then
    echo "   enabled"
  else
    echo "   FAILED"; FAILED+=("$NAME")
  fi
done
[ "${#FAILED[@]}" -eq 0 ] || { echo "failed: ${FAILED[*]}"; exit 1; }
echo "Done. deploy/update-agents.sh now updates these agents through the signed channel."
