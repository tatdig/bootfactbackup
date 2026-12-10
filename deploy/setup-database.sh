#!/usr/bin/env bash
#
# Provision the MariaDB database used by the PHP frontend.
#
# Idempotent and safe to re-run: the database, the user and the schema are all
# created only if absent, and an existing application password is preserved so
# that re-running does not invalidate a working deployment.
#
# The application user gets DML only (SELECT/INSERT/UPDATE/DELETE) on one
# database. It deliberately cannot ALTER or DROP anything: schema changes are an
# administrator action performed with this script, not something the web
# application can do.

set -euo pipefail

DB_NAME="${VMBACKUP_DB_NAME:-vmbackup}"
DB_USER="${VMBACKUP_DB_USER:-vmbackup}"
DB_PASS_FILE="${VMBACKUP_DB_PASS_FILE:-/etc/vmbackup/web-db.pass}"
SCHEMA_FILE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/sql/schema.sql"

say()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mWARN:\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "This script must run as root."
[[ -f "$SCHEMA_FILE" ]] || die "Schema not found: $SCHEMA_FILE"

# Root access is via the unix_socket plugin, so no password is needed when
# running as root on the local machine.
mysql_root() { mysql --protocol=socket -uroot "$@"; }

say "Starting MariaDB"
systemctl enable --now mariadb >/dev/null 2>&1 || true

for _ in $(seq 1 30); do
    if mysql_root -e 'SELECT 1' >/dev/null 2>&1; then break; fi
    sleep 1
done
mysql_root -e 'SELECT 1' >/dev/null 2>&1 || die "MariaDB did not become reachable."

say "Generating the application password"
[[ -d "$(dirname "$DB_PASS_FILE")" ]] || install -d -m 0750 "$(dirname "$DB_PASS_FILE")"
if [[ -s "$DB_PASS_FILE" ]]; then
    # Owner, group and mode are left exactly as they are: install-web.sh gives
    # the web server's group read access (root:apache 0640), and taking it away
    # here took the whole web interface down (HTTP 500 on every page,
    # 2026-10-07, when this script was re-run to add a column).
    say "Keeping the existing $DB_PASS_FILE (its owner and mode unchanged)"
else
    # base64 minus the characters that would need escaping in SQL.
    ( umask 077; openssl rand -base64 24 | tr -d '/+=' | cut -c1-24 > "$DB_PASS_FILE" )
    chmod 0600 "$DB_PASS_FILE"
fi
DB_PASS="$(cat "$DB_PASS_FILE")"
[[ -n "$DB_PASS" ]] || die "Application password file is empty."

say "Creating database '$DB_NAME' and user '$DB_USER'@'localhost'"
mysql_root <<SQL
CREATE DATABASE IF NOT EXISTS \`${DB_NAME}\`
    CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER IF NOT EXISTS '${DB_USER}'@'localhost' IDENTIFIED BY '${DB_PASS}';
ALTER USER '${DB_USER}'@'localhost' IDENTIFIED BY '${DB_PASS}';
GRANT SELECT, INSERT, UPDATE, DELETE ON \`${DB_NAME}\`.* TO '${DB_USER}'@'localhost';
FLUSH PRIVILEGES;
SQL

say "Applying the schema"
mysql_root "$DB_NAME" < "$SCHEMA_FILE"

say "Verifying the application user can reach the schema"
EXPECTED="$(mysql_root -N -B -e "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='${DB_NAME}'")"
ACTUAL="$(
    MYSQL_PWD="$DB_PASS" mysql --protocol=socket -u"$DB_USER" -N -B \
        -e "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='${DB_NAME}'" 2>/dev/null
)" || die "The application user cannot connect. Check $DB_PASS_FILE."

[[ "$EXPECTED" == "$ACTUAL" ]] || die "Table count mismatch (root=$EXPECTED, app=$ACTUAL)"
say "Application user sees $ACTUAL table(s)"

# Establish the initial administrator only when the table is empty, so this can
# run on every deploy without clobbering real accounts.
USERS="$(mysql_root -N -B -e "SELECT COUNT(*) FROM \`${DB_NAME}\`.users")"
if [[ "$USERS" == "0" ]]; then
    warn "No accounts exist yet. Create the first administrator with:"
    warn "  deploy/sql/create-admin.php  (or let install-web.sh do it)"
else
    say "$USERS account(s) present"
fi

cat <<EOF

Database ready.

  Database      ${DB_NAME}
  User          ${DB_USER}@localhost
  Password file ${DB_PASS_FILE}  (install-web.sh makes it readable by the web server's group)

EOF
