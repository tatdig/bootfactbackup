#!/bin/bash
# Install the Bootfact Operator Desktop's tools on a desk (docs/FILE-RESTORE.md):
# run as root on the desk itself, from a checkout or an unpacked release.
#
#   install-desk.sh [--source DIR] [--user admin] [--scratch-gib 150]
#                   [--repo SITE=NAS:/export]... [--manager-from ADDRESS]
#                   [--fetch-key "ssh-ed25519 AAAA..."] [--access-key "ssh-ed25519 AAAA..."]
#
# What every desk gets, however it was made (deploy-workstation on vSphere, the KVM
# install's --desk): the scratch disk, cloud-init off, libguestfs proven, each
# site's repository read-only (the NAS proven to refuse a write first), the browse,
# menu, scan, offsite and release tools with their units, ClamAV, the manager's
# fetch key pinned to one command, the desk account's sudoers, the operators'
# tunnel keys. Moved out of deploy-workstation's finishing script 2026-11-01
# (the project's design notes, step 6b), the same steps in the same order.
#
#   --source DIR       the tree to install from (default: the one this script is in)
#   --ca-file FILE     an organisation's CA certificate(s) to trust system-wide
#                      (deploy/trust-ca.sh; repeatable; not kept with the options)
#   --user NAME        the desk account people sign in as (default admin)
#   --scratch-gib N    format and mount the one empty disk of N GiB as /srv/scratch;
#                      without it, /srv/scratch must already be there
#   --repo SITE=NAS:/export
#                      a site's repository share, mounted read-only at
#                      /mnt/repo/SITE; repeat for each site the desk serves
#   --manager-from A   the address the manager connects from (the fetch key's from=,
#                      and the tunnel-key exchange)
#   --fetch-key KEY    the manager's report-fetch public key (the scan verdicts)
#   --access-key KEY   the manager's desk-access public key (the tunnel keys)
#   --operator-address A
#                      where operators' launchers reach this desk, when the manager
#                      knows it by another address: an address, or "auto" (this
#                      desk's default route; a KVM desk on the LAN, from DHCP)
#   --docker           a desk for a Docker site, in a container (add-desk.sh): its
#                      backups are archives, so there are no disk images to open -
#                      no libguestfs to prove, no udev rule for the nbd devices; no
#                      systemd either (desk-supervise.py runs its services, and the
#                      systemctl there is a stand-in), and its packages are in the image
#
# Optional tools are installed where the tree has them: vmbackup-recovery (and the
# Samba it shares with) recovers computers, which a desk for KVM and Docker sites
# does not do.
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
SRC=$(cd "$HERE/../.." && pwd)
DESK_USER="admin"
SCRATCH_GIB=""
REPOS=()
MANAGER_FROM=""
FETCH_KEY=""
ACCESS_KEY=""
DOCKER=0
OPERATOR_ADDRESS=""

die() { echo "install-desk.sh: $*" >&2; exit 1; }
# What a desk update installs it again with (desk-update-install.sh): every option
# but --source, one per line. Public keys and addresses only.
SETTINGS=()
for ((i = 1; i <= $#; i++)); do
  # --ca-file too: its CAs stay trusted in the system store, and the file is not kept.
  if [[ ${!i} == --source || ${!i} == --ca-file ]]; then i=$((i + 1)); else SETTINGS+=("${!i}"); fi
done
CA_FILES=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --source) SRC=$(cd "${2:?}" && pwd); shift 2 ;;
    --ca-file) CA_FILES+=("${2:?}"); shift 2 ;;
    --user) DESK_USER=${2:?}; shift 2 ;;
    --scratch-gib) SCRATCH_GIB=${2:?}; shift 2 ;;
    --repo) REPOS+=("${2:?}"); shift 2 ;;
    --manager-from) MANAGER_FROM=${2:?}; shift 2 ;;
    --fetch-key) FETCH_KEY=${2:-}; shift 2 ;;
    --access-key) ACCESS_KEY=${2:-}; shift 2 ;;
    --docker) DOCKER=1; shift ;;
    --operator-address) OPERATOR_ADDRESS=${2:?}; shift 2 ;;
    -h|--help) sed -n '2,31p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown option: $1" ;;
  esac
done

[[ $(id -u) -eq 0 ]] || die "run as root"
# An organisation's own CAs (--ca-file), trusted system-wide first (deploy/trust-ca.sh).
if [[ ${#CA_FILES[@]} -gt 0 ]]; then
  bash "$SRC/deploy/trust-ca.sh" "${CA_FILES[@]}" || die "the CA file(s) were not trusted (above)"
fi
DESK=$SRC/deploy/restore-workstation
LIB=$SRC/backend/vmbackup
[[ -f $DESK/vmbackup-browse && -f $LIB/offsite.py ]] || die "$SRC is not a checkout or an unpacked release"
id -u "$DESK_USER" >/dev/null 2>&1 || die "no account $DESK_USER"
[[ $SCRATCH_GIB =~ ^[0-9]*$ ]] || die "--scratch-gib takes a number of GiB"
for repo in "${REPOS[@]}"; do
  [[ $repo =~ ^[A-Za-z0-9._-]+=[^:]+:/.+$ ]] || die "--repo is SITE=NAS:/export, not $repo"
done
[[ -z $FETCH_KEY && -z $ACCESS_KEY ]] || [[ -n $MANAGER_FROM ]] || die "--manager-from goes with the manager's keys"
[[ -z $OPERATOR_ADDRESS || $OPERATOR_ADDRESS == auto || $OPERATOR_ADDRESS =~ ^[0-9.]{7,15}$ ]] \
  || die "--operator-address is an IPv4 address or auto"

# put SOURCE TARGET MODE: one file from the tree, installed whole.
put() { install -m "$3" "$1" "$2"; }

if [[ -n $SCRATCH_GIB ]]; then
  # The scratch disk: the one empty disk of the size asked for.
  DEV=$(lsblk -bdn -o NAME,SIZE,TYPE | awk -v size=$((SCRATCH_GIB * 1024 * 1024 * 1024)) '$3=="disk" && $2==size {print "/dev/"$1}')
  [ "$(echo "$DEV" | wc -w)" -eq 1 ] || die "expected one $SCRATCH_GIB GiB disk, found: $DEV"
  if ! blkid "$DEV" >/dev/null; then mkfs.ext4 -q -L scratch "$DEV"; fi
  grep -q '^LABEL=scratch ' /etc/fstab || echo 'LABEL=scratch /srv/scratch ext4 defaults,nofail 0 2' >> /etc/fstab
  mkdir -p /srv/scratch
  mount -a && mountpoint -q /srv/scratch
fi
[[ -d /srv/scratch ]] || die "no /srv/scratch: give --scratch-gib, or make it first"
# The scratch disk is where people copy files out to, as the desk account.
chown "$DESK_USER:$DESK_USER" /srv/scratch && install -d -o "$DESK_USER" -g "$DESK_USER" /srv/scratch/restored
if [[ -d /etc/cloud ]]; then touch /etc/cloud/cloud-init.disabled; fi
if [[ $DOCKER -eq 0 ]]; then
  libguestfs-test-tool 2>&1 | grep -q 'TEST FINISHED OK'
fi

# The repositories: the NAS itself must refuse a write, whatever the client asks for.
for repo in "${REPOS[@]}"; do
  site=${repo%%=*}
  share=${repo#*=}
  point=/mnt/repo/$site
  mkdir -p /run/rw-probe "$point"
  mount -t nfs -o rw,vers=4.2,soft,timeo=50,retrans=1 "$share" /run/rw-probe
  if touch /run/rw-probe/.vmbackup-write-probe 2>/dev/null; then
    rm -f /run/rw-probe/.vmbackup-write-probe; umount /run/rw-probe
    die "the NAS ACCEPTED a write on $share: make that share read-only first"
  fi
  umount /run/rw-probe
  # soft, with a timeout: on a NAS that has gone away a read fails after about a
  # minute instead of waiting for ever - safe on a read-only mount, and what lets
  # the desk shut down: on 2026-11-28 an open backup's nbdkit, blocked in a read on
  # the hard (default) mount, held ACME-RESTORE's shutdown until its VM was killed.
  LINE="$share $point nfs ro,nosuid,nodev,noexec,vers=4.2,soft,timeo=150,retrans=3,_netdev,nofail,x-systemd.automount 0 0"
  # One entry per folder: an older line for it (a desk update) is replaced, never
  # left beside the new one. The new options apply at its next mount.
  if ! grep -qxF "$LINE" /etc/fstab; then
    awk -v point="$point" '!($2 == point && $3 ~ /^nfs/)' /etc/fstab > /etc/fstab.vmbackup-new \
      && echo "$LINE" >> /etc/fstab.vmbackup-new && cat /etc/fstab.vmbackup-new > /etc/fstab
    rm -f /etc/fstab.vmbackup-new
  fi
  # Already mounted when the desk is installed again (a desk update).
  systemctl daemon-reload && { mountpoint -q "$point" || mount "$point"; }
  test -d "$point/repository"
done

if [[ $DOCKER -eq 0 ]]; then
  put "$DESK/90-vmbackup-browse.rules" /etc/udev/rules.d/90-vmbackup-browse.rules 0644
  udevadm control --reload
fi
mkdir -p /usr/local/lib/vmbackup
put "$DESK/vmbackup-chainview.py" /usr/local/lib/vmbackup/vmbackup-chainview.py 0644
put "$DESK/vmbackup-browse" /usr/local/bin/vmbackup-browse 0755
put "$DESK/vmbackup-browse-menu" /usr/local/bin/vmbackup-browse-menu 0755
put "$SRC/deploy/branding/bootfact-mark.svg" /usr/share/icons/hicolor/scalable/apps/bootfact-backup.svg 0644
put "$DESK/vmbackup-browse.desktop" /usr/share/applications/vmbackup-browse.desktop 0644
put "$DESK/vmbackup-desktop-setup" /usr/local/bin/vmbackup-desktop-setup 0755
put "$DESK/vmbackup-desktop-setup.desktop" /etc/xdg/autostart/vmbackup-desktop-setup.desktop 0644
put "$DESK/vmbackup-copy-to-scratch" /usr/local/bin/vmbackup-copy-to-scratch 0755
if [[ -f $DESK/vmbackup-recovery ]]; then
  put "$DESK/vmbackup-recovery" /usr/local/bin/vmbackup-recovery 0755
fi
put "$DESK/vmbackup-offsite" /usr/local/bin/vmbackup-offsite 0755
mkdir -p /usr/local/lib/vmbackup/py/vmbackup
for name in __init__ errors digest transfer s3lite offsitestores offsite util; do
  put "$LIB/$name.py" "/usr/local/lib/vmbackup/py/vmbackup/$name.py" 0644
done
# Offsite fetches (vmbackup-offsite) land on the scratch disk and are browsed read-only.
# (In the Docker desk the same volume is mounted at both places: compose.desk.yaml.)
[[ $DOCKER -eq 1 ]] || grep -q ' /mnt/repo/offsite ' /etc/fstab || echo '/srv/scratch/offsite /mnt/repo/offsite none bind,ro,nofail,x-systemd.requires-mounts-for=/srv/scratch 0 0' >> /etc/fstab
put "$DESK/vmbackup-scan" /usr/local/bin/vmbackup-scan 0755
put "$DESK/microsoft-roots.pem" /usr/local/lib/vmbackup/microsoft-roots.pem 0644
put "$DESK/vmbackup-release" /usr/local/bin/vmbackup-release 0755
put "$DESK/vmbackup-release.service" /etc/systemd/system/vmbackup-release.service 0644
put "$DESK/vmbackup-scan.service" /etc/systemd/system/vmbackup-scan.service 0644
put "$DESK/vmbackup-scan.timer" /etc/systemd/system/vmbackup-scan.timer 0644
put "$DESK/vmbackup-scan-summary.service" /etc/systemd/system/vmbackup-scan-summary.service 0644
put "$DESK/vmbackup-scan-summary.timer" /etc/systemd/system/vmbackup-scan-summary.timer 0644
put "$DESK/vmbackup-wallpaper" /usr/local/bin/vmbackup-wallpaper 0755
# needrestart lists, never restarts: after an apt run it restarted vmbackup-scan in the
# middle of a nightly scan (2026-10-09); an RDP session would be cut the same way.
mkdir -p /etc/needrestart/conf.d
printf '%s\n' "# Restore desk: never restart services after apt (a scan or an RDP session would be cut); list only." \
  "\$nrconf{restart} = 'l';" > /etc/needrestart/conf.d/90-vmbackup-desk.conf
# The journal survives a reboot, so an incident can be traced afterwards (2026-10-14).
mkdir -p /etc/systemd/journald.conf.d
printf '%s\n' "# Bootfact: keep the journal across reboots, 1 GB here; the manager keeps 3 months (install-desk.sh)." \
  "[Journal]" "Storage=persistent" "SystemMaxUse=1G" \
  > /etc/systemd/journald.conf.d/bootfact-persistent.conf
[[ $DOCKER -eq 1 ]] || { systemctl restart systemd-journald && journalctl --flush || true; }
if [[ -f $DESK/vmbackup-recovery ]]; then
  # Samba only for vmbackup-recovery's private, temporary share: its own services stay off.
  DEBIAN_FRONTEND=noninteractive apt-get install -y -q samba >/dev/null
  systemctl disable --now smbd nmbd samba-ad-dc 2>/dev/null || true
fi
# Malware scanning (vmbackup-scan, G4): ClamAV with its signature updates, the
# nightly timer, and the service that closes open backups before shutdown.
# clamd too, which vmbackup-scan starts for a batch and stops after it: masked while
# it is installed, so it never starts on its own and holds 1.5 GB all day; then
# unmasked and disabled, service and socket (the service Requires the socket, so a
# masked socket would make clamd impossible to start - found 2026-10-09).
systemctl mask clamav-daemon.service clamav-daemon.socket >/dev/null 2>&1 || true
# The Docker desk's image has them already, and no package lists to install from.
if [[ $DOCKER -eq 0 ]]; then
  DEBIAN_FRONTEND=noninteractive apt-get install -y -q clamav clamav-freshclam clamav-daemon clamdscan osslsigncode python3-pil >/dev/null
fi
# clamd is the VM desks' service (vmbackup-scan starts it for a batch); the Docker
# desk has no service and starts a clamd of its own for a batch, set up there.
clamd_set() {
  [[ $DOCKER -eq 0 ]] || return 0
  if grep -q "^$1 " /etc/clamav/clamd.conf; then sed -i "s|^$1 .*|$1 $2|" /etc/clamav/clamd.conf
  else echo "$1 $2" >> /etc/clamav/clamd.conf; fi
}
clamd_set MaxFileSize 400M            # the same limits as clamscan's (vmbackup-scan LIMITS)
clamd_set MaxScanSize 1000M
clamd_set StreamMaxLength 400M         # a file streamed to clamd (a Linux or Docker backup, TODO P52) as MaxFileSize
clamd_set ConcurrentDatabaseReload no # a reload must not hold two copies of the signatures
clamd_set CacheSize 1048576           # clean-file cache: ~80 MB; the default 65536 is less than one Windows server's files
clamd_set PhishingScanURLs false      # URL heuristics flag ordinary stored mail (vmbackup-scan LIMITS)
systemctl unmask clamav-daemon.service clamav-daemon.socket >/dev/null
systemctl disable --now clamav-daemon.service clamav-daemon.socket >/dev/null 2>&1 || true
# freshclam fetches the signatures until the manager sends them (vmbackup-scan,
# "signatures from the manager"); then it stays off, an update included.
if [[ -f /var/lib/vmbackup-scan/signatures-from-manager ]]; then
  systemctl disable --now clamav-freshclam >/dev/null 2>&1 || true
else
  systemctl enable --now clamav-freshclam
fi
systemctl daemon-reload
systemctl enable --now vmbackup-release.service vmbackup-scan.timer vmbackup-scan-summary.timer
# A desk installed again takes the scan timer's new schedule now, not at its next boot
# (on Docker the supervisor runs it: nothing to restart).
[[ $DOCKER -eq 1 ]] || systemctl restart vmbackup-scan.timer
# The weekly scan of the desk's own system (deploy/clamav), with the signatures the
# backups are scanned with; not while a scan of the backups runs. On Docker the
# supervisor runs it (desk-supervise.py), and the backups' volumes are not local
# filesystems of the container.
SYSCAN=(--database /var/lib/clamav --busy "vmbackup-scan.service vmbackup-scan-menu.service")
[[ $DOCKER -eq 0 ]] || SYSCAN+=(--no-timer)
bash "$SRC/deploy/clamav/install-syscan.sh" "${SYSCAN[@]}"
/usr/local/bin/vmbackup-scan summary
# The manager fetches the scan verdicts with its report-fetch key, pinned here to one
# command and to the address this desk sees the manager connect from: `vmbackup-scan
# exchange` takes the manager's allow-list on stdin (strictly checked) and prints the
# summary - nothing else is reachable with that key. It logs in as root (forced
# command only), not as the desk account: the allow-list disarms the scanner for the
# files on it, so the desk account may not run that command (it refuses sudo).
if [[ -n $FETCH_KEY ]]; then
  AK=$(getent passwd "$DESK_USER" | cut -d: -f6)/.ssh/authorized_keys
  if [[ -f $AK ]]; then
    grep -v ' vmbackup-manager:scan-verdicts$' "$AK" > "$AK.tmp" || true
    cat "$AK.tmp" > "$AK" && rm -f "$AK.tmp"
  fi
  install -d -m 0700 -o root -g root /root/.ssh
  touch /root/.ssh/authorized_keys && chmod 0600 /root/.ssh/authorized_keys
  grep -v ' vmbackup-manager:scan-verdicts$' /root/.ssh/authorized_keys > /root/.ssh/.ak.tmp || true
  echo "restrict,from=\"$MANAGER_FROM\",command=\"/usr/local/bin/vmbackup-scan exchange\" $FETCH_KEY vmbackup-manager:scan-verdicts" >> /root/.ssh/.ak.tmp
  cat /root/.ssh/.ak.tmp > /root/.ssh/authorized_keys && rm -f /root/.ssh/.ak.tmp
fi
# What the desk account may run as root: the desk programs (checked before use), for
# the account this desk has.
sed -E "s/^[a-z_][a-z0-9_-]* ALL=/$DESK_USER ALL=/" "$DESK/50-vmbackup-desk.sudoers" > /etc/sudoers.d/.50-vmbackup-desk.new
chmod 0440 /etc/sudoers.d/.50-vmbackup-desk.new
visudo -cf /etc/sudoers.d/.50-vmbackup-desk.new
mv /etc/sudoers.d/.50-vmbackup-desk.new /etc/sudoers.d/50-vmbackup-desk
# Operators' tunnel keys (vmbackup-desk-access): the tunnel account, its sshd fence,
# and root reachable only by the manager's desk-access key for that one command.
put "$DESK/vmbackup-desk-access" /usr/local/sbin/vmbackup-desk-access 0755
put "$DESK/vmbackup-desk-access-setup" /usr/local/sbin/vmbackup-desk-access-setup 0755
if [[ -n $ACCESS_KEY ]]; then
  /usr/local/sbin/vmbackup-desk-access-setup "$MANAGER_FROM" "$ACCESS_KEY"
  if [[ -n $OPERATOR_ADDRESS ]]; then
    printf '%s\n' "$OPERATOR_ADDRESS" > /etc/vmbackup-desk/operator-address
  fi
  # Every desk is reached the same way (decided 2026-11-01): through an operator's
  # tunnel key and the launcher the Agents page gives them, never RDP on the
  # network. xrdp moves to 127.0.0.1; files cannot leave by drive or clipboard.
  if ! grep -qx 'port=tcp://.:3389' /etc/xrdp/xrdp.ini; then
    /usr/local/sbin/vmbackup-desk-access-setup --rdp-behind-tunnel "$DESK_USER"
  fi
fi
HOME_DIR=$(getent passwd "$DESK_USER" | cut -d: -f6)
# ratarmount (Docker archives, a Linux computer's): pipx installed it for the desk
# account; vmbackup-browse, run as root, finds it in /usr/local/bin whatever that
# account is called (it looked under /home/admin alone; the KVM and Docker desks' is desk).
if [[ -x $HOME_DIR/.local/bin/ratarmount ]]; then
  ln -sfn "$HOME_DIR/.local/bin/ratarmount" /usr/local/bin/ratarmount
fi
install -d -o "$DESK_USER" -g "$DESK_USER" "$HOME_DIR/Desktop"
install -o "$DESK_USER" -g "$DESK_USER" -m 0755 /usr/share/applications/vmbackup-browse.desktop "$HOME_DIR/Desktop/vmbackup-browse.desktop"
if [[ $DOCKER -eq 0 ]]; then
  install -d -m 0755 /etc/vmbackup-desk
  printf '%s\n' "${SETTINGS[@]}" > /etc/vmbackup-desk/install.args.new
  chmod 0600 /etc/vmbackup-desk/install.args.new && mv -f /etc/vmbackup-desk/install.args.new /etc/vmbackup-desk/install.args
fi
# Which release this desk runs, from the tree it was installed from: its summary
# carries it, and the manager alarms on a desk left on an older one (vmbackup.desks).
install -d -m 0755 /etc/vmbackup-desk
python3 - "$SRC/backend/vmbackup/_build.py" > /etc/vmbackup-desk/release.json.new <<'PY'
import json, re, sys
try:
    text = open(sys.argv[1]).read()
except OSError:
    text = ""
pick = lambda key: (re.search(rf"^{key} = '([^']*)'", text, re.M) or [None, ""])[1]
print(json.dumps({"commit": pick("COMMIT"), "built_utc": pick("BUILT_UTC")}))
PY
chmod 0644 /etc/vmbackup-desk/release.json.new && mv -f /etc/vmbackup-desk/release.json.new /etc/vmbackup-desk/release.json
vmbackup-browse list | tail -5
