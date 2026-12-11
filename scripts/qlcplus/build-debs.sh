#!/usr/bin/env bash
# Build QLC+ 4.14.4 .deb packages for Debian/Raspberry Pi OS trixie.
#
# Why: trixie ships QLC+ 4.14.1, whose web server stops accepting connections
# after its 30th (fixed upstream in 4.14.2). Debian's newer packages need a
# newer Qt than trixie has, so we rebuild upstream 4.14.4 with trixie's own
# Qt 5 packaging. Every input comes from deb.debian.org and is checked against
# the SHA-256 below. Our own patches in scripts/qlcplus/patches/ are added to
# Debian's quilt series:
#   headless-load-errors-no-dialog.patch  a workspace that loads with errors
#     (a missing fixture definition) no longer leaves headless QLC+ waiting on
#     a dialog nobody can close, with no web server.
#   universe-blocking-wait.patch  each Universe thread waits for the
#     MasterTimer tick with an untimed QSemaphore::acquire(). The timed
#     tryAcquire() busy-polled on armhf (Qt 5 hands a 64-bit timespec to the
#     32-bit futex syscall, so every wait times out at once): ~18% CPU per
#     idle universe on a Pi 3. The destructor releases the semaphore and
#     joins the thread without a timeout, so a workspace load never deletes
#     a Universe whose thread is still running.
#
# Runs on a workstation with Docker. Builds each architecture in a
# debian:trixie container for that platform (QEMU emulation where needed),
# then writes the .debs and a SHA256SUMS file to the output directory.
#
#   bash scripts/qlcplus/build-debs.sh [out_dir] [arch ...]
#   bash scripts/qlcplus/build-debs.sh dist/qlcplus armhf arm64
#
# armhf = 32-bit Raspberry Pi OS (Pi 3 and older images), arm64 = 64-bit.
# Takes 20-60 minutes per architecture depending on the machine.
set -euo pipefail

OUT="${1:-dist/qlcplus}"
shift || true
ARCHES=("$@")
[[ ${#ARCHES[@]} -gt 0 ]] || ARCHES=(armhf arm64)

UPSTREAM_VERSION="4.14.4"
PKG_VERSION="4.14.4-0+lightspi3"
POOL="https://deb.debian.org/debian/pool/main/q/qlcplus"
ORIG="qlcplus_${UPSTREAM_VERSION}.orig.tar.gz"
ORIG_SHA256="f90165e00f9a203fb871f50fa4ffc2ed236dce2a836208de22d63cfdbd8090c1"
DEBIAN_TAR="qlcplus_4.14.1-1.debian.tar.xz"   # trixie's packaging (Qt 5)
DEBIAN_TAR_SHA256="dcbcafc2105831af85cbd873a41d9cc974f59bc0302ded91f37b6491dbfdbe56"

PATCHES="$(cd "$(dirname "$0")/patches" && pwd)"
command -v docker >/dev/null || { echo "Docker is required." >&2; exit 1; }
mkdir -p "$OUT"
OUT="$(cd "$OUT" && pwd)"
SRC="$(mktemp -d)"
trap 'rm -rf "$SRC"' EXIT

fetch() {  # fetch <file> <sha256>
  curl -fsSL -o "$SRC/$1" "$POOL/$1"
  echo "$2  $SRC/$1" | shasum -a 256 -c - >/dev/null \
    || { echo "Checksum mismatch for $1" >&2; exit 1; }
}
fetch "$ORIG" "$ORIG_SHA256"
fetch "$DEBIAN_TAR" "$DEBIAN_TAR_SHA256"

# Per-architecture image repos: the shared debian:trixie tag holds whichever
# platform was pulled last, so --platform alone can silently build the wrong one.
image_for() {
  case "$1" in
    armhf) echo "linux/arm/v7 arm32v7/debian:trixie" ;;
    arm64) echo "linux/arm64 arm64v8/debian:trixie" ;;
    amd64) echo "linux/amd64 amd64/debian:trixie" ;;
    *) echo "Unsupported arch: $1" >&2; exit 1 ;;
  esac
}

for arch in "${ARCHES[@]}"; do
  read -r platform image <<<"$(image_for "$arch")"
  echo "=== Building qlcplus ${PKG_VERSION} for ${arch} (${platform}) ==="
  docker run --rm --platform "$platform" \
    -v "$SRC:/src:ro" -v "$PATCHES:/patches:ro" -v "$OUT:/out" \
    -e PKG_VERSION="$PKG_VERSION" -e UPSTREAM_VERSION="$UPSTREAM_VERSION" \
    -e ORIG="$ORIG" -e DEBIAN_TAR="$DEBIAN_TAR" -e ARCH="$arch" \
    "$image" bash -euo pipefail -c '
      export DEBIAN_FRONTEND=noninteractive
      [ "$(dpkg --print-architecture)" = "$ARCH" ] \
        || { echo "Container is $(dpkg --print-architecture), wanted $ARCH" >&2; exit 1; }
      apt-get update -qq
      apt-get install -y -qq --no-install-recommends \
        build-essential devscripts equivs ca-certificates >/dev/null
      mkdir -p /build && cd /build
      cp "/src/$ORIG" .
      mkdir src && tar xf "$ORIG" -C src --strip-components=1
      cd src
      # Use trixie'"'"'s packaging, not the one in the upstream tarball.
      rm -rf debian && tar xf "/src/$DEBIAN_TAR"
      # 0001 (udev rules dir) is upstream since 4.14.2; keep the rest.
      rm -f debian/patches/0001-*
      sed -i "/^0001-/d" debian/patches/series
      for p in /patches/*.patch; do
        cp "$p" debian/patches/
        basename "$p" >> debian/patches/series
      done
      {
        echo "qlcplus ($PKG_VERSION) trixie; urgency=medium"
        echo
        echo "  * New upstream $UPSTREAM_VERSION, built with Qt 5 using the trixie"
        echo "    4.14.1-1 packaging, for lights-pi. Fixes the web server"
        echo "    refusing connections after its 30th (upstream 371deebde4)."
        echo "  * Headless (--nogui): log project load errors instead of opening a"
        echo "    modal dialog that blocked the web server from starting."
        echo "  * Universe threads wait for the MasterTimer tick without a timeout;"
        echo "    the timed wait busy-polled on armhf with 64-bit time_t. Join the"
        echo "    thread without a timeout when a Universe is deleted."
        echo
        echo " -- lights-pi <noreply@lights-pi.invalid>  Tue, 01 Dec 2026 00:00:00 +0000"
        echo
        cat debian/changelog
      } > debian/changelog.new && mv debian/changelog.new debian/changelog
      mk-build-deps -i -r -t "apt-get -y -qq --no-install-recommends" \
        debian/control >/dev/null
      DEB_BUILD_OPTIONS="nocheck parallel=$(nproc)" dpkg-buildpackage -b -uc -us >/build/build.log 2>&1 \
        || { tail -40 /build/build.log; exit 1; }
      cp "/build/qlcplus_${PKG_VERSION}_${ARCH}.deb" /build/qlcplus-data_*.deb /out/
    '
done

cd "$OUT"
shasum -a 256 qlcplus_*.deb qlcplus-data_*.deb > SHA256SUMS
cat SHA256SUMS
