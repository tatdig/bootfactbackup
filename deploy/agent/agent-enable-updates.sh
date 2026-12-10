#!/bin/bash
# Put this agent on the signed update channel (Hardening 4b): run as root on the
# agent, by enable-signed-updates.sh from the manager, or by a KVM release's agent
# at its first boot (deploy/kvm/agent-firstboot.sh), which has the keys already.
#
#   agent-enable-updates.sh ACCOUNT UPDATE_PUB SIGNING_PUB FROM STAGE
#
# ACCOUNT receives the update key, forced to vmbackup-agent-update-forced and
# accepted from FROM only (the manager's addresses); SIGNING_PUB is pinned as the
# only signer whose bundles are applied; STAGE holds the two scripts (from
# deploy/docker), installed and then removed. Running it again changes nothing.
set -euo pipefail
ACCOUNT=$1 UPDATE_PUB=$2 SIGNING_PUB=$3 FROM=$4 STAGE=$5
getent passwd "$ACCOUNT" >/dev/null || { echo "no account $ACCOUNT"; exit 1; }
install -m 0755 -o root -g root "$STAGE/vmbackup-agent-update-forced" /usr/local/bin/vmbackup-agent-update-forced
install -m 0755 -o root -g root "$STAGE/vmbackup-agent-update-apply" /usr/local/sbin/vmbackup-agent-update-apply
rm -rf "$STAGE"
install -d -m 0755 /etc/vmbackup /var/lib/vmbackup
install -d -m 0750 -o "$ACCOUNT" -g "$ACCOUNT" /var/lib/vmbackup/updates
printf 'bootfact-update namespaces="bootfact-update" %s\n' "$SIGNING_PUB" > /etc/vmbackup/update-allowed-signers.new
chown root:root /etc/vmbackup/update-allowed-signers.new
chmod 0444 /etc/vmbackup/update-allowed-signers.new
mv -f /etc/vmbackup/update-allowed-signers.new /etc/vmbackup/update-allowed-signers
SUDOERS=/etc/sudoers.d/vmbackup-agent-update
tmp=$(mktemp /etc/sudoers.d/.vmbackup-agent-update.XXXXXX)
printf '# enable-signed-updates.sh: the update key may apply a delivered bundle, nothing else.\n%s ALL=(root) NOPASSWD: /usr/local/sbin/vmbackup-agent-update-apply /var/lib/vmbackup/updates/bundle-*.tgz\n' \
  "$ACCOUNT" > "$tmp"
chmod 0440 "$tmp"
visudo -cqf "$tmp" || { rm -f "$tmp"; echo "sudoers check failed"; exit 1; }
mv -f "$tmp" "$SUDOERS"
home=$(getent passwd "$ACCOUNT" | cut -d: -f6)
keys=$home/.ssh/authorized_keys
install -d -m 0700 -o "$ACCOUNT" -g "$ACCOUNT" "$home/.ssh"
touch "$keys"
new=$(mktemp "$home/.ssh/.authorized_keys.XXXXXX")
grep -v -e 'vmbackup-update-key$' "$keys" > "$new" || true
printf 'restrict,from="%s",command="/usr/local/bin/vmbackup-agent-update-forced" %s vmbackup-update-key\n' \
  "$FROM" "$UPDATE_PUB" >> "$new"
chown "$ACCOUNT:$ACCOUNT" "$new"; chmod 0600 "$new"
mv -f "$new" "$keys"
echo "pinned $(printf '%s\n' "$SIGNING_PUB" | ssh-keygen -lf - | cut -d' ' -f2); update key on $ACCOUNT"
