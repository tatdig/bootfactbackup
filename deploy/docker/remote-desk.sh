#!/bin/bash
# The manager's side of an Operator Desktop on a Docker host this manager does not
# run on (docs/DOCKER.md, section 4: "A desk for a Docker site of another
# manager"). The desk itself is added on that host by add-desk.sh --remote. As
# root on the manager:
#
#   sudo deploy/docker/remote-desk.sh keys SITE
#        the manager's two public keys for the desk, written to
#        bootfact-desk-SITE.keys here: copy it to the Docker host
#   sudo deploy/docker/remote-desk.sh register SITE --host ADDRESS --host-key KEY
#        [--port 2222]
#        the desk on the manager: its entry in config.yaml (desk-SITE), its SSH
#        host key pinned (as add-desk.sh --remote printed it, read on the host
#        itself), and the first exchange
#   sudo deploy/docker/remote-desk.sh remove SITE
#        the desk off the manager: its entry and its pinned key
#
#   SITE        the Docker site the desk opens the backups of (a site in config.yaml)
#   --host      the Docker host's address, as this manager and the operators reach it
#   --port      the port the desk's SSH is published on there (add-desk.sh --ssh-port)
#   --host-key  the desk's SSH host key ("ssh-ed25519 AAAA..."), as add-desk.sh printed
#
# The keys: the report key (/etc/vmbackup/site-fetch.key), which fetches the
# desk's scan verdicts and sends it signatures, and the desk-access key (made here
# when missing), which sends it the operators' tunnel keys. The desk accepts each
# only from this manager's address, and each runs only its one command there.
set -euo pipefail
say()  { printf '==> %s\n' "$*"; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

CONFIG=${VMBACKUP_CONFIG:-/etc/vmbackup/config.yaml}
PYTHON=${VMBACKUP_PYTHON:-/opt/vmbackup-venv/bin/python}
VMBACKUP=${VMBACKUP_CLI:-/opt/vmbackup-venv/bin/vmbackup}
KNOWN_HOSTS=${KNOWN_HOSTS:-/root/.ssh/known_hosts}
FETCH_KEY=${FETCH_KEY_FILE:-/etc/vmbackup/site-fetch.key}
ACCESS_KEY=${ACCESS_KEY_FILE:-/etc/vmbackup/desk-access.key}
API_UNIT=${VMBACKUP_API_UNIT:-vmbackup-api.service}

ACTION=${1:-}
SITE=${2:-}
[ $# -ge 2 ] && shift 2 || true
HOST="" PORT=2222 HOST_KEY=""
while [ $# -gt 0 ]; do
  case "$1" in
    --host) HOST=${2:-}; shift 2 ;;
    --port) PORT=${2:-}; shift 2 ;;
    --host-key) HOST_KEY=${2:-}; shift 2 ;;
    *) echo "unknown option: $1 (try --help)" >&2; exit 2 ;;
  esac
done
case $ACTION in
  keys|register|remove) ;;
  -h|--help|"") sed -n '2,29p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
  *) echo "unknown action: $ACTION (keys, register or remove)" >&2; exit 2 ;;
esac
[[ $SITE =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$ ]] || { echo "SITE: the site's name" >&2; exit 2; }
[ "$(id -u)" -eq 0 ] || die "run as root (sudo)"
[ -r "$CONFIG" ] || die "no $CONFIG: run this on the manager"
DESK="desk-$SITE"
"$PYTHON" -c 'import sys,yaml; sys.exit(sys.argv[1] not in (yaml.safe_load(open(sys.argv[2])).get("sites") or {}))' \
  "$SITE" "$CONFIG" || die "the manager has no site $SITE: add the Docker site first"

restart_api() {
  # A manager VM; a manager in a container is restarted from its host instead.
  if systemctl cat "$API_UNIT" >/dev/null 2>&1; then
    systemctl restart "$API_UNIT"
  else
    echo "  restart the manager so its web interface lists the change (docker compose ... restart manager)"
  fi
}

if [ "$ACTION" = keys ]; then
  [ -f "$FETCH_KEY.pub" ] || die "no $FETCH_KEY.pub: this manager has no report key"
  if [ ! -f "$ACCESS_KEY" ]; then
    ssh-keygen -q -t ed25519 -N "" -C "bootfact manager desk access" -f "$ACCESS_KEY"
    chmod 0600 "$ACCESS_KEY"
  fi
  OUT="bootfact-desk-$SITE.keys"
  {
    echo "# The manager's public keys for $SITE's Operator Desktop (remote-desk.sh keys)."
    echo "# Public halves only: for add-desk.sh --remote $SITE --keys $OUT on the Docker host."
    printf 'DESK_FETCH_KEY="%s"\n' "$(cut -d' ' -f1,2 "$FETCH_KEY.pub")"
    printf 'DESK_ACCESS_KEY="%s"\n' "$(cut -d' ' -f1,2 "$ACCESS_KEY.pub")"
  } > "$OUT"
  chmod 0644 "$OUT"
  echo "Wrote $OUT. Copy it to the Docker host and run there, from the unpacked release:"
  echo "  sudo ./bootfact/deploy/docker/add-desk.sh --remote $SITE --manager-from <this manager's address> --keys $OUT"
  exit 0
fi

if [ "$ACTION" = remove ]; then
  say "$DESK off the manager"
  "$PYTHON" - "$CONFIG" "$DESK" <<'PY'
"""Take the desk out of config.yaml as text, keeping everything else."""
import re
import sys
from pathlib import Path

import yaml

path, desk = Path(sys.argv[1]), sys.argv[2]
text = path.read_text()
current = ((yaml.safe_load(text) or {}).get("desks") or {}).get(desk)
if current is None:
    print(f"  no {desk} in {path}")
    raise SystemExit(0)
text = re.sub(rf"^  {re.escape(desk)}:\n(?:    .*\n|      .*\n)*", "", text, count=1, flags=re.M)
text = re.sub(r"^desks:[ \t]*\n(?=\S|\Z)", "", text, flags=re.M)
assert desk not in ((yaml.safe_load(text) or {}).get("desks") or {}), f"{desk} is still in {path}"
path.with_suffix(".yaml.bak").write_text(path.read_text())
path.write_text(text)
print(f"  {desk} taken out of {path} (the old one is config.yaml.bak)")
PY
  restart_api
  echo "  its pinned host key stays in $KNOWN_HOSTS (ssh-keygen -R '[host]:port' removes it)"
  echo "On the Docker host: sudo .../deploy/docker/add-desk.sh --remove --remote [--delete-data]"
  exit 0
fi

# register
[ -n "$HOST" ] || die "--host: the Docker host's address"
[[ $PORT =~ ^[0-9]+$ ]] && (( PORT >= 1 && PORT <= 65535 )) || die "--port: a port number"
[[ $HOST_KEY =~ ^ssh-ed25519\ [A-Za-z0-9+/=]+$ ]] || die "--host-key: the desk's key as add-desk.sh printed it (ssh-ed25519 AAAA...)"
[ -f "$ACCESS_KEY" ] || die "no $ACCESS_KEY: run 'remote-desk.sh keys $SITE' first (and add the desk with its file)"

say "the desk's host key, pinned"
PIN=$([ "$PORT" = 22 ] && echo "$HOST" || echo "[$HOST]:$PORT")
install -d -m 0700 "$(dirname "$KNOWN_HOSTS")"
touch "$KNOWN_HOSTS"
if grep -q "^$(printf '%s' "$PIN" | sed 's/[][\.]/\\&/g') " "$KNOWN_HOSTS"; then
  grep -qF "$PIN $HOST_KEY" "$KNOWN_HOSTS" \
    || die "$KNOWN_HOSTS has another key for $PIN: a different desk answers there (ssh-keygen -R '$PIN' if it was rebuilt)"
else
  printf '%s %s\n' "$PIN" "$HOST_KEY" >> "$KNOWN_HOSTS"
fi

say "$DESK in $CONFIG"
"$PYTHON" - "$CONFIG" "$DESK" "$SITE" "$HOST" "$PORT" "$ACCESS_KEY" <<'PY'
"""Add the desk to config.yaml as text, keeping what the operator wrote there."""
import re
import sys
from pathlib import Path

import yaml

path, desk, site, host, port, access = Path(sys.argv[1]), *sys.argv[2:7]
text = path.read_text()
config = yaml.safe_load(text) or {}
current = (config.get("desks") or {}).get(desk)
# Each desk its own local port on the operators' PCs (config.py refuses two alike:
# Windows keeps saved logins and certificates by address).
taken = {int((d or {}).get("launcher_port", 13389)) for d in (config.get("desks") or {}).values()}
launcher = next(p for p in range(13389, 13489) if p not in taken)
entry = (f'  {desk}:\n    host: "{host}"\n    port: {port}\n    user: "root"\n    mounts:\n      {site}: "{site}"\n'
         f'    access_id_file: "{access}"\n    operator_host: "{host}"\n    operator_port: {port}\n'
         f'    launcher_port: {launcher}\n'
         # Updated over this site's Docker host's update channel (update-agents.sh).
         f'    update_site: "{site}"\n')
if current is not None:
    if (current.get("host"), int(current.get("port", 22))) == (host, int(port)):
        print(f"  {desk} is already there: kept as it is")
        raise SystemExit(0)
    raise SystemExit(f"{desk} is in {path} at {current.get('host')}:{current.get('port', 22)}: "
                     f"remote-desk.sh remove {site} first")
text, n = re.subn(r"^desks:[ \t]*(\{\})?[ \t]*$\n", lambda m: "desks:\n" + entry, text, count=1, flags=re.M)
if not n:
    text = text.rstrip("\n") + "\n\n# Operator Desktops on other hosts (remote-desk.sh).\ndesks:\n" + entry
check = (yaml.safe_load(text) or {}).get("desks", {}).get(desk) or {}
assert check.get("host") == host and int(check.get("port")) == int(port), f"{path} did not take the desk"
# The manager's own reading of the result, before it replaces the config: a
# config it refuses would stop its every timer and its web interface.
candidate = path.with_suffix(".yaml.new")
candidate.write_text(text)
try:
    from vmbackup.config import load_config
    load_config(str(candidate))
except ImportError:
    pass
except Exception as exc:  # noqa: BLE001 - whatever it refuses, nothing is changed
    candidate.unlink()
    raise SystemExit(f"the manager would refuse the new config ({exc}): nothing changed")
candidate.unlink()
path.with_suffix(".yaml.bak").write_text(path.read_text())
path.write_text(text)
print(f"  {desk}: root@{host}:{port}, mounting {site} (the old one is config.yaml.bak)")
PY
restart_api

say "the first exchange with the desk"
fetched=0
for _ in $(seq 1 10); do
  if "$VMBACKUP" sites --fetch 2>&1 | grep -q "desk $DESK: ok"; then fetched=1; break; fi
  sleep 3
done
[ $fetched -eq 1 ] || die "the manager could not reach the desk at $HOST:$PORT ('$VMBACKUP sites --fetch' says why)"
echo "  the manager fetched the desk's summary"
cat <<EOF

$DESK is this manager's. In the web interface, Agents, "Operator access to the
restore desks", issue a key for whoever needs it: the launcher it gives opens the
tunnel to $HOST:$PORT and Remote Desktop through it.
EOF
