#!/bin/bash
# Install the weekly system scan (vmbackup-syscan) on this machine, as root. The
# manager's, an agent's and a desk's installs and updates run it, each with its own
# settings; running it again changes nothing else.
#
#   install-syscan.sh --database DIR [--owner USER] [--exclude PATHS] [--busy UNITS]
#                     [--state DIR] [--next-work COMMAND] [--freshclam-off] [--no-timer]
#
#   --database       where its signatures are (the manager's own copy, a desk's
#                    /var/lib/clamav, an agent's folder the manager's job key fills)
#   --owner          who owns that folder (an agent's job account, which receives them)
#   --exclude        more folders left out, separated by ':' (an agent's backup disk)
#   --busy           units that put the scan off while active (a backup, a boot check)
#   --state          where its state is kept (a container's state volume)
#   --next-work      a command printing the next scheduled backup (an agent's
#                    site-jobs.py next-slot): the scan starts only if it ends before
#   --freshclam-off  this machine never fetches signatures itself: freshclam masked,
#                    and the distribution's clamd service too (the scan runs its own)
#   --no-timer       no systemd here (a Docker container): its supervisor runs it
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
DATABASE="" OWNER="" EXCLUDE="" BUSY="" STATE="" NEXT_WORK="" FRESHCLAM_OFF=0 TIMER=1
while [ $# -gt 0 ]; do
  case "$1" in
    --database) DATABASE=${2:-}; shift 2 ;;
    --owner) OWNER=${2:-}; shift 2 ;;
    --exclude) EXCLUDE=${2:-}; shift 2 ;;
    --busy) BUSY=${2:-}; shift 2 ;;
    --state) STATE=${2:-}; shift 2 ;;
    --next-work) NEXT_WORK=${2:-}; shift 2 ;;
    --freshclam-off) FRESHCLAM_OFF=1; shift ;;
    --no-timer) TIMER=0; shift ;;
    -h|--help) sed -n '2,22p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $1 (try --help)" >&2; exit 2 ;;
  esac
done
[[ $DATABASE == /* ]] || { echo "--database DIR (absolute) is required" >&2; exit 2; }
[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 1; }
for tool in clamscan sigtool; do
  command -v "$tool" >/dev/null 2>&1 || { echo "install-syscan: no $tool here (ClamAV is not installed)" >&2; exit 3; }
done

install -m 0755 -o root -g root "$HERE/vmbackup-syscan" /usr/local/sbin/vmbackup-syscan
install -d -m 0755 "${STATE:-/var/lib/vmbackup-syscan}"
install -d -m 0755 "$DATABASE"
[ -z "$OWNER" ] || chown "$OWNER:" "$DATABASE"
{
  echo "# vmbackup-syscan's settings, written by deploy/clamav/install-syscan.sh."
  echo "SYSCAN_DATABASE=$DATABASE"
  echo "SYSCAN_EXCLUDE=$EXCLUDE"
  echo "SYSCAN_BUSY_UNITS=\"$BUSY\""
  [ -z "$STATE" ] || echo "SYSCAN_STATE=$STATE"
  [ -z "$NEXT_WORK" ] || echo "SYSCAN_NEXT_WORK=\"$NEXT_WORK\""
} > /etc/default/vmbackup-syscan.new
chmod 0644 /etc/default/vmbackup-syscan.new
mv /etc/default/vmbackup-syscan.new /etc/default/vmbackup-syscan
if [ "$FRESHCLAM_OFF" -eq 1 ] && [ "$TIMER" -eq 1 ]; then
  # Its signatures come from the manager alone: nothing here reaches ClamAV's servers.
  # EPEL's daily one too (clamav-freshclam-once.timer): it patches the folder the
  # manager keeps whole signed files in (found on the production manager, 2026-11-02).
  systemctl disable --now clamav-freshclam.service clamav-freshclam-once.timer clamav-freshclam-once.service \
    >/dev/null 2>&1 || true
  systemctl mask clamav-freshclam.service clamav-freshclam-once.timer clamav-freshclam-once.service >/dev/null 2>&1 || true
  # Ubuntu's clamd starts at boot with no signatures here and fails: the scan
  # starts a clamd of its own instead.
  systemctl disable --now clamav-daemon.service clamav-daemon.socket >/dev/null 2>&1 || true
  systemctl mask clamav-daemon.service clamav-daemon.socket >/dev/null 2>&1 || true
  systemctl reset-failed clamav-daemon.service clamav-freshclam.service >/dev/null 2>&1 || true
fi
# ClamAV runs confined, and the scan must read the whole system (2026-11-02):
if command -v selinuxenabled >/dev/null 2>&1 && selinuxenabled; then
  # SELinux (the Rocky manager): confined ClamAV is refused /etc/shadow and the like
  # without this switch; the scan's folders get ClamAV's types at each run.
  if getsebool antivirus_can_scan_system >/dev/null 2>&1; then
    setsebool -P antivirus_can_scan_system 1
  else
    # EL10's policy has no ClamAV module (no switch, no antivirus types; clamd is
    # bin_t): run from the scan's service it is unconfined and reads everything
    # (found on ACME-WINPC, Rocky 10.2, 2026-11-03).
    echo "install-syscan: SELinux has no ClamAV policy here: ClamAV runs unconfined"
  fi
fi
if [ -f /etc/apparmor.d/usr.sbin.clamd ] && [ "$TIMER" -eq 1 ]; then
  # AppArmor (Ubuntu): the clamd profile reads only its own paths. The scan hands
  # it each file open (--fdpass); it still needs its settings, socket and signatures.
  profile_local=/etc/apparmor.d/local/usr.sbin.clamd
  touch "$profile_local"
  sed -i '/# bootfact-syscan begin/,/# bootfact-syscan end/d' "$profile_local"
  {
    echo "# bootfact-syscan begin (deploy/clamav/install-syscan.sh)"
    echo "/run/vmbackup-syscan/ r,"
    echo "/run/vmbackup-syscan/** rwk,"
    echo "$DATABASE/ r,"
    echo "$DATABASE/** rk,"
    echo "# bootfact-syscan end"
  } >> "$profile_local"
  apparmor_parser -r /etc/apparmor.d/usr.sbin.clamd >/dev/null 2>&1 \
    || echo "install-syscan: WARNING: the clamd AppArmor profile did not reload" >&2
fi
if [ "$TIMER" -eq 1 ]; then
  install -m 0644 "$HERE/vmbackup-syscan.service" "$HERE/vmbackup-syscan.timer" /etc/systemd/system/
  systemctl daemon-reload
  systemctl enable vmbackup-syscan.timer >/dev/null
  # enable --now leaves a running timer on its old schedule (b968e45).
  systemctl restart vmbackup-syscan.timer
fi
# An agent's record of why it had no scan (vmbackup.syscan.OFF_FILE) no longer holds.
rm -f /var/lib/vmbackup/syscan-off.json
echo "vmbackup-syscan: installed (signatures in $DATABASE$([ "$TIMER" -eq 1 ] && echo ', a scan a week, tried hourly'))"
