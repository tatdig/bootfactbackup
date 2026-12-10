#!/bin/bash
# Update this agent's vmbackup package and the two site scripts it runs.
# Built from the appliance's repository; see the project's design notes,
# "The deploy key". Everything replaced is kept in BACKUP first.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "run as root (sudo)" >&2; exit 1; }
HERE=$(cd "$(dirname "$0")" && pwd)
cd "$HERE"
sha256sum --quiet -c SHA256SUMS

PKG=/opt/vmbackup/vmbackup
BIN=/usr/local/bin
PY=/opt/vmbackup/venv/bin/python
[ -d "$PKG" ] && [ -x "$PY" ] || { echo "no agent install at /opt/vmbackup" >&2; exit 1; }

# A VM fresh from the template has no site yet. It is brought up to date the
# same way, but nothing is started: vmbackup-agent-init does that once it knows
# which site it is (measured on ACME-WINPC 2026-10-04, from a Sep 22 template that
# predated the job channel).
CONFIGURED=0
grep -q '^site:' /etc/vmbackup/site.yaml 2>/dev/null && CONFIGURED=1

BACKUP=/root/agent-update-backup-$(date -u +%Y%m%dT%H%M%SZ)
mkdir -p "$BACKUP/bin"
cp -a "$PKG" "$BACKUP/vmbackup"
for existing in "$BIN/vmbackup-site-intake.py" "$BIN/vmbackup-site-jobs.py" \
                "$BIN/vmbackup-agent-init" "$BIN/vmbackup-agent-jobs-forced"; do
    [ -f "$existing" ] && cp -a "$existing" "$BACKUP/bin/"
done
# The schedule script exists only where the agent keeps its own schedule (a
# Hyper-V agent); it is replaced there and nowhere else.
SCHEDULE="$BIN/vmbackup-site-schedule.py"
[ -f "$SCHEDULE" ] && cp -a "$SCHEDULE" "$BACKUP/bin/"
# The boot check's timer script, where the agent boot-checks (Hyper-V, Proxmox,
# vSphere). It was not in this bundle until 2026-10-14, so every agent kept the
# copy it was set up with (ACME-VMWARE's missed c351448; ACME-PVE's timer missed
# the restore pool and was refused for a week).
BOOTCHECK="$BIN/vmbackup-site-bootcheck.py"
[ -f "$BOOTCHECK" ] && cp -a "$BOOTCHECK" "$BACKUP/bin/"
echo "backup: $BACKUP"

# Wait out a job the runner is in the middle of, rather than swap code under it.
# The timers come back whatever happens from here on, so a failed check can never
# leave the agent without its intake and job runner.
systemctl stop vmbackup-jobs.timer vmbackup-intake.timer 2>/dev/null || true
[ "$CONFIGURED" = 1 ] && trap 'systemctl start vmbackup-jobs.timer vmbackup-intake.timer' EXIT
while systemctl is-active --quiet vmbackup-jobs.service vmbackup-intake.service; do
    echo "waiting for a running job/intake to finish..."; sleep 10
done

install -m 0644 vmbackup/*.py "$PKG/"
install -m 0755 site-intake.py "$BIN/vmbackup-site-intake.py"
install -m 0755 site-jobs.py "$BIN/vmbackup-site-jobs.py"
if [ -f "$SCHEDULE" ]; then install -m 0755 site-schedule.py "$SCHEDULE"; fi
if [ -f "$BOOTCHECK" ]; then install -m 0755 site-bootcheck.py "$BOOTCHECK"; fi
# The setup script, so a VM from an older template can be set up as a newer
# kind (a windows agent, the project's design notes), and the windows agent's command for
# adding computers — inert on any other agent, which never runs it.
# The computers' and Proxmox's parts come only in a bundle built where they exist
# (not from the public release, which updates a KVM or Docker agent without them).
install -m 0755 vmbackup-agent-init "$BIN/vmbackup-agent-init"
# Its part for the agents the public release leaves out (Hyper-V, Proxmox, vSphere,
# Windows computers), which it loads from here.
if [ -f agent-init-hypervisors.sh ]; then
    install -d -m 0755 /usr/local/lib/vmbackup
    install -m 0644 agent-init-hypervisors.sh /usr/local/lib/vmbackup/agent-init-hypervisors.sh
fi
if [ -f windows-add.py ]; then
    install -m 0755 windows-add.py "$BIN/vmbackup-windows-add"
    install -m 0755 setup-capture.sh "$BIN/vmbackup-windows-setup-capture"
fi
# Linux computers on the same agent (the project's design notes): the enrolment command, and
# the read-only capture script it hands to each computer.
if [ -f linux-add.py ]; then
    install -m 0755 linux-add.py "$BIN/vmbackup-linux-add"
    install -d -m 0755 /usr/local/share/vmbackup
    install -m 0644 vmbackup-linux-capture /usr/local/share/vmbackup/vmbackup-linux-capture
fi
# A kvm agent's one-off: its stored .vma.zst runs become raw disks (dry run by default).
if [ -f convert-vma-runs.py ]; then install -m 0755 convert-vma-runs.py "$BIN/vmbackup-convert-vma-runs"; fi
# The fence the manager's dispatch key is locked to; vmbackup-agent-init refuses
# to install that key without it. Always replaced: it is the same everywhere.
install -m 0755 vmbackup-agent-jobs-forced "$BIN/vmbackup-agent-jobs-forced"
# The manager's report and dispatch keys, mended where an older vmbackup-agent-init
# wrote them loosely: a KVM install's report key went in with no options at all, a
# shell (found 2026-12-03, review of 0.2.2), and neither key named from=. The
# manager's address is the one its journal or update key is already pinned to; with
# neither, the report key is still forced to its one command.
for keys in /home/operator/.ssh/authorized_keys /home/admin/.ssh/authorized_keys; do
    [ -f "$keys" ] || continue
    manager=$(sed -n 's/^.*from="\([^"]*\)".*vmbackup-\(journals\|update\)-key$/\1/p' "$keys" | head -n 1)
    awk -v from="$manager" '
        BEGIN { pin = from == "" ? "" : ",from=\"" from "\"" }
        # A report key from a KVM install: no options, its ssh-keygen comment.
        $1 ~ /^(ssh-|ecdsa-|sk-)/ && / manager report fetch$/ {
            print "restrict,command=\"cat /var/lib/vmbackup/report.json\"" pin " " $1 " " $2 " vmbackup-report-key"
            next
        }
        # Either key forced to its command but accepted from anywhere.
        pin != "" && !/from="/ && (/^[^ ]*command="cat \/var\/lib\/vmbackup\/report.json"/ ||
                                   /^[^ ]*command="\/usr\/local\/bin\/vmbackup-agent-jobs-forced"/) {
            print "from=\"" from "\"," $0
            next
        }
        { print }
    ' "$keys" > "$keys.new"
    if cmp -s "$keys" "$keys.new"; then
        rm -f "$keys.new"
    else
        cp -a "$keys" "$BACKUP/$(basename "$(dirname "$(dirname "$keys")")")-authorized_keys"
        owner=$(stat -c %U "$keys")
        install -m 0600 -o "$owner" -g "$owner" "$keys.new" "$keys" && rm -f "$keys.new"
        echo "the manager's keys in $keys: forced to their commands${manager:+, from $manager only}"
    fi
done
# The signed update channel (Hardening 4b), where enable-signed-updates.sh set it
# up: its two scripts kept current. The key, the pin and the sudo rule are that
# script's alone, so a bundle cannot add the channel or change who signs.
if [ -f /etc/sudoers.d/vmbackup-agent-update ]; then
    install -m 0755 -o root -g root vmbackup-agent-update-forced "$BIN/vmbackup-agent-update-forced"
    install -m 0755 -o root -g root vmbackup-agent-update-apply /usr/local/sbin/vmbackup-agent-update-apply
fi
# The audit trail (vmbackup-logging baseline): root's commands and deletes under
# /mnt recorded, into the journal, closed hourly for the manager's pull. Forwarding
# to a syslog server is the manager's setting, sent on its own (vmbackup.logforward);
# a code update leaves it as it is.
install -m 0755 -o root -g root vmbackup/agentlogging.py /usr/local/sbin/vmbackup-logging
if command -v restorecon >/dev/null; then restorecon /usr/local/sbin/vmbackup-logging; fi
/usr/local/sbin/vmbackup-logging baseline || echo "WARNING: the audit baseline did not complete (the report says why)"
# The job runner's units, where the template predates them. An existing pair is
# left alone: vmbackup-agent-init has tailored it to this site.
for unit in vmbackup-jobs.service vmbackup-jobs.timer; do
    [ -f "/etc/systemd/system/$unit" ] || install -m 0644 "$unit" "/etc/systemd/system/$unit"
done
# The site's own daily sweep of its repository: the same everywhere, so always
# replaced, and enabled below once the agent is configured.
install -m 0644 vmbackup-scrub.service vmbackup-scrub.timer /etc/systemd/system/
# The repository's mount from site.yaml, not from each unit: the guard unit,
# and each repository unit requiring it. RequiresMountsFor=<path> comes out only
# where site.yaml declares a mount for the guard to check - an empty RequiresMountsFor=
# in a drop-in does not clear it (measured on systemd 252), so the line goes.
if [ -f vmbackup-repository-mount.service ] && [ -f repository-guard.conf ]; then
    install -m 0644 vmbackup-repository-mount.service /etc/systemd/system/
    if grep -Eq '^[[:space:]]+mount:[[:space:]]*"?/' /etc/vmbackup/site.yaml 2>/dev/null; then
        for unit in vmbackup-intake.service vmbackup-jobs.service vmbackup-bootcheck.service vmbackup-schedule.service; do
            [ -f "/etc/systemd/system/$unit" ] || continue
            install -d -m 0755 "/etc/systemd/system/$unit.d"
            guard=repository-guard.conf
            [ "$unit" = vmbackup-jobs.service ] && [ -f repository-guard-jobs.conf ] && guard=repository-guard-jobs.conf
            install -m 0644 "$guard" "/etc/systemd/system/$unit.d/50-repository.conf"
            sed -i '/^RequiresMountsFor=/d' "/etc/systemd/system/$unit"
        done
        echo "repository mount: from site.yaml (vmbackup-repository-mount.service)"
    else
        echo "repository mount: site.yaml declares none; the units keep their own"
    fi
fi
# The fleet's CAs, as the manager distributes them (its /etc/vmbackup/trusted-ca):
# trusted system-wide, and those it no longer lists taken out (deploy/trust-ca.sh).
# A bundle without the folder (an older builder) leaves them as they are.
[ -f trust-ca.sh ] && install -m 0755 -o root -g root trust-ca.sh /usr/local/sbin/bootfact-trust-ca
if [ -d trusted-ca ] && [ -x /usr/local/sbin/bootfact-trust-ca ]; then
    /usr/local/sbin/bootfact-trust-ca --sync trusted-ca || echo "WARNING: the fleet's CAs were not synced (above)"
fi
# The scan's installer kit, always: vmbackup-agent-init sets the scan up from it on
# an agent configured after this (every kind, not only a KVM appliance's).
if [ -f install-syscan.sh ] && [ -f vmbackup-syscan ]; then
    install -d -m 0755 /usr/local/lib/vmbackup/clamav
    install -m 0755 install-syscan.sh vmbackup-syscan /usr/local/lib/vmbackup/clamav/
    install -m 0644 vmbackup-syscan.service vmbackup-syscan.timer /usr/local/lib/vmbackup/clamav/
fi
# The weekly system scan (deploy/clamav), where the agent has it: the scanner and its
# units replaced; its settings (/etc/default/vmbackup-syscan) are the install's.
if [ -f /etc/default/vmbackup-syscan ] && [ -f vmbackup-syscan ]; then
    install -m 0755 -o root -g root vmbackup-syscan /usr/local/sbin/vmbackup-syscan
    install -m 0644 vmbackup-syscan.service vmbackup-syscan.timer /etc/systemd/system/
    SYSCAN_UPDATED=1
fi
# The chain view (the desks' nbdkit plugin): instant recovery serves a stored run to
# the KVM host as one read-only disk through it (vmbackup.instantview, TODO P30).
if [ -f vmbackup-chainview.py ]; then
    install -d -m 0755 /usr/local/lib/vmbackup
    install -m 0644 vmbackup-chainview.py /usr/local/lib/vmbackup/chainview.py
fi
# A serial getty only where the VM has the port (the file says why). One already
# looping on a missing port is restarted below, and then skipped; a getty on a
# real port is left alone, so nobody logged in on it is cut off.
if [ -f serial-getty-needs-port.conf ]; then
    install -d -m 0755 /etc/systemd/system/serial-getty@.service.d
    install -m 0644 serial-getty-needs-port.conf /etc/systemd/system/serial-getty@.service.d/bootfact-needs-port.conf
fi
systemctl daemon-reload
for unit in $(systemctl list-units 'serial-getty@*' --all --plain --no-legend 2>/dev/null | awk '{print $1}'); do
    port=${unit#serial-getty@}; port=${port%.service}
    stty -F "/dev/$port" >/dev/null 2>&1 || systemctl restart "$unit" >/dev/null 2>&1 || true
done
find "$PKG" -name '*.pyc' -delete

# Only what every agent can import: the engine needs pyVmomi, which only a
# vmware agent has, so it is checked only where pyVmomi is installed.
# The other agents' modules are imported where this bundle carries them.
"$PY" - <<'PY' && echo "modules ok"
import importlib, os, sys
sys.path.insert(0, "/opt/vmbackup")
for name in ("sitejobs", "inventory", "vmwarecapture", "windowspc", "windowscapture"):
    if name in ("sitejobs", "inventory") or os.path.exists(f"vmbackup/{name}.py"):
        importlib.import_module(f"vmbackup.{name}")
PY
if "$PY" -c "import pyVmomi" 2>/dev/null; then
    "$PY" -c "import sys; sys.path.insert(0, '/opt/vmbackup'); import vmbackup.engine" && echo "engine ok"
fi
"$PY" -m py_compile "$BIN/vmbackup-site-intake.py" "$BIN/vmbackup-site-jobs.py" && echo "scripts ok"
if [ -f "$SCHEDULE" ]; then "$PY" -m py_compile "$SCHEDULE" && echo "schedule script ok"; fi
if [ -f "$BOOTCHECK" ]; then "$PY" -m py_compile "$BOOTCHECK" && echo "boot check script ok"; fi

if [ "$CONFIGURED" = 0 ]; then
    echo "not configured yet: run vmbackup-agent-init (nothing was started)"
    exit 0
fi
systemctl start vmbackup-jobs.timer vmbackup-intake.timer
[ "${SYSCAN_UPDATED:-0}" = 1 ] && systemctl restart vmbackup-syscan.timer
systemctl enable --now vmbackup-scrub.timer >/dev/null 2>&1 && echo "scrub timer: $(systemctl show -p NextElapseUSecRealtime --value vmbackup-scrub.timer)"
systemctl start vmbackup-intake.service
"$PY" -c "import json; c = json.load(open('/var/lib/vmbackup/report.json'))['capabilities']; print('job_kinds:', c.get('job_kinds')); print('capture_blocked_by:', c.get('capture_blocked_by') or '(nothing)')"
"$PY" -c "import json; i = json.load(open('/var/lib/vmbackup/report.json')).get('inventory') or {}; print('inventory:', i.get('count'), 'VM(s)', ('- ' + i['error']) if i.get('error') else '')"
echo "To undo: cp -a $BACKUP/vmbackup/. $PKG/ && cp -a $BACKUP/bin/. $BIN/"
