#!/bin/sh
# Print the appliance's monitoring snapshot, for a Zabbix UserParameter.
#
# Runs as the zabbix user, so it can read the read-only monitoring token but not
# the API token — which is the point: the monitoring system must not be able to
# start jobs or restores.
#
# Prints nothing on failure. Zabbix then marks the item unsupported, which a
# `nodata()` trigger can alarm on; printing a partial document instead would
# make the JSONPath preprocessing fail in a way that looks like bad data rather
# than an unreachable API.
set -eu

TOKEN_FILE="${VMBACKUP_MONITOR_TOKEN:-/etc/vmbackup-monitor/token}"
ENDPOINT="${VMBACKUP_MONITOR_URL:-http://127.0.0.1:8088/api/v1/monitor}"

[ -r "$TOKEN_FILE" ] || exit 1
TOKEN=$(cat "$TOKEN_FILE")
[ -n "$TOKEN" ] || exit 1

exec curl -fsS --max-time 15 -H "X-Monitor-Token: ${TOKEN}" "$ENDPOINT"
