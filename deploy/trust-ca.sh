#!/bin/bash
# Trust an organisation's own certificate authorities on this machine, system-wide,
# so Bootfact reaches what they signed - a Zabbix server, an S3 endpoint, an SMTP
# relay, a syslog server - with its certificate checked, never with checking off.
# The manager, agents and desks use the system's store (Python's default context,
# curl, openssl), so a CA added here is trusted by all of it. Run as root:
#
#   trust-ca.sh [--plan] FILE...       add the CA certificates in FILE(s) (PEM)
#   trust-ca.sh --list                 the CAs Bootfact added here
#   trust-ca.sh --remove NAME | --all  take them out again (NAME as --list shows it)
#   trust-ca.sh --sync DIR             the fleet's CAs: exactly those in DIR
#
# Only certificates marked as CAs are taken (a server's own certificate in a chain
# file is left out, and said); each is shown with its fingerprint before it is
# added, and a file holding a private key is refused. RHEL-family systems
# (update-ca-trust) and Debian/Ubuntu (update-ca-certificates) are supported.
#
# --sync is what an update runs with the CAs the manager distributes (every PEM in
# the manager's /etc/vmbackup/trusted-ca/, carried in the signed update bundle): it
# adds what is new and removes the fleet's CAs that are no longer there, and never
# touches CAs added by hand with FILE (named bootfact-*, the fleet's
# bootfact-fleet-*).
set -euo pipefail

ANCHORS=${TRUST_ANCHORS:-}
REFRESH=${TRUST_REFRESH:-}
if [ -z "$ANCHORS" ]; then
  if [ -d /etc/pki/ca-trust/source/anchors ]; then
    ANCHORS=/etc/pki/ca-trust/source/anchors REFRESH=${REFRESH:-"update-ca-trust extract"}
  elif [ -d /usr/local/share/ca-certificates ] || command -v update-ca-certificates >/dev/null 2>&1; then
    ANCHORS=/usr/local/share/ca-certificates REFRESH=${REFRESH:-"update-ca-certificates"}
  else
    echo "trust-ca: no system trust store this script knows here (update-ca-trust or update-ca-certificates)" >&2
    exit 3
  fi
fi
[ -n "$REFRESH" ] || REFRESH=true

usage() { sed -n '2,22p' "$0" | sed 's/^# \{0,1\}//'; }
MODE=add
PREFIX=bootfact-
SYNC_DIR=""
REMOVE=""
FILES=()
while [ $# -gt 0 ]; do
  case "$1" in
    --plan) MODE=plan; shift ;;
    --list) MODE=list; shift ;;
    --remove) MODE=remove; REMOVE=${2:-}; shift 2 || { usage >&2; exit 2; } ;;
    --all) MODE=remove; REMOVE=--all; shift ;;
    --sync) MODE=sync; SYNC_DIR=${2:-}; shift 2 || { usage >&2; exit 2; } ;;
    -h|--help) usage; exit 0 ;;
    -*) echo "unknown option: $1 (try --help)" >&2; exit 2 ;;
    *) FILES+=("$1"); shift ;;
  esac
done
command -v openssl >/dev/null \
  || { echo "trust-ca: the openssl command is needed (dnf install openssl, or apt-get install openssl)" >&2; exit 3; }

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

# Each CA certificate in "$@" into $WORK/ready/<name>.crt, named by its subject and
# fingerprint; anything else said and left out. Fails on a private key.
collect() {
  local prefix=$1; shift
  local file n=0 cert subject fp name constraints
  mkdir -p "$WORK/split" "$WORK/ready"
  for file in "$@"; do
    [ -r "$file" ] || { echo "trust-ca: cannot read $file" >&2; return 1; }
    if grep -q -- "-----BEGIN [A-Z ]*PRIVATE KEY-----" "$file"; then
      echo "trust-ca: $file holds a private key: refused (pass the certificates alone, and keep the key off this machine's copies)" >&2
      return 1
    fi
    rm -f "$WORK"/split/*
    awk -v d="$WORK/split" '/-----BEGIN CERTIFICATE-----/{n++; f=sprintf("%s/%04d.pem", d, n)} f{print > f} /-----END CERTIFICATE-----/{f=""}' "$file"
    for cert in "$WORK"/split/*.pem; do
      [ -e "$cert" ] || { echo "trust-ca: no certificate in $file" >&2; return 1; }
      n=$((n + 1))
      subject=$(openssl x509 -in "$cert" -noout -subject -nameopt RFC2253 | sed 's/^subject=//')
      fp=$(openssl x509 -in "$cert" -noout -fingerprint -sha256 | sed 's/.*=//; s/://g' | tr 'A-F' 'a-f')
      constraints=$(openssl x509 -in "$cert" -noout -ext basicConstraints 2>/dev/null || true)
      if ! grep -q "CA:TRUE" <<<"$constraints"; then
        echo "  left out (not a CA): $subject"
        continue
      fi
      if ! openssl x509 -in "$cert" -noout -checkend 0 >/dev/null; then
        echo "  left out (expired): $subject"
        continue
      fi
      # The CN, as a file name: letters, digits and dashes.
      name=$(sed -n 's/.*CN=\([^,]*\).*/\1/p' <<<"$subject" | tr 'A-Z' 'a-z' | tr -c 'a-z0-9\n' '-' | sed 's/--*/-/g; s/^-//; s/-$//')
      # A CA added by hand whose CN starts "Fleet" must not read as the fleet's:
      # --sync would remove it.
      [ "$prefix" = "$PREFIX" ] && [[ $name == fleet || $name == fleet-* ]] && name="ca-$name"
      name="$prefix${name:-ca}-${fp:0:12}.crt"
      openssl x509 -in "$cert" -out "$WORK/ready/$name"
      echo "  CA: $subject"
      echo "      SHA256 $fp -> $name"
    done
  done
}

ours() { find "$ANCHORS" -maxdepth 1 -name "$1*.crt" -printf '%f\n' 2>/dev/null | sort; }

refresh() { $REFRESH >/dev/null; }

case "$MODE" in
  list)
    for name in $(ours "$PREFIX"); do
      echo "$name  $(openssl x509 -in "$ANCHORS/$name" -noout -subject -enddate -nameopt RFC2253 | tr '\n' ' ')"
    done
    exit 0 ;;
esac
[ "$(id -u)" -eq 0 ] || [ -n "${TRUST_ANCHORS:-}" ] || { echo "run as root" >&2; exit 1; }

case "$MODE" in
  add|plan)
    [ "${#FILES[@]}" -gt 0 ] || { usage >&2; exit 2; }
    collect "$PREFIX" "${FILES[@]}"
    ready=$(find "$WORK/ready" -name '*.crt' | wc -l)
    [ "$ready" -gt 0 ] || { echo "trust-ca: no CA certificate to add" >&2; exit 1; }
    if [ "$MODE" = plan ]; then
      echo "plan: $ready CA certificate(s) would be trusted in $ANCHORS; nothing changed"
      exit 0
    fi
    install -m 0644 "$WORK"/ready/*.crt "$ANCHORS/"
    command -v restorecon >/dev/null && restorecon "$ANCHORS"/"$PREFIX"*.crt 2>/dev/null || true
    refresh
    echo "trusted: $ready CA certificate(s) in $ANCHORS" ;;
  remove)
    [ -n "$REMOVE" ] || { usage >&2; exit 2; }
    if [ "$REMOVE" = --all ]; then
      gone=$(ours "$PREFIX")
    else
      [[ $REMOVE == "$PREFIX"*.crt && $REMOVE != */* ]] || { echo "trust-ca: $REMOVE is not one of Bootfact's (see --list)" >&2; exit 2; }
      [ -f "$ANCHORS/$REMOVE" ] || { echo "trust-ca: no $REMOVE here" >&2; exit 1; }
      gone=$REMOVE
    fi
    for name in $gone; do rm -f "$ANCHORS/$name"; echo "removed: $name"; done
    refresh ;;
  sync)
    [ -n "$SYNC_DIR" ] || { usage >&2; exit 2; }
    mapfile -t given < <(find "$SYNC_DIR" -maxdepth 1 -type f \( -name '*.pem' -o -name '*.crt' \) 2>/dev/null | sort)
    mkdir -p "$WORK/ready"
    [ "${#given[@]}" -eq 0 ] || collect "${PREFIX}fleet-" "${given[@]}"
    changed=0
    for name in $(ours "${PREFIX}fleet-"); do
      if [ ! -f "$WORK/ready/$name" ]; then rm -f "$ANCHORS/$name"; echo "removed: $name"; changed=1; fi
    done
    for path in "$WORK"/ready/*.crt; do
      [ -e "$path" ] || continue
      name=$(basename "$path")
      if ! cmp -s "$path" "$ANCHORS/$name"; then install -m 0644 "$path" "$ANCHORS/$name"; echo "trusted: $name"; changed=1; fi
    done
    if [ "$changed" -eq 1 ]; then
      command -v restorecon >/dev/null && restorecon "$ANCHORS"/"$PREFIX"fleet-*.crt 2>/dev/null || true
      refresh
    fi
    echo "fleet CAs: $(ours "${PREFIX}fleet-" | wc -l) trusted" ;;
esac
