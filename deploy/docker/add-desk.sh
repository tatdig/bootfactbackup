#!/bin/bash
# Add the Operator Desktop for this Docker host's site (docs/DOCKER.md): a desk in a
# container beside the manager, reading the agent's backups read-only. As root on
# that host, after add-site.sh --here:
#
#   sudo /opt/bootfact-docker/bootfact/deploy/docker/add-desk.sh --here NAME
#        [--ssh-port 2222] [--dir /opt/bootfact-docker]
#   sudo .../add-desk.sh --remove [--delete-data] [--dir /opt/bootfact-docker]
#
# Or on a Docker host whose manager runs elsewhere (its agent added from that
# manager), from the unpacked release, with the file remote-desk.sh keys made there:
#
#   sudo ./bootfact/deploy/docker/add-desk.sh --remote NAME --manager-from ADDRESS
#        --keys bootfact-desk-NAME.keys [--ssh-port 2222] [--dir /opt/bootfact-desk]
#        [--unsigned]
#   sudo ./bootfact/deploy/docker/add-desk.sh --remove --remote [--delete-data]
#
#   NAME        the site add-site.sh added (its agent is on this host)
#   --ssh-port  the port on this host the operators' tunnel keys reach the desk's SSH
#               on: the launcher the Agents page gives an operator tunnels through it
#               to the desktop, which is reached no other way
#   --remove    take the desk away: its container, its place in the Compose project,
#               its entry and keys on the manager; its volumes (its scan verdicts,
#               its SSH host keys, its unpacked copies) are kept unless --delete-data
#   --remote    the desk of this host's site NAME, for a manager on another machine:
#               a Compose project of its own (--dir), the manager's keys from --keys,
#               accepted only from --manager-from (the address this host sees the
#               manager connect from); it prints what to run on the manager
#               (remote-desk.sh register). The manager's update-agents.sh updates
#               it from then on (desk-remote-install.sh, with the options saved in
#               DIR/install.args); run again by hand, --keys may be left out: the
#               keys it holds stay, as its password, verdicts and volumes do
#
# It builds the desk's image from the release (deploy/container/Containerfile.desk),
# adds it to the Compose project (compose.desk.yaml, named in .env's COMPOSE_FILE)
# with the agent's repository mounted read-only, starts it, and tells the manager:
# the desk in config.yaml (its scan verdicts are fetched with the report key), the
# manager's desk-access key (the operators' tunnel keys), the desk's SSH host key
# pinned. It prints the desk's address and its account's password, once. Running
# it again rebuilds the image and changes nothing else (the project's design notes, step 6d).
set -euo pipefail
say()  { printf '==> %s\n' "$*"; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

wait_ready() {
  say "the desk installs its tools (ClamAV's signatures first: a few minutes)"
  # The supervisor writes the setup's outcome (desk-supervise.py): ready, or failed.
  local ready=0 state
  for _ in $(seq 1 90); do
    state=$(compose exec -T desk cat /run/bootfact-desk/setup 2>/dev/null || true)
    case $state in
      ready) ready=1; break ;;
      failed*) compose logs --no-color --tail 25 desk >&2 || true; break ;;
    esac
    sleep 10
  done
  [ $ready -eq 1 ] || die "the desk did not finish its setup (docker compose --project-directory $DIR logs desk)"
}

new_password() {   # the desk account's, made once and kept root-only in DIR/desk
  NEW_PASSWORD=0
  if [ ! -s "$DIR/desk/desk.pass" ]; then
    # Not tr </dev/urandom | head: head's exit is SIGPIPE to tr, which pipefail and
    # set -e made the end of this script (exit 141, seen on the Docker host).
    (umask 077; python3 -c 'import secrets; a = "abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"; print("".join(secrets.choice(a) for _ in range(20)), end="")' > "$DIR/desk/desk.pass")
    NEW_PASSWORD=1
  fi
  chmod 0600 "$DIR/desk/desk.pass"
}

password_and_room() {
  # Where the desk unpacks backups to open or scan them: Docker's own data, this host's disk.
  ROOT_DIR=$(docker info -f '{{.DockerRootDir}}' 2>/dev/null || echo /var/lib/docker)
  FREE=$(df -h --output=avail "$ROOT_DIR" 2>/dev/null | tail -1 | tr -d ' ')
  printf '\n    It unpacks a backup onto this host'"'"'s disk to open or scan it - the project'"'"'s\n'
  printf '    whole data, uncompressed, in Docker'"'"'s volumes (%s, %s free now).\n' "$ROOT_DIR" "${FREE:-?}"
  printf '    Leave room for the largest project and more, and close backups when done: a\n'
  printf '    full disk can stop the containers on this host (docs/DOCKER.md, section 4).\n\n'
  if [ $NEW_PASSWORD -eq 1 ]; then
    printf '    Password        %s\n\n  Shown once: it is kept in %s (root-only) for the desk itself.\n' \
      "$(cat "$DIR/desk/desk.pass")" "$DIR/desk/desk.pass"
  else
    printf '    Password        the one shown when the desk was added (%s, root-only)\n' "$DIR/desk/desk.pass"
  fi
}

DIR=""
NAME=""
SSH_PORT=2222
REMOVE=0
DELETE_DATA=0
REMOTE=0
MANAGER_FROM=""
KEYS=""
UNSIGNED=0
VIA_UPDATE=0
SITE_CONFIG=${SITE_CONFIG:-/etc/vmbackup/site.yaml}
while [ $# -gt 0 ]; do
  case "$1" in
    --here) NAME=${2:-}; shift 2 ;;
    --ssh-port) SSH_PORT=${2:-}; shift 2 ;;
    --remove) REMOVE=1; shift ;;
    --delete-data) DELETE_DATA=1; shift ;;
    --remote) REMOTE=1; [[ ${2:-} == -* || -z ${2:-} ]] && shift || { NAME=$2; shift 2; } ;;
    --manager-from) MANAGER_FROM=${2:-}; shift 2 ;;
    --keys) KEYS=${2:-}; shift 2 ;;
    --unsigned) UNSIGNED=1; shift ;;
    --via-update) VIA_UPDATE=1; shift ;;
    --dir) DIR=${2%/}; shift 2 ;;
    -h|--help) sed -n '2,40p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $1 (try --help)" >&2; exit 2 ;;
  esac
done
[ "$DELETE_DATA" -eq 0 ] || [ "$REMOVE" -eq 1 ] || { echo "--delete-data goes with --remove" >&2; exit 2; }
[ "$REMOVE" -eq 1 ] || [[ $NAME =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$ ]] || { echo "--here NAME (or --remote NAME) is required: this host's site" >&2; exit 2; }
[[ $SSH_PORT =~ ^[0-9]+$ ]] && (( SSH_PORT >= 1 && SSH_PORT <= 65535 )) || { echo "--ssh-port: a port number" >&2; exit 2; }
[ "$(id -u)" -eq 0 ] || die "run as root (sudo)"

if [ "$REMOTE" -eq 1 ]; then
  # The desk for a manager on another machine: a project of its own here, and the
  # manager's side done there (remote-desk.sh), with what this prints.
  DIR=${DIR:-/opt/bootfact-desk}
  RELEASE=$(cd "$(dirname "$0")/../.." && pwd)
  compose() { docker compose --project-directory "$DIR" "$@"; }
  if [ "$REMOVE" -eq 1 ]; then
    [ -f "$DIR/compose.yaml" ] || die "no Operator Desktop in $DIR (--dir)"
    say "the desk's container"
    if [ "$DELETE_DATA" -eq 1 ]; then
      compose down --volumes >/dev/null 2>&1 || true
      rm -rf "$DIR"
      docker image ls --format '{{.Repository}}:{{.Tag}}' bootfact-desk-remote | xargs -r docker rmi >/dev/null 2>&1 || true
      echo "  removed, with its volumes, its password and its images"
    else
      compose down >/dev/null 2>&1 || true
      echo "  removed; kept: its volumes (docker volume ls | grep bootfact-desk_) and $DIR (--delete-data removes them)"
    fi
    SITE_NOW=$(python3 -c 'import sys,yaml; print((yaml.safe_load(open(sys.argv[1])) or {}).get("site") or "SITE")' "$SITE_CONFIG" 2>/dev/null || echo SITE)
    echo "On the manager: sudo deploy/docker/remote-desk.sh remove $SITE_NOW"
    exit 0
  fi
  [[ $MANAGER_FROM =~ ^[0-9A-Fa-f.:]+$ ]] || die "--manager-from ADDRESS: the address this host sees the manager connect from"
  # The manager's keys: from the file it made, or (an update, a re-run) the ones
  # the desk holds already.
  if [ -z "$KEYS" ] && [ -f "$DIR/desk/desk.env" ]; then KEYS=$DIR/desk/desk.env; fi
  [ -r "$KEYS" ] || die "--keys FILE: the file 'remote-desk.sh keys $NAME' wrote on the manager"
  FETCH_KEY=$(sed -n 's/^DESK_FETCH_KEY="\(ssh-ed25519 [A-Za-z0-9+\/=]*\)"$/\1/p' "$KEYS")
  ACCESS_KEY=$(sed -n 's/^DESK_ACCESS_KEY="\(ssh-ed25519 [A-Za-z0-9+\/=]*\)"$/\1/p' "$KEYS")
  [ -n "$FETCH_KEY" ] && [ -n "$ACCESS_KEY" ] || die "$KEYS does not hold the manager's two keys (remote-desk.sh keys $NAME)"

  say "the release"
  # shellcheck source=../source.sh
  . "$RELEASE/deploy/source.sh"
  release_sums "$RELEASE" strict || die "the release's files do not match its checksums: download it again"
  if [ "$VIA_UPDATE" -eq 1 ]; then
    # The manager's update: its signature on the bundle was checked by
    # vmbackup-agent-update-apply before this ran.
    echo "  checked by the manager's signature on the update"
  else
    signed=0
    said=$(release_signature "$RELEASE" "$RELEASE/deploy/release-signers") || signed=$?
    case $signed in
      0) echo "  ${said:-signed}" ;;
      2) [ "$UNSIGNED" -eq 1 ] || die "the release is not signed: a development build (add --unsigned to use it anyway)"
         echo "  NOT SIGNED: a development build (--unsigned)" ;;
      *) die "the release's signature does not match its files: download it again" ;;
    esac
  fi
  COMMIT=$(sed -n "s/^COMMIT = '\([0-9a-f]\{40\}\)'\$/\1/p" "$RELEASE/backend/vmbackup/_build.py")
  [ -n "$COMMIT" ] || die "the release does not say which commit it is"

  # The agent's repository on this host, as site.yaml declares it.
  [ -r "$SITE_CONFIG" ] || die "no $SITE_CONFIG: this host's agent is not installed (install-agent.sh, from the manager)"
  REPO=$(python3 -c 'import sys,yaml; c=yaml.safe_load(open(sys.argv[1])) or {}; print((c.get("storage") or {}).get("root") or "")' "$SITE_CONFIG")
  SITE=$(python3 -c 'import sys,yaml; c=yaml.safe_load(open(sys.argv[1])) or {}; print(c.get("site") or "")' "$SITE_CONFIG")
  [ "$SITE" = "$NAME" ] || die "this host's agent is site '${SITE:-?}', not $NAME"
  [ -d "$REPO/repository" ] || die "the agent's repository $REPO/repository is not there (is its share mounted?)"

  say "the manager's keys, accepted from $MANAGER_FROM only"
  install -d -m 0750 "$DIR" "$DIR/desk"
  printf 'BOOTFACT_MANAGER_IP=%s\nDESK_FETCH_KEY="%s"\nDESK_ACCESS_KEY="%s"\n' "$MANAGER_FROM" "$FETCH_KEY" "$ACCESS_KEY" \
    > "$DIR/desk/desk.env.new"
  mv "$DIR/desk/desk.env.new" "$DIR/desk/desk.env"
  # What the manager's updates run it with (desk-remote-install.sh): no keys file,
  # the desk keeps the keys above.
  printf '%s\n' --remote "$NAME" --manager-from "$MANAGER_FROM" --ssh-port "$SSH_PORT" > "$DIR/install.args"
  chmod 0600 "$DIR/install.args"
  new_password

  say "the desk's image, from the release (a few minutes)"
  TAG=$(DESK_IMAGE_NAME=bootfact-desk-remote bash "$RELEASE/deploy/container/build-desk-image.sh" "$RELEASE" \
    "${COMMIT:0:12}") || die "the desk's image did not build"
  install -m 0644 "$RELEASE/deploy/container/compose.desk-remote.yaml" "$DIR/compose.yaml"
  ZONE=$(timedatectl show -p Timezone --value 2>/dev/null || true)
  printf '# Written by add-desk.sh --remote; docker compose reads it from this folder.\nBOOTFACT_DESK_IMAGE=%s\nBOOTFACT_DESK_REPO=%s\nBOOTFACT_DESK_SITE=%s\nBOOTFACT_DESK_SSH_PORT=%s\nTZ=%s\n' \
    "$TAG" "$REPO" "$NAME" "$SSH_PORT" "${ZONE:-UTC}" > "$DIR/.env"
  compose up -d desk >/dev/null || die "the desk did not start (docker compose --project-directory $DIR logs desk)"
  wait_ready
  # The images of earlier runs: the desk runs this one now.
  docker image ls --format '{{.Repository}}:{{.Tag}}' bootfact-desk-remote | grep -vx "bootfact-desk-remote:$TAG" \
    | xargs -r docker rmi >/dev/null 2>&1 || true

  ADDRESS=$(hostname -I 2>/dev/null | awk '{print $1}')
  HOST_KEY=$(compose exec -T desk cut -d' ' -f1,2 /etc/ssh/ssh_host_ed25519_key.pub) || die "the desk has no SSH host key"
  printf '\nThe desk runs (its SSH on port %s here). Now, on the manager, as root:\n\n' "$SSH_PORT"
  printf "    sudo deploy/docker/remote-desk.sh register %s --host %s --port %s \\\\\n        --host-key '%s'\n\n" \
    "$NAME" "${ADDRESS:-THIS-HOST}" "$SSH_PORT" "$HOST_KEY"
  printf '(--host: this host'"'"'s address as the manager and the operators reach it.) Then\n'
  printf 'issue operators their tunnel keys in the web interface, Agents.\n\n    Sign in as      desk\n'
  password_and_room
  exit 0
fi

DIR=${DIR:-/opt/bootfact-docker}
[ -f "$DIR/compose.yaml" ] || die "no manager installed in $DIR (deploy/container/install.sh first, or --dir)"
RELEASE=$DIR/bootfact
compose() { docker compose --project-directory "$DIR" "$@"; }
in_manager() { compose exec -T manager "$@"; }
compose ps --status running --services 2>/dev/null | grep -qx manager || die "the manager is not running: docker compose --project-directory $DIR up -d"

if [ "$REMOVE" -eq 1 ]; then
  grep -q '^BOOTFACT_DESK_IMAGE=' "$DIR/.env" || die "no Operator Desktop in $DIR"
  DESK_IP=$(sed -n 's/^BOOTFACT_DESK_IP=//p' "$DIR/.env" | tail -1); DESK_IP=${DESK_IP:-172.30.77.3}
  say "the desk's container"
  compose rm -s -f desk >/dev/null 2>&1 || true
  say "the desk on the manager"
  # shellcheck disable=SC2016 # expanded by the manager's shell
  in_manager /opt/vmbackup-venv/bin/python - <<'PY'
"""Take bootfact-desk out of config.yaml as text, keeping everything else."""
import re
from pathlib import Path

import yaml

path = Path("/etc/vmbackup/config.yaml")
text = path.read_text()
if "bootfact-desk" not in ((yaml.safe_load(text) or {}).get("desks") or {}):
    print("  no bootfact-desk in config.yaml")
    raise SystemExit(0)
text = re.sub(r"^  bootfact-desk:\n(?:    .*\n|      .*\n)*", "", text, count=1, flags=re.M)
text = re.sub(r"\n# The Operator Desktop \(add-desk.sh\).\ndesks:\n(?=\S|\Z)", "\n", text)
text = re.sub(r"^desks:[ \t]*\n(?=\S|\Z)", "", text, flags=re.M)
left = (yaml.safe_load(text) or {}).get("desks") or {}
assert "bootfact-desk" not in left, "bootfact-desk is still in config.yaml"
path.with_suffix(".yaml.bak").write_text(path.read_text())
path.write_text(text)
print("  bootfact-desk taken out of config.yaml (the old one is config.yaml.bak)")
# The access key is the remote desks' too (remote-desk.sh keys): kept while one
# names it, or their operator keys could no longer be issued or revoked.
key = Path("/etc/vmbackup/desk-access.key")
users = sorted(name for name, d in left.items() if str((d or {}).get("access_id_file") or "") == str(key))
if users:
    print(f"  kept {key}: {', '.join(users)} use it too")
else:
    for f in (key, key.with_name(key.name + ".pub")):
        f.unlink(missing_ok=True)
PY
  in_manager sh -c "sed -i '/^$DESK_IP /d' /root/.ssh/known_hosts 2>/dev/null"
  compose restart manager >/dev/null
  say "the desk in the Compose project"
  sed -i '/^COMPOSE_FILE=/d; /^BOOTFACT_DESK_/d' "$DIR/.env"
  rm -f "$DIR/compose.desk.yaml"
  if [ "$DELETE_DATA" -eq 1 ]; then
    for volume in scratch offsite browse work scans ssh access clamav home; do
      docker volume rm "bootfact_desk-$volume" >/dev/null 2>&1 || true
    done
    rm -rf "$DIR/desk"
    docker image ls --format '{{.Repository}}:{{.Tag}}' bootfact-desk | xargs -r docker rmi >/dev/null 2>&1 || true
    echo "  its volumes, its password and its images are deleted"
  else
    echo "  kept: its volumes (docker volume ls | grep bootfact_desk-) and $DIR/desk (--delete-data removes them)"
  fi
  echo "The Operator Desktop is removed; the manager, the agent and the backups are as they were."
  exit 0
fi

# The agent's repository on this host: the root its site.yaml declares.
[ -r "$SITE_CONFIG" ] || die "no $SITE_CONFIG: add the site first (add-site.sh --here $NAME)"
REPO=$(python3 -c 'import sys,yaml; c=yaml.safe_load(open(sys.argv[1])) or {}; print((c.get("storage") or {}).get("root") or "")' "$SITE_CONFIG")
SITE=$(python3 -c 'import sys,yaml; c=yaml.safe_load(open(sys.argv[1])) or {}; print(c.get("site") or "")' "$SITE_CONFIG")
[ "$SITE" = "$NAME" ] || die "this host's agent is site '${SITE:-?}', not $NAME"
[ -d "$REPO/repository" ] || die "the agent's repository $REPO/repository is not there (is its share mounted?)"
in_manager /opt/vmbackup-venv/bin/python -c 'import sys,yaml; sys.exit(sys.argv[1] not in (yaml.safe_load(open("/etc/vmbackup/config.yaml")).get("sites") or {}))' "$NAME" \
  || die "the manager has no site $NAME: add-site.sh --here $NAME first"

env_value() { sed -n "s/^$1=//p" "$DIR/.env" 2>/dev/null | tail -1; }
set_env() {   # set_env NAME VALUE: in DIR/.env, replaced or added
  if grep -q "^$1=" "$DIR/.env"; then sed -i "s|^$1=.*|$1=$2|" "$DIR/.env"; else printf '%s=%s\n' "$1" "$2" >> "$DIR/.env"; fi
}
MANAGER_IP=$(env_value BOOTFACT_MANAGER_IP); MANAGER_IP=${MANAGER_IP:-172.30.77.2}
DESK_IP=$(env_value BOOTFACT_DESK_IP); DESK_IP=${DESK_IP:-172.30.77.3}

say "the manager's keys for the desk"
FETCH_KEY=$(in_manager cut -d' ' -f1,2 /etc/vmbackup/site-fetch.key.pub) || die "the manager has no report key"
in_manager sh -c 'test -f /etc/vmbackup/desk-access.key || ssh-keygen -q -t ed25519 -N "" -C "bootfact manager desk access" -f /etc/vmbackup/desk-access.key' \
  || die "could not make the manager's desk-access key"
ACCESS_KEY=$(in_manager cut -d' ' -f1,2 /etc/vmbackup/desk-access.key.pub)
install -d -m 0750 "$DIR/desk"
printf 'BOOTFACT_MANAGER_IP=%s\nDESK_FETCH_KEY="%s"\nDESK_ACCESS_KEY="%s"\n' "$MANAGER_IP" "$FETCH_KEY" "$ACCESS_KEY" > "$DIR/desk/desk.env"
new_password

say "the desk's image, from the release (a few minutes)"
VERSION=$(env_value BOOTFACT_VERSION); VERSION=${VERSION:-local}
TAG=$(bash "$RELEASE/deploy/container/build-desk-image.sh" "$RELEASE" "$VERSION") || die "the desk's image did not build"

say "the desk in the Compose project"
install -m 0644 "$RELEASE/deploy/container/compose.desk.yaml" "$DIR/compose.desk.yaml"
# Absolute: docker compose reads relative COMPOSE_FILE paths from the shell's own
# directory, not --project-directory (seen on the Docker host, 2026-11-01).
set_env COMPOSE_FILE "$DIR/compose.yaml:$DIR/compose.desk.yaml"
set_env BOOTFACT_DESK_IMAGE "$TAG"
set_env BOOTFACT_DESK_REPO "$REPO"
set_env BOOTFACT_DESK_SITE "$NAME"
set_env BOOTFACT_DESK_SSH_PORT "$SSH_PORT"
compose up -d desk >/dev/null || die "the desk did not start (docker compose --project-directory $DIR logs desk)"

wait_ready

# Where operators' PCs reach this host: its first address (the desk is on the
# Compose network for the manager, and on this host's ports for people).
ADDRESS=$(hostname -I 2>/dev/null | awk '{print $1}')
[ -n "$ADDRESS" ] || die "could not tell this host's address (hostname -I)"

say "the desk on the manager"
DESK_HOST_KEY=$(compose exec -T desk cut -d' ' -f1,2 /etc/ssh/ssh_host_ed25519_key.pub) || die "the desk has no SSH host key"
in_manager sh -c "grep -q '^$DESK_IP ' /root/.ssh/known_hosts 2>/dev/null || printf '%s %s\n' '$DESK_IP' '$DESK_HOST_KEY' >> /root/.ssh/known_hosts"
# shellcheck disable=SC2016 # expanded by the manager's shell
in_manager /opt/vmbackup-venv/bin/python - "$NAME" "$DESK_IP" "$ADDRESS" "$SSH_PORT" <<'PY'
"""Add the desk to config.yaml as text, keeping what the operator wrote there."""
import re
import sys
from pathlib import Path

import yaml

site, host, operator_host, operator_port = sys.argv[1:5]
path = Path("/etc/vmbackup/config.yaml")


def refuse_unless_accepted(text):
    """The manager's own reading of the result, before it replaces the config: one
    it refuses would stop its every timer and its web interface (as remote-desk.sh)."""
    candidate = path.with_suffix(".yaml.new")
    candidate.write_text(text)
    try:
        from vmbackup.config import load_config
        load_config(str(candidate))
    except ImportError:
        pass
    except Exception as exc:  # noqa: BLE001 - whatever it refuses, nothing is changed
        raise SystemExit(f"the manager would refuse the new config ({exc}): nothing changed")
    finally:
        candidate.unlink()


text = path.read_text()
config = yaml.safe_load(text) or {}
operator = f'    operator_host: "{operator_host}"\n    operator_port: {operator_port}\n'
current = (config.get("desks") or {}).get("bootfact-desk")
if current is not None:
    # Kept as it is, but for where operators reach it: that follows this host.
    if (current.get("operator_host"), current.get("operator_port")) == (operator_host, int(operator_port)):
        print("  bootfact-desk is already a desk: kept as it is")
        sys.exit(0)
    # In bootfact-desk's own lines only: remote desks keep theirs.
    block = re.search(r"^  bootfact-desk:\n(?:    .*\n|[ \t]*\n)*", text, flags=re.M)
    assert block, "could not find bootfact-desk in config.yaml"
    body = re.sub(r"^    operator_(host|port):.*\n", "", block.group(0)[len("  bootfact-desk:\n"):], flags=re.M)
    text = text[:block.start()] + "  bootfact-desk:\n" + operator + body + text[block.end():]
    desks = yaml.safe_load(text)["desks"]
    check = desks["bootfact-desk"]
    assert check["operator_host"] == operator_host and check["host"] == current["host"]
    assert {k: v for k, v in desks.items() if k != "bootfact-desk"} == \
        {k: v for k, v in config["desks"].items() if k != "bootfact-desk"}, "another desk changed"
    refuse_unless_accepted(text)
    path.with_suffix(".yaml.bak").write_text(path.read_text())
    path.write_text(text)
    print(f"  bootfact-desk: operators reach it at {operator_host}:{operator_port}")
    sys.exit(0)
# Each desk its own local port on the operators' PCs, as remote-desk.sh gives
# them: a remote desk registered first holds 13389, and config.py refuses two alike.
taken = {int((d or {}).get("launcher_port", 13389)) for d in (config.get("desks") or {}).values()}
launcher = next(p for p in range(13389, 13489) if p not in taken)
entry = (f'  bootfact-desk:\n    host: "{host}"\n    user: "root"\n    mounts:\n      {site}: "{site}"\n'
         '    access_id_file: "/etc/vmbackup/desk-access.key"\n' + operator
         + (f'    launcher_port: {launcher}\n' if launcher != 13389 else ''))
text, n = re.subn(r"^desks:[ \t]*(\{\})?[ \t]*$\n", lambda m: "desks:\n" + entry, text, count=1, flags=re.M)
if not n:
    text = text.rstrip("\n") + "\n\n# The Operator Desktop (add-desk.sh).\ndesks:\n" + entry
check = yaml.safe_load(text)
assert check["desks"]["bootfact-desk"]["host"] == host, "config.yaml did not take the desk"
refuse_unless_accepted(text)
path.with_suffix(".yaml.bak").write_text(path.read_text())
path.write_text(text)
print(f"  bootfact-desk: root@{host}, mounting {site}, added to {path} (the old one is config.yaml.bak)")
PY
compose restart manager >/dev/null

say "the first exchange with the desk"
fetched=0
for _ in $(seq 1 20); do
  if in_manager /opt/vmbackup-venv/bin/vmbackup sites --fetch 2>&1 | grep -q "desk bootfact-desk: ok"; then fetched=1; break; fi
  sleep 3
done
[ $fetched -eq 1 ] || die "the manager could not reach the desk at $DESK_IP (in the manager: vmbackup sites --fetch)"
echo "  the manager fetched the desk's summary"

cat <<EOF

The Operator Desktop (single files, malware scans, offsite copies) is reached
through an operator's tunnel key, never directly: in the web interface, Agents,
"Operator access to the restore desks", issue a key for whoever needs the desk.
It gives them the key and a launcher (connect-bootfact-desk.bat) that opens the
tunnel to $ADDRESS:$SSH_PORT and Remote Desktop through it.

    Sign in as      desk
EOF
password_and_room
