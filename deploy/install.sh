#!/usr/bin/env bash
#
# Install / upgrade the vmbackup backend: the Python package, the systemd unit
# and the configuration skeleton.
#
# Safe to re-run. It never overwrites an existing config or token.
#
#   install.sh [--ca-file FILE]... [--unsigned]
#
#   --ca-file FILE   an organisation's CA certificate(s) to trust system-wide first
#                    (deploy/trust-ca.sh), so what they signed - an SMTP relay, an S3
#                    endpoint, a Zabbix or syslog server - is reached with its
#                    certificate checked. To give the agents and desks the same CAs,
#                    put the file in /etc/vmbackup/trusted-ca/: every update sends it.
#   --unsigned       install an unpacked release that is not signed (a development
#                    build); it pins no release key, so nothing checks a later one.
#
# From an unpacked release (not a git checkout), the release is checked against its
# SHA256SUMS and its signature first, and a signed one pins the project's keys in
# /etc/vmbackup/release-signers: upgrade-manager.sh then takes a later release only
# signed by one of them, checked by this release's verify-release.sh, which is kept
# in /opt/vmbackup/release-check - never by the new release's own scripts.

set -euo pipefail

CA_FILES=()
UNSIGNED=0
while [[ $# -gt 0 ]]; do
    case "$1" in
        --ca-file) CA_FILES+=("${2:?--ca-file takes a file}"); shift 2 ;;
        --unsigned) UNSIGNED=1; shift ;;
        -h|--help) sed -n '2,22p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) printf 'unknown option: %s (try --help)\n' "$1" >&2; exit 2 ;;
    esac
done

VENV="${VMBACKUP_VENV:-/opt/vmbackup-venv}"
# pip asks PyPI whether it is the newest pip itself: a call home nobody asked for.
export PIP_DISABLE_PIP_VERSION_CHECK=1
CONFIG_DIR="/etc/vmbackup"
CONFIG="${CONFIG_DIR}/config.yaml"
STATE_DIR="/var/lib/vmbackup"
LOG_DIR="/var/log/vmbackup"
INSTALL_ROOT="/opt/vmbackup"
SERVICE="vmbackup-api.service"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
BACKEND_DIR="${REPO_DIR}/backend"

say()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mWARN:\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "This installer must run as root."

# A manager installed from a release pins the keys that signed it, as the KVM and
# the Docker installs do; until 2026-12-03 this one pinned nothing, so its upgrades
# took any release whose SHA256SUMS matched, and update-agents.sh signed that for
# every agent (ultrareview of 0.2.2). A git checkout is the developer's own code.
PINNED="${CONFIG_DIR}/release-signers"
CHECKER="${INSTALL_ROOT}/release-check"
if ! git -C "${REPO_DIR}" rev-parse --git-dir >/dev/null 2>&1; then
    [[ -f "${REPO_DIR}/SHA256SUMS" ]] || die "${REPO_DIR} is neither a git checkout nor an unpacked release (it has no SHA256SUMS)"
    # shellcheck source=source.sh
    . "${SCRIPT_DIR}/source.sh"
    say "Checking the release"
    release_sums "${REPO_DIR}" || die "the release's files do not match its checksums: unpack it again"
    signed=0
    said=$(release_signature "${REPO_DIR}" "${REPO_DIR}/deploy/release-signers") || signed=$?
    case $signed in
        0) printf '  %s\n' "${said:-signed}"
           if [[ -f "$PINNED" ]]; then
               # A new pin comes with an upgrade that went through (release_repin), not a re-run.
               printf '  this manager already pins its release keys in %s: kept\n' "$PINNED"
           else
               printf '  compare that key with the one on https://www.bootfact.org/: if it differs, stop here\n'
               [[ -d "${CONFIG_DIR}" ]] || install -d -m 0750 "${CONFIG_DIR}"
               install -m 0444 "${REPO_DIR}/deploy/release-signers" "$PINNED"
               printf '  pinned the release keys in %s\n' "$PINNED"
           fi ;;
        2) [[ $UNSIGNED -eq 1 ]] || die "the release is not signed: a development build (add --unsigned to install it anyway)"
           warn "NOT SIGNED: a development build (--unsigned); no release key is pinned" ;;
        *) die "the release's signature does not match its files: download it again" ;;
    esac
    # The checks a later release must pass, as this release has them: run from here,
    # never from the new release, which could change its own (deploy/verify-release.sh).
    install -d -m 0755 "${CHECKER}"
    install -m 0755 "${SCRIPT_DIR}/source.sh" "${SCRIPT_DIR}/verify-release.sh" "${CHECKER}/"
fi

if [[ ${#CA_FILES[@]} -gt 0 ]]; then
    say "Trusting the given CA certificate(s) system-wide"
    bash "${SCRIPT_DIR}/trust-ca.sh" "${CA_FILES[@]}" || die "the CA file(s) were not trusted (above)"
fi
# The folder whose CAs every agent and desk update carries (deploy/trust-ca.sh --sync),
# trusted here too: the manager reaches what it gives its fleet to reach.
install -d -m 0755 "${CONFIG_DIR}/trusted-ca"
bash "${SCRIPT_DIR}/trust-ca.sh" --sync "${CONFIG_DIR}/trusted-ca" || warn "the CAs in ${CONFIG_DIR}/trusted-ca were not trusted (above)"

say "Checking prerequisites"
for tool in nbdkit qemu-img; do
    command -v "$tool" >/dev/null 2>&1 || die "$tool is not installed (dnf install nbdkit qemu-img)"
done
# The site fetch key is made with it; a minimal image may lack it.
command -v ssh-keygen >/dev/null 2>&1 || die "ssh-keygen is not installed (dnf install openssh-clients)"

# No VDDK: the manager backs up and restores nothing itself (TODO P27), and VDDK's
# licence keeps it off. Agents read VMware disks by hot-add.

say "Preparing ${VENV}"
if [[ ! -x "${VENV}/bin/python" ]]; then
    PYTHON_BIN="$(command -v python3.11 || command -v python3)"
    [[ -n "${PYTHON_BIN}" ]] || die "No python3 found."
    "${PYTHON_BIN}" -m venv "${VENV}"
fi

# The libraries at the versions the tests passed with, each file checked against
# its hash in the (signed) release: nothing else is taken from PyPI, which signs
# nothing (deploy/lock-python.py). Then the backend itself, built with the venv's
# own setuptools, and a check that every library it needs is there.
"${VENV}/bin/pip" install --quiet --require-hashes --no-deps -r "${SCRIPT_DIR}/requirements.lock" \
    || die "the pinned libraries did not install (deploy/requirements.lock): a file that does not match its hash is refused"
"${VENV}/bin/pip" install --quiet --no-deps --no-build-isolation --no-index --upgrade "${BACKEND_DIR}" \
    || die "the backend did not install"
"${VENV}/bin/pip" check >/dev/null || { "${VENV}/bin/pip" check; die "the venv lacks a library the backend needs"; }

# The CLI on root's PATH, so `vmbackup doctor` and the rest work as documented.
# Something else already there (the first prototype was) is moved aside, not removed.
CLI_LINK=/usr/local/sbin/vmbackup
if [[ "$(readlink "${CLI_LINK}" 2>/dev/null)" != "${VENV}/bin/vmbackup" ]]; then
    if [[ -e "${CLI_LINK}" || -L "${CLI_LINK}" ]]; then
        mv "${CLI_LINK}" "/root/vmbackup-prototype.$(date -u +%Y%m%dT%H%M%SZ)"
    fi
    ln -s "${VENV}/bin/vmbackup" "${CLI_LINK}"
fi

say "Creating directories"
# Made, never re-moded: install -d sets the mode of one that exists too, and
# install-web.sh makes it 0710 root:apache (the web server reaches its files without
# listing the folder) - a re-run here turned that into 0750, listable.
[[ -d "${CONFIG_DIR}" ]] || install -d -m 0750 "${CONFIG_DIR}"
install -d -m 0750 "${STATE_DIR}" "${LOG_DIR}"
# 0755, not 0750: install-web.sh deploys the frontend *under* this directory and
# Apache must be able to walk through it to reach the docroot. Tightening it here
# silently breaks the web tier the next time only the backend is reinstalled --
# Apache answers 403 with "search permissions are missing on a component of the
# path". Nothing secret lives here; the credentials are in ${CONFIG_DIR}.
install -d -m 0755 "${INSTALL_ROOT}"

# The engine must be able to write here; create them if the operator has not.
STAGING="$(sed -n 's/^[[:space:]]*staging:[[:space:]]*"\{0,1\}\([^"]*\)"\{0,1\}[[:space:]]*$/\1/p' "${CONFIG}" 2>/dev/null | head -1 || true)"
REPOSITORY="$(sed -n 's/^[[:space:]]*repository:[[:space:]]*"\{0,1\}\([^"]*\)"\{0,1\}[[:space:]]*$/\1/p' "${CONFIG}" 2>/dev/null | head -1 || true)"
for dir in "${STAGING:-/backup-local/staging}" "${REPOSITORY:-/backup-local/repository}"; do
    [[ -n "${dir}" ]] || continue
    install -d -m 0750 "${dir}" || warn "Could not create ${dir}; create it manually."
done

if [[ -f "${CONFIG}" ]]; then
    say "Keeping the existing ${CONFIG}"
else
    say "Installing a new ${CONFIG}"
    install -m 0640 "${SCRIPT_DIR}/config.yaml.example" "${CONFIG}"
    warn "Review ${CONFIG}: set esxi.host, esxi.user, storage paths and esxi.thumbprint."
fi

if [[ -s "${CONFIG_DIR}/api.token" ]]; then
    say "Keeping the existing API token"
else
    say "Generating a new API token"
    ( umask 077; openssl rand -hex 32 > "${CONFIG_DIR}/api.token" )
fi

# The monitoring token is separate from the API token on purpose. Everything
# under /api/v1 can start and cancel jobs and begin restores; a monitoring
# system must not be able to do any of that, and this token ends up in a
# template on a Zabbix server.
#
# It also lives in its OWN directory, and that is not tidiness. Group-readable
# is not enough: the reader needs *traverse* on every directory above the file.
# ${CONFIG_DIR} is shared with the web tier -- install-web.sh sets it to
# root:<web group> 0710 -- so a monitoring agent that is not in that group cannot
# reach a file inside it no matter how the file itself is permissioned. That
# combination silently broke monitoring: the Zabbix item became unsupported,
# every trigger based on it held its last value, and an alarm that should have
# cleared stayed open. Running the agent's command by hand as root, which is how
# it had been "verified", reported the file as perfectly readable.
MONITOR_DIR="${VMBACKUP_MONITOR_DIR:-/etc/vmbackup-monitor}"
TOKEN_FILE="${MONITOR_DIR}/token"
LEGACY_TOKEN="${CONFIG_DIR}/monitor.token"

install -d -m 0750 "${MONITOR_DIR}"

if [[ -s "${TOKEN_FILE}" ]]; then
    say "Keeping the existing monitoring token"
elif [[ -s "${LEGACY_TOKEN}" ]]; then
    # Migrate the existing token rather than generating a new one: the API reads
    # it from the configured path and the agent sends it, so rotating it here
    # would break monitoring until both were restarted.
    say "Moving the monitoring token out of ${CONFIG_DIR}"
    cp -p "${LEGACY_TOKEN}" "${TOKEN_FILE}"
    rm -f "${LEGACY_TOKEN}"
else
    say "Generating a new monitoring token"
    ( umask 077; openssl rand -hex 32 > "${TOKEN_FILE}" )
fi

# The backend reads it as root; the Zabbix agent reads it as the zabbix user if
# that account exists, so it can query the loopback API. Group-readable and
# group-traversable, never world-readable.
monitor_group="root"
if getent group zabbix >/dev/null 2>&1; then
    monitor_group="zabbix"
elif getent group nagios >/dev/null 2>&1; then
    monitor_group="nagios"
fi
chown "root:${monitor_group}" "${MONITOR_DIR}" 2>/dev/null || true
chmod 0750 "${MONITOR_DIR}"
chown "root:${monitor_group}" "${TOKEN_FILE}" 2>/dev/null || true
chmod 0640 "${TOKEN_FILE}"

# The token a remote *site* reports with. Root-only, unlike the monitoring token:
# nothing on this host but the API reads it, and the copy that matters lives on
# the site's own runner. Without it the report endpoint answers 503, which is a
# deliberate "off" rather than a failure.
SITE_TOKEN="${CONFIG_DIR}/sites.token"
if [[ -s "${SITE_TOKEN}" ]]; then
    say "Keeping the existing site token"
else
    say "Generating a new site token"
    ( umask 077; openssl rand -hex 32 > "${SITE_TOKEN}" )
fi
chmod 0600 "${SITE_TOKEN}"

# Name it in the config if the config does not already, so a fresh install has
# the endpoint on. An operator who has removed the key has switched reporting
# off on purpose, and that is left alone.
if [[ -f "${CONFIG}" ]] && ! grep -q "site_token_file:" "${CONFIG}"; then
    if grep -q "^  monitor_token_file:" "${CONFIG}"; then
        cp -p "${CONFIG}" "${CONFIG}.bak-site-token-$(date +%Y%m%dT%H%M%SZ)"
        sed -i "s|^\(  monitor_token_file:.*\)|\1\n  site_token_file: \"${SITE_TOKEN}\"|" "${CONFIG}"
        say "Added api.site_token_file to ${CONFIG} (backup kept alongside)"
    fi
fi

# Point an existing config at the moved token. Only the one key is touched, and
# only when it still names the old path, so a config that has deliberately been
# put somewhere else is left alone.
if [[ -f "${CONFIG}" ]] && grep -q "monitor_token_file:.*${LEGACY_TOKEN}" "${CONFIG}"; then
    cp -p "${CONFIG}" "${CONFIG}.bak-monitor-token-$(date +%Y%m%dT%H%M%SZ)"
    sed -i "s|monitor_token_file:.*${LEGACY_TOKEN}.*|monitor_token_file: \"${TOKEN_FILE}\"|" "${CONFIG}"
    say "Updated api.monitor_token_file in ${CONFIG} (backup kept alongside)"
fi

# The backend reads this token as root, but the PHP frontend reads it too:
# install-web.sh grants that by setting the group to the web group and the mode
# to 0640. Do NOT force a root-only mode here. Doing so silently revoked the
# frontend's access whenever this script ran after install-web.sh, which showed
# up as "Could not load ... the API token file" in the UI. chmod keeps the
# existing owner and group, so whatever install-web.sh set survives a re-run.
chmod 0640 "${CONFIG_DIR}/api.token"

for secret in esxi-root.pass rootpw; do
    if [[ -f "${CONFIG_DIR}/${secret}" ]]; then
        chmod 0600 "${CONFIG_DIR}/${secret}"
    fi
done

say "Installing the systemd unit"
install -m 0644 "${SCRIPT_DIR}/systemd/${SERVICE}" "/etc/systemd/system/${SERVICE}"
systemctl daemon-reload
systemctl enable "${SERVICE}" >/dev/null

# The key this appliance reads a site's report with. Generated here rather than
# left to the operator, so the public half to install at the far end is always
# one command away (printed below). Root-only: a systemd unit running as root is
# the only thing that uses it.
SITE_KEY="${CONFIG_DIR}/site-fetch.key"
if [[ -s "${SITE_KEY}" ]]; then
    say "Keeping the existing site fetch key"
else
    say "Generating a site fetch key"
    ssh-keygen -q -t ed25519 -N '' -C "vmbackup@$(hostname -s)" -f "${SITE_KEY}"
fi
chmod 0600 "${SITE_KEY}"
chmod 0644 "${SITE_KEY}.pub" 2>/dev/null || true

# The timers and their units (sites, collect, journals, logging, ClamAV's
# signatures, the weekly system scan): upgrade-manager.sh runs the same script.
bash "${SCRIPT_DIR}/install-units.sh" "${CONFIG}"

say "Starting ${SERVICE}"
systemctl restart "${SERVICE}"
sleep 3

if systemctl is-active --quiet "${SERVICE}"; then
    say "${SERVICE} is running"
else
    journalctl -u "${SERVICE}" -n 40 --no-pager || true
    die "${SERVICE} failed to start (see the journal above)."
fi

say "Running environment checks"
"${VENV}/bin/vmbackup" --config "${CONFIG}" doctor || warn "doctor reported problems (see above)."

cat <<EOF

Backend installed.

  Config       ${CONFIG}
  API token      ${CONFIG_DIR}/api.token      (root, plus the web group via install-web.sh)
  Monitor token  ${TOKEN_FILE}  (read-only; for Zabbix, Nagios, ...)
  Service      systemctl status ${SERVICE}
  Health       curl -s http://127.0.0.1:8088/api/v1/health
EOF

if grep -q '^sites:' "${CONFIG}" 2>/dev/null; then
    cat <<EOF

Sites are configured, so this appliance fetches their reports itself. Two things
have to exist at the far end before that works:

  1. this public key in the report account's ~/.ssh/authorized_keys, restricted
     to the one command that prints the report (the exact line is in
     deploy/hyperv/README.md):

       $(cat "${SITE_KEY}.pub" 2>/dev/null || echo '(key file missing)')

  2. the site's host key in /root/.ssh/known_hosts. The fetch fails closed on a
     key it has never seen rather than trusting one:

       ssh-keyscan -H <site host> >> /root/.ssh/known_hosts

Then check it with: vmbackup sites --fetch
EOF
fi

cat <<EOF

Next: run deploy/install-web.sh to install the PHP frontend.
EOF
