#!/bin/bash
# Add the Docker host the manager container runs on as a site (docs/DOCKER.md,
# section 2): the agent installed on this host, and the manager told about it.
# As root on that host, after deploy/container/install.sh:
#
#   sudo /opt/bootfact-docker/bootfact/deploy/docker/add-site.sh --here NAME
#        (--nas HOST:/export [--mount PATH] | --local PATH) [--user backupagent]
#        [--dir /opt/bootfact-docker]
#
#   NAME      the site's name in the web interface (letters, digits, - and _)
#   --nas     the backups on an NFS share (better: another machine than this one)
#   --local   or: on a disk of this host's own, already mounted at PATH
#   --user    the account the manager's keys log in as (default backupagent)
#
# The manager builds the agent's bundle (signed with its update key) and carries
# its keys; the agent is installed from it with the manager's fixed address on
# the Compose network as the only one its keys are taken from; the manager gets
# the site, this host's SSH key pinned (read from the host itself, not over the
# network), and fetches the first report. Running it again re-installs the agent
# and changes nothing else.
set -euo pipefail
say()  { printf '==> %s\n' "$*"; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

DIR=/opt/bootfact-docker
NAME=""
ACCOUNT=backupagent
WHERE=()
while [ $# -gt 0 ]; do
  case "$1" in
    --here) NAME=${2:-}; shift 2 ;;
    --nas|--mount|--local) WHERE+=("$1" "${2:-}"); shift 2 ;;
    --user) ACCOUNT=${2:-}; shift 2 ;;
    --dir) DIR=${2%/}; shift 2 ;;
    -h|--help) sed -n '2,21p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $1 (try --help)" >&2; exit 2 ;;
  esac
done
[[ $NAME =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$ ]] || { echo "--here NAME is required: letters, digits, - and _" >&2; exit 2; }
[[ $ACCOUNT =~ ^[a-z_][a-z0-9_-]{0,31}$ ]] || { echo "--user: a plain account name" >&2; exit 2; }
[ "${#WHERE[@]}" -gt 0 ] || { echo "--nas HOST:/export or --local PATH is required: where the backups go" >&2; exit 2; }
[ "$(id -u)" -eq 0 ] || die "run as root (sudo)"
[ -f "$DIR/compose.yaml" ] || die "no manager installed in $DIR (deploy/container/install.sh first, or --dir)"
compose() { docker compose --project-directory "$DIR" "$@"; }
in_manager() { compose exec -T manager "$@"; }
compose ps --status running --services 2>/dev/null | grep -qx manager || die "the manager is not running: docker compose --project-directory $DIR up -d"

# The Compose network's two fixed addresses (compose.yaml, .env): the manager's,
# which the agent takes the keys from, and this host's on that network.
env_value() { sed -n "s/^$1=//p" "$DIR/.env" 2>/dev/null | tail -1; }
MANAGER_IP=$(env_value BOOTFACT_MANAGER_IP); MANAGER_IP=${MANAGER_IP:-172.30.77.2}
HOST_IP=$(env_value BOOTFACT_GATEWAY); HOST_IP=${HOST_IP:-172.30.77.1}
HOST_KEY=/etc/ssh/ssh_host_ed25519_key.pub
[ -r "$HOST_KEY" ] || die "this host has no $HOST_KEY: is the SSH server installed (the manager reaches the agent over SSH)?"

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

say "the agent's bundle, built by the manager with its keys"
in_manager bash /opt/bootfact/deploy/docker/build-bundle.sh "" /var/lib/vmbackup/agent-bundle.tgz \
  || die "the manager could not build the agent's bundle (above)"
compose cp manager:/var/lib/vmbackup/agent-bundle.tgz "$WORK/agent.tgz" >/dev/null
in_manager rm -f /var/lib/vmbackup/agent-bundle.tgz
tar xzf "$WORK/agent.tgz" -C "$WORK"

say "the agent on this host"
(cd "$WORK/docker-agent" && ./install-agent.sh --site "$NAME" --user "$ACCOUNT" --manager-from "$MANAGER_IP" "${WHERE[@]}") \
  || die "the agent's install failed (above); nothing was changed on the manager"

say "the site on the manager"
# shellcheck disable=SC2016 # expanded by the manager's shell
in_manager /opt/vmbackup-venv/bin/python - "$NAME" "$HOST_IP" "$ACCOUNT" <<'PY'
"""Add the site to config.yaml as text, keeping what the operator wrote there."""
import re
import sys
from pathlib import Path

import yaml

name, host, account = sys.argv[1:4]
path = Path("/etc/vmbackup/config.yaml")
text = path.read_text()
config = yaml.safe_load(text) or {}
if name in (config.get("sites") or {}):
    print(f"  {name} is already a site: kept as it is")
    sys.exit(0)
entry = (f'  {name}:\n    host: "{host}"\n    user: "{account}"\n'
         '    id_file: "/etc/vmbackup/site-fetch.key"\n    dispatch_id_file: "/etc/vmbackup/dispatch.key"\n'
         '    report_path: "/var/lib/vmbackup/report.json"\n    port: 22\n    timeout_seconds: 30\n')
text, n = re.subn(r"^sites:[ \t]*(\{\})?[ \t]*$\n", lambda m: "sites:\n" + entry, text, count=1, flags=re.M)
if not n:
    text = text.rstrip("\n") + "\n\nsites:\n" + entry
journal = f'    {name}: "{account}@{host}"\n'
text, n = re.subn(r"^(journals:\n(?:[ \t]+.*\n)*?)[ \t]+hosts:[ \t]*(\{\})?[ \t]*\n",
                  lambda m: m.group(1) + "  hosts:\n" + journal, text, count=1, flags=re.M)
if not n:
    print("  (no journals.hosts in config.yaml: this host's journal is not copied - add it there)")
check = yaml.safe_load(text)
assert check["sites"][name]["host"] == host, "config.yaml did not take the site"
path.with_suffix(".yaml.bak").write_text(path.read_text())
path.write_text(text)
print(f"  {name}: {account}@{host}, added to {path} (the old one is config.yaml.bak)")
PY
# This host's key, read from the host itself: the manager's SSH checks it strictly.
in_manager sh -c "grep -q '^$HOST_IP ' /root/.ssh/known_hosts 2>/dev/null || printf '%s %s\n' '$HOST_IP' '$(cut -d' ' -f1,2 "$HOST_KEY")' >> /root/.ssh/known_hosts"
in_manager sh -c "printf '%s\n' '$MANAGER_IP' > /etc/vmbackup/update-from"
# The API reads the sites at its start.
compose restart manager >/dev/null

say "the first report"
for _ in $(seq 1 30); do
  in_manager /opt/vmbackup-venv/bin/vmbackup sites --fetch >/dev/null 2>&1 && break
  sleep 3
done
if in_manager /opt/vmbackup-venv/bin/vmbackup sites --fetch 2>&1 | tee "$WORK/fetch.log" | grep -q "$NAME"; then
  grep "$NAME" "$WORK/fetch.log" | sed 's/^/  /'
else
  sed 's/^/  /' "$WORK/fetch.log"
  die "the manager could not fetch $NAME's report. It connects from $MANAGER_IP to $HOST_IP port 22: a firewall on this host must let the Compose network (${HOST_IP%.*}.0/24) reach SSH"
fi
cat <<EOF

$NAME is a site. On the manager's web interface: Schedules, choose its projects and
when; a backup can be run by hand from there at once. What each project needs - a
database dump, a pause - goes in /etc/vmbackup/site.yaml on this host (docs/DOCKER.md).
EOF
