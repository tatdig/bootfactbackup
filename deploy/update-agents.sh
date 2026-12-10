#!/bin/bash
# Update every agent from this checkout, one after another (docs/ADMIN-GUIDE.md).
#
#   deploy/update-agents.sh                 all agents in /etc/vmbackup/config.yaml
#   deploy/update-agents.sh SITE-A SITE-B   only these
#
# The code is this script's own tree: the checkout's HEAD, or - in an unpacked
# release, which has no git history - the release itself (deploy/source.sh). To
# update from a newer release, unpack it and run its own copy of this script.
#
# An agent not yet on the signed channel is put there first, by an administrator:
# deploy/agent/enable-signed-updates.sh (or seal-machine.sh --agent for a new one).
#
# Pasting the per-agent commands broke twice on 2026-10-14 (a wrapped ssh line
# installed nothing and stopped the loop). This builds one bundle from HEAD and
# sends it the documented way: the Docker agent through its signed update key
# (deploy/docker/push-update.sh), every other agent through the same signed
# channel (Hardening 4b: the update key hands over the bundle, the agent applies
# it only if update-signing.key signed it). Each agent's result is said; one failure does not stop the
# others, and the script ends non-zero if any failed. The Agents page then shows
# each agent's commit beside the manager's once its next report is fetched.
set -uo pipefail

REPO=$(cd "$(dirname "$0")/.." && pwd)
UPDATE_KEY=/etc/vmbackup/docker-update.key
VENV=/opt/vmbackup-venv
[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 1; }
[ -f /etc/vmbackup/update-signing.key ] || { echo "no /etc/vmbackup/update-signing.key: agents refuse unsigned bundles" >&2; exit 1; }
# shellcheck source=source.sh
. "$REPO/deploy/source.sh"
source_init "$REPO" || exit 1
if [ "$SRC_KIND" = git ] && [ -n "$(git -C "$REPO" status --porcelain --untracked-files=no)" ]; then
  echo "the checkout has uncommitted changes: commit them first, so the commit agents report is the code they run" >&2
  exit 1
fi
SHORT=$SRC_SHORT
# What the builders are handed: the same commit, or the same release folder.
if [ "$SRC_KIND" = git ]; then SOURCE=$SRC_COMMIT; else SOURCE=$SRC_DIR; fi

# name user host kind, from the manager's own site list: that is the allow-list.
# The kind is what the agent last reported (docker or a VM agent); before its
# first report, an agent on the Docker installer's default account is a Docker one.
mapfile -t AGENTS < <("$VENV/bin/python" - "$@" <<'PY'
import sys
from vmbackup import lifecycle
from vmbackup.config import load_config
from vmbackup.db import Database
wanted = set(sys.argv[1:])
config = load_config("/etc/vmbackup/config.yaml")
# A frozen site is updated only when named (vmbackup.lifecycle).
database = Database(config.api.database)
held = lifecycle.declared(database)
reported = {row["name"]: str(row.get("hypervisor") or "") for row in database.list_sites()}
for name, site in config.sites.items():
    kind = "docker" if reported.get(name) == "docker" or (not reported.get(name) and site.user == "backupagent") else "vm"
    if (not wanted and name not in held) or name in wanted:
        print(name, site.user, site.host, kind)
    elif not wanted:
        print(f"skipping {name}: it is {held[name]} (name it to update it anyway)", file=sys.stderr)
PY
)
[ "${#AGENTS[@]}" -gt 0 ] || { echo "no agent matched: $*" >&2; exit 1; }

# What each machine ran before, as it last reported (an agent's report, a desk's
# summary), and the frozen sites left out: for the overview at the end.
declare -A BEFORE=()
OVERVIEW=()
while read -r WHAT NAME COMMIT; do
  case "$WHAT" in
    agent|desk) BEFORE["$WHAT:$NAME"]=$COMMIT ;;
    frozen) [ "$#" -gt 0 ] || OVERVIEW+=("agent|$NAME|${COMMIT%%:*}|skipped: ${COMMIT#*:}") ;;
  esac
done < <("$VENV/bin/python" - <<'PY'
import json, sqlite3
from vmbackup import lifecycle
from vmbackup.config import load_config
from vmbackup.db import Database
from vmbackup.desks import DESKS_DIR
config = load_config("/etc/vmbackup/config.yaml")
try:
    db = sqlite3.connect(f"file:{config.api.database}?mode=ro", uri=True)
    reports = {n: json.loads(p or "{}") for n, p in db.execute("select name, payload from sites")}
except (sqlite3.Error, ValueError):
    reports = {}
def short(commit):
    return str(commit or "")[:7] or "unknown"
for name in config.sites:
    print("agent", name, short((reports.get(name, {}).get("code") or {}).get("commit")))
for name in config.desks:
    try:
        summary = json.loads((DESKS_DIR / f"{name}.json").read_text()).get("summary") or {}
    except (OSError, ValueError):
        summary = {}
    print("desk", name, short((summary.get("release") or {}).get("commit")))
for name, state in lifecycle.declared(Database(config.api.database)).items():
    if name not in config.sites:
        continue                # a retired site's record: not a machine to update
    print("frozen", name, f"{short((reports.get(name, {}).get('code') or {}).get('commit'))}:{state}")
PY
)
# One line for the overview: kind, name, and what happened to it.
said() {
  local was=${BEFORE["$1:$2"]:-unknown}
  if [ "$3" = updated ] && [ "$was" = "$SHORT" ]; then
    OVERVIEW+=("$1|$2|$was|already on it, sent again")
  else
    OVERVIEW+=("$1|$2|$was|$3")
  fi
}

# The VM agents' bundle, built once when the first of them comes up.
BUNDLE=""
trap '[ -z "$BUNDLE" ] || rm -f "$BUNDLE"' EXIT
echo "Updating ${#AGENTS[@]} agent(s) to $SHORT ($SRC_TITLE)"

FAILED=()
for line in "${AGENTS[@]}"; do
  read -r NAME USER HOST KIND <<<"$line"
  echo "== $NAME ($USER@$HOST)"
  if [ "$KIND" = docker ]; then
    # The Docker agent has no deploy-key login: its own signed update channel.
    if "$REPO/deploy/docker/push-update.sh" "$SOURCE" "$HOST" "$USER"; then
      echo "   updated"; said agent "$NAME" updated
    else
      echo "   FAILED"; FAILED+=("$NAME"); said agent "$NAME" FAILED
    fi
    continue
  fi
  if [ -z "$BUNDLE" ]; then
    BUNDLE=$(mktemp /root/agent-update-XXXXXX.tgz)
    "$REPO/deploy/agent/build-agent-update.sh" "$SOURCE" "$BUNDLE" >/dev/null || { echo "could not build the bundle" >&2; exit 1; }
  fi
  if ssh -T -i "$UPDATE_KEY" -o BatchMode=yes -o IdentitiesOnly=yes "$USER@$HOST" < "$BUNDLE"; then
    echo "   updated"; said agent "$NAME" updated
  else
    echo "   FAILED"; FAILED+=("$NAME"); said agent "$NAME" FAILED
  fi
done

# Then the Operator Desktop VMs that take signed updates (a KVM release's desk:
# update_user in its desks: entry), with the same key and signature as the agents.
# Only when no site was named: a desk serves its sites, not one agent.
if [ "$#" -eq 0 ]; then
  mapfile -t DESKS < <("$VENV/bin/python" - <<'PY'
from vmbackup.config import load_config
for name, desk in sorted(load_config("/etc/vmbackup/config.yaml").desks.items()):
    if desk.update_user:
        print(name, desk.update_user, desk.host)
PY
)
  DESK_BUNDLE=""
  for line in "${DESKS[@]}"; do
    read -r NAME USER HOST <<<"$line"
    echo "== desk $NAME ($USER@$HOST)"
    if [ -z "$DESK_BUNDLE" ]; then
      DESK_BUNDLE=$(mktemp /root/desk-update-XXXXXX.tgz)
      "$REPO/deploy/restore-workstation/build-desk-update.sh" "$SOURCE" "$DESK_BUNDLE" >/dev/null \
        || { echo "   FAILED: could not build the desk's bundle"; FAILED+=("$NAME"); rm -f "$DESK_BUNDLE"; break; }
    fi
    if ssh -T -i "$UPDATE_KEY" -o BatchMode=yes -o IdentitiesOnly=yes "$USER@$HOST" < "$DESK_BUNDLE"; then
      echo "   updated"; said desk "$NAME" updated
    else
      echo "   FAILED"; FAILED+=("$NAME"); said desk "$NAME" FAILED
    fi
  done
  [ -z "$DESK_BUNDLE" ] || rm -f "$DESK_BUNDLE"

  # And the desks on Docker hosts of their own (add-desk.sh --remote: update_site),
  # over that host's update channel, the one its agent was just updated through.
  mapfile -t REMOTE < <("$VENV/bin/python" - <<'PY'
from vmbackup.config import load_config
config = load_config("/etc/vmbackup/config.yaml")
for name, desk in sorted(config.desks.items()):
    site = config.sites.get(desk.update_site) if desk.update_site else None
    if site is not None:
        print(name, site.user, site.host)
PY
)
  REMOTE_BUNDLE=""
  for line in "${REMOTE[@]}"; do
    read -r NAME USER HOST <<<"$line"
    echo "== desk $NAME (through $USER@$HOST's update channel)"
    if [ -z "$REMOTE_BUNDLE" ]; then
      REMOTE_BUNDLE=$(mktemp /root/desk-remote-XXXXXX.tgz)
      "$REPO/deploy/docker/build-desk-remote-bundle.sh" "$SOURCE" "$REMOTE_BUNDLE" >/dev/null \
        || { echo "   FAILED: could not build the remote desks' bundle"; FAILED+=("$NAME"); rm -f "$REMOTE_BUNDLE"; break; }
    fi
    if ssh -T -i "$UPDATE_KEY" -o BatchMode=yes -o IdentitiesOnly=yes "$USER@$HOST" < "$REMOTE_BUNDLE"; then
      echo "   updated"; said desk "$NAME" updated
    else
      echo "   FAILED"; FAILED+=("$NAME"); said desk "$NAME" FAILED
    fi
  done
  [ -z "$REMOTE_BUNDLE" ] || rm -f "$REMOTE_BUNDLE"
fi

echo ""
# The fleet at a glance: before is what each machine last reported, so a machine
# that missed its last report shows an older one than it ran.
echo "Fleet overview, to $SHORT:"
printf '  %-6s %-22s %-8s %s\n' kind name before result
for row in "${OVERVIEW[@]}"; do
  IFS='|' read -r K N W R <<<"$row"
  printf '  %-6s %-22s %-8s %s\n' "$K" "$N" "$W" "$R"
done
echo ""
if [ "${#FAILED[@]}" -gt 0 ]; then
  echo "Done with failures: ${FAILED[*]} (the others run $SHORT)"
  exit 1
fi
echo "Done: every agent runs $SHORT. The Agents page shows it after the next report fetch (within 15 minutes)."
