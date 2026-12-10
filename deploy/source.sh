# shellcheck shell=bash disable=SC2034  # sourced: SRC_* are for the caller
# Where an update's files come from - sourced by the bundle builders and the
# upgrade scripts, not run. Either a commit of a git checkout, or an unpacked
# release: the KVM installer leaves the release in /root/bootfact with no git
# history, and a newer release is unpacked beside it the same way.
#
#   source_init REPO [commit|folder]   sets SRC_KIND (git|tree), SRC_DIR, SRC_COMMIT,
#                                      SRC_SHORT, SRC_TITLE; non-zero with the reason
#   source_has PATH                    true when the source holds PATH
#   source_extract DEST PATH...        those paths into DEST, keeping their layout
#   release_sums DIR [strict]          DIR matches its SHA256SUMS, and holds nothing else
#   release_signature DIR SIGNERS      0 signed by a key SIGNERS names, 1 not, 2 unsigned
#   release_fingerprints SIGNERS       each key SIGNERS names, as ssh-keygen -l shows it
#   release_keys_change OFFERED PINNED true when OFFERED names other keys than PINNED
#   release_repin OFFERED PINNED       pin OFFERED's keys, when they changed (after an update)
#
# With no second argument the source is REPO itself: its HEAD when it is a git
# checkout, otherwise the release it is. A release is checked against its own
# SHA256SUMS before anything is taken from it, and says which commit it is in
# backend/vmbackup/_build.py (deploy/kvm/build-bundle.sh writes both).
#
# The sums alone prove nothing against tampering: they travel in the same
# download, and whoever changes a file can write them again (found 2026-10-30).
# A public release is signed (SHA256SUMS.sig, the release key), and a manager
# installed from one pins the keys in /etc/vmbackup/release-signers: a release is
# then taken only signed by one of them. BOOTFACT_UNSIGNED=1 takes an unsigned
# one (a development build) with a warning; a bad signature is never taken.
RELEASE_PRINCIPAL=release@bootfact.org
RELEASE_NAMESPACE=bootfact-release

source_init() {
  local repo=$1 arg=${2:-}
  SRC_REF=""
  if [ -n "$arg" ] && [ -d "$arg" ]; then
    SRC_KIND=tree; SRC_DIR=$(cd "$arg" && pwd)
  elif [ -z "$arg" ] && ! git -C "$repo" rev-parse --git-dir >/dev/null 2>&1; then
    SRC_KIND=tree; SRC_DIR=$(cd "$repo" && pwd)
  else
    SRC_KIND=git; SRC_DIR=$repo; SRC_REF=${arg:-HEAD}
  fi
  if [ "$SRC_KIND" = git ]; then
    SRC_COMMIT=$(git -C "$SRC_DIR" rev-parse --verify --quiet "$SRC_REF^{commit}") \
      || { echo "$SRC_REF is neither a folder nor a commit of $SRC_DIR" >&2; return 1; }
    SRC_TITLE=$(git -C "$SRC_DIR" log -1 --format=%s "$SRC_COMMIT")
  else
    [ -f "$SRC_DIR/SHA256SUMS" ] \
      || { echo "$SRC_DIR is neither a git checkout nor an unpacked release (it has no SHA256SUMS)" >&2; return 1; }
    release_sums "$SRC_DIR" || return 1
    local pinned=${RELEASE_SIGNERS:-/etc/vmbackup/release-signers} signed=0
    if [ -f "$pinned" ]; then
      release_signature "$SRC_DIR" "$pinned" >/dev/null || signed=$?
      case $signed in
        0) ;;
        2) [ "${BOOTFACT_UNSIGNED:-}" = 1 ] \
             || { echo "$SRC_DIR is not signed, and this manager takes only releases signed by the keys in $pinned (BOOTFACT_UNSIGNED=1 for a development build)" >&2; return 1; }
           echo "warning: $SRC_DIR is not signed (a development build), taken because BOOTFACT_UNSIGNED=1" >&2 ;;
        *) echo "$SRC_DIR is not signed by a key in $pinned: it is not a release of this project, or it was changed" >&2; return 1 ;;
      esac
    fi
    SRC_COMMIT=$(sed -n "s/^COMMIT = '\([0-9a-f]\{40\}\)'\$/\1/p" "$SRC_DIR/backend/vmbackup/_build.py" 2>/dev/null)
    [ -n "$SRC_COMMIT" ] \
      || { echo "$SRC_DIR/backend/vmbackup/_build.py does not say which commit the release is" >&2; return 1; }
    SRC_TITLE="the release in $SRC_DIR"
  fi
  SRC_SHORT=${SRC_COMMIT:0:7}
}

source_has() {
  if [ "$SRC_KIND" = git ]; then
    git -C "$SRC_DIR" cat-file -e "$SRC_COMMIT:$1" 2>/dev/null
  else
    [ -e "$SRC_DIR/$1" ]
  fi
}

source_extract() {
  local dest=$1; shift
  if [ "$SRC_KIND" = git ]; then
    git -C "$SRC_DIR" archive "$SRC_COMMIT" "$@" | tar x -C "$dest"
  else
    (cd "$SRC_DIR" && tar c --exclude=__pycache__ --exclude='*.pyc' "$@") | tar x -C "$dest"
  fi
}

release_sums() {
  local dir=$1 strict=${2:-} unlisted
  (cd "$dir" && sha256sum --quiet -c SHA256SUMS) \
    || { echo "$dir does not match its own SHA256SUMS: unpack the release again" >&2; return 1; }
  # A file the sums do not name is as foreign as a changed one: a module or a
  # script added beside the release would run with it. Installing from a release
  # leaves Python's caches and pip's build in it (backend/build, *.egg-info),
  # which nothing built from it takes; a fresh download (strict) has none at all.
  local skip=(! -path '*/__pycache__/*' ! -path './backend/build/*' ! -path './backend/*.egg-info/*')
  [ "$strict" = strict ] && skip=()
  unlisted=$(cd "$dir" && LC_ALL=C comm -23 \
    <(find . -type f ! -name SHA256SUMS ! -name SHA256SUMS.sig "${skip[@]}" | LC_ALL=C sort) \
    <(sed 's/^[0-9a-f]*  //' SHA256SUMS | LC_ALL=C sort))
  [ -z "$unlisted" ] \
    || { echo "$dir holds $(wc -l <<<"$unlisted") file(s) its SHA256SUMS does not name: $(head -3 <<<"$unlisted" | paste -sd, -)" >&2; return 1; }
}

release_signature() {
  local dir=$1 signers=$2
  [ -f "$dir/SHA256SUMS.sig" ] || return 2
  ssh-keygen -Y verify -f "$signers" -I "$RELEASE_PRINCIPAL" -n "$RELEASE_NAMESPACE" \
    -s "$dir/SHA256SUMS.sig" < "$dir/SHA256SUMS" 2>/dev/null || return 1
}

release_fingerprints() {
  local line key
  while read -r line; do
    case $line in ""|"#"*) continue ;; esac
    key=$(printf '%s\n' "$line" | grep -oE '(sk-)?(ssh|ecdsa)-[^ ]+ [A-Za-z0-9+/=]+' | head -1)
    [ -n "$key" ] && printf '%s\n' "$key" | ssh-keygen -lf - 2>/dev/null
  done < "$1"
  return 0
}

# The keys alone, one fingerprint a line: a comment or the order is not a change.
release_keys() {
  release_fingerprints "$1" | awk '{print $2}' | sort -u
}

release_keys_change() {
  local offered
  [ -f "$1" ] || return 1
  offered=$(release_keys "$1")
  # A release that names no key at all is not how the keys change.
  [ -n "$offered" ] && [ "$offered" != "$(release_keys "$2")" ]
}

# Only once the update has gone through: a check, or an upgrade that stopped and
# left the old release running, keeps the old pin (found 2026-11-13, the rotation
# drill on acme-kvm: --update --plan re-pinned while the manager ran the old release).
release_repin() {
  local offered=$1 pinned=$2
  release_keys_change "$offered" "$pinned" || return 0
  install -m 0444 "$offered" "$pinned.new" && mv -f "$pinned.new" "$pinned" || return 1
  echo "the release keys changed; $pinned now pins:"
  release_fingerprints "$pinned" | sed 's/^/  /'
}

# The fleet's CAs into a bundle: every PEM in the manager's FLEET_CA_DIR
# (/etc/vmbackup/trusted-ca), as <bundle>/trusted-ca/, which the bundle's install
# syncs with deploy/trust-ca.sh --sync. The folder is always there, so a CA taken
# off the manager is taken off the fleet with the next update; a bundle built
# without this function carries none, and its install leaves the fleet's as they are.
fleet_ca_into() {
  local bundle=$1 dir=${FLEET_CA_DIR:-/etc/vmbackup/trusted-ca} file
  install -d -m 0755 "$bundle/trusted-ca"
  for file in "$dir"/*.pem "$dir"/*.crt; do
    [ -f "$file" ] || continue
    if grep -q -- "-----BEGIN [A-Z ]*PRIVATE KEY-----" "$file"; then
      echo "fleet CAs: $file holds a private key: not sent" >&2
      continue
    fi
    install -m 0644 "$file" "$bundle/trusted-ca/"
  done
}
