#!/bin/bash
# Build the Operator Desktop's image (Containerfile.desk) from a checked release
# folder - shared by add-desk.sh, upgrade.sh and restore.sh, not run by hand:
#
#   build-desk-image.sh RELEASE_FOLDER VERSION      prints the image's tag
#
# Tagged as the manager's is (VERSION-YYYYMMDDHHMM), so a refresh never overwrites
# the image the desk runs and upgrade.sh --back can return to it; built on the
# base image and the OS packages of today, as the manager's.
set -euo pipefail
RELEASE=$1
VERSION=$2
# bootfact-desk beside a manager; add-desk.sh --remote's own name, so neither
# mode's clean-up ever removes the other's images (upgrade.sh --back needs its own).
NAME=${DESK_IMAGE_NAME:-bootfact-desk}
TAG=$VERSION-$(date -u +%Y%m%d%H%M)
docker build -q --pull --build-arg "OS_REFRESH=$(date -u +%F)" \
  -f "$RELEASE/deploy/container/Containerfile.desk" -t "$NAME:$TAG" "$RELEASE" >/dev/null \
  || { echo "the desk's image did not build (the same docker build without -q shows why)" >&2; exit 1; }
printf '%s\n' "$TAG"
