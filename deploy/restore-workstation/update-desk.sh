#!/bin/bash
# Install the offsite fetch, the menu and the chain view on an operator desk,
# from this checkout:
#
#   LOGIN_USER=localadmin LOGIN_KEY=/root/localadmin.pub \
#       deploy/restore-workstation/update-desk.sh ACME-RESTORE-VMW
#
# Run on the manager, as root, by an administrator: desks are sealed (step 4e), so
# it logs in with LOGIN_KEY as LOGIN_USER (a private key file, or its .pub with the
# private half in your ssh-agent: /root/localadmin.pub is the manager's copy of
# localadmin's public half; log in with ssh -A so your PC's agent signs) and uses
# that account's sudo. It installs
#
#   /usr/local/bin/vmbackup-offsite, vmbackup-browse-menu,  the tool, the menu, and the
#     vmbackup-browse                                       opener (offsite copies open as -offsite)
#   /usr/local/lib/vmbackup/vmbackup-chainview.py           the chain view (a delta's declared changes, P23)
#   /usr/local/lib/vmbackup/py/vmbackup/                    the manager's modules it uses
#   /etc/sudoers.d/50-vmbackup-desk                          the desk account's four programs (visudo-checked)
#   /etc/fstab: /srv/scratch/offsite on /mnt/repo/offsite, read-only
#   /etc/vmbackup/offsite-desk.json                          the bucket, and this desk's sites only:
#                                                            offsite.sites that the desk mounts
#
# A desk that mounts none of offsite.sites (ACME-RESTORE) gets the menu, the opener,
# the chain view and the sudoers file only: no offsite tool, mount or configuration.
# The chain view needs nbdkit's python plugin, which desks built before 2026-10-07
# lack; it is checked, never installed (apt install nbdkit-plugin-python).
#
# No key of any kind goes to the desk: the operator brings the secrets .pfx and a
# read-only B2 key each time. Running it again changes nothing.
set -uo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$HERE/../.." && pwd)
VENV=/opt/vmbackup-venv
LOGIN_KEY=${LOGIN_KEY:-}
LOGIN_USER=${LOGIN_USER:-}
DESK=${1:-}
[ -n "$LOGIN_KEY" ] && [ -n "$LOGIN_USER" ] \
  || { echo "set LOGIN_USER and LOGIN_KEY (an administrator, e.g. LOGIN_USER=localadmin LOGIN_KEY=/root/localadmin.pub with ssh -A)" >&2; exit 1; }
[ -n "$DESK" ] || { echo "usage: update-desk.sh DESK (a name under desks: in /etc/vmbackup/config.yaml)" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 1; }
[ -r "$LOGIN_KEY" ] || { echo "missing $LOGIN_KEY" >&2; exit 1; }

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
# The desk's address and its offsite configuration, from the manager's config.
HOST=$("$VENV/bin/python" - "$DESK" "$WORK/offsite-desk.json" <<'PY'
import json, sys
import yaml
desk, out = sys.argv[1], sys.argv[2]
raw = yaml.safe_load(open("/etc/vmbackup/config.yaml", encoding="utf-8")) or {}
entry = (raw.get("desks") or {}).get(desk)
if not isinstance(entry, dict) or not entry.get("host"):
    sys.exit(f"no desk {desk} under desks: in /etc/vmbackup/config.yaml")
section = raw.get("offsite") or {}
mounted = set((entry.get("mounts") or {}).values())
sites = [s for s in section.get("sites") or [] if s in mounted]
if sites:
    json.dump({"endpoint": section["endpoint"], "bucket": section["bucket"], "sites": sites},
              open(out, "w"), indent=1)
print(entry["host"])
PY
) || exit 1
if [ -f "$WORK/offsite-desk.json" ]; then
  MODE=offsite
  echo "$DESK at $HOST: offsite sites $("$VENV/bin/python" -c 'import json,sys; print(", ".join(json.load(open(sys.argv[1]))["sites"]))' "$WORK/offsite-desk.json")"
else
  MODE=menu
  echo "$DESK at $HOST: mounts none of offsite.sites, so the menu and chain view only (restores are site-bound)"
fi

cp "$HERE/vmbackup-browse-menu" "$HERE/vmbackup-browse" "$HERE/vmbackup-chainview.py" \
   "$HERE/50-vmbackup-desk.sudoers" "$WORK/"
if [ "$MODE" = offsite ]; then
  mkdir -p "$WORK/lib"
  cp "$HERE/vmbackup-offsite" "$WORK/"
  for name in __init__ errors digest transfer s3lite offsitestores offsite util; do
    cp "$REPO/backend/vmbackup/$name.py" "$WORK/lib/" || exit 1
  done
fi
COMMIT=$(git -C "$REPO" rev-parse --short HEAD)

# Runs as root on the desk, from the staged folder.
read -r -d '' REMOTE <<'SH'
set -euo pipefail
STAGE=$1 MODE=$2
# Preconditions before anything is installed, so a refused run changes nothing.
if [ "$MODE" = offsite ]; then
  mountpoint -q /srv/scratch || { echo "/srv/scratch (the scratch disk) is not mounted"; exit 1; }
elif [ -e /etc/vmbackup/offsite-desk.json ]; then
  echo "this desk has the offsite fetch installed, but the manager's config gives it no offsite site:"
  echo "check its mounts: and offsite.sites, or remove the offsite install by hand first"
  exit 1
fi
install -m 0755 -o root -g root "$STAGE/vmbackup-browse-menu" /usr/local/bin/vmbackup-browse-menu
install -m 0755 -o root -g root "$STAGE/vmbackup-browse" /usr/local/bin/vmbackup-browse
install -d -m 0755 /usr/local/lib/vmbackup
install -m 0644 -o root -g root "$STAGE/vmbackup-chainview.py" /usr/local/lib/vmbackup/vmbackup-chainview.py
tmp=$(mktemp /etc/sudoers.d/.50-vmbackup-desk.XXXXXX)
cat "$STAGE/50-vmbackup-desk.sudoers" > "$tmp"
chmod 0440 "$tmp"
visudo -cqf "$tmp" || { rm -f "$tmp"; echo "sudoers check failed"; exit 1; }
mv -f "$tmp" /etc/sudoers.d/50-vmbackup-desk
nbdkit python --version >/dev/null 2>&1 \
  && echo "nbdkit python plugin: present" \
  || echo "nbdkit python plugin: MISSING - incrementals will not open (apt install nbdkit-plugin-python)"
if [ "$MODE" = menu ]; then
  rm -rf "$STAGE"
  exit 0
fi
install -m 0755 -o root -g root "$STAGE/vmbackup-offsite" /usr/local/bin/vmbackup-offsite
install -d -m 0755 /usr/local/lib/vmbackup/py/vmbackup
install -m 0644 -o root -g root "$STAGE"/lib/*.py /usr/local/lib/vmbackup/py/vmbackup/
install -d -m 0755 /etc/vmbackup
install -m 0644 -o root -g root "$STAGE/offsite-desk.json" /etc/vmbackup/offsite-desk.json
install -d -m 0755 /srv/scratch/offsite /mnt/repo/offsite
grep -q ' /mnt/repo/offsite ' /etc/fstab \
  || echo '/srv/scratch/offsite /mnt/repo/offsite none bind,ro,nofail,x-systemd.requires-mounts-for=/srv/scratch 0 0' >> /etc/fstab
systemctl daemon-reload
mountpoint -q /mnt/repo/offsite || mount /mnt/repo/offsite
findmnt -n -o OPTIONS /mnt/repo/offsite | tr ',' '\n' | grep -qx ro || { echo "/mnt/repo/offsite is not read-only"; exit 1; }
rm -rf "$STAGE"
python3 -c 'import sys; sys.path.insert(0, "/usr/local/lib/vmbackup/py"); from vmbackup import offsite, offsitestores, digest, transfer, s3lite'
command -v zstd >/dev/null || { echo "zstd is missing (apt install zstd)"; exit 1; }
/usr/local/bin/vmbackup-offsite status
SH

SSH=(ssh -i "$LOGIN_KEY" -o BatchMode=yes -o IdentitiesOnly=yes -o ConnectTimeout=15 "$LOGIN_USER@$HOST")
STAGE=/tmp/bootfact-desk-$$
"${SSH[@]}" "mkdir -m 0700 $STAGE" \
  && tar -C "$WORK" -cf - . | "${SSH[@]}" "tar -xf - -C $STAGE" \
  && "${SSH[@]}" "sudo -n bash -c $(printf '%q' "$REMOTE") update $(printf '%q' "$STAGE") $MODE" \
  || { echo "$DESK: the update did not complete" >&2; exit 1; }
if [ "$MODE" = offsite ]; then
  echo "$DESK: offsite fetch, menu and chain view installed from $COMMIT"
else
  echo "$DESK: menu and chain view installed from $COMMIT"
fi
