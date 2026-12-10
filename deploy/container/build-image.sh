#!/bin/bash
# Build the manager's image from a checked release folder - shared by install.sh,
# upgrade.sh and restore.sh, not run by hand:
#
#   build-image.sh RELEASE_FOLDER VERSION      prints the image's tag
#
# The tag is the release and the minute it was built (VERSION-YYYYMMDDHHMM), so a
# refresh never overwrites the image the manager runs: upgrade.sh --back returns
# to it. --pull takes the base image as it is now, and OS_REFRESH (today) makes a
# build on a new day redo the OS layer rather than reuse a saved one, so each
# build carries the distribution's security fixes of that day.
set -euo pipefail
RELEASE=$1
VERSION=$2
TAG=$VERSION-$(date -u +%Y%m%d%H%M)
docker build -q --pull --build-arg "OS_REFRESH=$(date -u +%F)" \
  -f "$RELEASE/deploy/container/Containerfile" -t "bootfact-manager:$TAG" "$RELEASE" >/dev/null \
  || { echo "the image did not build (the same docker build without -q shows why)" >&2; exit 1; }
printf '%s\n' "$TAG"
