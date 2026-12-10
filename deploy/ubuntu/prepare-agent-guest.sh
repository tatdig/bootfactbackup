#!/usr/bin/env bash
#
# Prepare a stock Ubuntu 24.04 guest to become a vmbackup agent template.
#
# Runs *inside* the guest, as root. It is the Ubuntu counterpart of
# deploy/agent/build-agent-template.sh: that script builds an OS from scratch,
# this one takes an installed Ubuntu and turns it into the same kind of template.
#
#   prepare-agent-guest.sh                 prepare (packages, network, boot, agent)
#   prepare-agent-guest.sh --verify        report on the state, change nothing
#   prepare-agent-guest.sh --seal          last step before imaging: identity
#   prepare-agent-guest.sh --seal --lock-admin
#   prepare-agent-guest.sh --appliance     a running agent, not a template: the
#                                          packages and the agent payload only
#                                          (the KVM release's first boot)
#
# No VDDK (TODO P25, 2026-10-27): a vmware site reads and writes vSphere disks by
# hot-add with nbdkit's file plugin, which the packages phase installs. VMware's
# licensed VDDK is not part of the agent build any more.
#
# Why the phases are separate: everything except --seal can run while the guest is
# still in use, and --seal is the only irreversible one (it removes the SSH host
# keys and the admin password), so it belongs immediately before the disk is
# captured, once verification has passed.
#
# What this removes, and what has to replace it
# ---------------------------------------------
# The template purges cloud-init. On Ubuntu cloud-init is not decoration: it is
# what generates the SSH host keys, resets the machine identity, grows the root
# filesystem into a bigger disk, and writes the network configuration. Removing it
# without replacing those four jobs produces a clone that boots, cannot be reached,
# and cannot grow. Each is replaced explicitly below:
#
#   host keys   -> vmbackup-ssh-host-keys.service (there is NO sshd-keygen.service
#                  on Ubuntu as there is on RHEL; without this the clone's sshd
#                  has no keys and refuses to start)
#   identity    -> machine-id truncated in --seal
#   disk growth -> x-systemd.growfs on the root mount, plus vmbackup-agent-init's
#                  sfdisk path, plus the `parted` package that path measures with
#   network     -> a name-agnostic netplan file (the installer's is bound to the
#                  interface name cloud-init happened to see: ens18, ens33, eth0)
#
set -euo pipefail

STAGE="${VMB_STAGE:-/tmp/vmbackup-stage}"
HOSTNAME_NEW="vmbackup-agent"
MODE="prepare"
LOCK_ADMIN=0
DEPLOY_KEY=""
FAILURES=0

log()  { printf '\n\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mWARN:\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

# A check that never lies: it says what it looked at, and it counts.
check() { # check <description> <command...>
  local what="$1"; shift
  if "$@" >/dev/null 2>&1; then
    printf '  \033[1;32mok\033[0m    %s\n' "$what"
  else
    printf '  \033[1;31mFAIL\033[0m  %s\n' "$what"
    FAILURES=$((FAILURES + 1))
  fi
}
check_absent() { # check_absent <description> <path>
  if [[ ! -e "$2" ]]; then printf '  \033[1;32mok\033[0m    %s\n' "$1"
  else printf '  \033[1;31mFAIL\033[0m  %s (still at %s)\n' "$1" "$2"; FAILURES=$((FAILURES + 1)); fi
}

# A driver is available at boot either because the kernel has it built in or
# because the initramfs carries it as a module. Looking only at the initramfs
# listing reports a working template as broken: Ubuntu builds virtio, virtio_pci
# and virtio_blk into its kernel, so they legitimately appear nowhere in the
# initramfs. This reports which of the two it found, and only fails on neither.
#
# It matches against INITRD_LISTING rather than piping lsinitramfs into `grep -q`:
# under `set -o pipefail`, grep -q exiting on its first match gives lsinitramfs a
# SIGPIPE, and the pipeline then reports failure *because it succeeded early*. That
# made this check claim four present drivers were missing.
INITRD_LISTING=""
driver_ok() { # driver_ok <description> <config-symbol> <module-name>
  local what="$1" sym="$2" mod="$3" k; k="$(uname -r)"
  if grep -qE "^${sym}=y" "/boot/config-$k" 2>/dev/null; then
    printf '  \033[1;32mok\033[0m    %s (built into the kernel)\n' "$what"; return 0
  fi
  if grep -qE "^${sym}=m" "/boot/config-$k" 2>/dev/null &&
     [[ "$INITRD_LISTING" == *"/$mod.ko"* || "$INITRD_LISTING" == *"/$mod.ko."* ]]; then
    printf '  \033[1;32mok\033[0m    %s (module in the initramfs)\n' "$what"; return 0
  fi
  printf '  \033[1;31mFAIL\033[0m  %s (neither built in nor in the initramfs)\n' "$what"
  FAILURES=$((FAILURES + 1))
  # Deliberately zero: a failed check is counted and reported at the end, and must
  # not abort the run under `set -e` before the rest has been looked at.
  return 0
}

usage() { sed -n '3,20p' "$0" | sed 's/^# \{0,1\}//'; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --stage)      STAGE="${2:?--stage needs a directory}"; shift 2 ;;
    --hostname)   HOSTNAME_NEW="${2:?--hostname needs a name}"; shift 2 ;;
    --seal)       MODE="seal"; shift ;;
    --verify)     MODE="verify"; shift ;;
    --appliance)  MODE="appliance"; shift ;;
    --lock-admin) LOCK_ADMIN=1; shift ;;
    --build-key|--deploy-key) DEPLOY_KEY="${2:?--build-key needs a file}"; shift 2 ;;
    --vddk-archive|--vddk-tree)
                  die "$1: VDDK is no longer part of the agent build; a vmware site reads by hot-add (TODO P25)" ;;
    -h|--help)    usage; exit 0 ;;
    *)            die "unknown option: $1 (try --help)" ;;
  esac
done

[[ $EUID -eq 0 ]] || die "run me as root: sudo $0"
# shellcheck disable=SC1091
. /etc/os-release
[[ "${ID:-}" == "ubuntu" ]] || die "this prepares Ubuntu, but found ID=${ID:-unknown}"
[[ "${VERSION_ID:-}" == "24.04" ]] || warn "expected Ubuntu 24.04, found ${VERSION_ID:-unknown}; continuing"
[[ -d /target ]] && die "this is the live installer (it has /target), not an installed system"

# ---------------------------------------------------------------------------
# prepare
# ---------------------------------------------------------------------------
phase_packages() {
  log "Packages: the agent's tools, minus what a template should not carry"
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq

  # qemu-guest-agent / open-vm-tools / the hyperv daemons: one template must be
  # able to answer all three hypervisors, and vmbackup-agent-init enables whichever
  # one the site turns out to be.
  # parted: vmbackup-agent-init measures the partition table with `parted --machine`
  # before growing it. Ubuntu does not install parted by default, so a template
  # without it grows nothing (the RHEL template got it as a dependency of dracut).
  # netplan.io is in this list for a reason that is not obvious: on Ubuntu Server
  # it arrives as a *dependency of cloud-init*, so purging cloud-init below makes
  # it "no longer required" and autoremove takes it - and with it the only thing
  # that turns /etc/netplan into a networkd configuration. The guest then boots
  # with no network and the failure looks like a NIC fault. Installing it here,
  # explicitly, is what marks it wanted in its own right.
  # ClamAV's own freshclam and clamd masked before the packages arrive, which would
  # enable and start them: only the manager fetches signatures, and a resident clamd
  # holds about 1 GB (more than a 512 MiB agent has). The weekly scan starts a clamd
  # of its own (vmbackup-agent-init sets it up). Links, not systemctl: they work
  # whether this runs in the booted guest or in a chroot.
  local unit
  for unit in clamav-freshclam.service clamav-daemon.service clamav-daemon.socket; do
    ln -sf /dev/null "/etc/systemd/system/$unit"
  done
  apt-get install -y -qq --no-install-recommends \
    openssh-server qemu-guest-agent open-vm-tools nfs-common rsync qemu-utils \
    python3-venv python3 ca-certificates parted cloud-guest-utils netplan.io tar gzip \
    auditd audispd-plugins rsyslog \
    libvirt-clients libnbd-bin python3-libnbd nbdkit nbdkit-plugin-python clamav clamav-daemon clamdscan
  # nbdkit: a vmware site serves each hot-added disk with its file plugin and an
  # incremental through its extentlist filter (TODO P25) - no VDDK needed.
  # libvirt-clients, libnbd-bin and python3-libnbd: a plain KVM host's agent
  # (hypervisor libvirt, deploy/libvirt) drives the host with virsh and reads the
  # disks over NBD; the capture is declared only when all three are there.
  # nbdkit-plugin-python: instant recovery (TODO P30) serves a stored run to the
  # host as one read-only disk through the desks' chain view plugin.
  # clamav, clamav-daemon, clamdscan (only recommended by clamav-daemon, so named:
  # this list takes no recommends): the weekly scan of the agent's own system (deploy/clamav),
  # on every core through a clamd of its own, with the signatures the manager sends;
  # the packages' own freshclam and clamd services are masked (above).

  # Hyper-V's integration services (the Ubuntu names for hyperv-daemons). A missing
  # meta-package must not sink the build, but it must not pass unremarked either.
  local m
  for m in linux-cloud-tools-virtual linux-tools-virtual; do
    if apt-get install -y -qq --no-install-recommends "$m"; then
      log "  installed $m"
    else
      warn "$m could not be installed: Hyper-V integration will be incomplete"
    fi
  done

  # Packages the template needs in their own right, which would otherwise be swept
  # away with cloud-init as "automatically installed" dependencies.
  #   cloud-guest-utils -> growpart
  #   netplan.io        -> the netplan generator (see above)
  apt-mark manual cloud-guest-utils netplan.io >/dev/null 2>&1 || true

  local p purge=""
  # A running appliance (--appliance) keeps cloud-init: it is what booted this VM
  # and set its network, and it is running this very script.
  [[ "$MODE" == "appliance" ]] && return 0
  for p in cloud-init snapd unattended-upgrades popularity-contest landscape-common fwupd byobu; do
    if dpkg -l "$p" 2>/dev/null | grep -q '^ii'; then purge="$purge $p"; fi
  done
  if [[ -n "$purge" ]]; then
    log "  purging:$purge"
    # unattended-upgrades on a template means every clone patches itself at its own
    # convenience; the estate is patched deliberately instead.
    apt-get purge -y -qq $purge
  fi
  apt-get autoremove -y -qq --purge
}

phase_swap() {
  log "Swap: a template ships without it (the RHEL template has none either)"
  swapoff -a 2>/dev/null || true
  # /swap.img is 2 GiB of the 4.4 GiB this guest had used - the single biggest
  # thing "minimise" can remove, and it is removed by policy anyway.
  rm -f /swap.img
  if grep -qE '^[^#].*[[:space:]]swap[[:space:]]' /etc/fstab; then
    sed -i -E '/^[^#].*[[:space:]]swap[[:space:]]/d' /etc/fstab
  fi
  systemctl daemon-reload
}

phase_growfs() {
  log "Root growth: a clone is given a bigger disk than the template's"
  # The deployed VM is usually handed a larger disk. vmbackup-agent-init grows the
  # partition; this flag is what grows the filesystem to fill it on the reboot that
  # follows, and it is what vmbackup-agent-init itself checks for.
  if ! grep -qE '^[^#].*[[:space:]]/[[:space:]]+ext4[[:space:]]+[^[:space:]]*x-systemd\.growfs' /etc/fstab; then
    sed -i -E 's|^([^#][^[:space:]]*[[:space:]]+/[[:space:]]+ext4[[:space:]]+)([^[:space:]]+)|\1\2,x-systemd.growfs|' /etc/fstab
  fi
  systemctl daemon-reload
  grep -E '^[^#].*[[:space:]]/[[:space:]]' /etc/fstab | sed 's/^/    /'
}

phase_netplan() {
  log "Network: name-agnostic DHCP, because a clone may get a different NIC name"
  # The installer's file is bound to whatever interface name cloud-init saw. On this
  # guest that is ens18; a clone on VMware or Hyper-V sees ens33, eth0, or worse.
  cat > /etc/netplan/01-vmbackup-agent.yaml <<'YAML'
# Managed by the vmbackup agent template. Deliberately name-agnostic: the same
# image is deployed on KVM (ens*), VMware and Hyper-V (eth*, ens*), and the
# interface name the firmware hands out is not ours to predict.
network:
  version: 2
  renderer: networkd
  ethernets:
    vmb-any-en:
      match: {name: "en*"}
      dhcp4: true
      dhcp6: false
      optional: true
    vmb-any-eth:
      match: {name: "eth*"}
      dhcp4: true
      dhcp6: false
      optional: true
YAML
  chmod 0600 /etc/netplan/01-vmbackup-agent.yaml
  rm -f /etc/netplan/50-cloud-init.yaml

  # Validate against a throwaway root: `netplan generate` on the live system writes
  # into /run/systemd/network, which systemd-networkd watches - it would reconfigure
  # the interface this session is running over.
  local tmp; tmp="$(mktemp -d)"
  mkdir -p "$tmp/etc/netplan"
  cp /etc/netplan/01-vmbackup-agent.yaml "$tmp/etc/netplan/"
  if netplan generate --root-dir "$tmp" >/dev/null 2>&1; then
    if grep -q 'DHCP=yes' "$tmp"/run/systemd/network/*.network 2>/dev/null; then
      log "  netplan renders DHCP for the wildcard match ($(ls "$tmp"/run/systemd/network/ | tr '\n' ' '))"
    else
      warn "netplan generated no DHCP stanza; inspect /etc/netplan/01-vmbackup-agent.yaml"
    fi
  else
    warn "could not validate netplan offline; it will be exercised by the clone boot test"
  fi
  rm -rf "$tmp"
}

phase_initramfs() {
  log "initramfs: drivers for all three hypervisors, not just the one we build on"
  install -d -m 0755 /etc/initramfs-tools/conf.d
  # "most" is the generic set; "dep" would build a host-only initramfs that boots
  # on this hypervisor and nowhere else.
  cat > /etc/initramfs-tools/conf.d/90-vmbackup-template.conf <<'EOF'
# A template is built on one hypervisor and booted on another, so the initramfs
# must carry the storage and network drivers for all of them (MODULES=most).
MODULES=most
EOF
  : > /etc/initramfs-tools/modules
  local m where builtin=""
  for m in virtio_pci virtio_blk virtio_scsi virtio_net vmw_pvscsi vmxnet3 \
           hv_vmbus hv_storvsc hv_netvsc hv_utils hv_balloon mptspi; do
    where="$(modinfo -n "$m" 2>/dev/null || true)"
    if [[ "$where" == /* ]]; then
      echo "$m" >> /etc/initramfs-tools/modules
    elif [[ -n "$where" ]]; then
      # Built into this kernel (its modinfo path is the literal "(builtin)"):
      # Ubuntu builds virtio, virtio_pci and virtio_blk in, which is also why a
      # check for them cannot look at the initramfs listing alone.
      builtin="$builtin $m"
    else
      warn "$m does not exist in kernel $(uname -r)"
    fi
  done
  [[ -n "$builtin" ]] && log "  built into the kernel, so not loadable here:$builtin"
  update-initramfs -u -k all >/dev/null
  log "  rebuilt: $(ls /boot/initrd.img-* 2>/dev/null | tr '\n' ' ')"
}

phase_grub() {
  log "Bootloader: console on both VGA and serial, and a path fresh firmware can find"
  set_grub() {
    local k="$1" v="$2"
    if grep -qE "^${k}=" /etc/default/grub; then
      sed -i -E "s|^${k}=.*|${k}=${v}|" /etc/default/grub
    else
      printf '%s=%s\n' "$k" "$v" >> /etc/default/grub
    fi
  }
  # Both consoles: a Proxmox guest whose kernel logs only to ttyS0 shows a black
  # VNC screen, and one that logs only to tty0 is silent on the serial console.
  # The Rocky template had console=ttyS0 alone, which is half of why its Proxmox
  # failure was so hard to read.
  set_grub GRUB_CMDLINE_LINUX '"console=tty0 console=ttyS0,115200"'
  # A short visible menu: a template is cloned and then debugged by somebody who
  # did not build it.
  set_grub GRUB_TIMEOUT 3
  set_grub GRUB_TIMEOUT_STYLE menu
  set_grub GRUB_DISABLE_OS_PROBER true
  set_grub GRUB_DISABLE_RECOVERY true
  update-grub >/dev/null

  # The removable-media fallback. The installer registers an NVRAM boot entry
  # pointing at EFI/ubuntu/shimx64.efi; a *fresh* VM created from this image has a
  # fresh, empty NVRAM, and firmware then falls back to EFI/BOOT/BOOTX64.EFI on the
  # ESP. Ubuntu's installer does not create that path, RHEL's build did create it,
  # and a template without it only boots where an NVRAM entry already exists.
  local esp=/boot/efi src=/boot/efi/EFI/ubuntu dst=/boot/efi/EFI/BOOT
  if [[ -d "$src" ]]; then
    install -d -m 0755 "$dst"
    local f
    for f in shimx64.efi grubx64.efi mmx64.efi fbx64.efi BOOTX64.CSV grub.cfg; do
      [[ -f "$src/$f" ]] && cp -a "$src/$f" "$dst/$f"
    done
    [[ -f "$dst/BOOTX64.EFI" ]] || cp -a "$src/shimx64.efi" "$dst/BOOTX64.EFI"
    log "  EFI fallback written: $(ls "$dst" | tr '\n' ' ')"
  else
    warn "$src does not exist: fresh firmware would have no fallback path to boot"
  fi
  [[ -n "$esp" ]] || true
}

# The half of cloud-init that no Ubuntu package replaces.
phase_ssh_keys_unit() {
  log "SSH host keys: Ubuntu has no sshd-keygen unit, so a clone must get one"
  cat > /etc/systemd/system/vmbackup-ssh-host-keys.service <<'EOF'
[Unit]
Description=Generate SSH host keys if missing (vmbackup agent template)
# On RHEL this job is sshd-keygen@.service. Ubuntu has no such unit: host keys are
# generated by the openssh-server postinst and, on cloud images, by cloud-init -
# which this template purges. Without this unit a clone boots with no host keys,
# and Ubuntu socket-activates sshd, so every connection spawns a daemon that reads
# the keys from disk and dies without them.
#
# Before=ssh.socket is deliberately absent. ssh.socket is pulled in by
# sockets.target, which starts before multi-user.target pulls this unit; ordering
# this unit before the socket forms a cycle, and systemd breaks such a cycle by
# not starting the socket at all - measured on the first build as a refused
# connection on port 22, with the unit enabled and the keys present.
Before=ssh.service
ConditionPathExists=!/etc/ssh/ssh_host_ed25519_key

[Service]
Type=oneshot
ExecStart=/usr/bin/ssh-keygen -A

[Install]
WantedBy=multi-user.target
EOF
  # The unit above covers boot. This covers the connection that arrives while the
  # boot transaction is still running: whichever path starts sshd, the keys it is
  # about to read are generated first. Both names are installed because whether
  # sshd is socket-activated per connection (ssh@.service) or once from the socket
  # (ssh.service) is a detail of the distribution, and a drop-in for a unit that
  # does not exist is simply ignored.
  local u
  for u in ssh.service ssh@.service; do
    install -d -m 0755 "/etc/systemd/system/$u.d"
    cat > "/etc/systemd/system/$u.d/10-host-keys.conf" <<'EOF'
[Service]
ExecStartPre=-/usr/bin/ssh-keygen -A
EOF
  done
  systemctl daemon-reload
  systemctl enable vmbackup-ssh-host-keys.service >/dev/null 2>&1
}

phase_agent() {
  log "Agent payload: the manager's scripts, installed but inert"
  [[ -d "$STAGE" ]] || die "no staged payload at $STAGE"
  [[ -f "$STAGE/vmbackup-pkg.tgz" ]] || die "$STAGE/vmbackup-pkg.tgz is missing"

  install -d -m 0755 /opt/vmbackup
  tar xzf "$STAGE/vmbackup-pkg.tgz" -C /opt/vmbackup
  # The runner runs as operator and reads the package from here; a package copied as root
  # with a restrictive umask is unreadable to it (a failure this estate has had).
  chmod -R a+rX /opt/vmbackup
  [[ -x /opt/vmbackup/venv/bin/python ]] || python3 -m venv /opt/vmbackup/venv
  # PyYAML for the schedule, from the release's requirements.lock staged beside the
  # package: its version, and PyPI's file only when it matches its hash - this runs
  # as root, and PyPI signs nothing.
  local lock="$STAGE/requirements.lock" want
  if [[ -f "$lock" ]]; then
    want=$(mktemp)
    awk '/^[A-Za-z]/ { keep = tolower($1) ~ /^pyyaml==/ } keep' "$lock" > "$want"
    [[ $(grep -c '==' "$want") -eq 1 ]] || die "$lock does not pin PyYAML"
    /opt/vmbackup/venv/bin/pip install --quiet --disable-pip-version-check --require-hashes --no-deps -r "$want"
    rm -f "$want"
  elif [[ "$MODE" == "appliance" ]]; then
    die "no requirements.lock staged in $STAGE: an appliance takes no library unchecked"
  else
    warn "no requirements.lock staged in $STAGE: PyYAML comes from PyPI unchecked (stage deploy/requirements.lock)"
    /opt/vmbackup/venv/bin/pip install --quiet --disable-pip-version-check pyyaml
  fi
  chmod -R a+rX /opt/vmbackup

  # push holds captured bytes; operator runs the jobs. Both with locked passwords.
  id -u push >/dev/null 2>&1 || useradd --system --create-home --home-dir /home/push --shell /bin/bash push
  # The admin account is `operator` (admin on the agents built before 2026-10-15). Some
  # distributions ship a system account of that name (RHEL: uid 11, home /root,
  # primary group root); reusing it would hand the agent's queue to the root group,
  # so a pre-existing one that is not ours stops the build instead.
  if getent passwd operator >/dev/null; then
    [[ "$(getent passwd operator | cut -d: -f6)" == "/home/operator" ]] \
      || die "this system already has an 'operator' account that is not the agent's (home $(getent passwd operator | cut -d: -f6)); remove it first"
  elif getent group operator >/dev/null; then
    # Ubuntu ships a system *group* called operator (gid 37, no members): useradd
    # then refuses ("group operator exists"), and so did cloud-init's user module
    # (measured building ACME-KVM's agent 2026-10-18). The account takes that group.
    useradd --create-home --home-dir /home/operator --shell /bin/bash --gid operator operator
  else
    useradd --create-home --home-dir /home/operator --shell /bin/bash operator
  fi

  install -d -m 0700 -o push -g push /home/push/.ssh /home/push/incoming
  install -d -m 0755 /var/log/vmbackup
  install -d -m 0755 /etc/vmbackup
  install -d -m 0755 /mnt/msshare            # the repository mount point
  install -d -m 0755 /home/push/bootcheck    # the jobs unit's ReadWritePaths needs it
  install -d -m 0770 -o operator -g operator /var/lib/vmbackup/jobs
  install -d -m 0755 -o root -g root /var/lib/vmbackup/results
  # The report is read by the appliance through operator's forced `cat`, so operator must be
  # able to traverse the directory holding it. `install -d` leaves the parent at
  # 0750 here, and the fetch then fails with "Permission denied" on a file the
  # agent has just written - measured on the first Proxmox agent, where the
  # working RHEL agent has 0755.
  chmod 0755 /var/lib/vmbackup
  install -d -m 0700 -o operator -g operator /home/operator/.ssh

  # push stays empty: the hypervisor's push key is installed per site. operator gets the
  # build key, because without one a deployed agent has no way in at all - the
  # template ships no passwords, and reaching it through the hypervisor is not
  # available everywhere (the QEMU guest agent works on Proxmox, Hyper-V needs
  # fcopy, VMware needs guest operations and guest credentials). The RHEL template
  # ships a build key for exactly this reason, and operator is put in sudo so that
  # whoever holds it can actually configure the agent. That is for the build only
  # (Hardening 4e): once vmbackup-agent-init has run, deploy/admins/seal-machine.sh
  # --agent hands the agent to the administrators and takes operator's sudo and
  # this key away. Use a build key, not one that stays in use.
  local f
  : > /home/push/.ssh/authorized_keys
  chmod 0600 /home/push/.ssh/authorized_keys
  chown push:push /home/push/.ssh/authorized_keys
  install -d -m 0700 -o operator -g operator /home/operator/.ssh
  if [[ -n "$DEPLOY_KEY" ]]; then
    [[ -f "$DEPLOY_KEY" ]] || die "$DEPLOY_KEY does not exist"
    cat "$DEPLOY_KEY" > /home/operator/.ssh/authorized_keys
    usermod -aG sudo operator
    # The key gets the operator in; this lets them actually configure the agent.
    # It is what the live RHEL agent has (/etc/sudoers.d/acme-nopasswd), and operator has
    # no password in this image, so without it sudo has nothing to ask for.
    printf 'operator ALL=(ALL) NOPASSWD:ALL\n' > /etc/sudoers.d/operator-nopasswd
    chmod 0440 /etc/sudoers.d/operator-nopasswd
    log "  installed the build key for operator, put operator in sudo, and granted NOPASSWD"
  else
    : > /home/operator/.ssh/authorized_keys
    warn "no --build-key: this image has no login path once deployed; only a hypervisor channel could reach it"
  fi
  chmod 0600 /home/operator/.ssh/authorized_keys
  chown operator:operator /home/operator/.ssh/authorized_keys

  for f in site-intake.py site-jobs.py site-bootcheck.py; do
    install -m 0755 "$STAGE/$f" "/usr/local/bin/vmbackup-${f%.py}.py"
  done
  # Hyper-V's push schedule: not in the KVM release, so only when staged.
  if [ -f "$STAGE/site-schedule.py" ]; then
    install -m 0755 "$STAGE/site-schedule.py" /usr/local/bin/vmbackup-site-schedule.py
  fi
  install -m 0755 "$STAGE/vmbackup-agent-jobs-forced" /usr/local/bin/vmbackup-agent-jobs-forced
  install -m 0755 "$STAGE/vmbackup-agent-init"        /usr/local/bin/vmbackup-agent-init
  # Instant recovery's chain view (vmbackup.instantview, TODO P30), when staged.
  if [ -f "$STAGE/vmbackup-chainview.py" ]; then
    install -d -m 0755 /usr/local/lib/vmbackup
    install -m 0644 "$STAGE/vmbackup-chainview.py" /usr/local/lib/vmbackup/chainview.py
  fi
  install -m 0644 "$STAGE"/vmbackup-*.service "$STAGE"/vmbackup-*.timer /etc/systemd/system/

  systemctl daemon-reload
  # Inert until vmbackup-agent-init is told which site this is. A template that
  # starts pushing or capturing on first boot would report as an agent before
  # anybody has said which site it belongs to.
  systemctl disable --now vmbackup-intake.timer vmbackup-schedule.timer \
    vmbackup-bootcheck.timer vmbackup-jobs.timer 2>/dev/null || true

  # The audit trail every agent keeps (vmbackup-logging baseline): root's commands
  # and deletes under /mnt into the journal, closed hourly for the manager's pull.
  # Forwarding is per site, set at the seal: none in the template, rsyslog off.
  install -m 0755 -o root -g root /opt/vmbackup/vmbackup/agentlogging.py /usr/local/sbin/vmbackup-logging
  /usr/local/sbin/vmbackup-logging baseline
  /usr/local/sbin/vmbackup-logging off
  systemctl disable --now rsyslog >/dev/null 2>&1 || true

  /opt/vmbackup/venv/bin/python - <<'PY'
import sys
sys.path.insert(0, "/opt/vmbackup")
import vmbackup.protocol, vmbackup.sitejobs
print("    the agent package imports under the venv's python")
PY
}

# ---------------------------------------------------------------------------
# seal - the irreversible one, immediately before the disk is captured
# ---------------------------------------------------------------------------
phase_seal() {
  log "Sealing identity: everything a clone must not share with its siblings"
  [[ -x /opt/vmbackup/venv/bin/python ]] || die "the agent payload is not installed; run prepare first"

  log "  hostname -> $HOSTNAME_NEW"
  hostnamectl set-hostname "$HOSTNAME_NEW"
  if grep -qE '^127\.0\.1\.1' /etc/hosts; then
    sed -i -E "s|^127\.0\.1\.1.*|127.0.1.1\t$HOSTNAME_NEW|" /etc/hosts
  else
    printf '127.0.1.1\t%s\n' "$HOSTNAME_NEW" >> /etc/hosts
  fi

  log "  machine-id cleared (systemd regenerates it on first boot)"
  chmod 0644 /etc/machine-id
  : > /etc/machine-id
  chmod 0444 /etc/machine-id

  log "  SSH host keys removed; vmbackup-ssh-host-keys.service regenerates them"
  rm -f /etc/ssh/ssh_host_*

  # Root gets its break-glass password per machine at the seal (set-breakglass.sh);
  # one set while building would be shared by every clone.
  usermod --password '!' root
  log "  root locked (each deployed agent gets its own sealed break-glass password)"

  rm -f /var/lib/systemd/random-seed
  rm -rf /var/lib/cloud /etc/cloud
  rm -f /root/.bash_history /home/*/.bash_history
  rm -f /etc/apt/apt.conf.d/20auto-upgrades

  if [[ "$LOCK_ADMIN" == "1" && -n "$(getent passwd helper || true)" ]]; then
    # The build account's password is known to whoever built the template. Shipping
    # it inside every clone would give the whole estate one shared credential; the
    # agent's admin path is operator plus the build key until seal-machine.sh, then
    # the Bootfact administrators.
    passwd -l helper >/dev/null 2>&1 || true
    gpasswd -d helper sudo >/dev/null 2>&1 || true
    rm -f /home/helper/.ssh/authorized_keys
    log "  helper locked out of password login and sudo (use --seal without --lock-admin to keep it)"
  fi

  # Logs, caches and temporary state: they are evidence of the build, not part of
  # the template, and /var/lib/apt/lists alone was 196 MB on this guest.
  find /var/log -type f -exec truncate -s 0 {} + 2>/dev/null || true
  rm -rf /var/log/journal/* /var/log/wtmp /var/log/btmp /var/log/lastlog
  rm -rf /var/lib/apt/lists/*
  apt-get clean
  rm -rf /var/cache/apt/archives/*.deb
  rm -rf "$STAGE"
  rm -rf /tmp/* /var/tmp/* 2>/dev/null || true
}

# ---------------------------------------------------------------------------
# verify - changes nothing, and counts what it cannot confirm
# ---------------------------------------------------------------------------
phase_verify() {
  log "Verifying"
  echo "  os          $(. /etc/os-release; echo "$PRETTY_NAME") / $(uname -r)"
  echo "  filesystem  $(df -h / | awk 'NR==2 {print $3" used of "$2}')"
  # Read once, for driver_ok: see the note on that function about pipefail.
  INITRD_LISTING="$(lsinitramfs "/boot/initrd.img-$(uname -r)" 2>/dev/null || true)"

  check "no swap device is active"            bash -c '[ -z "$(swapon --show --noheadings)" ]'
  check_absent "no /swap.img"                 /swap.img
  check "fstab carries x-systemd.growfs"      grep -qE '^[^#].*[[:space:]]/[[:space:]]+ext4[[:space:]]+[^[:space:]]*x-systemd\.growfs' /etc/fstab
  check "netplan itself is installed"         command -v netplan
  check "netplan config is present"           test -s /etc/netplan/01-vmbackup-agent.yaml
  check_absent "the installer's netplan file is gone" /etc/netplan/50-cloud-init.yaml
  check "cloud-init is not installed"         bash -c '! dpkg -l cloud-init 2>/dev/null | grep -q "^ii"'
  check "snapd is not installed"              bash -c '! dpkg -l snapd 2>/dev/null | grep -q "^ii"'
  check "kernels log to tty0 and ttyS0"       grep -q 'console=tty0 console=ttyS0' /boot/grub/grub.cfg
  check "GRUB's EFI modules are where GRUB looks" bash -c 'ls /boot/grub/x86_64-efi/*.mod >/dev/null 2>&1'
  check "ESP has the fallback BOOTX64.EFI"    test -f /boot/efi/EFI/BOOT/BOOTX64.EFI
  check "ESP fallback has grubx64.efi"        test -f /boot/efi/EFI/BOOT/grubx64.efi
  check "ESP fallback has a grub.cfg"         test -f /boot/efi/EFI/BOOT/grub.cfg
  driver_ok "a VMware SCSI driver (vmw_pvscsi)"    CONFIG_VMWARE_PVSCSI vmw_pvscsi
  driver_ok "a VMware NIC driver (vmxnet3)"        CONFIG_VMXNET3 vmxnet3
  driver_ok "a Hyper-V NIC driver (hv_netvsc)"     CONFIG_HYPERV_NET hv_netvsc
  driver_ok "a Hyper-V storage driver (hv_storvsc)" CONFIG_HYPERV_STORAGE hv_storvsc
  driver_ok "a virtio disk driver (virtio_blk)"    CONFIG_VIRTIO_BLK virtio_blk
  driver_ok "a virtio NIC driver (virtio_net)"     CONFIG_VIRTIO_NET virtio_net
  check "parted is installed (growth needs it)" command -v parted
  check "virsh and nbdcopy (a libvirt site)"   bash -c 'command -v virsh && command -v nbdcopy'
  check "libnbd's Python binding (a libvirt site)" /usr/bin/python3 -c 'import nbd'
  check "nbdkit file plugin + extentlist (a vmware site, hot-add)" nbdkit --filter=extentlist file --dump-plugin
  check "nbdkit python plugin (a libvirt site, instant recovery)" nbdkit python --dump-plugin
  # No VDDK in the build (TODO P25): a left-over library from an older template
  # is worth knowing about: the build ships none, for its licence.
  if [[ -d /usr/lib/vmware-vix-disklib ]]; then
    printf '  \033[1;33mWARN\033[0m  VMware VDDK is still in /usr/lib/vmware-vix-disklib (no longer used: remove it)\n'
  fi
  check "the agent package is installed"      test -d /opt/vmbackup/vmbackup
  check "the agent package is world-readable" bash -c 'su -s /bin/sh operator -c "test -r /opt/vmbackup/vmbackup/protocol.py"'
  check "the venv imports the package"        /opt/vmbackup/venv/bin/python -c 'import sys; sys.path.insert(0,"/opt/vmbackup"); import vmbackup.protocol, vmbackup.sitejobs'
  check "operator exists"                     id -u operator
  check "push exists"                         id -u push
  check "the jobs directory is operator's"    bash -c '[ "$(stat -c "%U:%G" /var/lib/vmbackup/jobs)" = "operator:operator" ]'
  check "operator can traverse /var/lib/vmbackup" bash -c 'su -s /bin/sh operator -c "test -x /var/lib/vmbackup"'
  check "no site.yaml (the agent is inert)"   bash -c '! test -e /etc/vmbackup/site.yaml'
  check "root's commands are audited"         grep -q -- '-k root-exec' /etc/audit/rules.d/90-forensics.rules
  check "audit records reach the journal"     grep -qE '^\s*active\s*=\s*yes' /etc/audit/plugins.d/syslog.conf
  check "the journal closes hourly"           grep -q 'MaxFileSec=1h' /etc/systemd/journald.conf.d/bootfact-offsite.conf
  check "auditd is enabled"                   systemctl is-enabled --quiet auditd
  check "no log forwarding (set at the seal)" bash -c '! grep -lqsE "omfwd|^\s*[^#[:space:]]\S*\s+@{1,2}\S" /etc/rsyslog.d/*.conf'
  check "rsyslog is off (on per site)"        bash -c '! systemctl is-enabled --quiet rsyslog'
  check "the ssh host-key unit is enabled"    bash -c '[ "$(systemctl is-enabled vmbackup-ssh-host-keys.service 2>/dev/null)" = "enabled" ]'
  local t
  for t in vmbackup-intake.timer vmbackup-schedule.timer vmbackup-bootcheck.timer; do
    check "$t is not enabled"                 bash -c "[ \"\$(systemctl is-enabled $t 2>/dev/null)\" != \"enabled\" ]"
  done

  printf '\n'
  if [[ $FAILURES -eq 0 ]]; then
    printf '\033[1;32m%s\033[0m\n' "all checks passed"
  else
    printf '\033[1;31m%d check(s) FAILED\033[0m\n' "$FAILURES"
    return 1
  fi
}

case "$MODE" in
  prepare)
    phase_packages
    phase_swap
    phase_growfs
    phase_netplan
    phase_initramfs
    phase_grub
    phase_ssh_keys_unit
    phase_agent
    log "Prepare complete. Next: verify, then --seal, then capture the disk."
    ;;
  appliance)
    # The KVM release (the project's design notes): this VM is the agent itself, made by
    # bootfact-kvm-install.sh from a cloud image. No template steps: cloud-init
    # set the network, the host keys and the disk; vmbackup-agent-init runs next.
    phase_packages
    phase_agent
    log "Agent payload installed. Next: vmbackup-agent-init."
    ;;
  seal)   phase_seal ;;
  verify) phase_verify ;;
esac
