#!/bin/bash
# The manager's journal setting, and its timers and their units, installed and
# switched on or off by what the config holds: run by install.sh, and by upgrade-manager.sh, so an upgrade
# brings the units a release adds (the signatures and the weekly system scan,
# 2026-11-02, were missed by an upgrade that replaced only the code).
#
#   deploy/install-units.sh [CONFIG]       as root; CONFIG defaults to /etc/vmbackup/config.yaml
#
# Running it again changes nothing that is already as it should be.
set -euo pipefail
SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
CONFIG=${1:-/etc/vmbackup/config.yaml}
say() { printf '==> %s\n' "$*"; }
[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 1; }

# The manager's journal survives a reboot and holds the 14 days a support bundle
# can ask for. Without /var/log/journal it lived in /run, about 300 MB: 2 hours here,
# since the root-exec audit records (auditd, to the journal) are ~99% of it and the
# nightly jobs run ~20,000 commands in ten minutes. A 3-day bundle of 2026-11-03
# held 2 hours. The agents and desks keep theirs the same way (1 GB each).
say "Keeping the journal on disk (/var/log/journal, at most 8 GB)"
install -d -m 0755 /etc/systemd/journald.conf.d
printf '%s\n' '# Bootfact: keep the journal across reboots, 8 GB here (deploy/install-units.sh).' \
  '[Journal]' 'Storage=persistent' 'SystemMaxUse=8G' > /etc/systemd/journald.conf.d/bootfact-persistent.conf
systemctl restart systemd-journald 2>/dev/null && journalctl --flush 2>/dev/null || true

# The units are always installed; the timer is only enabled when the config
# actually names a site to fetch from, because a timer that can never do
# anything is noise in the journal. A plain match on the top-level key is
# deliberate: this script does not parse YAML.
say "Installing the site fetch units"
install -m 0644 "${SCRIPT_DIR}/systemd/vmbackup-sites.service" /etc/systemd/system/
install -m 0644 "${SCRIPT_DIR}/systemd/vmbackup-sites.timer" /etc/systemd/system/
install -m 0644 "${SCRIPT_DIR}/systemd/vmbackup-collect.service" /etc/systemd/system/
install -m 0644 "${SCRIPT_DIR}/systemd/vmbackup-collect.timer" /etc/systemd/system/
systemctl daemon-reload
if grep -q '^sites:' "${CONFIG}" 2>/dev/null; then
    systemctl enable vmbackup-sites.timer >/dev/null && systemctl restart vmbackup-sites.timer
    say "Enabled vmbackup-sites.timer (fetches the sites in ${CONFIG} every 15 minutes)"
    systemctl enable vmbackup-collect.timer >/dev/null && systemctl restart vmbackup-collect.timer
    say "Enabled vmbackup-collect.timer (a job's result within a minute or two of it finishing)"
else
    systemctl disable --now vmbackup-sites.timer >/dev/null 2>&1 || true
    systemctl disable --now vmbackup-collect.timer >/dev/null 2>&1 || true
    say "No 'sites:' section in ${CONFIG}; the fetch timer is installed but off"
fi

# The journal archive (vmbackup.journals): installed always, on only when the
# config has a journals: section.
install -m 0644 "${SCRIPT_DIR}/systemd/vmbackup-journals.service" /etc/systemd/system/
install -m 0644 "${SCRIPT_DIR}/systemd/vmbackup-journals.timer" /etc/systemd/system/
systemctl daemon-reload
if grep -q '^journals:' "${CONFIG}" 2>/dev/null; then
    systemctl enable --now vmbackup-journals.timer >/dev/null
    say "Enabled vmbackup-journals.timer (keeps the machines' journals, hourly)"
else
    systemctl disable --now vmbackup-journals.timer >/dev/null 2>&1 || true
fi

# The agents' log forwarding (vmbackup.logforward): installed always and on
# wherever there are sites; it pushes nothing until log_forwarding is managed
# (config.yaml, or the Settings page).
install -m 0644 "${SCRIPT_DIR}/systemd/vmbackup-logging.service" /etc/systemd/system/
install -m 0644 "${SCRIPT_DIR}/systemd/vmbackup-logging.timer" /etc/systemd/system/
systemctl daemon-reload
if grep -q '^sites:' "${CONFIG}" 2>/dev/null; then
    systemctl enable --now vmbackup-logging.timer >/dev/null
    say "Enabled vmbackup-logging.timer (sets the agents' log forwarding when it is managed)"
else
    systemctl disable --now vmbackup-logging.timer >/dev/null 2>&1 || true
fi

# ClamAV (EPEL's clamav and clamav-update). The signatures (vmbackup.signatures):
# freshclam here every two hours, handed on to the desks and agents; and the weekly
# malware scan of the manager's own system with them (deploy/clamav).
install -m 0644 "${SCRIPT_DIR}/systemd/vmbackup-signatures.service" /etc/systemd/system/
install -m 0644 "${SCRIPT_DIR}/systemd/vmbackup-signatures.timer" /etc/systemd/system/
systemctl daemon-reload
if command -v freshclam >/dev/null 2>&1 && command -v clamscan >/dev/null 2>&1; then
    bash "${SCRIPT_DIR}/clamav/install-syscan.sh" --database /var/lib/clamav --freshclam-off
    systemctl enable vmbackup-signatures.timer >/dev/null && systemctl restart vmbackup-signatures.timer
    # A round now, not at the timer's next two-hour mark: a new manager, its desks
    # and agents have no signatures until the first (Persistent= catches up only
    # what a timer once ran).
    systemctl start --no-block vmbackup-signatures.service
    say "Enabled vmbackup-signatures.timer (ClamAV's signatures, every two hours) and vmbackup-syscan.timer"
else
    systemctl disable --now vmbackup-signatures.timer >/dev/null 2>&1 || true
    say "WARNING: no ClamAV here (dnf install epel-release clamav clamav-update): no signatures for the desks and agents, no weekly scan of this manager"
fi
