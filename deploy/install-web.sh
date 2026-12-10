#!/usr/bin/env bash
#
# Install / upgrade the vmbackup web tier: httpd + php-fpm + MariaDB, the PHP
# application, a self-signed certificate and the Apache virtual host.
#
# Safe to re-run. It preserves an existing web configuration, database password
# and any accounts that already exist.

set -euo pipefail

INSTALL_ROOT="${VMBACKUP_ROOT:-/opt/vmbackup}"
CONFIG_DIR="/etc/vmbackup"
WEB_CONFIG="${CONFIG_DIR}/web-config.php"
CONFIG="${CONFIG_DIR}/config.yaml"

# The unprivileged user and group PHP-FPM runs as on Rocky Linux / RHEL.
WEB_USER="apache"
WEB_GROUP="apache"

CERT_CRT="/etc/pki/tls/certs/vmbackup-selfsigned.crt"
CERT_KEY="/etc/pki/tls/private/vmbackup-selfsigned.key"
SERVER_NAME="${VMBACKUP_SERVER_NAME:-$(hostname -f 2>/dev/null || hostname)}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
FRONTEND_DIR="${REPO_DIR}/frontend"

say()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mWARN:\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "This installer must run as root."
[[ -d "$FRONTEND_DIR" ]] || die "Frontend directory not found: $FRONTEND_DIR"
[[ -f "$CONFIG" ]] || die "Backend config not found: $CONFIG. Run deploy/install.sh first."

# ---------------------------------------------------------------- packages

say "Installing packages"
dnf install -y --setopt=install_weak_deps=False \
    httpd mod_ssl php php-fpm php-cli php-mbstring php-json php-mysqlnd php-ldap php-opcache \
    mariadb-server >/dev/null

# ---------------------------------------------------------------- database

say "Provisioning MariaDB"
"${SCRIPT_DIR}/setup-database.sh"

# Read the application password path the database script settled on.
DB_PASS_FILE="$CONFIG_DIR/web-db.pass"

# ------------------------------------------------------------------- code

say "Deploying the application to ${INSTALL_ROOT}/frontend"
install -d -m 0755 "${INSTALL_ROOT}/frontend"
# The backend installer creates ${INSTALL_ROOT} as 0750, which is right for a
# directory holding secrets but wrong for one Apache must walk through: the web
# server then reports "search permissions are missing on a component of the
# path" and answers 403 for every request.
chmod 0755 "${INSTALL_ROOT}"
if command -v rsync >/dev/null 2>&1; then
    rsync -a --delete "${FRONTEND_DIR}/" "${INSTALL_ROOT}/frontend/"
else
    rm -rf "${INSTALL_ROOT}/frontend"
    cp -a "${FRONTEND_DIR}" "${INSTALL_ROOT}/frontend"
fi
chown -R root:root "${INSTALL_ROOT}/frontend"
find "${INSTALL_ROOT}/frontend" -type d -exec chmod 0755 {} +
find "${INSTALL_ROOT}/frontend" -type f -exec chmod 0644 {} +

# ------------------------------------------------------- web configuration

say "Configuring the web application"

read_api_key() {
    awk -v want="$1" '
        /^[A-Za-z_]+:/ { section = $1; sub(/:$/, "", section); next }
        section == "api" && $1 == want ":" {
            value = $2
            gsub(/"/, "", value)
            print value
            exit
        }
    ' "$CONFIG"
}

API_HOST="$(read_api_key host)"
API_PORT="$(read_api_key port)"
API_TOKEN="$(read_api_key token_file)"
API_HOST="${API_HOST:-127.0.0.1}"
API_PORT="${API_PORT:-8088}"
API_TOKEN="${API_TOKEN:-${CONFIG_DIR}/api.token}"
API_BASE="http://${API_HOST}:${API_PORT}/api/v1"

# Read the database name/user that setup-database.sh used.
DB_NAME="${VMBACKUP_DB_NAME:-vmbackup}"
DB_USER="${VMBACKUP_DB_USER:-vmbackup}"
DB_DSN="mysql:host=127.0.0.1;port=3306;dbname=${DB_NAME};charset=utf8mb4"

if [[ -f "$WEB_CONFIG" ]]; then
    say "Keeping the existing $WEB_CONFIG"
else
    [[ -f "${FRONTEND_DIR}/config/config.example.php" ]] \
        || die "Missing ${FRONTEND_DIR}/config/config.example.php"

    # The placeholder names here must match frontend/config/config.example.php.
    sed \
        -e "s|__API_BASE__|${API_BASE}|g" \
        -e "s|__API_TOKEN_FILE__|${API_TOKEN}|g" \
        -e "s|__DB_DSN__|${DB_DSN}|g" \
        -e "s|__DB_USER__|${DB_USER}|g" \
        -e "s|__DB_PASSWORD_FILE__|${DB_PASS_FILE}|g" \
        "${FRONTEND_DIR}/config/config.example.php" > "${WEB_CONFIG}.new"

    if grep -qE '__API_BASE__|__API_TOKEN_FILE__|__DB_DSN__|__DB_USER__|__DB_PASSWORD_FILE__' "${WEB_CONFIG}.new"; then
        rm -f "${WEB_CONFIG}.new"
        die "Could not substitute every placeholder in the web configuration."
    fi

    install -m 0640 "${WEB_CONFIG}.new" "${WEB_CONFIG}"
    rm -f "${WEB_CONFIG}.new"
    say "Wrote ${WEB_CONFIG} (endpoint ${API_BASE}, database ${DB_NAME})"
fi

# PHP must be able to *read* the web config, the API token and the DB password,
# so all three are root:<fpm-group> 0640.
for secret in "$WEB_CONFIG" "$API_TOKEN" "$DB_PASS_FILE"; do
    [[ -f "$secret" ]] || { warn "Missing $secret"; continue; }
    chown "root:${WEB_GROUP}" "$secret" 2>/dev/null || warn "Could not set the group on $secret"
    chmod 0640 "$secret"
done

# ...but it must also be able to *traverse* the directory to reach them, while
# staying unable to list it: the ESXi password file lives here too and is
# root-only. Execute-without-read (0710) gives exactly that.
chown "root:${WEB_GROUP}" "$CONFIG_DIR" 2>/dev/null || warn "Could not set the group on ${CONFIG_DIR}"
chmod 0710 "$CONFIG_DIR"

# The ESXi credentials stay root-only: PHP has no business reading them, and it
# reaches vSphere through the API rather than directly.
for rootonly in "${CONFIG_DIR}/esxi-root.pass" "${CONFIG_DIR}/rootpw" "${CONFIG_DIR}/vcenter.pass"; do
    [[ -f "$rootonly" ]] && chmod 0600 "$rootonly" 2>/dev/null || true
done

# Prove the web user can really read what the frontend needs, rather than
# trusting the modes above. Running the backend installer afterwards used to
# re-chmod the token to 0600, and the first symptom was an unhelpful
# "could not read the API token file" message in the browser. Checking here
# turns that into an install-time failure with the actual cause.
for readable in "$WEB_CONFIG" "$API_TOKEN" "$DB_PASS_FILE"; do
    [[ -f "$readable" ]] || continue
    if ! sudo -u "$WEB_USER" test -r "$readable"; then
        die "${WEB_USER} cannot read ${readable}. The frontend will fail to load. \
Check the mode is 0640 and the group is ${WEB_GROUP} (re-running deploy/install.sh \
after this script used to reset the API token to 0600)."
    fi
done
say "Verified ${WEB_USER} can read the web config, API token and DB password"

# ----------------------------------------------------------- first account

USER_COUNT="$(mysql --protocol=socket -uroot -N -B -e "SELECT COUNT(*) FROM \`${DB_NAME}\`.users" 2>/dev/null || echo 0)"
if [[ "$USER_COUNT" == "0" ]]; then
    say "Creating the first administrator account"
    ADMIN_OUTPUT="$(php "${SCRIPT_DIR}/create-admin.php" --username admin --role admin)"
    printf '%s\n' "$ADMIN_OUTPUT"
    GENERATED_ADMIN_PASSWORD="$(printf '%s\n' "$ADMIN_OUTPUT" | awk -F': ' '/Password:/ {print $2}' | head -1)"
else
    say "$USER_COUNT account(s) already exist; not touching them"
fi

# ------------------------------------------------------------- certificate

if [[ -f "$CERT_CRT" && -f "$CERT_KEY" ]]; then
    say "Keeping the existing self-signed certificate"
else
    say "Generating a self-signed certificate for ${SERVER_NAME}"
    # CA:FALSE and serverAuth matter: without them OpenSSL emits a *CA*
    # certificate, which Apache warns about and browsers reject as a server
    # certificate.
    openssl req -x509 -nodes -newkey rsa:2048 -days 825 \
        -keyout "$CERT_KEY" -out "$CERT_CRT" \
        -subj "/C=US/ST=Local/L=Local/O=vmbackup/CN=${SERVER_NAME}" \
        -addext "basicConstraints=critical,CA:FALSE" \
        -addext "keyUsage=critical,digitalSignature,keyEncipherment" \
        -addext "extendedKeyUsage=serverAuth" \
        -addext "subjectAltName=DNS:${SERVER_NAME},DNS:$(hostname),IP:127.0.0.1,IP:$(hostname -I 2>/dev/null | awk '{print $1}')" \
        >/dev/null 2>&1
    chmod 0600 "$CERT_KEY"
    chmod 0644 "$CERT_CRT"
fi

# ------------------------------------------------------------------ apache

say "Installing the Apache virtual host"

# Every name and address this host answers to, so the vhost is selected by name
# as well as by being the only one for the port.
SERVER_ALIAS="$( { hostname -f 2>/dev/null; hostname 2>/dev/null; hostname -I 2>/dev/null | tr ' ' '\n'; } \
    | grep -vE '^\s*$' | sort -u | paste -sd' ' - )"
[[ -n "$SERVER_ALIAS" ]] || SERVER_ALIAS="localhost"

sed -e "s|ServerName vmbackup.local|ServerName ${SERVER_NAME}|g" \
    -e "s|ServerAlias __SERVER_ALIAS__|ServerAlias ${SERVER_ALIAS}|g" \
    "${SCRIPT_DIR}/httpd/vmbackup.conf" > /etc/httpd/conf.d/vmbackup.conf

# Rocky's stock /etc/httpd/conf.d/ssl.conf ships a sample vhost that Apache
# treats as the DEFAULT for :443 (it loads before ours, since ssl.conf sorts
# first). Requests whose Host matches no name — anything using an IP address,
# which is how an appliance is usually reached — then land on that vhost's
# /var/www/html and PHP answers "File not found." Disable just its
# <VirtualHost> block, keeping the file's global mod_ssl settings and its
# "Listen 443", so ours becomes the only :443 vhost.
STOCK_SSL=/etc/httpd/conf.d/ssl.conf
if [[ -f "$STOCK_SSL" ]] && grep -qE '^<VirtualHost _default_:443>' "$STOCK_SSL"; then
    if [[ ! -f "${STOCK_SSL}.vmbackup-orig" ]]; then
        cp -a "$STOCK_SSL" "${STOCK_SSL}.vmbackup-orig"
    fi
    awk '
        /^<VirtualHost _default_:443>/ {
            print "# Disabled by vmbackup: as the first :443 vhost this sample would"
            print "# become the default and swallow requests addressed by IP."
            skip = 1
            next
        }
        skip && /^<\/VirtualHost>/ { skip = 0; print "# (end of disabled stock vhost)"; next }
        skip { print "#" $0; next }
        { print }
    ' "${STOCK_SSL}.vmbackup-orig" > "$STOCK_SSL"
    say "Disabled the stock ssl.conf sample vhost (backup: ${STOCK_SSL}.vmbackup-orig)"
fi

# php-fpm session storage. Sessions themselves live in MariaDB now, but PHP
# still needs a writable save_path to start.
install -d -m 0700 -o "$WEB_USER" -g "$WEB_GROUP" /var/lib/php/session

# ---------------------------------------------------------------- services

say "Enabling services"
systemctl enable --now php-fpm >/dev/null 2>&1 || true
systemctl enable --now httpd >/dev/null 2>&1 || true
systemctl restart php-fpm
systemctl restart httpd

sleep 2
if ! systemctl is-active --quiet httpd; then
    journalctl -u httpd -n 30 --no-pager || true
    die "httpd failed to start."
fi
if ! systemctl is-active --quiet php-fpm; then
    journalctl -u php-fpm -n 30 --no-pager || true
    die "php-fpm failed to start."
fi

if command -v getenforce >/dev/null 2>&1 && [[ "$(getenforce)" != "Disabled" ]]; then
    say "Applying SELinux boolean for php-fpm over a unix socket"
    setsebool -P httpd_can_network_connect 1 || warn "Could not set httpd_can_network_connect"
fi

cat <<EOF

Web tier installed.

  Application   ${INSTALL_ROOT}/frontend  (docroot: public/)
  Web config    ${WEB_CONFIG}
  Database      ${DB_NAME} @ 127.0.0.1  (password in ${DB_PASS_FILE})
  Vhost         /etc/httpd/conf.d/vmbackup.conf   (ServerName ${SERVER_NAME})
  Certificate   ${CERT_CRT}  (self-signed)

  https://${SERVER_NAME}/   <= sign in here

EOF

if [[ -n "${GENERATED_ADMIN_PASSWORD:-}" ]]; then
cat <<EOF
  ---------------------------------------------------------------
  Username: admin
  Password: ${GENERATED_ADMIN_PASSWORD}

  Shown once and not stored in plain text. Change it after signing
  in, or set a new one with:

    php deploy/create-admin.php --username admin --reset-password

  ---------------------------------------------------------------

EOF
fi

cat <<EOF
The certificate is self-signed, so browsers will warn until you install
a real one. See deploy/README-tls.md.
EOF
