#!/bin/bash
# Bootfact Backup for KVM: install it on the libvirt host it will back up.
#
#   bootfact-kvm-install.sh --plan --bundle FILE    check this host and say what an
#                                                    install would do; changes nothing
#   bootfact-kvm-install.sh --bundle FILE           install
#   bootfact-kvm-install.sh --remove
#   bootfact-kvm-install.sh --reset-admin-password
#                                                    a new password for the web
#                                                    interface's account 'admin',
#                                                    shown once (a lost password)
#   bootfact-kvm-install.sh --update --bundle FILE [--plan]
#                                                    update the manager, the agent
#                                                    (and the desk) to this release,
#                                                    and this host's own setup;
#                                                    with --plan, only check it
#   bootfact-kvm-install.sh --restore-manager --bundle FILE --manager-backup-share
#                            SERVER:/EXPORT --manager-backup-recipient CERT
#                            --manager-backup-key KEY
#                                                    make the manager again from its
#                                                    own backup, when its VM is lost
#                                                    and the agent is not
#   bootfact-kvm-install.sh --support [--keep-names] [--days N] [--bundle FILE]
#                                                    gather this host's side for
#                                                    support into a folder to read
#   bootfact-kvm-install.sh --support-package FOLDER [--no-seal]
#                                                    pack the folder you read, sealed
#                                                    so only Bootfact support opens it
#   bootfact-kvm-install.sh --support-read REPLY [--key FILE]
#                                                    show support's reply in your own names
#                                                    (the key --support wrote; default: the newest here)
#
# Options for the install (or, for a longer list, the same in a file):
#   --config FILE        read the options below from FILE, one "key: value" a line
#                        (deploy/kvm/install.conf.example); an option given on the
#                        command line wins over the file
#   --bundle FILE        the release bundle (bootfact-0.2.2.tgz); a release
#                        is signed, and the install shows the key that signed it
#   --unsigned           install a bundle that is not signed (a development build)
#   --bridge NAME        put both VMs' first network card on this LAN bridge, so
#                        the web interface is reachable from the LAN; without it,
#                        libvirt's NAT network "default" (reachable from this host)
#   --address CIDR       with --bridge: the manager's fixed LAN address, such as
#                        192.0.2.50/24 (this or --manager-reserved is required:
#                        the web interface, monitoring and agents reach it there)
#   --manager-reserved IP, --manager-mac MAC
#                        with --bridge, instead of --address: the manager's address
#                        reserved on the LAN's DHCP server for MAC, as the agent's
#   --agent-address CIDR with --bridge: the agent's fixed LAN address, the same way
#   --agent-reserved IP  with --bridge, instead of --agent-address: the agent takes
#                        its address from the LAN's DHCP server, which has IP
#                        reserved for it; its first boot stops if the lease differs
#   --agent-mac MAC      with --agent-reserved: the agent's MAC address, the one the
#                        reservation is made for (52:54:00:xx:xx:xx is libvirt's)
#   --gateway IP         the LAN's gateway, for --address and --agent-address
#   --dns IP[,IP]        the LAN's DNS servers for them (default: the gateway)
#   --backup-share SERVER:/EXPORT
#                        the NFS export the agent keeps the backups on (required):
#                        read-write for the agent's address, root not squashed.
#                        No backup is kept on this host: every VM has a fixed size,
#                        and the backups grow on the NAS (docs/kvm/INSTALL.md)
#   --site NAME          the site's name in the web interface (default KVM-<host>)
#   --timezone ZONE      the VMs' time zone (default this host's)
#   --admin-key FILE     an SSH public key for the account 'bootfact-admin' on
#                        both VMs (sudo), for troubleshooting; none by default
#   --ca-file FILE       your organisation's CA certificate(s) (PEM), trusted on
#                        every VM it makes (deploy/trust-ca.sh), and kept on the
#                        manager (/etc/vmbackup/trusted-ca) so updates keep them
#   --desk              also make the Operator Desktop, bootfact-desk (Ubuntu
#                        24.04, a desktop over RDP): single files out of any
#                        backup, malware scans of backups, offsite fetches. It
#                        mounts SERVER:/EXPORT/vmbackup read-only, which the NAS
#                        exports to its address alone: needs --bridge and
#                        --desk-address or --desk-reserved
#   --desk-address CIDR  with --desk: the desk's fixed LAN address
#   --desk-reserved IP, --desk-mac MAC
#                        with --desk, instead of --desk-address: its address
#                        reserved on the LAN's DHCP server for MAC, as the agent's
#   --desk-scratch GIB   the desk's scratch disk, for files copied out (thin;
#                        default 50)
#   --manager-backup-share SERVER:/EXPORT
#                        an NFS export off this host where the manager backs
#                        itself up daily (its settings, accounts and history);
#                        goes with --manager-backup-recipient
#   --manager-backup-recipient FILE
#                        a certificate (PEM) the backup's accounts and secrets
#                        are encrypted to; its private key stays with you, off
#                        this host (docs/kvm/INSTALL.md, "Protect the manager")
#   --manager-backup-key FILE
#                        with --restore-manager: that certificate's private key.
#                        Read here and sent to the new manager over this host's
#                        key, which opens the backup with it in memory; never
#                        written to its disk or to this host's
#
# The install makes two VMs from cloud images - bootfact-manager (Rocky 9: the
# web interface, schedules, alarms) and bootfact-agent (Ubuntu 24.04: backups,
# restores, boot checks; the backups on --backup-share) - and the host-side pieces the
# agent needs (the project's design notes, phase 1). Run --plan first, as root, and read
# every line.
#
# Exit status: 0 done (or, with --plan, nothing would stop an install); 1 a check
# or a step failed; 2 a usage error.
set -uo pipefail

# What the appliance needs. Minimums are conservative: proved on libvirt 11.10
# and QEMU 10.1 (acme-kvm, Rocky 9.8), libvirt 11.3 and QEMU 10.0 (acme-kvm, Debian 13); pull-mode backup jobs with checkpoints are
# usable from libvirt 8.0 / QEMU 6.2 (Debian 12: 9.0 / 7.2, Ubuntu 24.04:
# 10.0 / 8.2), older is refused rather than guessed at.
MIN_LIBVIRT=8.0.0
MIN_QEMU=6.2.0
MANAGER_NAME=bootfact-manager
AGENT_NAME=bootfact-agent
MANAGER_MEMORY_MIB=2560   # 1 GiB of it for the weekly ClamAV scan of its own system (2026-11-02)
AGENT_MEMORY_MIB=2048
APPLIANCE_MEMORY_MIB=$((MANAGER_MEMORY_MIB + AGENT_MEMORY_MIB))
APPLIANCE_DISK_GIB=40   # two 20 GiB system disks; the backup disk grows as used
# The Operator Desktop (--desk; the project's design notes, step 6c): a desktop, libguestfs's
# own small VM to open a backup's disks, and ClamAV (about 1.5 GiB while it scans).
DESK_NAME=bootfact-desk
DESK_MEMORY_MIB=4096
DESK_SYSTEM_GIB=30
DESK_USER=desk   # not "operator": Ubuntu has a group of that name, and useradd refuses it
ROCKY_IMAGE_URL=${SB_ROCKY_IMAGE_URL:-https://dl.rockylinux.org/pub/rocky/9/images/x86_64/Rocky-9-GenericCloud-Base.latest.x86_64.qcow2}
UBUNTU_IMAGE_URL=${SB_UBUNTU_IMAGE_URL:-https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img}

# Overridable for tests: where the host's facts are read from.
OS_RELEASE=${SB_OS_RELEASE:-/etc/os-release}
CPUINFO=${SB_CPUINFO:-/proc/cpuinfo}
MEMINFO=${SB_MEMINFO:-/proc/meminfo}
KVM_DEVICE=${SB_KVM_DEVICE:-/dev/kvm}
IMAGES_DIR=${SB_IMAGES_DIR:-/var/lib/libvirt/images}
UID_NOW=${SB_UID:-$(id -u)}

PLAN=0
REMOVE=0
BUNDLE=""
BRIDGE=""
MANAGER_ADDRESS=""
MANAGER_RESERVED=""
MANAGER_MAC=""
AGENT_ADDRESS=""
AGENT_RESERVED=""
AGENT_MAC=""
LAN_GATEWAY=""
LAN_DNS=""
BACKUP_SHARE=""
DESK_ADDRESS=""
DESK_RESERVED=""
DESK_MAC=""
SITE_NAME=""
TIMEZONE=""
ADMIN_KEY=""
CA_FILE=""
DESK=0
DESK_SCRATCH_GIB=50
MANAGER_BACKUP_SHARE=""
MANAGER_BACKUP_RECIPIENT=""
SUPPORT=0
SUPPORT_PACKAGE=""
SUPPORT_READ=""
SUPPORT_KEY=""
KEEP_NAMES=0
NO_SEAL=0
UNSIGNED=0
SUPPORT_DAYS=3
RESET_ADMIN=0
UPDATE=0
RESTORE_MANAGER=0
MANAGER_BACKUP_KEY=""
FAILS=0
WARNS=0

# The options, from the header: line 2 up to (not including) its closing paragraph.
usage() { sed -n '2,/^# The install makes/p' "$0" | sed '$d'; }
line() {   # line STATUS TEXT
  printf '  %-5s %s\n' "$1" "$2"
  case "$1" in FAIL) FAILS=$((FAILS + 1)) ;; WARN) WARNS=$((WARNS + 1)) ;; esac
}
info() { printf '        %s\n' "$*"; }
# version_ge A B: A >= B, comparing dotted numbers.
version_ge() { [[ "$(printf '%s\n%s\n' "$2" "$1" | sort -V | head -1)" == "$2" ]]; }
# An IPv4 address as a number, or nothing (and status 1) if it is not one.
ipv4_number() {
  local IFS=. a b c d
  [[ $1 =~ ^[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}$ ]] || return 1
  read -r a b c d <<< "$1"
  (( a <= 255 && b <= 255 && c <= 255 && d <= 255 )) || return 1
  echo $(( (a << 24) | (b << 16) | (c << 8) | d ))
}
# Why ADDRESS/PREFIX cannot be a VM's fixed LAN address with GATEWAY, or nothing.
static_problem() {   # static_problem OPTION CIDR GATEWAY
  local option=$1 ip=${2%/*} prefix=${2##*/} gateway=$3 n g mask
  [[ $2 == */* && $prefix =~ ^[0-9]+$ ]] && (( prefix >= 8 && prefix <= 30 )) \
    || { echo "$option takes an address with its prefix, such as 192.0.2.50/24 (prefix 8 to 30)"; return; }
  n=$(ipv4_number "$ip") || { echo "$option: $ip is not an IPv4 address"; return; }
  mask=$(( (0xFFFFFFFF << (32 - prefix)) & 0xFFFFFFFF ))
  (( (n & ~mask & 0xFFFFFFFF) != 0 && (n & ~mask & 0xFFFFFFFF) != (~mask & 0xFFFFFFFF) )) \
    || { echo "$option: $2 is its network's own or broadcast address"; return; }
  [[ $ip != "$SB_PREFIX".* ]] || { echo "$option: $SB_PREFIX.0/24 is the VMs' private network, not the LAN"; return; }
  g=$(ipv4_number "$gateway") || return 0
  (( (n & mask) == (g & mask) )) || echo "$option: the gateway $gateway is not on $2's network"
}
# --- the install itself ---------------------------------------------------------
WORK_ROOT=${SB_WORK_ROOT:-/var/lib/bootfact-install}
# libvirt's own log directory: under SELinux QEMU may write a serial console file
# there and nowhere else (2026-10-22, acme-kvm: /var/log/bootfact was refused).
CONSOLE_DIR=${SB_CONSOLE_DIR:-/var/log/libvirt/qemu}
# Each run's own output, and the consoles of a removed install.
LOG_DIR=${SB_LOG_DIR:-$WORK_ROOT/logs}
CACHE_DIR="$IMAGES_DIR/bootfact-cache"
SB_NET=bootfact
SB_PREFIX=10.255.77
SB_ACCOUNT_KEYS=/home/bootfact/.ssh/authorized_keys
# The host's way into the manager for what only the host's owner may ask
# (--reset-admin-password): a key forced to deploy/kvm/manager-host-command.sh on the
# manager's account 'bootfact-host', and the manager's pinned host key. Root-only,
# kept for as long as the install is.
HOST_COMMAND_DIR=$WORK_ROOT/host-command
HOST_COMMAND_USER=bootfact-host

step() { echo; echo "== $*"; }
die_install() { echo "bootfact-kvm-install: $*" >&2; exit 1; }

# A MAC address in libvirt's own range, random in the last three octets.
new_mac() { printf '52:54:00:%02x:%02x:%02x\n' $((RANDOM % 256)) $((RANDOM % 256)) $((RANDOM % 256)); }

# A password the person types once: 20 characters, no look-alikes.
# tr reads a fixed amount, not /dev/urandom through head: where SIGPIPE is ignored
# (run from a systemd unit, 2026-11-14) tr said "write error: Broken pipe" when
# head stopped reading. 4096 bytes keep about 900 of these characters.
new_password() {
  local chars
  chars=$(LC_ALL=C tr -dc 'abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789' < <(head -c 4096 /dev/urandom))
  printf '%s' "${chars:0:20}"
}

# The first address on the private network that no agent key names and nothing answers.
free_address() {   # free_address START [TAKEN...]
  local n=$1 ip; shift
  while (( n < 250 )); do
    ip="$SB_PREFIX.$n"
    if [[ " $* " != *" $ip "* ]] \
       && ! grep -q "from=\"$ip\"" "$SB_ACCOUNT_KEYS" 2>/dev/null \
       && ! ping -c1 -W1 "$ip" >/dev/null 2>&1; then
      echo "$ip"; return 0
    fi
    n=$((n + 1))
  done
  return 1
}

# fetch URL SUMS-URL FILE: download into the cache once, checked against the
# publisher's checksum list every time.
fetch_image() {
  local url=$1 sums_url=$2 target=$3 name expected
  name=$(basename "$url")
  if [[ ! -s $target ]]; then
    echo "  downloading $name"
    curl -fL --retry 3 -o "$target.part" "$url" || die_install "could not download $url"
    mv "$target.part" "$target"
  fi
  expected=$(curl -fsL --retry 3 "$sums_url" | grep -E "[ (*]$name\)?( |$)" | grep -oE '[0-9a-f]{64}' | head -1)
  [[ -n $expected ]] || die_install "no checksum for $name in $sums_url"
  if [[ $(sha256sum "$target" | cut -d' ' -f1) != "$expected" ]]; then
    rm -f "$target"
    die_install "$name does not match its published checksum (deleted; run again to download it anew)"
  fi
  echo "  $name: checksum ok"
}

# The best OS name this host's osinfo database knows, from a list; generic if none.
pick_osinfo() {
  local known name
  known=$(osinfo-query os -f short-id 2>/dev/null)
  for name in "$@"; do
    grep -qx "[[:space:]]*${name}[[:space:]]*" <<< "$known" && { echo "$name"; return; }
  done
  echo generic
}

make_seed() {   # make_seed DIR ISO
  local maker
  for maker in xorriso genisoimage mkisofs; do command -v "$maker" >/dev/null 2>&1 && break; done
  if [[ $maker == xorriso ]]; then
    xorriso -as mkisofs -quiet -V cidata -J -r -o "$2" "$1" 2>/dev/null || die_install "could not make $2"
  else
    "$maker" -quiet -V cidata -J -r -o "$2" "$1" || die_install "could not make $2"
  fi
  chmod 0600 "$2"
}

# The first boot, the same in both VMs: copy the seed disk (root-only), unpack
# the bundle, run this VM's script. cloud-init runs it once.
# Its whole output also goes to the serial console, marked "bootfact-log|", so the
# host's console log - which --support reads - holds it even when the VM never comes
# up. Lines that may carry a secret stay in the VM's own log only (the web
# installer prints the admin password it made); tee -p keeps the file written if the
# console stops taking lines.
runcmd_block() {   # runcmd_block SCRIPT
  cat <<YAML
runcmd:
  - [bash, -c, "install -d -m 0700 /var/lib/bootfact-seed && mkdir -p /mnt/seed && mount -o ro /dev/disk/by-label/cidata /mnt/seed && cp -a /mnt/seed/. /var/lib/bootfact-seed/ && umount /mnt/seed && chmod -R go-rwx /var/lib/bootfact-seed"]
  - [bash, -c, "mkdir -p /root && tar xzf /var/lib/bootfact-seed/bundle.tgz -C /root"]
  - [bash, -c, "bash /root/bootfact/deploy/kvm/$1 2>&1 | tee -p /var/log/bootfact-firstboot.log | grep --line-buffered -aviE 'password|passwd|token|secret|private key' | sed -u 's/^/bootfact-log| /' > /dev/ttyS0"]
YAML
}

# --admin-key's keys, one YAML list item each, single-quoted: the file was pasted
# as it was, so a second key landed at column 0 and a comment like "Admin: me" made
# a mapping - cloud-init refused the whole user-data and the install waited it out.
admin_keys() {   # admin_keys INDENT
  local line q="'"
  while IFS= read -r line || [[ -n $line ]]; do
    [[ $line =~ ^[[:space:]]*(#|$) ]] && continue
    printf "%s- '%s'\n" "$1" "${line//$q/$q$q}"
  done < "$ADMIN_KEY"
}

admin_users_block() {
  [[ -n $ADMIN_KEY ]] || { echo "users: [default]"; return; }
  cat <<YAML
users:
  - default
  - name: bootfact-admin
    sudo: "ALL=(ALL) NOPASSWD:ALL"
    shell: /bin/bash
    lock_passwd: true
    ssh_authorized_keys:
$(admin_keys "      ")
YAML
}

# The manager's accounts: the image's default, bootfact-admin with --admin-key, and
# bootfact-host, whose one key (the host's, from the host's private address) runs
# nothing but the host's command (deploy/kvm/manager-host-command.sh).
manager_users_block() {   # manager_users_block HOST_COMMAND_PUB HOST_IP
  echo "users:"
  echo "  - default"
  if [[ -n $ADMIN_KEY ]]; then
    echo "  - name: bootfact-admin"
    echo "    sudo: \"ALL=(ALL) NOPASSWD:ALL\""
    echo "    shell: /bin/bash"
    echo "    lock_passwd: true"
    echo "    ssh_authorized_keys:"
    admin_keys "      "
  fi
  echo "  - name: $HOST_COMMAND_USER"
  echo "    gecos: Bootfact host commands"
  echo "    shell: /bin/bash"
  echo "    lock_passwd: true"
  echo "    ssh_authorized_keys:"
  echo "      - 'restrict,from=\"$2\",command=\"/usr/local/sbin/bootfact-host-command\" $(cut -d' ' -f1,2 "$1") bootfact host commands'"
}

# The desk's packages: the list every Operator Desktop is built from
# (deploy/restore-workstation/user-data.template), with the QEMU guest agent in
# place of Hyper-V's guest services; Samba comes with computer recovery, where
# install-desk.sh finds it in the tree.
desk_packages() {   # desk_packages TEMPLATE
  awk '/^packages:/ {on=1; next} on && /^[^ #]/ {exit} on && /^  - / {print $2}' "$1" \
    | grep -vx -e linux-cloud-tools-virtual -e linux-tools-virtual -e samba
  echo qemu-guest-agent
}

# The desk's cloud-config: its account (a password for RDP, no sudo: the desk's own
# sudoers names the programs it may run as root), its packages and desktop session.
desk_user_data() {   # desk_user_data TEMPLATE TZ PASSWORD_HASH HOST_KEY HOST_PUB
  echo "#cloud-config"
  echo "hostname: $DESK_NAME"
  echo "timezone: $2"
  echo "ssh_pwauth: false"
  echo "users:"
  echo "  - default"
  echo "  - name: $DESK_USER"
  echo "    gecos: Bootfact Operator Desktop"
  echo "    shell: /bin/bash"
  echo "    lock_passwd: false"
  echo "    passwd: \"$3\""
  if [[ -n $ADMIN_KEY ]]; then
    echo "  - name: bootfact-admin"
    echo "    sudo: \"ALL=(ALL) NOPASSWD:ALL\""
    echo "    shell: /bin/bash"
    echo "    lock_passwd: true"
    echo "    ssh_authorized_keys:"
    admin_keys "      "
  fi
  echo "ssh_keys:"
  echo "  ed25519_private: |"; sed 's/^/    /' "$4"
  echo "  ed25519_public: $(cat "$5")"
  echo "package_update: true"
  echo "package_upgrade: true"
  echo "packages:"
  desk_packages "$1" | sed 's/^/  - /'
  echo "write_files:"
  echo "  - path: /etc/skel/.xsession"
  echo "    permissions: \"0644\""
  echo "    content: |"
  echo "      startxfce4"
  runcmd_block desk-firstboot.sh
}

network_block() {   # network_block MAC1 MAC2 PRIVATE_IP [LAN_CIDR GATEWAY DNS,...]
  local lan="    dhcp4: true"
  # A fixed LAN address (--address, --agent-address), or the LAN's DHCP server's.
  [[ -n ${4:-} ]] && lan="    dhcp4: false
    addresses: [$4]
    routes: [{to: 0.0.0.0/0, via: $5}]
    nameservers: {addresses: [${6//,/, }]}"
  cat <<YAML
version: 2
ethernets:
  lan:
    match: {macaddress: "$1"}
$lan
  private:
    match: {macaddress: "$2"}
    dhcp4: false
    addresses: [$3/24]
YAML
}

# A VM's LAN address: libvirt's lease (the NAT network), the guest agent, the host's
# neighbour table, then the VM's own console, where cloud-init prints each card's
# address beside its MAC at every boot. On a --bridge with DHCP only the console is
# sure to know: on a Debian 13 host (2026-11-14) the host had never talked to the
# new manager over the LAN, and the done screen gave no address.
lan_address() {   # lan_address NAME
  local name=$1 address mac console="$CONSOLE_DIR/$1-console.log"
  address=$(virsh domifaddr "$name" --source lease 2>/dev/null | awk '/ipv4/ && $4 !~ /^10\.255\.77\./ {split($4,a,"/"); print a[1]; exit}')
  [[ -n $address ]] || address=$(virsh domifaddr "$name" --source agent 2>/dev/null | awk '/ipv4/ && $4 !~ /^(127|10\.255\.77)\./ {split($4,a,"/"); print a[1]; exit}')
  [[ -n $address ]] || address=$(virsh domifaddr "$name" --source arp 2>/dev/null | awk '/ipv4/ && $4 !~ /^(127|10\.255\.77)\./ {split($4,a,"/"); print a[1]; exit}')
  if [[ -z $address && -r $console ]]; then
    mac=$(virsh domiflist "$name" 2>/dev/null | awk -v net="$SB_NET" 'NR > 2 && $3 != net && $5 ~ /:/ {print $5; exit}')
    [[ -n $mac ]] && address=$(tr -d '\r' < "$console" | grep -a 'ci-info: |' | grep -aiF "| $mac |" \
      | awk -F'|' '$3 ~ /True/ && $4 ~ /^ *[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+ *$/ {gsub(/ /, "", $4); a = $4} END {print a}')
  fi
  printf '%s' "$address"
}

# Wait for one VM's last line on its serial console: READY, or FAILED with why.
# A console still empty after 5 minutes is said once: the VM's own system never
# started (on a Debian 13 host, 2026-11-14, the manager hung before its bootloader
# printed a line, and the install waited 45 silent minutes).
wait_for() {   # wait_for NAME LOG READY-WORD FAILED-WORD MINUTES
  local name=$1 log=$2 ready=$3 failed=$4 minutes=$5 seen=0 deadline line quiet
  deadline=$((SECONDS + minutes * 60))
  quiet=$((SECONDS + 300))
  while (( SECONDS < deadline )); do
    if (( quiet && SECONDS >= quiet )); then
      [[ -s $log ]] || echo "  $name: nothing on its console in 5 minutes: its system may not have started (virsh console $name)"
      quiet=0
    fi
    if [[ -f $log ]]; then
      while IFS= read -r line; do
        case "$line" in
          *"BOOTFACT "*:*) echo "  $name: ${line#*: }" ;;
        esac
      done < <(tail -n +$((seen + 1)) "$log" | tr -d '\r' | grep -a 'BOOTFACT')
      seen=$(wc -l < "$log")
      grep -aq "$ready" "$log" && return 0
      if grep -aq "$failed" "$log"; then
        echo "  $name: $(grep -a "$failed" "$log" | tail -1 | tr -d '\r')"
        return 1
      fi
    fi
    sleep 10
  done
  echo "  $name: no word in $minutes minutes (its console: $log; or: virsh console $name)"
  return 1
}

install_now() {
  local work stamp bundle_dir host_ip agent_ip manager_ip site tz password
  local agent_mac1 agent_mac2 manager_mac1 manager_mac2 lan rocky ubuntu
  local desk_ip="" desk_mac1 desk_mac2 desk_password=""
  stamp=$(date -u +%Y%m%dT%H%M%SZ)
  work="$WORK_ROOT/$stamp"
  install -d -m 0700 "$WORK_ROOT" "$work" || die_install "can't make $work"
  install -d -m 0750 "$CACHE_DIR"
  site=${SITE_NAME:-KVM-$(hostname -s | tr '[:lower:]' '[:upper:]')}
  tz=${TIMEZONE:-$(timedatectl show -p Timezone --value 2>/dev/null || echo UTC)}

  step "the bundle"
  tar xzf "$BUNDLE" -C "$work" || die_install "can't unpack $BUNDLE"
  bundle_dir="$work/bootfact"
  # shellcheck source=/dev/null
  . "$bundle_dir/deploy/source.sh" || die_install "the bundle has no deploy/source.sh: it is not a release bundle"
  release_sums "$bundle_dir" strict || die_install "the bundle's checksums do not match: download it again"
  signed=0
  said=$(release_signature "$bundle_dir" "$bundle_dir/deploy/release-signers") || signed=$?
  case $signed in
    0) echo "  ${said:-signed}"
       echo "  compare that key with the one on https://www.bootfact.org/: if it differs, stop here (--remove)" ;;
    2) [[ $UNSIGNED -eq 1 ]] || die_install "the bundle is not signed: a development build (add --unsigned to install it anyway)"
       echo "  NOT SIGNED: a development build (--unsigned); later releases are taken unsigned too" ;;
    *) die_install "the bundle's signature does not match its files: download it again" ;;
  esac
  cp "$BUNDLE" "$work/bundle.tgz"
  echo "  $(sed -n "s/^COMMIT = '\(.......\).*/\1/p" "$bundle_dir/backend/vmbackup/_build.py") checked"

  step "the cloud images"
  rocky="$CACHE_DIR/$(basename "$ROCKY_IMAGE_URL")"
  ubuntu="$CACHE_DIR/$(basename "$UBUNTU_IMAGE_URL")"
  fetch_image "$ROCKY_IMAGE_URL" "$(dirname "$ROCKY_IMAGE_URL")/CHECKSUM" "$rocky"
  fetch_image "$UBUNTU_IMAGE_URL" "$(dirname "$UBUNTU_IMAGE_URL")/SHA256SUMS" "$ubuntu"

  step "addresses on the private network '$SB_NET'"
  host_ip="$SB_PREFIX.1"
  agent_ip=$(free_address 2) || die_install "no free address on $SB_PREFIX.0/24"
  manager_ip=$(free_address 2 "$agent_ip") || die_install "no free address on $SB_PREFIX.0/24"
  if [[ $DESK -eq 1 ]]; then
    desk_ip=$(free_address 2 "$agent_ip" "$manager_ip") || die_install "no free address on $SB_PREFIX.0/24"
  fi
  echo "  host $host_ip, agent $agent_ip, manager $manager_ip${desk_ip:+, desk $desk_ip}"
  # Written now, not at the end: --remove needs the agent's address to take its
  # key back off the host even when an install stopped half-way.
  printf 'AGENT_IP=%q\nMANAGER_IP=%q\nSTAMP=%q\nBACKUP_SHARE=%q\nMANAGER_BACKUP_SHARE=%q\n' \
    "$agent_ip" "$manager_ip" "$stamp" "$BACKUP_SHARE" "$MANAGER_BACKUP_SHARE" > "$WORK_ROOT/installed.env"

  step "keys and the first administrator's password"
  (umask 077
   ssh-keygen -q -t ed25519 -N "" -C "bootfact agent $site to its KVM host" -f "$work/libvirt.key"
   ssh-keygen -q -t ed25519 -N "" -C "bootfact manager report fetch" -f "$work/fetch.key"
   ssh-keygen -q -t ed25519 -N "" -C "bootfact manager dispatch" -f "$work/dispatch.key"
   ssh-keygen -q -t ed25519 -N "" -C "bootfact manager journals" -f "$work/journals.key"
   # Updates (deploy/update-agents.sh): the key that hands the agent a bundle, and
   # the key that signs it - the agent applies only what the manager signed.
   ssh-keygen -q -t ed25519 -N "" -C "bootfact manager agent updates" -f "$work/update.key"
   ssh-keygen -q -t ed25519 -N "" -C "bootfact manager update signing" -f "$work/update-signing.key"
   ssh-keygen -q -t ed25519 -N "" -C "root@bootfact-agent" -f "$work/agent-host"
   # The host's own way in (--reset-admin-password), and the manager's host key it pins.
   ssh-keygen -q -t ed25519 -N "" -C "bootfact host commands" -f "$work/host-command.key"
   ssh-keygen -q -t ed25519 -N "" -C "root@$MANAGER_NAME" -f "$work/manager-host"
   new_password > "$work/admin.password"
   if [[ $DESK -eq 1 ]]; then
     # The manager's key for the desk's operator tunnel keys, the desk's own host key
     # (pinned on the manager), and the desktop's password, shown once.
     ssh-keygen -q -t ed25519 -N "" -C "bootfact manager desk access" -f "$work/desk-access.key"
     ssh-keygen -q -t ed25519 -N "" -C "root@$DESK_NAME" -f "$work/desk-host"
     new_password > "$work/desk.password"
   fi)
  password=$(cat "$work/admin.password")
  [[ ${#password} -eq 20 ]] || die_install "could not make a password"
  echo "  made (they stay in $work, root-only, until the VMs have them)"

  step "this host: the private network, the firewall zone, the account 'bootfact'"
  bash "$bundle_dir/deploy/libvirt/host-setup.sh" --agent-key "$(cat "$work/libvirt.key.pub")" \
    --agent-ip "$agent_ip" --add --firewall "$FIREWALL" || die_install "host-setup.sh failed: its output is above"

  step "the VMs' disks"
  agent_mac1=${AGENT_MAC:-$(new_mac)}; agent_mac2=$(new_mac); manager_mac1=${MANAGER_MAC:-$(new_mac)}; manager_mac2=$(new_mac)
  qemu-img convert -O qcow2 "$ubuntu" "$IMAGES_DIR/$AGENT_NAME.qcow2" && qemu-img resize -q "$IMAGES_DIR/$AGENT_NAME.qcow2" 20G \
    || die_install "could not make $AGENT_NAME's system disk"
  qemu-img convert -O qcow2 "$rocky" "$IMAGES_DIR/$MANAGER_NAME.qcow2" && qemu-img resize -q "$IMAGES_DIR/$MANAGER_NAME.qcow2" 20G \
    || die_install "could not make $MANAGER_NAME's system disk"
  echo "  $IMAGES_DIR/$AGENT_NAME.qcow2, $MANAGER_NAME.qcow2 (the backups go to $BACKUP_SHARE)"
  if [[ $DESK -eq 1 ]]; then
    desk_mac1=${DESK_MAC:-$(new_mac)}; desk_mac2=$(new_mac)
    qemu-img convert -O qcow2 "$ubuntu" "$IMAGES_DIR/$DESK_NAME.qcow2" && qemu-img resize -q "$IMAGES_DIR/$DESK_NAME.qcow2" "${DESK_SYSTEM_GIB}G" \
      || die_install "could not make $DESK_NAME's system disk"
    qemu-img create -q -f qcow2 "$IMAGES_DIR/$DESK_NAME-scratch.qcow2" "${DESK_SCRATCH_GIB}G" \
      || die_install "could not make the desk's scratch disk"
    echo "  $IMAGES_DIR/$DESK_NAME.qcow2, $DESK_NAME-scratch.qcow2 (${DESK_SCRATCH_GIB} GiB, thin)"
  fi

  step "the first-boot seed disks"
  mkdir -p "$work/agent-seed" "$work/manager-seed"
  printf 'SITE=%q\nHOST_IP=%q\nAGENT_IP=%q\nMANAGER_IP=%q\nREPO_MOUNT=/srv/bootfact\nBACKUP_SHARE=%q\nTIMEZONE=%q\nDESK_IP=%q\nDESK_NAME=%q\nDESK_USER=%q\nDESK_SCRATCH_GIB=%q\nAGENT_LAN_IP=%q\nDESK_LAN_IP=%q\n' \
    "$site" "$host_ip" "$agent_ip" "$manager_ip" "$BACKUP_SHARE" "$tz" "$desk_ip" "$DESK_NAME" "$DESK_USER" "$DESK_SCRATCH_GIB" \
    "${AGENT_ADDRESS:+${AGENT_ADDRESS%/*}}${AGENT_RESERVED}" "${DESK_ADDRESS:+${DESK_ADDRESS%/*}}${DESK_RESERVED}" \
    > "$work/agent-seed/bootfact.env"
  cp "$work/agent-seed/bootfact.env" "$work/manager-seed/bootfact.env"
  cp "$work/bundle.tgz" "$work/agent-seed/"; cp "$work/bundle.tgz" "$work/manager-seed/"
  cp "$work/libvirt.key" "$work/libvirt.key.pub" "$work/agent-seed/"
  cut -d' ' -f1,2 /etc/ssh/ssh_host_ed25519_key.pub > "$work/agent-seed/host.pub"
  cp "$work/fetch.key.pub" "$work/agent-seed/fetch.pub"; cp "$work/dispatch.key.pub" "$work/agent-seed/dispatch.pub"
  cp "$work/journals.key.pub" "$work/agent-seed/journals.pub"
  cp "$work/update.key.pub" "$work/agent-seed/update.pub"; cp "$work/update-signing.key.pub" "$work/agent-seed/update-signing.pub"
  cp "$work/fetch.key" "$work/dispatch.key" "$work/journals.key" "$work/admin.password" "$work/manager-seed/"
  cp "$work/update.key" "$work/update.key.pub" "$work/update-signing.key" "$work/update-signing.key.pub" "$work/manager-seed/"
  cp "$work/agent-host.pub" "$work/manager-seed/agent-host.pub"
  if [[ $DESK -eq 1 ]]; then
    mkdir -p "$work/desk-seed"
    cp "$work/agent-seed/bootfact.env" "$work/bundle.tgz" "$work/desk-seed/"
    cp "$work/fetch.key.pub" "$work/desk-seed/fetch.pub"; cp "$work/desk-access.key.pub" "$work/desk-seed/desk-access.pub"
    cp "$work/update.key.pub" "$work/desk-seed/update.pub"; cp "$work/update-signing.key.pub" "$work/desk-seed/update-signing.pub"
    cp "$work/desk-access.key" "$work/desk-access.key.pub" "$work/desk-host.pub" "$work/manager-seed/"
    printf 'instance-id: %s-%s\nlocal-hostname: %s\n' "$DESK_NAME" "$stamp" "$DESK_NAME" > "$work/desk-seed/meta-data"
    network_block "$desk_mac1" "$desk_mac2" "$desk_ip" ${DESK_ADDRESS:+"$DESK_ADDRESS" "$LAN_GATEWAY" "$LAN_DNS"} \
      > "$work/desk-seed/network-config"
    desk_user_data "$bundle_dir/deploy/restore-workstation/user-data.template" "$tz" \
      "$(openssl passwd -6 -stdin < "$work/desk.password")" "$work/desk-host" "$work/desk-host.pub" \
      > "$work/desk-seed/user-data"
  fi
  # The manager's own backup (--manager-backup-*): the share and the certificate, to
  # the manager alone.
  if [[ -n $MANAGER_BACKUP_SHARE ]]; then
    printf 'MANAGER_BACKUP_SHARE=%q\n' "$MANAGER_BACKUP_SHARE" > "$work/manager-seed/manager-backup.env"
    install -m 0644 "$MANAGER_BACKUP_RECIPIENT" "$work/manager-seed/manager-backup-recipient.pem"
  fi
  # The organisation's CAs (--ca-file), into every VM's seed: each first boot trusts them.
  if [[ -n "$CA_FILE" ]]; then
    for seed in "$work/agent-seed" "$work/manager-seed" "$work/desk-seed"; do
      [[ -d "$seed" ]] && install -m 0644 "$CA_FILE" "$seed/trusted-ca.pem"
    done
  fi
  printf 'instance-id: %s-%s\nlocal-hostname: %s\n' "$AGENT_NAME" "$stamp" "$AGENT_NAME" > "$work/agent-seed/meta-data"
  printf 'instance-id: %s-%s\nlocal-hostname: %s\n' "$MANAGER_NAME" "$stamp" "$MANAGER_NAME" > "$work/manager-seed/meta-data"
  network_block "$agent_mac1" "$agent_mac2" "$agent_ip" ${AGENT_ADDRESS:+"$AGENT_ADDRESS" "$LAN_GATEWAY" "$LAN_DNS"} \
    > "$work/agent-seed/network-config"
  network_block "$manager_mac1" "$manager_mac2" "$manager_ip" ${MANAGER_ADDRESS:+"$MANAGER_ADDRESS" "$LAN_GATEWAY" "$LAN_DNS"} \
    > "$work/manager-seed/network-config"
  printf 'MANAGER_LAN_IP=%q\n' "${MANAGER_ADDRESS:+${MANAGER_ADDRESS%/*}}${MANAGER_RESERVED}" >> "$work/manager-seed/bootfact.env"
  { echo "#cloud-config"
    echo "hostname: $AGENT_NAME"
    echo "timezone: $tz"
    echo "ssh_pwauth: false"
    admin_users_block
    echo "ssh_keys:"
    echo "  ed25519_private: |"; sed 's/^/    /' "$work/agent-host"
    echo "  ed25519_public: $(cat "$work/agent-host.pub")"
    runcmd_block agent-firstboot.sh
  } > "$work/agent-seed/user-data"
  { echo "#cloud-config"
    echo "hostname: $MANAGER_NAME"
    echo "timezone: $tz"
    echo "ssh_pwauth: false"
    manager_users_block "$work/host-command.key.pub" "$host_ip"
    echo "ssh_keys:"
    echo "  ed25519_private: |"; sed 's/^/    /' "$work/manager-host"
    echo "  ed25519_public: $(cat "$work/manager-host.pub")"
    runcmd_block manager-firstboot.sh
  } > "$work/manager-seed/user-data"
  make_seed "$work/agent-seed" "$IMAGES_DIR/$AGENT_NAME-seed.iso"
  make_seed "$work/manager-seed" "$IMAGES_DIR/$MANAGER_NAME-seed.iso"
  [[ $DESK -eq 1 ]] && make_seed "$work/desk-seed" "$IMAGES_DIR/$DESK_NAME-seed.iso"
  echo "  the seed disks (root-only); the private keys are on them until first boot copies them in"

  step "the VMs"
  if [[ -n $BRIDGE ]]; then lan="bridge=$BRIDGE"; else lan="network=default"; fi
  # QEMU makes the console files itself, with the label SELinux wants; an old one goes.
  rm -f "$CONSOLE_DIR/$AGENT_NAME-console.log" "$CONSOLE_DIR/$MANAGER_NAME-console.log" "$CONSOLE_DIR/$DESK_NAME-console.log"
  # --quiet: errors only. Without it virt-install adds its progress lines and warns that
  # the agent's 2048 MiB is under its Ubuntu default, which is a choice, not a problem.
  virt-install --quiet --import --name "$AGENT_NAME" --memory "$AGENT_MEMORY_MIB" --vcpus 2 \
    --osinfo "$(pick_osinfo ubuntu24.04 ubuntu22.04 linux2024 linux2022)" \
    --disk "path=$IMAGES_DIR/$AGENT_NAME.qcow2,bus=virtio" \
    --disk "path=$IMAGES_DIR/$AGENT_NAME-seed.iso,device=cdrom" \
    --network "$lan,model=virtio,mac=$agent_mac1" --network "network=$SB_NET,model=virtio,mac=$agent_mac2" \
    --graphics none --serial "file,path=$CONSOLE_DIR/$AGENT_NAME-console.log" --noautoconsole \
    || die_install "virt-install could not create $AGENT_NAME: fix what it says above, then run --remove and install again"
  # --video vga: no screen to connect to, but a video card. Without one, Debian's
  # SeaBIOS leaves Rocky 9's GRUB nothing to write to and it hangs before a line is
  # printed (a Debian 13 host, 2026-11-14; Rocky's own SeaBIOS copes, and Ubuntu's
  # GRUB, on the agent and the desk, boots either way).
  virt-install --quiet --import --name "$MANAGER_NAME" --memory "$MANAGER_MEMORY_MIB" --vcpus 2 \
    --osinfo "$(pick_osinfo rocky9 rhel9-unknown rhel9.6 linux2024 linux2022)" \
    --disk "path=$IMAGES_DIR/$MANAGER_NAME.qcow2,bus=virtio" \
    --disk "path=$IMAGES_DIR/$MANAGER_NAME-seed.iso,device=cdrom" \
    --network "$lan,model=virtio,mac=$manager_mac1" --network "network=$SB_NET,model=virtio,mac=$manager_mac2" \
    --graphics none --video vga --serial "file,path=$CONSOLE_DIR/$MANAGER_NAME-console.log" --noautoconsole \
    || die_install "virt-install could not create $MANAGER_NAME: fix what it says above, then run --remove and install again"
  virsh autostart "$AGENT_NAME" >/dev/null; virsh autostart "$MANAGER_NAME" >/dev/null
  if [[ $DESK -eq 1 ]]; then
    virt-install --quiet --import --name "$DESK_NAME" --memory "$DESK_MEMORY_MIB" --vcpus 2 --cpu host-passthrough \
      --osinfo "$(pick_osinfo ubuntu24.04 ubuntu22.04 linux2024 linux2022)" \
      --disk "path=$IMAGES_DIR/$DESK_NAME.qcow2,bus=virtio" \
      --disk "path=$IMAGES_DIR/$DESK_NAME-scratch.qcow2,bus=virtio" \
      --disk "path=$IMAGES_DIR/$DESK_NAME-seed.iso,device=cdrom" \
      --network "$lan,model=virtio,mac=$desk_mac1" --network "network=$SB_NET,model=virtio,mac=$desk_mac2" \
      --graphics none --serial "file,path=$CONSOLE_DIR/$DESK_NAME-console.log" --noautoconsole \
      || die_install "virt-install could not create $DESK_NAME: fix what it says above, then run --remove and install again"
    virsh autostart "$DESK_NAME" >/dev/null
  fi
  echo "  started; they install themselves now (their consoles: $CONSOLE_DIR/)"

  step "first boot (10-20 minutes; each line is a step inside a VM)"
  wait_for "$AGENT_NAME" "$CONSOLE_DIR/$AGENT_NAME-console.log" BOOTFACT-AGENT-READY BOOTFACT-AGENT-FAILED 30 \
    || die_install "$AGENT_NAME did not finish: read its log with 'virsh console $AGENT_NAME' (/var/log/bootfact-firstboot.log inside); collect what support needs with --support, then --remove and try again"
  wait_for "$MANAGER_NAME" "$CONSOLE_DIR/$MANAGER_NAME-console.log" BOOTFACT-READY BOOTFACT-FAILED 45 \
    || die_install "$MANAGER_NAME did not finish: read its log with 'virsh console $MANAGER_NAME' (/var/log/bootfact-firstboot.log inside); collect what support needs with --support, then --remove and try again"
  if [[ $DESK -eq 1 ]]; then
    wait_for "$DESK_NAME" "$CONSOLE_DIR/$DESK_NAME-console.log" BOOTFACT-DESK-READY BOOTFACT-DESK-FAILED 45 \
      || die_install "$DESK_NAME did not finish: read its log with 'virsh console $DESK_NAME' (/var/log/bootfact-firstboot.log inside); collect what support needs with --support, then --remove and try again"
    desk_password=$(cat "$work/desk.password")
  fi

  step "done"
  local address
  address=${MANAGER_ADDRESS%/*}${MANAGER_RESERVED}
  [[ -n $address ]] || address=$(lan_address "$MANAGER_NAME")
  # Worked out before the here-document: bash refuses an apostrophe inside a
  # ${...:-word} there ("bad substitution"), which cost the first walk-through its
  # password - the text failed after the password's last copy was shredded.
  local shown_address=${address:-ADDRESS} nat_note=""
  [[ -n $address ]] || shown_address="<the manager's address: virsh domifaddr $MANAGER_NAME>"
  if [[ -z $BRIDGE ]]; then
    nat_note="The manager is on libvirt's NAT network: from another machine, use
    ssh -L 8443:${address:-ADDRESS}:443 root@$(hostname -f)   then open https://localhost:8443/"
  fi
  # The password goes to the screen alone: this run's log (for --support) must not hold it.
  local screen=1
  [[ -n ${INSTALL_LOG:-} ]] && { screen=3; echo "  (the address and the password are on the screen only, not in this log)"; sleep 1; }
  cat >&"$screen" <<TEXT

  Bootfact Backup is running on this host.

    Web interface   https://$shown_address/
    Sign in as      admin
    Password        $password

  This password is shown once and is not kept anywhere: write it down now.
  The browser warns about the certificate: it is the manager's own (see the guide).
  $nat_note

  Next: in the web interface, open Schedules and choose which VMs to back up.
TEXT
  if [[ $DESK -eq 1 ]]; then
    local desk_address
    desk_address=$(lan_address "$DESK_NAME")
    [[ -n $desk_address ]] || desk_address="<the desk's address: virsh domifaddr $DESK_NAME>"
    cat >&"$screen" <<TEXT

  The Operator Desktop (single files, malware scans, offsite copies) is reached
  through an operator's tunnel key, never directly: in the web interface, Agents,
  "Operator access to the restore desks", issue a key for whoever needs the desk.
  It gives them the key and a launcher (connect-$DESK_NAME.bat) that opens the
  tunnel to the desk ($desk_address) and Remote Desktop through it.

    Sign in as      $DESK_USER
    Password        $desk_password

  Shown once, like the one above. It reboots once into its updated system first.
TEXT
  fi
  # The host's own way into the manager stays, root-only: --reset-admin-password.
  install -d -m 0700 "$HOST_COMMAND_DIR"
  install -m 0600 "$work/host-command.key" "$HOST_COMMAND_DIR/host-command.key"
  echo "$manager_ip $(cut -d' ' -f1,2 "$work/manager-host.pub")" > "$HOST_COMMAND_DIR/known_hosts"
  # Only now, with the password on the screen: the private keys are inside the
  # VMs, and this host keeps only what --remove and --reset-admin-password need.
  shred -u "$work/libvirt.key" "$work/fetch.key" "$work/dispatch.key" "$work/journals.key" "$work/agent-host" \
    "$work/update.key" "$work/update-signing.key" \
    "$work/admin.password" "$work"/agent-seed/*.key "$work"/manager-seed/*.key "$work/manager-seed/admin.password" \
    "$work/desk-access.key" "$work/desk-host" "$work/desk.password" \
    "$work/host-command.key" "$work/manager-host" 2>/dev/null
  rm -rf "$work/bootfact" "$work/agent-seed" "$work/manager-seed" "$work/desk-seed"
  eject_seed "$AGENT_NAME"; eject_seed "$MANAGER_NAME"
  [[ $DESK -eq 1 ]] && eject_seed "$DESK_NAME"
  shred -u "$IMAGES_DIR/$AGENT_NAME-seed.iso" "$IMAGES_DIR/$MANAGER_NAME-seed.iso" "$IMAGES_DIR/$DESK_NAME-seed.iso" 2>/dev/null
  exit 0
}

# The seed CD comes out of a VM, running and as defined: libvirt refuses to start a
# VM whose CD's file is gone, so a seed shredded but left in the definition stopped
# both VMs autostarting on the walk-through host's first reboot (2026-10-26).
eject_seed() {   # eject_seed VM
  local target
  target=$(virsh domblklist "$1" --details 2>/dev/null | awk '$2 == "cdrom" {print $3; exit}')
  [[ -n $target ]] || return 0
  virsh change-media "$1" "$target" --eject --live --config --force >/dev/null 2>&1 \
    || echo "  WARN: could not take the seed disk out of $1; before the host reboots, run: virsh change-media $1 $target --eject --config --force"
  return 0
}

remove_install() {
  [[ $UID_NOW -eq 0 ]] || { echo "--remove must run as root." >&2; exit 1; }
  local vm agent_ip=""
  [[ -f $WORK_ROOT/installed.env ]] && agent_ip=$(sed -n 's/^AGENT_IP=//p' "$WORK_ROOT/installed.env")
  for vm in "$DESK_NAME" "$MANAGER_NAME" "$AGENT_NAME"; do
    if virsh dominfo "$vm" >/dev/null 2>&1; then
      virsh destroy "$vm" >/dev/null 2>&1
      virsh undefine "$vm" --nvram >/dev/null 2>&1 || virsh undefine "$vm" >/dev/null 2>&1
      echo "  removed the VM $vm"
    fi
  done
  rm -f "$IMAGES_DIR/$MANAGER_NAME.qcow2" "$IMAGES_DIR/$AGENT_NAME.qcow2" \
        "$IMAGES_DIR/$MANAGER_NAME-seed.iso" "$IMAGES_DIR/$AGENT_NAME-seed.iso" \
        "$IMAGES_DIR/$DESK_NAME.qcow2" "$IMAGES_DIR/$DESK_NAME-scratch.qcow2" "$IMAGES_DIR/$DESK_NAME-seed.iso"
  # The backups are on the share (--backup-share) and stay there. A backup disk an
  # earlier release made on this host is never deleted here: it may be their only copy.
  local share=""
  [[ -f $WORK_ROOT/installed.env ]] && share=$(sed -n 's/^BACKUP_SHARE=//p' "$WORK_ROOT/installed.env")
  [[ -n $share ]] && echo "  the backups stay on $share"
  # The manager's own backups stay too, and a new install there is refused as another
  # installation's (found on the 0.2.0 test install, 2026-11-23): said, with the way on.
  share=""
  [[ -f $WORK_ROOT/installed.env ]] && share=$(sed -n 's/^MANAGER_BACKUP_SHARE=//p' "$WORK_ROOT/installed.env")
  if [[ -n $share ]]; then
    echo "  the manager's own backups stay on $share: a new install there needs it empty,"
    echo "  or --restore-manager brings this manager back from them"
  fi
  if [[ -f $IMAGES_DIR/$AGENT_NAME-backups.qcow2 ]]; then
    echo "  left an earlier release's backup disk, $IMAGES_DIR/$AGENT_NAME-backups.qcow2: delete it yourself once"
    echo "  its backups are not needed (or copied to a share)"
  fi
  if [[ -n $agent_ip && -f $SB_ACCOUNT_KEYS ]]; then
    grep -v -F "from=\"$agent_ip\"" "$SB_ACCOUNT_KEYS" > "$SB_ACCOUNT_KEYS.new" || true
    cat "$SB_ACCOUNT_KEYS.new" > "$SB_ACCOUNT_KEYS"; rm -f "$SB_ACCOUNT_KEYS.new"
    echo "  removed the agent's key ($agent_ip) from the account 'bootfact'; other agents' keys stay"
  fi
  if [[ -d $HOST_COMMAND_DIR ]]; then
    shred -u "$HOST_COMMAND_DIR/host-command.key" 2>/dev/null
    rm -rf "$HOST_COMMAND_DIR"
    echo "  removed this host's key into the manager"
  fi
  # The consoles are what a failed install left to diagnose it with: kept for --support.
  local kept log
  kept="$LOG_DIR/removed-$(date -u +%Y%m%dT%H%M%SZ)"
  for log in "$CONSOLE_DIR/$AGENT_NAME-console.log" "$CONSOLE_DIR/$MANAGER_NAME-console.log" \
             "$CONSOLE_DIR/$DESK_NAME-console.log" "$WORK_ROOT/installed.env"; do
    [[ -f $log ]] || continue
    install -d -m 0700 "$kept" && mv "$log" "$kept/" || rm -f "$log"
  done
  [[ -d $kept ]] && echo "  kept the consoles of what was removed in $kept (--support includes them)"
  # An install that stopped half-way leaves its work directory, with private keys.
  local dir
  for dir in "$WORK_ROOT"/*/; do
    [[ -d $dir ]] || continue
    [[ ${dir%/} == "${LOG_DIR%/}" ]] && continue   # the logs stay, for --support
    find "$dir" -type f -exec shred -u {} + 2>/dev/null
    rm -rf "$dir"
    echo "  removed the install's work files ($(basename "$dir"))"
  done
  echo "  the network 'bootfact', its firewall zone and the account stay (another agent may use them)"
  exit 0
}

# The host's way into the manager (HOST_COMMAND_DIR): checked before it is used.
# Sets HC_MANAGER_IP, HC_KEY and HC_KNOWN.
host_command_ready() {   # host_command_ready OPTION OTHERWISE
  [[ $UID_NOW -eq 0 ]] || { echo "$1 must run as root." >&2; exit 1; }
  HC_MANAGER_IP="" HC_KEY="$HOST_COMMAND_DIR/host-command.key" HC_KNOWN="$HOST_COMMAND_DIR/known_hosts"
  [[ -f $WORK_ROOT/installed.env ]] && HC_MANAGER_IP=$(sed -n 's/^MANAGER_IP=//p' "$WORK_ROOT/installed.env")
  if [[ -z $HC_MANAGER_IP || ! -f $HC_KEY || ! -f $HC_KNOWN ]]; then
    die_install "this host has no key into $MANAGER_NAME: the install was made before $1
  (2026-11-12) or is not finished. $2"
  fi
  virsh domstate "$MANAGER_NAME" 2>/dev/null | grep -qx running \
    || die_install "$MANAGER_NAME is not running: start it (virsh start $MANAGER_NAME), wait a minute, and run this again"
}

# host_command REQUEST: ask the manager, with this host's key and its pinned host key;
# standard input goes to the manager.
host_command() {
  ssh -T -i "$HC_KEY" -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes \
    -o UserKnownHostsFile="$HC_KNOWN" -o ConnectTimeout=20 -o ServerAliveInterval=30 \
    "$HOST_COMMAND_USER@$HC_MANAGER_IP" "$1"
}

# --update: the release bundle goes to the manager, which checks it with the release
# it has (its pinned key) before anything in it runs, upgrades itself, updates the
# agent (and the desk) over the signed channel, and keeps the new release; --plan
# stops after the check. What the manager says is shown, and kept for --support.
# The firewall host-setup.sh fences the agent's network with, as the checks choose it.
firewall_kind() {
  if systemctl is-active --quiet firewalld 2>/dev/null; then echo firewalld
  elif command -v nft >/dev/null 2>&1; then echo nftables
  fi
}

# --update, this host's half. The manager and the agent are updated by the manager;
# the host's own layer (the agent network, its fence, the account 'bootfact', the
# scratch folder) only by host-setup.sh, which an update never ran: a fix there
# reached new installs only (the scratch folder, 2026-11-15). So the host checks the
# bundle too, with the release it installed - the bundle it kept and the keys that
# release trusts, as the manager checks it with its own - before anything in it runs
# here, and after the manager's update runs the new host-setup.sh with the
# install's own settings. The kept bundle then becomes the new one, so the next
# update is checked with the keys this release trusts (a key change, as on the
# manager).
host_update_check() {   # host_update_check DIR: unpacks $BUNDLE checked into DIR/new
  local dir=$1 stamp kept signed=0 said
  stamp=$(sed -n 's/^STAMP=//p' "$WORK_ROOT/installed.env" 2>/dev/null)
  kept="$WORK_ROOT/$stamp/bundle.tgz"
  [[ -n $stamp && -r $kept ]] \
    || die_install "this host kept no record of its install ($WORK_ROOT/installed.env and the bundle it installed from): it cannot check the update"
  mkdir -p "$dir/old" "$dir/new"
  tar xzf "$kept" -C "$dir/old" bootfact/deploy/source.sh bootfact/deploy/release-signers \
    || die_install "the bundle this host installed from ($kept) cannot be read"
  tar xzf "$BUNDLE" -C "$dir/new" || die_install "can't unpack $BUNDLE"
  # shellcheck source=/dev/null
  . "$dir/old/bootfact/deploy/source.sh" || die_install "the installed release has no deploy/source.sh"
  release_sums "$dir/new/bootfact" strict || die_install "REFUSED on this host: the bundle's files do not match its checksums: download it again"
  said=$(release_signature "$dir/new/bootfact" "$dir/old/bootfact/deploy/release-signers") || signed=$?
  case $signed in
    0) echo "  this host: ${said:-signed}, by a key the installed release trusts" ;;
    2) [[ $UNSIGNED -eq 1 ]] || die_install "REFUSED on this host: the bundle is not signed (a development build takes --unsigned)"
       echo "  this host: NOT SIGNED, a development build (--unsigned)" ;;
    *) die_install "REFUSED on this host: the bundle is not signed by a key the installed release trusts" ;;
  esac
}

host_update_setup() {   # host_update_setup DIR: the new host-setup.sh, the install's settings
  local dir=$1 stamp agent_ip key
  stamp=$(sed -n 's/^STAMP=//p' "$WORK_ROOT/installed.env")
  agent_ip=$(sed -n 's/^AGENT_IP=//p' "$WORK_ROOT/installed.env")
  key="$WORK_ROOT/$stamp/libvirt.key.pub"
  [[ -n $agent_ip && -r $key ]] || { echo "  this host kept no agent address or key: its setup is left as it is"; return 1; }
  bash "$dir/new/bootfact/deploy/libvirt/host-setup.sh" --agent-key "$(cat "$key")" \
    --agent-ip "$agent_ip" --add --firewall "$(firewall_kind)" || return 1
  cp "$WORK_ROOT/$stamp/bundle.tgz" "$WORK_ROOT/$stamp/bundle-previous.tgz"
  install -m 0600 "$BUNDLE" "$WORK_ROOT/$stamp/bundle.tgz.new" && mv -f "$WORK_ROOT/$stamp/bundle.tgz.new" "$WORK_ROOT/$stamp/bundle.tgz"
}

update_now() {
  host_command_ready "--update" "With --admin-key at the install, update as root on the manager
  (docs/kvm/INSTALL.md, 'Update it'); without it, --remove and a new install keep the backups."
  [[ -n $BUNDLE && -r $BUNDLE ]] || usage_error "--update needs --bundle FILE (the new release's bootfact-0.2.2.tgz)"
  local request=update log status
  [[ $PLAN -eq 1 ]] && request=update-check
  [[ $UNSIGNED -eq 1 ]] && request+=" --unsigned"
  install -d -m 0700 "$LOG_DIR" 2>/dev/null
  log="$LOG_DIR/update-$(date -u +%Y%m%dT%H%M%SZ).log"
  checked=$(mktemp -d "$WORK_ROOT/update.XXXXXX") || die_install "can't make a folder in $WORK_ROOT"
  trap 'rm -rf "$checked"' EXIT
  echo "Bootfact Backup for KVM: $( [[ $PLAN -eq 1 ]] && echo "checking an update (nothing is changed)" || echo "updating") from $BUNDLE"
  echo "  this host and the manager each check it with the release they have, before anything in it runs"
  echo
  host_update_check "$checked" 2>&1 | tee -a "$log"
  (( PIPESTATUS[0] == 0 )) || { echo; echo "Stopped: nothing was changed (and in $log)."; exit 1; }
  host_command "$request" < "$BUNDLE" 2>&1 | tee -a "$log"
  status=${PIPESTATUS[0]}
  echo
  if (( status != 0 )); then
    echo "Stopped: what the manager said is above (and in $log)."
    exit 1
  fi
  if [[ $PLAN -eq 1 ]]; then
    echo "  this host: its setup (the agent network, its fence, the account 'bootfact', the scratch"
    echo "  folder) would be made again from this release"
    echo
    echo "Ready: run the same without --plan to update."
    exit 0
  fi
  echo "== this host's setup, from this release"
  host_update_setup "$checked" 2>&1 | tee -a "$log"
  if (( PIPESTATUS[0] != 0 )); then
    echo
    echo "The manager and the agent run the new release, but this host's setup stopped: its output is"
    echo "above (and in $log). Run the same again once it is mended."
    exit 1
  fi
  echo
  echo "Done. The Agents page shows the agent's version beside the manager's within 15 minutes."
  exit 0
}

# --reset-admin-password: the way back in when the only administrator's password is
# lost. The VMs have no other way in for the host's owner (no password, no key but
# the --admin-key one), so the host asks the manager over its own key, forced on the
# manager to deploy/kvm/manager-host-command.sh. The new password is made here, sent
# on standard input, and shown once on this screen; it is in no log.
reset_admin_password() {
  host_command_ready "--reset-admin-password" "If another administrator can sign in, they reset it on the Users page;
  with --admin-key at the install: ssh bootfact-admin@<the manager> and
  sudo php /root/bootfact/deploy/create-admin.php --username admin --reset-password"
  local password said address
  password=$(new_password)
  [[ ${#password} -eq 20 ]] || die_install "could not make a password"
  said=$(printf '%s\n' "$password" | host_command reset-admin-password 2>&1) \
    || die_install "$MANAGER_NAME did not take the new password, so it is unchanged: ${said:-no answer}"
  address=$(lan_address "$MANAGER_NAME")
  # Worked out before the here-document, as at the install: bash refuses an
  # apostrophe inside ${...:-word} there.
  [[ -n $address ]] || address="<the manager's address: virsh domifaddr $MANAGER_NAME>"
  cat <<TEXT

  The web interface's account 'admin' has a new password.

    Web interface   https://$address/
    Sign in as      admin
    Password        $password

  This password is shown once and is not kept anywhere: write it down now, and
  change it after signing in (your name, top right, Profile, Password).
  If sign-in says the account is locked (wrong passwords tried), wait 5 minutes.
TEXT
  exit 0
}

# --restore-manager: the manager VM is lost, the agent (and its backups) and this
# host are not. A new manager VM is made as the install made it - the same private
# address, this host's key into it, the share and the certificate - but first-booted
# to be restored (RESTORE=1): no keys, no password, no backup of its own. Then this
# host sends it the backup's private key over that key (manager-host-command.sh
# restore-manager), and the manager opens its newest backup with it in memory and
# puts back its configuration, history, keys and accounts: the agent's keys are the
# ones it already trusts, so it reports again as before.
restore_manager() {
  [[ $UID_NOW -eq 0 ]] || { echo "--restore-manager must run as root." >&2; exit 1; }
  [[ -n $BUNDLE && -r $BUNDLE ]] || usage_error "--restore-manager needs --bundle FILE: this release, or a later one"
  [[ -n $MANAGER_BACKUP_SHARE && -n $MANAGER_BACKUP_RECIPIENT ]] \
    || usage_error "--restore-manager needs --manager-backup-share and --manager-backup-recipient, as at the install"
  [[ -n $MANAGER_BACKUP_KEY && -r $MANAGER_BACKUP_KEY ]] \
    || usage_error "--restore-manager needs --manager-backup-key FILE, the certificate's private key"
  grep -q -- "-----BEGIN [A-Z ]*PRIVATE KEY-----" "$MANAGER_BACKUP_KEY" \
    || usage_error "--manager-backup-key $MANAGER_BACKUP_KEY holds no private key in PEM (from a .pfx: openssl pkcs12 -in FILE.pfx -nocerts -nodes)"
  [[ "$(openssl x509 -noout -pubkey -in "$MANAGER_BACKUP_RECIPIENT" 2>/dev/null)" == "$(openssl pkey -pubout -in "$MANAGER_BACKUP_KEY" 2>/dev/null)" ]] \
    || usage_error "--manager-backup-key is not the private key of --manager-backup-recipient"
  local manager_ip agent_ip stamp work site tz lan rocky checked mac1 mac2 said address host_ip
  [[ -f $WORK_ROOT/installed.env ]] \
    || die_install "this host has no record of an install ($WORK_ROOT/installed.env): there is no agent to restore a manager for; install instead"
  manager_ip=$(sed -n 's/^MANAGER_IP=//p' "$WORK_ROOT/installed.env")
  agent_ip=$(sed -n 's/^AGENT_IP=//p' "$WORK_ROOT/installed.env")
  [[ -n $manager_ip && -n $agent_ip && -f $HOST_COMMAND_DIR/host-command.key ]] \
    || die_install "this host kept no address or key into the manager (an install before 2026-11-12, or one not finished): install again instead"
  if virsh dominfo "$MANAGER_NAME" >/dev/null 2>&1; then
    die_install "$MANAGER_NAME still exists. If it is truly lost, remove it first, keeping its disk to look at:
    virsh destroy $MANAGER_NAME; virsh undefine $MANAGER_NAME
    mv $IMAGES_DIR/$MANAGER_NAME.qcow2 $IMAGES_DIR/$MANAGER_NAME.qcow2.lost"
  fi
  [[ ! -e $IMAGES_DIR/$MANAGER_NAME.qcow2 ]] \
    || die_install "$IMAGES_DIR/$MANAGER_NAME.qcow2 is still there: move it aside (mv ... $MANAGER_NAME.qcow2.lost) so nothing is written over it"
  stamp=$(date -u +%Y%m%dT%H%M%SZ)
  work="$WORK_ROOT/restore-$stamp"
  install -d -m 0700 "$work" || die_install "can't make $work"
  trap 'find "$work" -type f -exec shred -u {} + 2>/dev/null; rm -rf "$work"' EXIT
  site=${SITE_NAME:-KVM-$(hostname -s | tr '[:lower:]' '[:upper:]')}
  tz=${TIMEZONE:-$(timedatectl show -p Timezone --value 2>/dev/null || echo UTC)}
  host_ip="$SB_PREFIX.1"
  echo "Bootfact Backup for KVM: making $MANAGER_NAME again from its own backup on $MANAGER_BACKUP_SHARE"
  echo "  the agent stays as it is; the new manager takes the address $manager_ip and the old one's keys"

  step "the bundle, checked with the release this host installed"
  checked="$work/check"
  host_update_check "$checked"
  cp "$BUNDLE" "$work/bundle.tgz"

  step "the cloud image"
  install -d -m 0750 "$CACHE_DIR"
  rocky="$CACHE_DIR/$(basename "$ROCKY_IMAGE_URL")"
  fetch_image "$ROCKY_IMAGE_URL" "$(dirname "$ROCKY_IMAGE_URL")/CHECKSUM" "$rocky"

  step "the manager's disk and its first-boot seed"
  (umask 077; ssh-keygen -q -t ed25519 -N "" -C "root@$MANAGER_NAME" -f "$work/manager-host"
   ssh-keygen -y -f "$HOST_COMMAND_DIR/host-command.key" > "$work/host-command.key.pub") \
    || die_install "could not make the manager's host key"
  qemu-img convert -O qcow2 "$rocky" "$IMAGES_DIR/$MANAGER_NAME.qcow2" && qemu-img resize -q "$IMAGES_DIR/$MANAGER_NAME.qcow2" 20G \
    || die_install "could not make $MANAGER_NAME's system disk"
  mac1=${MANAGER_MAC:-$(new_mac)}; mac2=$(new_mac)
  mkdir -p "$work/manager-seed"
  printf 'SITE=%q\nHOST_IP=%q\nAGENT_IP=%q\nMANAGER_IP=%q\nTIMEZONE=%q\nRESTORE=1\nMANAGER_LAN_IP=%q\n' \
    "$site" "$host_ip" "$agent_ip" "$manager_ip" "$tz" "${MANAGER_ADDRESS:+${MANAGER_ADDRESS%/*}}${MANAGER_RESERVED}" \
    > "$work/manager-seed/bootfact.env"
  cp "$work/bundle.tgz" "$work/manager-seed/"
  printf 'MANAGER_BACKUP_SHARE=%q\n' "$MANAGER_BACKUP_SHARE" > "$work/manager-seed/manager-backup.env"
  install -m 0644 "$MANAGER_BACKUP_RECIPIENT" "$work/manager-seed/manager-backup-recipient.pem"
  [[ -n $CA_FILE ]] && install -m 0644 "$CA_FILE" "$work/manager-seed/trusted-ca.pem"
  printf 'instance-id: %s-%s\nlocal-hostname: %s\n' "$MANAGER_NAME" "$stamp" "$MANAGER_NAME" > "$work/manager-seed/meta-data"
  network_block "$mac1" "$mac2" "$manager_ip" ${MANAGER_ADDRESS:+"$MANAGER_ADDRESS" "$LAN_GATEWAY" "$LAN_DNS"} \
    > "$work/manager-seed/network-config"
  { echo "#cloud-config"
    echo "hostname: $MANAGER_NAME"
    echo "timezone: $tz"
    echo "ssh_pwauth: false"
    manager_users_block "$work/host-command.key.pub" "$host_ip"
    echo "ssh_keys:"
    echo "  ed25519_private: |"; sed 's/^/    /' "$work/manager-host"
    echo "  ed25519_public: $(cat "$work/manager-host.pub")"
    runcmd_block manager-firstboot.sh
  } > "$work/manager-seed/user-data"
  make_seed "$work/manager-seed" "$IMAGES_DIR/$MANAGER_NAME-seed.iso"

  step "the VM"
  if [[ -n $BRIDGE ]]; then lan="bridge=$BRIDGE"; else lan="network=default"; fi
  rm -f "$CONSOLE_DIR/$MANAGER_NAME-console.log"
  virt-install --quiet --import --name "$MANAGER_NAME" --memory "$MANAGER_MEMORY_MIB" --vcpus 2 \
    --osinfo "$(pick_osinfo rocky9 rhel9-unknown rhel9.6 linux2024 linux2022)" \
    --disk "path=$IMAGES_DIR/$MANAGER_NAME.qcow2,bus=virtio" \
    --disk "path=$IMAGES_DIR/$MANAGER_NAME-seed.iso,device=cdrom" \
    --network "$lan,model=virtio,mac=$mac1" --network "network=$SB_NET,model=virtio,mac=$mac2" \
    --graphics none --video vga --serial "file,path=$CONSOLE_DIR/$MANAGER_NAME-console.log" --noautoconsole \
    || die_install "virt-install could not create $MANAGER_NAME: fix what it says above, remove it, and run this again"
  virsh autostart "$MANAGER_NAME" >/dev/null
  # The new manager's host key, pinned for this host's key into it, before it is used.
  echo "$manager_ip $(cut -d' ' -f1,2 "$work/manager-host.pub")" > "$HOST_COMMAND_DIR/known_hosts"

  step "first boot (10-15 minutes)"
  wait_for "$MANAGER_NAME" "$CONSOLE_DIR/$MANAGER_NAME-console.log" BOOTFACT-READY BOOTFACT-FAILED 45 \
    || die_install "$MANAGER_NAME did not finish: read its log with 'virsh console $MANAGER_NAME' (/var/log/bootfact-firstboot.log inside); collect what support needs with --support"
  eject_seed "$MANAGER_NAME"
  shred -u "$IMAGES_DIR/$MANAGER_NAME-seed.iso" 2>/dev/null

  step "the restore (the key goes to the manager, which opens its backup with it)"
  host_command_ready "--restore-manager" "Run --remove and install again."
  host_command restore-manager < "$MANAGER_BACKUP_KEY"
  (( $? == 0 )) || die_install "the manager did not restore (what it said is above): it is running as installed, not restored. Mend what it says, then remove it and run this again"
  address=${MANAGER_ADDRESS%/*}${MANAGER_RESERVED}
  [[ -n $address ]] || address=$(lan_address "$MANAGER_NAME")
  [[ -n $address ]] || address="<the manager's address: virsh domifaddr $MANAGER_NAME>"
  said=""
  cat <<TEXT

  $MANAGER_NAME is back, from its own backup.

    Web interface   https://$address/
    Sign in         with the accounts and passwords it had
$said
  Check Agents (each agent reporting again), Schedules and Settings; the browser
  warns about a new certificate, which is this VM's own.
TEXT
  exit 0
}

# --- a support bundle (docs/SUPPORT-BUNDLE.md) -------------------------------------
# The host's side of what support needs: the manager's own bundle (its Support
# page) holds the rest. Gathered raw into a private temporary folder, redacted by
# the bundle's own code (deploy/kvm/support-host.py, the manager's rules), written
# as a folder to read, then packed by --support-package. The raw copy is shredded.

# The release code to redact with: --bundle's, else the bundle this host installed
# or last updated from (kept as <stamp>/bundle.tgz: a good install deletes the
# unpacked copy), else an unpacked one a stopped install left.
support_code() {   # support_code TMPDIR -> prints the bundle's directory
  local dir bundle=$BUNDLE stamp
  if [[ -z $bundle && -f $WORK_ROOT/installed.env ]]; then
    stamp=$(sed -n 's/^STAMP=//p' "$WORK_ROOT/installed.env")
    [[ -n $stamp && -f $WORK_ROOT/$stamp/bundle.tgz ]] && bundle=$WORK_ROOT/$stamp/bundle.tgz
  fi
  if [[ -n $bundle ]]; then
    mkdir -p "$1"
    tar xzf "$bundle" -C "$1" || die_install "can't unpack $bundle"
    (cd "$1/bootfact" && sha256sum --quiet -c SHA256SUMS) || die_install "the bundle's checksums do not match: download it again"
    echo "$1/bootfact"; return
  fi
  dir=$(ls -1d "$WORK_ROOT"/*/bootfact 2>/dev/null | sort | tail -1)
  [[ -n $dir && -f $dir/deploy/kvm/support-host.py ]] \
    || die_install "no installed bundle with the support code here: add --bundle FILE (the release bundle)"
  echo "$dir"
}

# grab FILE COMMAND...: the command and what it printed, appended to FILE.
grab() {
  local file=$1; shift
  { printf '$ %s\n' "$*"; "$@" 2>&1; printf '(exit %s)\n\n' "$?"; } >> "$file"
}

support_gather() {   # support_gather RAW
  local raw=$1 h=$1/host dom disk
  mkdir -p "$h"
  grab "$h/system.txt" cat "$OS_RELEASE"
  grab "$h/system.txt" uname -a
  grab "$h/system.txt" uptime
  grab "$h/system.txt" free -m
  grab "$h/system.txt" df -h -x tmpfs -x devtmpfs
  grab "$h/system.txt" timedatectl
  grab "$h/system.txt" nproc
  grep -m1 '^model name' "$CPUINFO" >> "$h/system.txt" 2>/dev/null
  command -v getenforce >/dev/null && grab "$h/system.txt" getenforce
  grab "$h/libvirt.txt" virsh version
  grab "$h/libvirt.txt" virsh list --all
  grab "$h/libvirt.txt" virsh net-list --all
  grab "$h/libvirt.txt" virsh net-dumpxml "$SB_NET"
  grab "$h/libvirt.txt" virsh pool-list --all --details
  grab "$h/libvirt.txt" ip -br addr
  while read -r dom; do
    [[ -n $dom ]] || continue
    echo "vm $dom" >> "$raw/names.txt"
    grab "$h/guests.txt" virsh dominfo "$dom"
    grab "$h/guests.txt" virsh domblklist "$dom" --details
    grab "$h/guests.txt" virsh checkpoint-list "$dom" --name
    grab "$h/guests.txt" virsh domjobinfo "$dom"
    while read -r disk; do
      [[ -f $disk ]] && grab "$h/guests.txt" qemu-img info -U "$disk"
    done < <(virsh domblklist "$dom" --details 2>/dev/null | awk '$2 == "disk" {print $4}')
  done < <(virsh list --all --name 2>/dev/null)
  if [[ -n ${SB_HOST_SETUP:-} ]]; then
    grab "$h/host-setup-check.txt" bash "$SB_HOST_SETUP" --check
  elif [[ -f ${SUPPORT_DIR:-}/deploy/libvirt/host-setup.sh ]]; then
    grab "$h/host-setup-check.txt" bash "$SUPPORT_DIR/deploy/libvirt/host-setup.sh" --check
  fi
  if command -v firewall-cmd >/dev/null && systemctl is-active --quiet firewalld 2>/dev/null; then
    grab "$h/firewall.txt" firewall-cmd --get-active-zones
    grab "$h/firewall.txt" firewall-cmd --zone=bootfact --list-all
  fi
  command -v nft >/dev/null && grab "$h/firewall.txt" nft list table inet bootfact
  command -v ufw >/dev/null && grab "$h/firewall.txt" ufw status verbose
  grab "$h/units.txt" systemctl --failed --no-pager
  grab "$h/units.txt" systemctl list-units --all --no-pager 'libvirt*' 'virt*' 'bootfact*'
  grab "$h/journal.txt" journalctl -u 'libvirt*' -u 'virt*' -u 'bootfact*' --since "-${SUPPORT_DAYS}d" -o short-iso --no-pager
  [[ -f $WORK_ROOT/installed.env ]] && grab "$h/install.txt" cat "$WORK_ROOT/installed.env"
  grab "$h/install.txt" ls -l "$WORK_ROOT" "$CACHE_DIR"
  for dom in "$AGENT_NAME" "$MANAGER_NAME"; do
    [[ -f $CONSOLE_DIR/$dom-console.log ]] && tail -n 3000 "$CONSOLE_DIR/$dom-console.log" > "$h/console-$dom.txt"
  done
  # This installer's own runs (the newest three), and the consoles of the newest
  # removed installs: what a failed install leaves when there is no manager.
  local log kept
  while read -r log; do
    [[ -n $log ]] && tail -n 3000 "$log" > "$h/$(basename "$log" .log).txt"
  done < <(ls -1t "$LOG_DIR"/install-*.log 2>/dev/null | head -n 3)
  while read -r kept; do
    [[ -n $kept ]] || continue
    for log in "$kept"/*-console.log; do
      [[ -f $log ]] && tail -n 3000 "$log" > "$h/$(basename "$kept")-$(basename "$log" .log).txt"
    done
  done < <(ls -1dt "$LOG_DIR"/removed-* 2>/dev/null | head -n 2)
  local short full
  short=$(hostname -s 2>/dev/null); full=$(hostname -f 2>/dev/null)
  printf 'host %s\nhost %s\nhost %s\nsite KVM-%s\n' "$short" "$full" "$(uname -n)" \
    "$(tr '[:lower:]' '[:upper:]' <<<"$short")" >> "$raw/names.txt"
  return 0
}

support_bundle() {
  local tmp code raw folder names_flag=() seal_flag=()
  if [[ -n $SUPPORT_READ ]]; then
    # A reply from support, in your names: no manager needed, only the key
    # --support wrote beside its folder. Root only if the files are root's.
    local key=$SUPPORT_KEY
    [[ -n $key ]] || key=$(ls -1t "$PWD"/bootfact-support-host-*.names.txt 2>/dev/null | head -n 1)
    [[ -n $key && -r $key ]] || die_install "no names key to read it with: --key FILE (the .names.txt --support wrote)"
    [[ -r $SUPPORT_READ ]] || die_install "can't read $SUPPORT_READ"
    tmp=$(mktemp -d) || die_install "can't make a temporary folder"
    trap 'rm -rf "$tmp"' EXIT
    code=$(support_code "$tmp/code") || exit 1
    python3 -I "$code/deploy/kvm/support-host.py" read "$SUPPORT_READ" --key "$key"
    exit $?
  fi
  [[ $UID_NOW -eq 0 ]] || die_install "run --support as root: libvirt's guests and the firewall can't be read otherwise"
  command -v python3 >/dev/null || die_install "python3 is needed for the redaction (dnf/apt install python3)"
  tmp=$(mktemp -d) || die_install "can't make a temporary folder"
  chmod 0700 "$tmp"
  trap 'find "$tmp" -type f -exec shred -u {} + 2>/dev/null; rm -rf "$tmp"' EXIT
  code=$(support_code "$tmp/code") || exit 1
  if [[ -n $SUPPORT_PACKAGE ]]; then
    [[ $NO_SEAL -eq 1 ]] && seal_flag=(--no-seal)
    python3 -I "$code/deploy/kvm/support-host.py" package "$SUPPORT_PACKAGE" "${seal_flag[@]}"
    exit $?
  fi
  SUPPORT_DIR=$code
  raw="$tmp/raw"
  install -d -m 0700 "$raw"
  echo "Gathering this host's side for support (it changes nothing)..."
  support_gather "$raw"
  folder="$PWD/bootfact-support-host-$(date -u +%Y%m%dT%H%M%SZ)"
  [[ $KEEP_NAMES -eq 1 ]] && names_flag=(--keep-names)
  python3 -I "$code/deploy/kvm/support-host.py" prepare "$raw" "$folder" --days "$SUPPORT_DAYS" "${names_flag[@]}"
  exit $?
}

# --config FILE: the install's options from a file, read before the command line so
# that an option given there wins. Plain "key: value" lines, a list as [a, b] (a
# .conf, not YAML: no nesting), read here with nothing to install. Nothing in it is run.
CONFIG=""
CONFIG_KEYS="bundle:BUNDLE bridge:BRIDGE address:MANAGER_ADDRESS manager_reserved:MANAGER_RESERVED manager_mac:MANAGER_MAC agent_address:AGENT_ADDRESS agent_reserved:AGENT_RESERVED agent_mac:AGENT_MAC gateway:LAN_GATEWAY
  dns:LAN_DNS backup_share:BACKUP_SHARE desk_address:DESK_ADDRESS desk_reserved:DESK_RESERVED desk_mac:DESK_MAC site:SITE_NAME timezone:TIMEZONE admin_key:ADMIN_KEY ca_file:CA_FILE
  desk:DESK desk_scratch:DESK_SCRATCH_GIB unsigned:UNSIGNED
  manager_backup_share:MANAGER_BACKUP_SHARE manager_backup_recipient:MANAGER_BACKUP_RECIPIENT"
read_config() {   # read_config FILE
  local file=$1 dir n=0 raw key value var pair
  [[ -r $file ]] || { echo "bootfact-kvm-install: --config $file can't be read" >&2; exit 2; }
  dir=$(cd "$(dirname "$file")" && pwd)
  while IFS= read -r raw || [[ -n $raw ]]; do
    n=$((n + 1))
    raw=${raw%%$'\r'}
    [[ $raw =~ ^[[:space:]]*(#.*)?$ || $raw == "---" ]] && continue
    [[ $raw =~ ^([a-z_]+):[[:space:]]*(.*)$ ]] \
      || { echo "bootfact-kvm-install: --config $file line $n: not \"key: value\": $raw" >&2; exit 2; }
    key=${BASH_REMATCH[1]}; value=${BASH_REMATCH[2]}
    value=$(sed -E 's/[[:space:]]+#.*$//; s/[[:space:]]+$//' <<< "$value")
    [[ $value =~ ^\"(.*)\"$ || $value =~ ^\'(.*)\'$ ]] && value=${BASH_REMATCH[1]}
    [[ $value =~ ^\[(.*)\]$ ]] && value=$(tr -d ' "'"'" <<< "${BASH_REMATCH[1]}")
    var=""
    for pair in $CONFIG_KEYS; do [[ ${pair%%:*} == "$key" ]] && var=${pair#*:}; done
    [[ -n $var ]] || { echo "bootfact-kvm-install: --config $file line $n: unknown key '$key' (the keys: deploy/kvm/install.conf.example)" >&2; exit 2; }
    case $var in
      DESK|UNSIGNED)
        case ${value,,} in true|yes|on) value=1 ;; false|no|off) value=0 ;;
          *) echo "bootfact-kvm-install: --config $file line $n: $key is true or false" >&2; exit 2 ;; esac ;;
      BUNDLE|ADMIN_KEY|CA_FILE|MANAGER_BACKUP_RECIPIENT)
        # A file named in the file is found beside it, as a reader would expect.
        [[ -n $value && $value != /* ]] && value="$dir/$value" ;;
    esac
    printf -v "$var" '%s' "$value"
  done < "$file"
}
for (( i = 1; i <= $#; i++ )); do
  if [[ ${!i} == --config ]]; then
    j=$((i + 1)); CONFIG=${!j:-}
    [[ -n $CONFIG ]] || { echo "bootfact-kvm-install: --config needs a file" >&2; exit 2; }
    read_config "$CONFIG"
  fi
done

while [[ $# -gt 0 ]]; do
  case "$1" in
    --config) shift 2 ;;   # read above
    --plan) PLAN=1; shift ;;
    --remove) REMOVE=1; shift ;;
    --reset-admin-password) RESET_ADMIN=1; shift ;;
    --update) UPDATE=1; shift ;;
    --restore-manager) RESTORE_MANAGER=1; shift ;;
    --manager-backup-key) MANAGER_BACKUP_KEY=${2:-}; shift 2 ;;
    --bundle) BUNDLE=${2:-}; shift 2 ;;
    --bridge) BRIDGE=${2:-}; shift 2 ;;
    --address) MANAGER_ADDRESS=${2:-}; shift 2 ;;
    --manager-reserved) MANAGER_RESERVED=${2:-}; shift 2 ;;
    --manager-mac) MANAGER_MAC=${2:-}; shift 2 ;;
    --agent-address) AGENT_ADDRESS=${2:-}; shift 2 ;;
    --agent-reserved) AGENT_RESERVED=${2:-}; shift 2 ;;
    --agent-mac) AGENT_MAC=${2:-}; shift 2 ;;
    --gateway) LAN_GATEWAY=${2:-}; shift 2 ;;
    --dns) LAN_DNS=${2:-}; shift 2 ;;
    --backup-share) BACKUP_SHARE=${2:-}; shift 2 ;;
    --desk-address) DESK_ADDRESS=${2:-}; shift 2 ;;
    --desk-reserved) DESK_RESERVED=${2:-}; shift 2 ;;
    --desk-mac) DESK_MAC=${2:-}; shift 2 ;;
    --site) SITE_NAME=${2:-}; shift 2 ;;
    --timezone) TIMEZONE=${2:-}; shift 2 ;;
    --admin-key) ADMIN_KEY=${2:-}; shift 2 ;;
    --ca-file) CA_FILE=${2:-}; shift 2 ;;
    --desk) DESK=1; shift ;;
    --desk-scratch) DESK_SCRATCH_GIB=${2:-}; shift 2 ;;
    --manager-backup-share) MANAGER_BACKUP_SHARE=${2:-}; shift 2 ;;
    --manager-backup-recipient) MANAGER_BACKUP_RECIPIENT=${2:-}; shift 2 ;;
    --support) SUPPORT=1; shift ;;
    --support-package) SUPPORT_PACKAGE=${2:-}; shift 2 ;;
    --support-read) SUPPORT_READ=${2:-}; shift 2 ;;
    --key) SUPPORT_KEY=${2:-}; shift 2 ;;
    --keep-names) KEEP_NAMES=1; shift ;;
    --no-seal) NO_SEAL=1; shift ;;
    --unsigned) UNSIGNED=1; shift ;;
    --days) SUPPORT_DAYS=${2:-}; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "bootfact-kvm-install: unknown argument $1" >&2; usage >&2; exit 2 ;;
  esac
done

usage_error() { echo "bootfact-kvm-install: $*" >&2; exit 2; }
# The backups' share: SERVER:/EXPORT, checked at the plan (it is required for an
# install; --remove, --update and the rest do not need it).
[[ -z $BACKUP_SHARE || $BACKUP_SHARE =~ ^[A-Za-z0-9][A-Za-z0-9.-]*:/[^[:space:]]*[^/[:space:]]$ ]] \
  || usage_error "--backup-share $BACKUP_SHARE is not SERVER:/EXPORT"
[[ -z $SITE_NAME || $SITE_NAME =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ ]] || usage_error "--site may hold letters, digits, dot, dash and underscore"
[[ -z $ADMIN_KEY || -r $ADMIN_KEY ]] || usage_error "--admin-key $ADMIN_KEY can't be read"
# One OpenSSH public key a line (blank lines and # comments aside), no options: it
# goes into each VM's cloud-config, and one cloud-init cannot read stops the install
# only after it has waited for the VMs.
if [[ -n $ADMIN_KEY ]]; then
  admin_count=0
  while IFS= read -r line || [[ -n $line ]]; do
    [[ $line =~ ^[[:space:]]*(#|$) ]] && continue
    [[ $line =~ ^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)|sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-nistp256@openssh\.com)\ [A-Za-z0-9+/]+=*(\ [^[:cntrl:]]*)?$ ]] \
      || usage_error "--admin-key $ADMIN_KEY: not an OpenSSH public key line: ${line:0:40}"
    admin_count=$((admin_count + 1))
  done < "$ADMIN_KEY"
  [[ $admin_count -gt 0 ]] || usage_error "--admin-key $ADMIN_KEY holds no key"
  unset admin_count line
fi
# Fixed LAN addresses (otherwise the LAN's DHCP server gives them): on a bridge only,
# since libvirt's NAT network hands out its own, and with the gateway they route by.
# The desk mounts the backups from the NAS, which exports them read-only to the
# desk's address alone: a fixed one, on the LAN (behind NAT the NAS would see this
# host's address for the agent and the desk alike, and could not tell them apart).
if [[ $DESK -eq 1 ]]; then
  [[ -n $BRIDGE && -n $DESK_ADDRESS$DESK_RESERVED ]] \
    || usage_error "--desk needs --bridge and --desk-address (or --desk-reserved): the NAS exports the backups read-only to the desk's fixed address"
fi
[[ -z $DESK_ADDRESS$DESK_RESERVED$DESK_MAC || $DESK -eq 1 ]] || usage_error "--desk-address, --desk-reserved and --desk-mac go with --desk"
if [[ -n $MANAGER_ADDRESS || -n $AGENT_ADDRESS || -n $DESK_ADDRESS ]]; then
  [[ -n $BRIDGE ]] || usage_error "--address, --agent-address and --desk-address are LAN addresses: they need --bridge"
  [[ -n $LAN_GATEWAY ]] || usage_error "--address, --agent-address and --desk-address need --gateway, the LAN's router"
  ipv4_number "$LAN_GATEWAY" >/dev/null || usage_error "--gateway $LAN_GATEWAY is not an IPv4 address"
  LAN_DNS=${LAN_DNS:-$LAN_GATEWAY}
  for dns in ${LAN_DNS//,/ }; do
    ipv4_number "$dns" >/dev/null || usage_error "--dns $dns is not an IPv4 address"
  done
  for pair in "--address:$MANAGER_ADDRESS" "--agent-address:$AGENT_ADDRESS" "--desk-address:$DESK_ADDRESS"; do
    [[ -n ${pair#*:} ]] || continue
    problem=$(static_problem "${pair%%:*}" "${pair#*:}" "$LAN_GATEWAY")
    [[ -z $problem ]] || usage_error "$problem"
  done
  taken=()
  for cidr in "$MANAGER_ADDRESS" "$AGENT_ADDRESS" "$DESK_ADDRESS"; do
    [[ -n $cidr ]] || continue
    [[ ${cidr%/*} != "$LAN_GATEWAY" ]] || usage_error "--gateway is the router's address, not a VM's"
    [[ " ${taken[*]} " != *" ${cidr%/*} "* ]] || usage_error "--address, --agent-address and --desk-address must differ"
    taken+=("${cidr%/*}")
  done
elif [[ -n $LAN_GATEWAY || -n $LAN_DNS ]]; then
  usage_error "--gateway and --dns go with --address, --agent-address or --desk-address"
fi
# Or an address is reserved on the LAN's DHCP server (the agent's, the desk's). A
# reservation names a MAC address, so the MAC is chosen before the VM exists, and
# given here; each first boot checks its lease is the reserved address.
reserved_check() {   # reserved_check WHO STATIC-OPTION IP STATIC MAC OTHER-IP...
  local who=$1 option=$2 ip=$3 static=$4 mac=$5 other; shift 5
  if [[ -n $ip ]]; then
    [[ -n $BRIDGE ]] || usage_error "--$who-reserved is a LAN address: it needs --bridge"
    [[ -z $static ]] || usage_error "$option or --$who-reserved, not both"
    ipv4_number "$ip" >/dev/null || usage_error "--$who-reserved $ip is not an IPv4 address (no prefix: the DHCP server gives it)"
    [[ $ip != "$SB_PREFIX".* ]] || usage_error "--$who-reserved: $SB_PREFIX.0/24 is the VMs' private network, not the LAN"
    for other in "$@"; do
      [[ -z $other || $other != "$ip" ]] || usage_error "--$who-reserved $ip is already given to another"
    done
    [[ -n $mac ]] || usage_error "--$who-reserved needs --$who-mac: reserve $ip for a MAC address such as $(new_mac), and give it"
  fi
  if [[ -n $mac ]]; then
    [[ -n $ip ]] || usage_error "--$who-mac goes with --$who-reserved"
    [[ $mac =~ ^[0-9a-f]{2}(:[0-9a-f]{2}){5}$ ]] || usage_error "--$who-mac $mac is not a MAC address, such as 52:54:00:12:34:56"
    (( (16#${mac:0:2} & 1) == 0 )) || usage_error "--$who-mac $mac is a multicast address: a network card's is not"
  fi
}
AGENT_MAC=${AGENT_MAC,,}; DESK_MAC=${DESK_MAC,,}; MANAGER_MAC=${MANAGER_MAC,,}
reserved_check manager --address "$MANAGER_RESERVED" "$MANAGER_ADDRESS" "$MANAGER_MAC" \
  "${AGENT_ADDRESS%/*}" "$AGENT_RESERVED" "${DESK_ADDRESS%/*}" "$DESK_RESERVED" "$LAN_GATEWAY"
reserved_check agent --agent-address "$AGENT_RESERVED" "$AGENT_ADDRESS" "$AGENT_MAC" \
  "${MANAGER_ADDRESS%/*}" "${DESK_ADDRESS%/*}" "$DESK_RESERVED" "$LAN_GATEWAY"
reserved_check desk --desk-address "$DESK_RESERVED" "$DESK_ADDRESS" "$DESK_MAC" \
  "${MANAGER_ADDRESS%/*}" "${AGENT_ADDRESS%/*}" "$LAN_GATEWAY"
macs=$(printf '%s\n' "$MANAGER_MAC" "$AGENT_MAC" "$DESK_MAC" | sed '/^$/d')
[[ $(sort <<< "$macs" | uniq -d) == "" ]] || usage_error "--manager-mac, --agent-mac and --desk-mac must differ"
# On the LAN (--bridge) the agent has a fixed address, set here: the NAS export
# names it, so it must never move. Behind NAT the NAS sees this
# host's own address, which is fixed already.
INSTALLING=1
(( REMOVE + UPDATE + RESET_ADMIN + RESTORE_MANAGER + SUPPORT == 0 )) && [[ -z $SUPPORT_PACKAGE$SUPPORT_READ ]] || INSTALLING=0
if [[ -n $BRIDGE && -z $AGENT_ADDRESS$AGENT_RESERVED && $INSTALLING -eq 1 ]]; then
  usage_error "--bridge needs --agent-address (and --gateway), or --agent-reserved (and --agent-mac): the agent's fixed LAN address, which the NAS export names"
fi
# And the manager's: the web interface, monitoring and mail reach it there, and so
# would a manager's agents on other hosts. A manager made again (--restore-manager)
# takes it again; with a reservation, give the lost one's MAC (--manager-mac).
if [[ -n $BRIDGE && -z $MANAGER_ADDRESS$MANAGER_RESERVED ]] && (( INSTALLING + RESTORE_MANAGER )); then
  usage_error "--bridge needs --address (and --gateway), or --manager-reserved (and --manager-mac): the manager's fixed LAN address, where its web interface and monitoring reach it"
fi
if [[ -n $CA_FILE ]]; then
  [[ -r $CA_FILE ]] || usage_error "--ca-file $CA_FILE can't be read"
  grep -q -- "-----BEGIN CERTIFICATE-----" "$CA_FILE" || usage_error "--ca-file $CA_FILE holds no PEM certificate"
  ! grep -q -- "-----BEGIN [A-Z ]*PRIVATE KEY-----" "$CA_FILE" \
    || usage_error "--ca-file $CA_FILE holds a private key: pass the CA certificates alone"
fi
[[ $DESK_SCRATCH_GIB =~ ^[0-9]+$ ]] && (( DESK_SCRATCH_GIB >= 10 )) || usage_error "--desk-scratch must be a whole number of GiB, 10 or more"
# The manager's own backup (--manager-backup-*): both or neither. A share without
# the certificate would hold bundles without the accounts and the secrets (they are
# written only sealed), which is not a backup a dead manager comes back from.
if [[ -n $MANAGER_BACKUP_SHARE || -n $MANAGER_BACKUP_RECIPIENT ]]; then
  [[ -n $MANAGER_BACKUP_SHARE && -n $MANAGER_BACKUP_RECIPIENT ]] \
    || usage_error "--manager-backup-share and --manager-backup-recipient go together: without the certificate the backup leaves out the accounts and secrets"
  [[ $MANAGER_BACKUP_SHARE =~ ^[A-Za-z0-9][A-Za-z0-9.-]*:/[^[:space:]]*$ ]] \
    || usage_error "--manager-backup-share $MANAGER_BACKUP_SHARE is not SERVER:/EXPORT"
  [[ -r $MANAGER_BACKUP_RECIPIENT ]] || usage_error "--manager-backup-recipient $MANAGER_BACKUP_RECIPIENT can't be read"
  ! grep -q -- "-----BEGIN [A-Z ]*PRIVATE KEY-----" "$MANAGER_BACKUP_RECIPIENT" \
    || usage_error "--manager-backup-recipient $MANAGER_BACKUP_RECIPIENT holds a private key: pass the certificate alone, and keep the key off this host"
  openssl x509 -noout -in "$MANAGER_BACKUP_RECIPIENT" >/dev/null 2>&1 \
    || usage_error "--manager-backup-recipient $MANAGER_BACKUP_RECIPIENT is not a PEM certificate"
fi
if [[ $DESK -eq 1 ]]; then
  APPLIANCE_MEMORY_MIB=$((APPLIANCE_MEMORY_MIB + DESK_MEMORY_MIB))
  APPLIANCE_DISK_GIB=$((APPLIANCE_DISK_GIB + DESK_SYSTEM_GIB))
fi
VMS_WORD="two VMs"; [[ $DESK -eq 1 ]] && VMS_WORD="three VMs"
[[ -z $SUPPORT_KEY || -n $SUPPORT_READ ]] || usage_error "--key goes with --support-read only"
if [[ $SUPPORT -eq 1 || -n $SUPPORT_PACKAGE || -n $SUPPORT_READ ]]; then
  [[ $SUPPORT_DAYS =~ ^[0-9]+$ ]] && (( SUPPORT_DAYS >= 1 )) || usage_error "--days must be a whole number of days, 1 or more"
  support_bundle   # defined above; exits
fi
[[ $KEEP_NAMES -eq 0 && $NO_SEAL -eq 0 ]] || usage_error "--keep-names and --no-seal go with --support / --support-package only"
if [[ $REMOVE -eq 1 ]]; then
  remove_install   # defined below; exits
fi
if [[ $RESET_ADMIN -eq 1 ]]; then
  reset_admin_password   # defined above; exits
fi
if [[ $UPDATE -eq 1 ]]; then
  update_now   # defined above; exits
fi
[[ -z $MANAGER_BACKUP_KEY || $RESTORE_MANAGER -eq 1 ]] || usage_error "--manager-backup-key goes with --restore-manager only"
if [[ $RESTORE_MANAGER -eq 1 ]]; then
  [[ $PLAN -eq 0 ]] || usage_error "--restore-manager has no --plan: it checks everything it was given before it makes anything"
  restore_manager   # defined above; exits
fi
[[ -n $BUNDLE || $PLAN -eq 1 ]] || usage_error "--bundle FILE is required (the release bundle, bootfact-0.2.2.tgz)"

# This run's output, kept for --support: an install that fails has no manager
# to make a bundle, and the screen is gone once the terminal is. The first
# administrator's password goes to the screen only (fd 3), never into the log.
INSTALL_LOG=""
if [[ $UID_NOW -eq 0 ]] && install -d -m 0700 "$LOG_DIR" 2>/dev/null; then
  INSTALL_LOG="$LOG_DIR/install-$(date -u +%Y%m%dT%H%M%SZ).log"
  exec 3>&1
  exec > >(tee -a "$INSTALL_LOG") 2>&1
fi

echo "Bootfact Backup for KVM: checking this host (nothing is changed)"
[[ -n $CONFIG ]] && echo "(the options from $CONFIG, and the command line's over them)"
[[ -n $INSTALL_LOG ]] && echo "(this run's output is kept in $INSTALL_LOG, for --support)"
echo

# --- the host ----------------------------------------------------------------
echo "The host"
if [[ $UID_NOW -ne 0 ]]; then
  line WARN "not run as root: libvirt's guests, networks and pools can't be read; run again as root"
fi
if [[ -r $OS_RELEASE ]]; then
  # shellcheck disable=SC1090
  OS_NAME=$( . "$OS_RELEASE"; echo "${PRETTY_NAME:-${NAME:-unknown}}" )
  line ok "$OS_NAME"
else
  line WARN "can't read $OS_RELEASE: the distribution is unknown"
fi
if [[ -e $KVM_DEVICE ]]; then
  line ok "hardware virtualisation available ($KVM_DEVICE)"
else
  line FAIL "no $KVM_DEVICE: virtualisation is off in the firmware, or the kvm module isn't loaded"
fi
if [[ $DESK -eq 1 ]]; then
  # The desk opens a backup's disks with libguestfs, which starts a small VM of its own.
  nested=$(cat "${SB_ROOT:-}/sys/module/kvm_intel/parameters/nested" "${SB_ROOT:-}/sys/module/kvm_amd/parameters/nested" 2>/dev/null | head -1)
  case $nested in
    Y|1) line ok "nested virtualisation is on: the desk opens a backup's disks at full speed" ;;
    *) line WARN "nested virtualisation is off: the desk still opens a backup's disks, in software and more slowly (the kvm_intel or kvm_amd module's nested=1 turns it on)" ;;
  esac
fi
FLAGS=$(grep -m1 '^flags' "$CPUINFO" 2>/dev/null || true)
missing=""
for flag in sse4_2 popcnt ssse3 cx16; do
  [[ " $FLAGS " == *" $flag "* ]] || missing+=" $flag"
done
if [[ -z $FLAGS ]]; then
  line WARN "can't read the CPU's flags from $CPUINFO"
elif [[ -n $missing ]]; then
  line FAIL "the CPU lacks x86-64-v2 ($missing ): the manager (an EL9 system) can't run"
else
  line ok "CPU is x86-64-v2 or better (the manager runs on EL9)"
fi
avail_kib=$(awk '/^MemAvailable:/ {print $2}' "$MEMINFO" 2>/dev/null)
if [[ -z $avail_kib ]]; then
  line WARN "can't read the available memory from $MEMINFO"
else
  avail_mib=$((avail_kib / 1024))
  if (( avail_mib >= APPLIANCE_MEMORY_MIB + 512 )); then
    line ok "memory: ${avail_mib} MiB available, the $VMS_WORD need ${APPLIANCE_MEMORY_MIB} MiB"
  elif (( avail_mib >= APPLIANCE_MEMORY_MIB )); then
    line WARN "memory: ${avail_mib} MiB available, the $VMS_WORD need ${APPLIANCE_MEMORY_MIB} MiB: it fits, with little to spare for a boot check's copy"
  else
    line FAIL "memory: ${avail_mib} MiB available, the $VMS_WORD need ${APPLIANCE_MEMORY_MIB} MiB"
  fi
fi
if [[ -d $IMAGES_DIR ]]; then
  free_gib=$(df -P -BG "$IMAGES_DIR" 2>/dev/null | awk 'NR==2 {gsub("G","",$4); print $4}')
  if [[ -n $free_gib ]] && (( free_gib >= APPLIANCE_DISK_GIB + 10 )); then
    line ok "disk: ${free_gib} GiB free in $IMAGES_DIR (the $VMS_WORD' system disks take ${APPLIANCE_DISK_GIB} GiB, the backups more)"
  elif [[ -n $free_gib ]]; then
    line FAIL "disk: only ${free_gib} GiB free in $IMAGES_DIR; the $VMS_WORD' system disks alone take ${APPLIANCE_DISK_GIB} GiB"
  else
    line WARN "can't read the free space in $IMAGES_DIR"
  fi
else
  line WARN "$IMAGES_DIR does not exist: libvirt's default storage path is elsewhere"
fi

# --- libvirt and QEMU -----------------------------------------------------------
echo
echo "libvirt and QEMU"
if ! command -v virsh >/dev/null 2>&1; then
  line FAIL "virsh is missing: libvirt isn't installed"
  LIBVIRT=""
else
  LIBVIRT=$(virsh --version 2>/dev/null | tr -d '[:space:]')
  if [[ -z $LIBVIRT ]]; then
    line FAIL "virsh doesn't say its version"
  elif version_ge "$LIBVIRT" "$MIN_LIBVIRT"; then
    line ok "libvirt $LIBVIRT (backup jobs with checkpoints need $MIN_LIBVIRT or newer)"
  else
    line FAIL "libvirt $LIBVIRT is older than $MIN_LIBVIRT: no pull-mode backups with checkpoints"
  fi
fi
QEMU_BIN=""
for candidate in /usr/libexec/qemu-kvm /usr/bin/qemu-system-x86_64 /usr/bin/kvm; do
  [[ -x ${SB_ROOT:-}$candidate ]] && { QEMU_BIN=${SB_ROOT:-}$candidate; break; }
done
if [[ -z $QEMU_BIN ]]; then
  line FAIL "no QEMU found (qemu-kvm or qemu-system-x86_64)"
else
  QEMU=$("$QEMU_BIN" --version 2>/dev/null | sed -n 's/.*version \([0-9][0-9.]*\).*/\1/p' | head -1)
  if [[ -z $QEMU ]]; then
    line WARN "$QEMU_BIN doesn't say its version"
  elif version_ge "$QEMU" "$MIN_QEMU"; then
    line ok "QEMU $QEMU (needs $MIN_QEMU or newer)"
  else
    line FAIL "QEMU $QEMU is older than $MIN_QEMU"
  fi
fi
for tool in virt-install qemu-img curl ssh-keygen openssl sha256sum; do
  if command -v "$tool" >/dev/null 2>&1; then
    line ok "$tool present"
  else
    case $tool in
      virt-install) hint="dnf install virt-install; apt install virtinst" ;;
      qemu-img) hint="dnf install qemu-img; apt install qemu-utils" ;;
      *) hint="the install needs it" ;;
    esac
    line FAIL "$tool is missing ($hint)"
  fi
done
if command -v xorriso >/dev/null 2>&1 || command -v genisoimage >/dev/null 2>&1 || command -v mkisofs >/dev/null 2>&1; then
  line ok "an ISO maker present (the VMs' first-boot seed disks)"
else
  line FAIL "no xorriso, genisoimage or mkisofs (dnf install xorriso; apt install xorriso)"
fi
if [[ -n $BUNDLE ]]; then
  if [[ -r $BUNDLE ]] && tar tzf "$BUNDLE" bootfact/SHA256SUMS >/dev/null 2>&1; then
    line ok "release bundle $BUNDLE"
    if tar tzf "$BUNDLE" 2>/dev/null | grep -qx bootfact/SHA256SUMS.sig; then
      line ok "the bundle is signed (the install checks it, and shows the key)"
    elif [[ $UNSIGNED -eq 1 ]]; then
      line ok "the bundle is not signed: a development build (--unsigned)"
    else
      line FAIL "the bundle is not signed: a development build (add --unsigned to install it anyway)"
    fi
  else
    line FAIL "$BUNDLE is not a release bundle (it has no bootfact/SHA256SUMS)"
  fi
fi
helper=""
for candidate in /usr/bin/virt-ssh-helper /usr/libexec/virt-ssh-helper /usr/lib/libvirt/virt-ssh-helper; do
  [[ -x ${SB_ROOT:-}$candidate ]] && { helper=$candidate; break; }
done
if [[ -n $helper ]]; then
  line ok "virt-ssh-helper present (the agent's only way into libvirt)"
else
  line FAIL "virt-ssh-helper is missing (libvirt 6.0+ ships it; on Debian/Ubuntu: libvirt-clients)"
fi

# --- the firewall ---------------------------------------------------------------
echo
echo "Firewall"
if systemctl is-active --quiet firewalld 2>/dev/null; then
  line ok "firewalld is running: the agent's network gets its own zone"
  FIREWALL=firewalld
elif command -v nft >/dev/null 2>&1; then
  line ok "nftables: the agent's network gets its own table"
  FIREWALL=nftables
  if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q 'Status: active'; then
    info "ufw is active too: its rules stay, Bootfact adds a table of its own"
  fi
else
  line FAIL "neither firewalld nor nftables: nothing to fence the agent's network with"
  FIREWALL=""
fi

# --- where the backups go -----------------------------------------------------------
echo
echo "The backups' share"
if [[ -z $BACKUP_SHARE ]]; then
  line FAIL "no --backup-share: the agent keeps the backups on an NFS export, never on this host (every VM has a fixed size; the backups grow on the NAS)"
else
  if [[ -n $BRIDGE ]]; then
    agent_from=${AGENT_ADDRESS%/*}${AGENT_RESERVED}
  else
    agent_from="this host's address (the agent is behind libvirt's NAT: the export also needs 'insecure')"
  fi
  # What the NAS allows can't be seen from here: said as a need, not as "ok"
  # (found 2026-11-23: an export squashing root passed the plan as ok).
  info "$BACKUP_SHARE must be read-write for $agent_from, root not squashed: not checked from"
  info "this host; the agent's first boot checks it, and the install stops if it is not"
  [[ $DESK -eq 1 ]] && info "and $BACKUP_SHARE/vmbackup exported read-only to the desk's ${DESK_ADDRESS%/*}${DESK_RESERVED} alone (the desk refuses a share it can write)"
  share_server=${BACKUP_SHARE%%:*}
  if timeout 3 bash -c "exec 3<>/dev/tcp/$share_server/2049" 2>/dev/null; then
    line ok "$share_server answers on NFS (2049) from this host"
  else
    line WARN "$share_server does not answer on NFS (2049) from this host: the agent's first boot mounts it, and the install stops if it cannot"
  fi
fi

# --- the manager's own backup -----------------------------------------------------
echo
echo "The manager's own backup"
if [[ -n $MANAGER_BACKUP_SHARE ]]; then
  recipient_says=$(openssl x509 -noout -subject -fingerprint -sha256 -in "$MANAGER_BACKUP_RECIPIENT" 2>/dev/null \
    | sed -E 's/^subject=[[:space:]]*//; s/^sha256 Fingerprint=/SHA-256 /I' | paste -sd ',' | sed 's/,/, /')
  line ok "daily to $MANAGER_BACKUP_SHARE, its accounts and secrets sealed to $recipient_says"
  if [[ -n $BRIDGE ]]; then
    manager_from=${MANAGER_ADDRESS%/*}${MANAGER_RESERVED}
  else
    manager_from="this host's address (the manager is behind libvirt's NAT: the export also needs 'insecure')"
  fi
  info "$MANAGER_BACKUP_SHARE must be read-write for $manager_from, root not squashed: not checked"
  info "from this host; the manager's first backup, during the install, checks it"
  backup_server=${MANAGER_BACKUP_SHARE%%:*}
  if timeout 3 bash -c "exec 3<>/dev/tcp/$backup_server/2049" 2>/dev/null; then
    line ok "$backup_server answers on NFS (2049) from this host"
  else
    line WARN "$backup_server does not answer on NFS (2049) from this host: the manager's first backup needs it, and the install stops if it fails"
  fi
else
  line WARN "not set up: keep a copy of the manager's VM disk off this host (docs/kvm/INSTALL.md, \"Protect the manager\"), or install with --manager-backup-share and --manager-backup-recipient"
fi

# --- what libvirt holds (root only) ---------------------------------------------
echo
echo "Guests"
if [[ $UID_NOW -ne 0 ]] || [[ -z ${LIBVIRT:-} ]]; then
  line WARN "not checked (needs root and libvirt)"
else
  domains=$(virsh list --all --name 2>/dev/null | sed '/^$/d')
  if [[ -z $domains ]]; then
    line ok "no guests yet: nothing to back up, but the install works"
  else
    while IFS= read -r dom; do
      [[ $dom == "$MANAGER_NAME" || $dom == "$AGENT_NAME" ]] && { info "$dom: Bootfact itself (not backed up by itself)"; continue; }
      # One tag per line first, so a disk's own type= is never read as its format.
      formats=$(virsh dumpxml "$dom" 2>/dev/null | sed 's/>[[:space:]]*</>\n</g' \
        | awk '/<disk / {d = ($0 ~ /device=.disk./)} d && /<driver / {match($0, / type=.[a-z0-9]+./); print substr($0, RSTART+7, RLENGTH-8); d=0}' \
        | sort | uniq -c | awk '{printf "%s %s, ", $1, $2}' | sed 's/, $//')
      if [[ $formats == *raw* ]]; then
        line WARN "$dom: disks ${formats:-unknown}: a raw disk is copied whole every night (incrementals need qcow2)"
      else
        line ok "$dom: disks ${formats:-none}: incremental backups"
      fi
    done <<< "$domains"
  fi
  if virsh net-info bootfact >/dev/null 2>&1; then
    NET_EXISTS=1
    info "the network 'bootfact' already exists (another agent's, or an earlier install's): it is reused"
  fi
  for vm in "$MANAGER_NAME" "$AGENT_NAME" "$DESK_NAME"; do
    if virsh dominfo "$vm" >/dev/null 2>&1; then
      line FAIL "a guest named '$vm' already exists: remove the earlier install first (--remove)"
    fi
  done
  if [[ -f $IMAGES_DIR/$AGENT_NAME-backups.qcow2 ]]; then
    info "an earlier release's backup disk is here ($IMAGES_DIR/$AGENT_NAME-backups.qcow2): this release does"
    info "not use it (the backups go to --backup-share); it is left as it is"
  fi
  if [[ -n $BRIDGE ]] && ! ip link show "$BRIDGE" >/dev/null 2>&1; then
    line FAIL "--bridge $BRIDGE: no such bridge on this host"
  elif [[ -z $BRIDGE ]] && ! virsh net-info default >/dev/null 2>&1; then
    line FAIL "no --bridge and no libvirt network 'default' for the VMs' first network card"
  elif [[ -z $BRIDGE && ! $(virsh net-info default 2>/dev/null) =~ Active:[[:space:]]+yes ]]; then
    # Debian and Ubuntu define it but do not start it.
    line FAIL "libvirt's network 'default' is not running: virsh net-start default && virsh net-autostart default (or use --bridge)"
  fi
  # A fixed address must be free: one that answers already belongs to something.
  for pair in "--address:${MANAGER_ADDRESS%/*}" "--manager-reserved:$MANAGER_RESERVED" "--agent-address:${AGENT_ADDRESS%/*}" "--agent-reserved:$AGENT_RESERVED" \
              "--desk-address:${DESK_ADDRESS%/*}" "--desk-reserved:$DESK_RESERVED"; do
    [[ -n ${pair#*:} ]] || continue
    if ping -c1 -W1 "${pair#*:}" >/dev/null 2>&1; then
      line FAIL "${pair%%:*} ${pair#*:}: something on the LAN answers there already"
    else
      line ok "${pair%%:*} ${pair#*:}: nothing answers there"
    fi
  done
  # With --bridge the choice is made (step 3 names the bridge): no hint.
  if [[ -z $BRIDGE ]]; then
    bridges=$(ip -o link show type bridge 2>/dev/null | awk -F': ' '{print $2}' | grep -v -E '^(virbr|sb-agent)' | tr '\n' ' ')
    if [[ -n $bridges ]]; then
      info "LAN bridges for the manager's web interface: $bridges(--bridge NAME); otherwise libvirt's NAT network"
    else
      info "no LAN bridge: the VMs go on libvirt's NAT network and the web interface is reached through the host"
    fi
  fi
fi

# --- what an install would do ---------------------------------------------------
echo
echo "An install would:"
if [[ ${NET_EXISTS:-0} -eq 1 ]]; then
  info "1. on this host: reuse the private network 'bootfact' (10.255.77.0/24, no forwarding) on a free"
  info "   address, check its ${FIREWALL:-firewall} fence (SSH and NBD 10809-10818 only), and add this agent's key"
  info "   to the account 'bootfact' beside the keys already there (each libvirt only, from its own address)"
else
  info "1. on this host: make the private network 'bootfact' (10.255.77.0/24, no forwarding),"
  info "   fence it with ${FIREWALL:-the firewall} (SSH and NBD 10809-10818 only), add the NVRAM and restore pools,"
  info "   the backup scratch directory and the account 'bootfact' (the agent's key: libvirt only, from its address)"
fi
info "2. download and check the cloud images (Rocky 9, Ubuntu 24.04), into $IMAGES_DIR/bootfact-cache"
info "3. create $MANAGER_NAME (${MANAGER_MEMORY_MIB} MiB, 2 vCPU, 20 GiB) and $AGENT_NAME"
info "   (${AGENT_MEMORY_MIB} MiB, 2 vCPU, 20 GiB; its backups on ${BACKUP_SHARE:-the share}), on ${BRIDGE:-the NAT network 'default'}"
info "   and on 'bootfact'; each installs itself on first boot (10-20 minutes)"
if [[ -n $MANAGER_ADDRESS$MANAGER_RESERVED$AGENT_ADDRESS$AGENT_RESERVED$DESK_ADDRESS$DESK_RESERVED ]]; then
  manager_said=${MANAGER_ADDRESS:-from DHCP}
  [[ -n $MANAGER_RESERVED ]] && manager_said="$MANAGER_RESERVED from DHCP (reserved for $MANAGER_MAC)"
  agent_said=${AGENT_ADDRESS:-from DHCP}
  [[ -n $AGENT_RESERVED ]] && agent_said="$AGENT_RESERVED from DHCP (reserved for $AGENT_MAC)"
  desk_said=${DESK_ADDRESS:+, the desk $DESK_ADDRESS}
  [[ -n $DESK_RESERVED ]] && desk_said=", the desk $DESK_RESERVED from DHCP (reserved for $DESK_MAC)"
  info "   LAN addresses: the manager $manager_said, the agent $agent_said$desk_said${LAN_GATEWAY:+;}"
  [[ -z $LAN_GATEWAY ]] || info "   gateway $LAN_GATEWAY, DNS ${LAN_DNS//,/, }"
fi
if [[ $DESK -eq 1 ]]; then
  info "   and $DESK_NAME, the Operator Desktop (${DESK_MEMORY_MIB} MiB, 2 vCPU, ${DESK_SYSTEM_GIB} GiB, a ${DESK_SCRATCH_GIB} GiB thin"
  info "   scratch disk), at ${DESK_ADDRESS%/*}${DESK_RESERVED}: it mounts the backups read-only from $BACKUP_SHARE/vmbackup"
  info "   and reboots once into its updated system"
  info "4. print the web address and the first administrator's password, and the desk's address and"
  info "   its account's password, once"
else
  info "4. print the web address and the first administrator's password, once"
fi
info "   (a key into the manager stays here, root-only, for --reset-admin-password)"
if [[ -n $MANAGER_BACKUP_SHARE ]]; then
  info "5. on the manager: back itself up daily at 03:30 to $MANAGER_BACKUP_SHARE (7 kept), the first"
  info "   backup during the install"
fi
echo
if (( FAILS > 0 )); then
  echo "Not ready: $FAILS problem(s) above would stop an install$( (( WARNS > 0 )) && echo ", $WARNS warning(s)")."
  exit 1
fi
echo "Ready for an install$( (( WARNS > 0 )) && echo " ($WARNS warning(s) above)")."
[[ $PLAN -eq 1 ]] && exit 0
[[ $UID_NOW -eq 0 ]] || { echo "The install itself must run as root." >&2; exit 1; }
install_now   # defined above; exits
