#!/bin/bash
# Prepare a plain KVM host (libvirt) for its Bootfact Backup agent.
#
# The agent is a VM on this host and reaches it through libvirt alone
# (vmbackup.libvirtcapture). This makes, idempotently:
#
#   * the private agent network "bootfact": an isolated libvirt network (no
#     forwarding, no DHCP) on bridge sb-agent0, the host at 10.255.77.1, fenced so
#     that from it only SSH and the NBD ports reach the host: its own firewalld
#     zone where firewalld runs (RHEL family), else a table of its own in
#     nftables, loaded at boot by bootfact-agent-net.service (Debian, Ubuntu;
#     with ufw active, the same two ports are allowed there too);
#   * the storage pool "bootfact-nvram" over libvirt's NVRAM directory, so the
#     agent can read and write a UEFI guest's NVRAM with vol-download/vol-upload;
#   * the scratch directory libvirt's backup jobs write to;
#   * the storage pool "bootfact-restore", where restores and boot checks put
#     their disks when the host has no pool "default" (installing libvirt makes
#     none; virt-install and virt-manager do, the first time they are used);
#   * the account "bootfact", in group libvirt, whose only key can run nothing
#     but virt-ssh-helper qemu:///system, and only from the agent's address.
#
# Usage, as root on the host:
#   host-setup.sh --agent-key 'ssh-ed25519 AAAA... comment' [--agent-ip 10.255.77.2] [--add]
#   host-setup.sh --check
#
# --add keeps the keys of agents at other addresses and replaces only the line
# for --agent-ip: a second agent on a host that already has one (the KVM
# release's installer on acme-kvm, beside ACME-KVM's agent). Without it the file
# holds this one key, as before.
#
# --firewall firewalld|nftables chooses the fence; by default firewalld when it
# runs, else nftables.
#
# Measured on acme-kvm (Rocky 9.8, libvirt 11.10) 2026-10-17.
set -euo pipefail

NETWORK=bootfact
BRIDGE=sb-agent0
HOST_IP=10.255.77.1
PREFIX=24
AGENT_IP=10.255.77.2
ZONE=bootfact
NBD_PORTS=10809-10818
NVRAM_POOL=bootfact-nvram
NVRAM_DIR=/var/lib/libvirt/qemu/nvram
SCRATCH=/var/lib/libvirt/images/bootfact-scratch
RESTORE_POOL=bootfact-restore
RESTORE_DIR=/var/lib/libvirt/images/bootfact-restore
ACCOUNT=bootfact
AGENT_KEY=""
CHECK=0
ADD=0
FIREWALL=""
NFT_FILE=${SB_NFT_FILE:-/etc/bootfact/agent-network.nft}
NFT_UNIT=bootfact-agent-net.service
NFT_UNIT_FILE=${SB_NFT_UNIT_FILE:-/etc/systemd/system/$NFT_UNIT}

die() { echo "host-setup: $*" >&2; exit 1; }
# Read whole outputs before matching: under pipefail, grep -q closing the pipe
# early makes the writer's SIGPIPE look like a failure.
net_active()  { [[ $(virsh net-info "$NETWORK" 2>/dev/null) =~ Active:[[:space:]]+yes ]]; }
pool_running() { [[ $(virsh pool-info "${1:-$NVRAM_POOL}" 2>/dev/null) =~ State:[[:space:]]+running ]]; }
say() { echo "  $*"; }
# --- keys: write_keys FILE LINE ADDRESS ADD ----------------------------------
# ADD=0: the file holds LINE alone. ADD=1: every line for another from= address
# stays, the one for ADDRESS (if any) is replaced by LINE.
write_keys() {
  local file=$1 line=$2 address=$3 add=$4 kept=""
  if [[ $add -eq 1 && -f $file ]]; then
    kept=$(grep -v -F "from=\"$address\"" "$file" | sed '/^[[:space:]]*$/d' || true)
  fi
  { [[ -n $kept ]] && printf '%s\n' "$kept"; printf '%s\n' "$line"; } >"$file"
}
# --- end keys
# --- fence: nft_ruleset BRIDGE PORTS ------------------------------------------
# The nftables fence: from BRIDGE only SSH, the NBD PORTS and replies reach this
# host. Its own table, so nothing else's rules are touched; "table" then "delete
# table" makes loading it again replace it rather than add to it. A drop in any
# table is final in nftables, so this holds whatever else the host has; an accept
# here is not, which is why ufw, when active, is told about the two ports too.
nft_ruleset() {
  cat <<NFT
# Bootfact Backup: the private agent network's fence (deploy/libvirt/host-setup.sh).
# Loaded at boot by bootfact-agent-net.service; written again by host-setup.sh.
table inet bootfact
delete table inet bootfact
table inet bootfact {
  chain input {
    type filter hook input priority filter - 5; policy accept;
    iifname "$1" ct state established,related accept
    iifname "$1" tcp dport { 22, $2 } accept
    iifname "$1" counter drop
  }
}
NFT
}
nft_unit() {
  cat <<UNIT
[Unit]
Description=Bootfact Backup: the private agent network's fence (nftables)
Documentation=file:$NFT_FILE
# After the distribution's own rules, and again whenever they are reloaded:
# Debian's /etc/nftables.conf starts with "flush ruleset", which would take this
# table with it.
After=nftables.service
PartOf=nftables.service
Before=libvirtd.service virtqemud.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=$1 -f $NFT_FILE
ExecStop=$1 delete table inet bootfact

[Install]
WantedBy=multi-user.target
UNIT
}
# --- end fence

while [[ $# -gt 0 ]]; do
  case "$1" in
    --agent-key) AGENT_KEY="$2"; shift 2 ;;
    --agent-ip) AGENT_IP="$2"; shift 2 ;;
    --check) CHECK=1; shift ;;
    --add) ADD=1; shift ;;
    --firewall) FIREWALL="$2"; shift 2 ;;
    -h|--help) sed -n '2,34p' "$0"; exit 0 ;;
    *) die "unknown argument $1" ;;
  esac
done
[[ $(id -u) -eq 0 ]] || die "run as root"
command -v virsh >/dev/null || die "libvirt is not installed (dnf install qemu-kvm libvirt; apt install libvirt-daemon-system)"
HELPER=""
for candidate in /usr/bin/virt-ssh-helper /usr/libexec/virt-ssh-helper /usr/lib/libvirt/virt-ssh-helper; do
  [[ -x $candidate ]] && { HELPER=$candidate; break; }
done
[[ -n $HELPER ]] || die "virt-ssh-helper is missing (libvirt 6.0+ ships it; Debian/Ubuntu: libvirt-clients)"
if [[ -z $FIREWALL ]]; then
  if systemctl is-active --quiet firewalld 2>/dev/null; then FIREWALL=firewalld; else FIREWALL=nftables; fi
fi
case $FIREWALL in
  firewalld) command -v firewall-cmd >/dev/null || die "--firewall firewalld, but firewall-cmd is missing" ;;
  nftables) NFT=$(command -v nft) || die "nftables is missing (apt install nftables)" ;;
  *) die "--firewall must be firewalld or nftables" ;;
esac
ufw_active() { command -v ufw >/dev/null && [[ $(ufw status 2>/dev/null) == *"Status: active"* ]]; }
relabel() { if command -v restorecon >/dev/null; then restorecon -R "$@"; fi; }

check() {
  local bad=0
  ok() { printf '  %-4s %s\n' "$1" "$2"; [[ $1 == ok ]] || bad=$((bad + 1)); }
  net_active && ok ok "network $NETWORK active" || ok FAIL "network $NETWORK not active"
  [[ $(virsh net-dumpxml "$NETWORK" 2>/dev/null) == *"<forward"* ]] && ok FAIL "network $NETWORK forwards (must be isolated)" || ok ok "network $NETWORK isolated"
  [[ $(ip -4 -br addr show "$BRIDGE" 2>/dev/null) == *"$HOST_IP/"* ]] && ok ok "$BRIDGE has $HOST_IP" || ok FAIL "$BRIDGE has no $HOST_IP"
  if [[ $FIREWALL == firewalld ]]; then
    [[ $(firewall-cmd --get-zone-of-interface="$BRIDGE" 2>/dev/null) == "$ZONE" ]] && ok ok "$BRIDGE in zone $ZONE" || ok FAIL "$BRIDGE not in zone $ZONE"
    firewall-cmd -q --zone="$ZONE" --query-port="$NBD_PORTS/tcp" 2>/dev/null && ok ok "zone $ZONE lets in NBD $NBD_PORTS" || ok FAIL "zone $ZONE does not let in NBD"
  else
    local table
    table=$("$NFT" list table inet bootfact 2>/dev/null || true)
    [[ $table == *"iifname \"$BRIDGE\" tcp dport { 22, $NBD_PORTS } accept"* && $table == *"iifname \"$BRIDGE\" counter"*"drop"* ]] \
      && ok ok "nftables fences $BRIDGE: SSH and NBD $NBD_PORTS only" || ok FAIL "nftables table inet bootfact is missing or not the fence"
    [[ $(systemctl is-enabled "$NFT_UNIT" 2>/dev/null) == enabled ]] && ok ok "$NFT_UNIT loads it at boot" || ok FAIL "$NFT_UNIT is not enabled: the fence is gone after a reboot"
    if ufw_active; then
      [[ $(ufw status 2>/dev/null) == *"$NBD_PORTS"*"on $BRIDGE"* || $(ufw status 2>/dev/null) == *"${NBD_PORTS/-/:}/tcp on $BRIDGE"* ]] \
        && ok ok "ufw lets in NBD on $BRIDGE" || ok FAIL "ufw is active and does not let in NBD on $BRIDGE"
    fi
  fi
  pool_running && ok ok "pool $NVRAM_POOL running" || ok FAIL "pool $NVRAM_POOL not running"
  # Restores and boot checks need a pool for their disks: "default" where the host
  # has one, else this one (vmbackup.libvirtrestore.choose_pool). With neither,
  # every boot check failed (acme-kvm, Debian 13, 2026-11-16).
  pool_running "$RESTORE_POOL" && ok ok "pool $RESTORE_POOL running (restores and boot checks)" \
    || ok FAIL "pool $RESTORE_POOL not running: restores and boot checks have nowhere for their disks"
  # Its SELinux type where there is SELinux; a host without it (Debian, Ubuntu) has
  # no label, and stat said "failed to get security context" (2026-11-14). stat
  # fails there, so "|| label=": under set -e and pipefail the bare assignment
  # stopped host-setup.sh.
  local label
  label=$(stat -c %C "$SCRATCH" 2>/dev/null | cut -d: -f3) || label=
  if [[ ! -d $SCRATCH ]]; then
    ok FAIL "no scratch $SCRATCH"
  elif [[ -z $(find "$SCRATCH" -maxdepth 0 -perm -0001) ]]; then
    ok FAIL "scratch $SCRATCH is closed to QEMU: chmod 0711 it (or run host-setup.sh again)"
  else
    ok ok "scratch $SCRATCH${label:+ ($label)}"
  fi
  [[ " $(id -nG "$ACCOUNT" 2>/dev/null) " == *" libvirt "* ]] && ok ok "account $ACCOUNT in group libvirt" || ok FAIL "account $ACCOUNT missing or not in libvirt"
  local keyfile="/home/$ACCOUNT/.ssh/authorized_keys" total restricted
  # grep -c prints 0 and exits 1 on no match: take its count, not its status.
  total=$(grep -c -v -E '^[[:space:]]*(#|$)' "$keyfile" 2>/dev/null || true); total=${total:-0}
  restricted=$(grep -c "command=\"$HELPER qemu:///system\",restrict,from=" "$keyfile" 2>/dev/null || true)
  restricted=${restricted:-0}
  if [[ $total -gt 0 && $total -eq $restricted ]]; then
    ok ok "$ACCOUNT's $total key(s) run only virt-ssh-helper, each from one address"
  else
    ok FAIL "$ACCOUNT has $total key(s), $restricted of them restricted"
  fi
  echo "  $bad problem(s)"
  return "$bad"
}

if [[ $CHECK -eq 1 ]]; then check; exit $?; fi
[[ -n $AGENT_KEY ]] || die "--agent-key is required (the agent's public key)"
[[ $AGENT_KEY =~ ^(ssh-ed25519|ecdsa-sha2-nistp256|ssh-rsa)\ [A-Za-z0-9+/=]+( .*)?$ ]] || die "--agent-key is not an OpenSSH public key"

if [[ $FIREWALL == firewalld ]]; then
  echo "== firewalld zone $ZONE"
  if [[ " $(firewall-cmd --permanent --get-zones) " != *" $ZONE "* ]]; then
    firewall-cmd -q --permanent --new-zone="$ZONE"
  fi
  firewall-cmd -q --permanent --zone="$ZONE" --set-target=default
  firewall-cmd -q --permanent --zone="$ZONE" --add-service=ssh
  firewall-cmd -q --permanent --zone="$ZONE" --add-port="$NBD_PORTS/tcp"
  firewall-cmd -q --reload
  say "ssh and $NBD_PORTS/tcp, nothing else"
else
  echo "== nftables table inet bootfact"
  install -d -m 0755 "$(dirname "$NFT_FILE")"
  nft_ruleset "$BRIDGE" "$NBD_PORTS" >"$NFT_FILE.new"
  "$NFT" -c -f "$NFT_FILE.new" || die "nft refused the fence (above); nothing was changed"
  mv -f "$NFT_FILE.new" "$NFT_FILE"; chmod 0644 "$NFT_FILE"
  nft_unit "$NFT" >"$NFT_UNIT_FILE"; chmod 0644 "$NFT_UNIT_FILE"
  systemctl daemon-reload
  systemctl enable -q "$NFT_UNIT"
  systemctl restart "$NFT_UNIT"
  say "from $BRIDGE: ssh and $NBD_PORTS/tcp, nothing else ($NFT_FILE, loaded at boot by $NFT_UNIT)"
  if ufw_active; then
    ufw allow in on "$BRIDGE" proto tcp to any port 22 >/dev/null
    ufw allow in on "$BRIDGE" proto tcp to any port "${NBD_PORTS/-/:}" >/dev/null
    say "ufw is active: ssh and ${NBD_PORTS/-/:}/tcp allowed in on $BRIDGE as well"
  fi
fi

echo "== network $NETWORK"
# libvirt puts the bridge in a firewalld zone only when told, and refuses to start
# a network whose zone it cannot set: with nftables there is none to name.
ZONE_ATTR=""
[[ $FIREWALL == firewalld ]] && ZONE_ATTR=" zone='$ZONE'"
if ! virsh net-info "$NETWORK" >/dev/null 2>&1; then
  xml=$(mktemp)
  cat >"$xml" <<XML
<network>
  <name>$NETWORK</name>
  <bridge name='$BRIDGE' stp='off'$ZONE_ATTR/>
  <ip address='$HOST_IP' prefix='$PREFIX'/>
</network>
XML
  virsh -q net-define "$xml"; rm -f "$xml"
  say "defined (isolated: no forward, no DHCP)"
elif [[ $FIREWALL == firewalld && $(virsh net-dumpxml --inactive "$NETWORK") != *"zone='$ZONE'"* ]]; then
  # An earlier hand-made definition without the zone: put the zone on it.
  xml=$(mktemp)
  virsh net-dumpxml --inactive "$NETWORK" | sed "s|<bridge name='$BRIDGE'\([^/]*\)/>|<bridge name='$BRIDGE'\1 zone='$ZONE'/>|" >"$xml"
  grep -q "zone='$ZONE'" "$xml" || die "could not add the zone to $NETWORK's bridge"
  if net_active; then virsh -q net-destroy "$NETWORK"; fi
  virsh -q net-define "$xml"; rm -f "$xml"
  say "zone $ZONE set on the existing definition"
fi
virsh -q net-autostart "$NETWORK"
net_active || virsh -q net-start "$NETWORK"
say "$BRIDGE $HOST_IP/$PREFIX"

echo "== pools $NVRAM_POOL and $RESTORE_POOL, and scratch"
mkdir -p "$NVRAM_DIR" "$SCRATCH" "$RESTORE_DIR"
# QEMU opens its backup scratch files here by name, as qemu (or libvirt-qemu on
# Debian): installed under a umask of 0077 the folder was 0700, and every backup
# was refused (acme-kvm, 2026-11-15). Traversable, not listable.
chmod 0711 "$SCRATCH"
relabel "$SCRATCH"
if ! virsh pool-info "$NVRAM_POOL" >/dev/null 2>&1; then
  virsh -q pool-define-as "$NVRAM_POOL" dir --target "$NVRAM_DIR"
fi
virsh -q pool-autostart "$NVRAM_POOL"
pool_running || virsh -q pool-start "$NVRAM_POOL"
chmod 0711 "$RESTORE_DIR"
relabel "$RESTORE_DIR"
if ! virsh pool-info "$RESTORE_POOL" >/dev/null 2>&1; then
  virsh -q pool-define-as "$RESTORE_POOL" dir --target "$RESTORE_DIR"
fi
virsh -q pool-autostart "$RESTORE_POOL"
pool_running "$RESTORE_POOL" || virsh -q pool-start "$RESTORE_POOL"
say "$NVRAM_POOL on $NVRAM_DIR; $RESTORE_POOL on $RESTORE_DIR; scratch $SCRATCH"

echo "== account $ACCOUNT"
if ! id "$ACCOUNT" >/dev/null 2>&1; then
  useradd --system --create-home --shell /bin/bash --comment "Bootfact Backup agent (libvirt only)" "$ACCOUNT"
fi
usermod -aG libvirt "$ACCOUNT"
passwd -l "$ACCOUNT" >/dev/null
home=$(getent passwd "$ACCOUNT" | cut -d: -f6)
install -d -m 0700 -o "$ACCOUNT" -g "$ACCOUNT" "$home/.ssh"
keys="$home/.ssh/authorized_keys"
line="command=\"$HELPER qemu:///system\",restrict,from=\"$AGENT_IP\" $AGENT_KEY"
[[ -f $keys ]] && cp -a "$keys" "$keys.bak-$(date -u +%Y%m%dT%H%M%SZ)"
write_keys "$keys" "$line" "$AGENT_IP" "$ADD"
chown "$ACCOUNT:$ACCOUNT" "$keys"; chmod 0600 "$keys"
relabel "$home/.ssh"
say "$(grep -c . "$keys") key(s); this one from $AGENT_IP only, runs only $HELPER qemu:///system"

echo "== check"
check
