#!/bin/bash
# The database container's first start (the official MariaDB image runs this from
# /docker-entrypoint-initdb.d once, as root, on an empty data volume): what
# deploy/setup-database.sh does on a manager VM. The application account may
# read and write rows, never change the schema; schema.sql is applied here and,
# on an update, by deploy/container/upgrade.sh.
set -euo pipefail
pass=$(cat /run/secrets/web-db.pass)
root=$(cat /run/secrets/db-root.pass)
mariadb --protocol=socket -uroot -p"$root" <<SQL
CREATE DATABASE IF NOT EXISTS \`vmbackup\` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER IF NOT EXISTS 'vmbackup'@'%' IDENTIFIED BY '${pass}';
GRANT SELECT, INSERT, UPDATE, DELETE ON \`vmbackup\`.* TO 'vmbackup'@'%';
FLUSH PRIVILEGES;
SQL
mariadb --protocol=socket -uroot -p"$root" vmbackup < /bootfact/schema.sql
