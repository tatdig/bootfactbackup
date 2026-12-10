#!/bin/bash
# Put an Operator Desktop VM that was not installed with updates (a vSphere or
# Hyper-V desk, deploy-workstation; one older than desk updates) on the manager's
# signed update channel, so deploy/update-agents.sh updates it as it does a KVM
# release's desk, and the out-of-date alarm can clear for it. Run on the manager,
# as root, by an administrator (decided 2026-11-02):
#
#   LOGIN_USER=localadmin LOGIN_KEY=/root/localadmin.pub \
#       deploy/restore-workstation/enable-desk-updates.sh DESK [--plan]
#           [--add-repo SITE=NAS:/export]...
#
# Like update-desk.sh it logs in as LOGIN_USER with LOGIN_KEY (a private key, or its
# .pub with the private half in your ssh-agent: ssh -A) and uses that account's
# sudo. On the desk it:
#
#   * keeps the options it was installed with (/etc/vmbackup-desk/install.args), or,
#     on a desk from before they were kept, works them out from the desk itself: its
#     account (the desk's sudoers), its repository shares (/etc/fstab, /mnt/repo/*),
#     the manager's address (the scan key's from=) and the manager's two keys;
#   * makes the account sbupdate, takes the manager's update key on it from the
#     manager's address only, forced to hand over a bundle, and pins the manager's
#     signing key as the only signer it applies (agent-enable-updates.sh, as a KVM
#     desk's first boot does).
#
# Then the desk gets update_user: "sbupdate" in config.yaml. Nothing is installed on
# the desk yet: the next deploy/update-agents.sh installs it from the manager's
# release with those options (install-desk.sh, as deploy-workstation does), and from
# then on every release. --plan shows the options and changes nothing.
#
# --add-repo gives the desk a repository share it does not mount yet (a read-only
# export made for it on the NAS): added to its options, and mounted by that first
# install, which first proves the NAS refuses a write on it.
set -uo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$HERE/../.." && pwd)
VENV=${VMBACKUP_VENV:-/opt/vmbackup-venv}
CONFIG=${VMBACKUP_CONFIG:-/etc/vmbackup/config.yaml}
LOGIN_KEY=${LOGIN_KEY:-}
LOGIN_USER=${LOGIN_USER:-}
UPDATE_PUB=/etc/vmbackup/docker-update.key.pub
SIGNING_PUB=/etc/vmbackup/update-signing.key.pub
FETCH_PUB=/etc/vmbackup/site-fetch.key.pub
ACCESS_PUB=/etc/vmbackup/desk-access.key.pub
DESK=${1:-}
MODE=apply
ADD_REPOS=()
[ $# -gt 0 ] && shift
while [ $# -gt 0 ]; do
  case "$1" in
    --plan) MODE=plan; shift ;;
    --add-repo)
      [[ ${2:-} =~ ^[A-Za-z0-9_-]+=[A-Za-z0-9._-]+:/[A-Za-z0-9._/-]+$ ]] \
        || { echo "--add-repo SITE=NAS:/export (a /mnt/repo name, then the share)" >&2; exit 2; }
      ADD_REPOS+=("$2"); shift 2 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
[ -n "$LOGIN_KEY" ] && [ -n "$LOGIN_USER" ] \
  || { echo "set LOGIN_USER and LOGIN_KEY (an administrator, e.g. LOGIN_USER=localadmin LOGIN_KEY=/root/localadmin.pub with ssh -A)" >&2; exit 1; }
[ -n "$DESK" ] || { echo "usage: enable-desk-updates.sh DESK [--plan] (a name under desks: in $CONFIG)" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 1; }
[ -r "$LOGIN_KEY" ] || { echo "missing $LOGIN_KEY" >&2; exit 1; }
for f in "$UPDATE_PUB" "$SIGNING_PUB" "$FETCH_PUB"; do
  [ -r "$f" ] || { echo "missing $f: this manager has no update channel to give (enable-signed-updates.sh makes it for the agents)" >&2; exit 1; }
done

read -r HOST MOUNTS < <("$VENV/bin/python" - "$CONFIG" "$DESK" <<'PY'
import sys
import yaml
config, desk = sys.argv[1], sys.argv[2]
entry = ((yaml.safe_load(open(config, encoding="utf-8")) or {}).get("desks") or {}).get(desk)
if not isinstance(entry, dict) or not entry.get("host"):
    sys.exit(f"no desk {desk} under desks: in {config}")
if entry.get("update_site"):
    sys.exit(f"{desk} is a Docker desk (update_site): update-agents.sh updates it already")
# The repository mounts the manager reads this desk's verdicts by (/mnt/repo/<name>).
print(entry["host"], ",".join(sorted(entry.get("mounts") or {})))
PY
) && [ -n "$HOST" ] || exit 1
key() { cut -d' ' -f1,2 "$1"; }
ACCESS=""
[ -r "$ACCESS_PUB" ] && ACCESS=$(key "$ACCESS_PUB")

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
cp "$REPO/deploy/docker/vmbackup-agent-update-forced" "$REPO/deploy/docker/vmbackup-agent-update-apply" \
   "$REPO/deploy/agent/agent-enable-updates.sh" "$WORK/" || exit 1

# Runs as root on the desk, from the staged folder.
read -r -d '' REMOTE <<'SH'
set -euo pipefail
STAGE=$1 MODE=$2 UPDATE_KEY=$3 SIGNING_KEY=$4 FETCH_KEY=$5 ACCESS_KEY=$6 MOUNTS=$7 ADD=$8
ARGS=/etc/vmbackup-desk/install.args
if [ -s "$ARGS" ]; then
  mapfile -t settings < "$ARGS"
  echo "the options it was installed with: ${settings[*]}"
  DERIVED=0
else
  # Worked out from the desk, as deploy-workstation would have passed them.
  mapfile -t settings < <(python3 - "$FETCH_KEY" "$ACCESS_KEY" <<'PY'
import re, sys
fetch, access = sys.argv[1], sys.argv[2]
user = ""
try:
    for line in open("/etc/sudoers.d/50-vmbackup-desk"):
        if line.strip() and not line.lstrip().startswith(("#", "Defaults", "Cmnd_Alias")):
            user = line.split()[0]
            break
except OSError:
    pass
repos = {}
# fstab first (install-desk.sh writes each share there), then what is mounted now:
# a share added by hand some other way (ACME-RESTORE-VMW's docker, 2026-11-02).
for path in ("/etc/fstab", "/proc/self/mounts"):
    try:
        lines = open(path).read().splitlines()
    except OSError:
        continue
    for line in lines:
        f = line.split()
        if len(f) >= 3 and f[1].startswith("/mnt/repo/") and f[1] != "/mnt/repo/offsite" and f[2].startswith("nfs") \
                and ":" in f[0]:
            repos.setdefault(f[1][len("/mnt/repo/"):], f[0])
repos = [f"{site}={share}" for site, share in sorted(repos.items())]
manager = ""
try:
    for line in open("/root/.ssh/authorized_keys"):
        if "vmbackup-manager:scan-verdicts" in line:
            m = re.search(r'from="([^"]+)"', line)
            manager = m.group(1) if m else ""
except OSError:
    pass
if not (user and repos and manager):
    sys.exit(f"cannot work out its options: account {user or '?'}, shares {repos or '?'}, manager {manager or '?'}")
out = ["--user", user]
for repo in repos:
    out += ["--repo", repo]
out += ["--manager-from", manager, "--fetch-key", fetch]
if access:
    out += ["--access-key", access]
print("\n".join(out))
PY
)
  [ "${#settings[@]}" -gt 0 ] || { echo "refused: its options could not be worked out (above)"; exit 2; }
  echo "its options, worked out from the desk: ${settings[*]}"
  DERIVED=1
fi
# A share given by the administrator (--add-repo): added, or in place of the same site's.
for repo in ${ADD//,/ }; do
  site=${repo%%=*}
  kept=()
  for ((i = 0; i < ${#settings[@]}; i++)); do
    if [ "${settings[$i]}" = --repo ] && [[ ${settings[$((i + 1))]:-} == "$site="* ]]; then i=$((i + 1)); continue; fi
    kept+=("${settings[$i]}")
  done
  settings=("${kept[@]}" --repo "$repo")
  DERIVED=1
  echo "with the share given: --repo $repo (mounted by the first update, once the NAS refuses a write on it)"
done
# Every repository the manager knows this desk by must be among them: an update
# installs the desk with these alone.
for site in ${MOUNTS//,/ }; do
  printf '%s\n' "${settings[@]}" | grep -q "^$site=" \
    || { echo "refused: the manager's config has /mnt/repo/$site on this desk, and no share for it is in its options (fstab, mounts)"; exit 2; }
done
FROM=""
for ((i = 0; i < ${#settings[@]}; i++)); do
  [ "${settings[$i]}" = --manager-from ] && FROM=${settings[$((i + 1))]:-}
done
[ -n "$FROM" ] || { echo "refused: no --manager-from in its options"; exit 2; }
if [ "$MODE" = plan ]; then
  echo "plan: install options ${settings[*]}"
  echo "plan: the update account would take the manager's key from $FROM only; nothing changed"
  rm -rf "$STAGE"
  exit 0
fi
getent passwd sbupdate >/dev/null \
  || useradd --system --create-home --home-dir /var/lib/bootfact-update --shell /bin/bash sbupdate
bash "$STAGE/agent-enable-updates.sh" sbupdate "$UPDATE_KEY" "$SIGNING_KEY" "$FROM" "$STAGE"
if [ "$DERIVED" -eq 1 ]; then
  install -d -m 0755 /etc/vmbackup-desk
  printf '%s\n' "${settings[@]}" > "$ARGS.new"
  chmod 0600 "$ARGS.new" && mv -f "$ARGS.new" "$ARGS"
fi
echo "the update channel is set up (account sbupdate, from $FROM only)"
SH

SSH=(ssh -i "$LOGIN_KEY" -o BatchMode=yes -o IdentitiesOnly=yes -o ConnectTimeout=15 "$LOGIN_USER@$HOST")
STAGE=/tmp/bootfact-desk-updates-$$
echo "$DESK at $HOST"
"${SSH[@]}" "mkdir -m 0700 $STAGE" \
  && tar -C "$WORK" -cf - . | "${SSH[@]}" "tar -xf - -C $STAGE" \
  && "${SSH[@]}" "sudo -n bash -c $(printf '%q' "$REMOTE") enable $(printf '%q' "$STAGE") $MODE \
       $(printf '%q' "$(key "$UPDATE_PUB")") $(printf '%q' "$(key "$SIGNING_PUB")") \
       $(printf '%q' "$(key "$FETCH_PUB")") $(printf '%q' "$ACCESS") $(printf '%q' "$MOUNTS") \
       $(printf '%q' "$(IFS=,; echo "${ADD_REPOS[*]}")")" \
  || { echo "$DESK: not done (above)" >&2; exit 1; }
[ "$MODE" = plan ] && exit 0

"$VENV/bin/python" - "$CONFIG" "$DESK" <<'PY' || exit 1
"""update_user: "sbupdate" on the desk's entry, as text; checked by the manager's own loader first."""
import re
import sys
from pathlib import Path

import yaml

path, desk = Path(sys.argv[1]), sys.argv[2]
text = path.read_text()
entry = ((yaml.safe_load(text) or {}).get("desks") or {}).get(desk) or {}
if entry.get("update_user") == "sbupdate":
    print(f"  {desk} has update_user already")
    raise SystemExit(0)
if entry.get("update_user"):
    raise SystemExit(f"{desk} has update_user {entry['update_user']!r}: left as it is")
text, n = re.subn(rf"^(  {re.escape(desk)}:[ \t]*\n)", lambda m: m.group(1) + '    update_user: "sbupdate"\n',
                  text, count=1, flags=re.M)
assert n == 1, f"could not find {desk} in {path}"
candidate = path.with_suffix(".yaml.new")
candidate.write_text(text)
try:
    from vmbackup.config import load_config
    assert load_config(str(candidate)).desks[desk].update_user == "sbupdate"
except Exception as exc:  # noqa: BLE001 - whatever it refuses, nothing is changed
    candidate.unlink()
    raise SystemExit(f"the manager would refuse the new config ({exc}): nothing changed")
candidate.unlink()
path.with_suffix(".yaml.bak").write_text(path.read_text())
path.write_text(text)
print(f"  {desk}: update_user \"sbupdate\" in {path} (the old one is config.yaml.bak)")
PY
if systemctl cat vmbackup-api.service >/dev/null 2>&1; then systemctl restart vmbackup-api.service; fi
cat <<EOF
$DESK takes signed updates now. Bring it to this manager's release - a full install
of the desk's tools from it, with the options above - with:
    deploy/update-agents.sh
EOF
