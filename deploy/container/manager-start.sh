#!/bin/bash
# The manager container's entry point: what deploy/install.sh, install-web.sh and
# the KVM manager's first boot do on a VM, done at each start - everything that
# exists is kept, so the first start makes it and every later one only checks -
# then the supervisor (supervise.py) runs the manager.
#
# State lives on the volumes, nothing in the image: /etc/vmbackup (config, keys,
# tokens, the certificate), /var/lib/vmbackup (history, journals, the SSH
# known_hosts), /var/log/vmbackup. The database is the `db` container; its
# application password is the secret web-db.pass.
set -euo pipefail
say()  { printf '==> %s\n' "$*"; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

RELEASE=/opt/bootfact
CONF=/etc/vmbackup
CONFIG=$CONF/config.yaml
WEB_GROUP=apache
DB_HOST=${BOOTFACT_DB_HOST:-db}
DB_NAME=vmbackup
DB_USER=vmbackup
DB_PASS_SECRET=${BOOTFACT_DB_PASS_FILE:-/run/secrets/web-db.pass}

install -d -m 0710 -o root -g "$WEB_GROUP" "$CONF"
# The organisation's CAs (any PEM in the config volume's trusted-ca/): trusted in
# this container at every start - its store comes from the image - and sent to the
# agents and desks with every update (deploy/trust-ca.sh).
install -d -m 0755 "$CONF/trusted-ca"
bash "$RELEASE/deploy/trust-ca.sh" --sync "$CONF/trusted-ca" || say "WARNING: the CAs in $CONF/trusted-ca were not trusted (above)"
install -d -m 0750 "$CONF/monitor" "$CONF/tls" /var/lib/vmbackup/staging /var/lib/vmbackup/repository \
    /var/log/vmbackup
install -d -m 0700 /var/lib/vmbackup/ssh
install -d -m 0755 /run/httpd /run/php-fpm
touch /var/lib/vmbackup/ssh/known_hosts

if [[ ! -f $CONFIG ]]; then
  say "first start: the configuration (no sites yet: deploy/docker/add-site.sh adds them)"
  cat > "$CONFIG" <<'YAML'
# Written by the Bootfact manager container at its first start
# (deploy/container/manager-start.sh). Sites are added with add-site.sh.
storage:
  # The manager backs up nothing itself; the agents keep the backups.
  staging: "/var/lib/vmbackup/staging"
  repository: "/var/lib/vmbackup/repository"

sites: {}

# The agents' journals, copied here hourly and kept three months (vmbackup.journals).
journals:
  enabled: true
  key: "/etc/vmbackup/journals.key"
  hosts: {}
YAML
  chmod 0640 "$CONFIG"
fi

# The keys the agents are given the public halves of (the KVM installer's set):
# reports, jobs, journals, the update channel and the key updates are signed with.
for key in site-fetch dispatch journals docker-update update-signing; do
  if [[ ! -f $CONF/$key.key ]]; then
    say "first start: the $key key"
    ssh-keygen -q -t ed25519 -N "" -C "bootfact $key" -f "$CONF/$key.key"
  fi
  chmod 0600 "$CONF/$key.key"; chmod 0644 "$CONF/$key.key.pub"
done
[[ -s $CONF/api.token ]] || ( umask 077; openssl rand -hex 32 > "$CONF/api.token" )
[[ -s $CONF/monitor/token ]] || ( umask 077; openssl rand -hex 32 > "$CONF/monitor/token" )

[[ -s $DB_PASS_SECRET ]] || die "no database password at $DB_PASS_SECRET (the web-db.pass secret)"
install -m 0640 -o root -g "$WEB_GROUP" "$DB_PASS_SECRET" "$CONF/web-db.pass"
if [[ ! -f $CONF/web-config.php ]]; then
  sed -e "s|__API_BASE__|http://127.0.0.1:8088/api/v1|g" \
      -e "s|__API_TOKEN_FILE__|$CONF/api.token|g" \
      -e "s|__DB_DSN__|mysql:host=$DB_HOST;port=3306;dbname=$DB_NAME;charset=utf8mb4|g" \
      -e "s|__DB_USER__|$DB_USER|g" \
      -e "s|__DB_PASSWORD_FILE__|$CONF/web-db.pass|g" \
      /opt/vmbackup/frontend/config/config.example.php > "$CONF/web-config.php"
  ! grep -qE '__API_BASE__|__API_TOKEN_FILE__|__DB_DSN__|__DB_USER__|__DB_PASSWORD_FILE__' "$CONF/web-config.php" \
    || die "could not fill in the web configuration"
fi
for secret in "$CONF/web-config.php" "$CONF/api.token"; do
  chown "root:$WEB_GROUP" "$secret"; chmod 0640 "$secret"
done

if [[ ! -f $CONF/tls/web.crt ]]; then
  name=${BOOTFACT_HOSTNAME:-bootfact}
  say "first start: a self-signed certificate for $name"
  openssl req -x509 -nodes -newkey rsa:2048 -days 825 \
      -keyout "$CONF/tls/web.key" -out "$CONF/tls/web.crt" -subj "/O=Bootfact/CN=$name" \
      -addext "basicConstraints=critical,CA:FALSE" \
      -addext "keyUsage=critical,digitalSignature,keyEncipherment" \
      -addext "extendedKeyUsage=serverAuth" \
      -addext "subjectAltName=DNS:$name,DNS:localhost,IP:127.0.0.1" >/dev/null 2>&1
  chmod 0600 "$CONF/tls/web.key"
fi

say "waiting for the database"
export H=$DB_HOST U=$DB_USER P=$CONF/web-db.pass D=$DB_NAME
for _ in $(seq 1 60); do
  php -r 'mysqli_report(MYSQLI_REPORT_OFF); exit(@new mysqli(getenv("H"), getenv("U"), trim(file_get_contents(getenv("P"))), getenv("D")) && !mysqli_connect_errno() ? 0 : 1);' \
    2>/dev/null && break
  sleep 2
done
users=$(php -r '
  $db = new mysqli(getenv("H"), getenv("U"), trim(file_get_contents(getenv("P"))), getenv("D"));
  echo $db->query("SELECT COUNT(*) FROM users")->fetch_row()[0];') || die "the database is not reachable, or has no schema"
unset H U P D
if [[ $users == 0 ]]; then
  # Never into the log: Docker keeps container logs, and they are often shipped
  # elsewhere. Root-only in the config volume until it is read and removed;
  # install.sh shows it.
  out=$(php "$RELEASE/deploy/create-admin.php" --username admin --role admin)
  ( umask 077; printf '%s\n' "$out" | awk -F': ' '/Password:/ {print $2; exit}' > "$CONF/first-admin.password" )
  [[ -s $CONF/first-admin.password ]] || die "the first administrator was made, but its password could not be kept"
  say "the first administrator is 'admin'; its password is in $CONF/first-admin.password (delete it once you have signed in)"
fi

exec /usr/bin/python3.11 "$RELEASE/deploy/container/supervise.py"
