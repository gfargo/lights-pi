#!/usr/bin/env bash
# Build a patched libqt5core5t64 for Debian / Raspberry Pi OS trixie armhf.
#
# Why: on 32-bit ARM with a 64-bit time_t (trixie's t64 ABI), Qt 5.15 passes
# a 64-bit struct timespec to the 32-bit futex syscall. Every timed wait
# shorter than a second returns at once and Qt retries until the deadline, so
# QSemaphore::tryAcquire(n, ms) and QMutex::tryLock(ms) busy-poll a core
# (QTBUG-110429, lights-pi #419). patches/qfutex-time64.diff makes Qt call
# futex_time64 instead. arm64 and amd64 are not affected.
#
# Every input comes from deb.debian.org and is checked against the SHA-256
# below. The patch is added to Debian's quilt series and the whole source
# package is rebuilt in an arm32v7/debian:trixie container (QEMU emulation
# on a workstation: expect several hours). Only libqt5core5t64 carries the
# change, so only that .deb is copied out, with a SHA256SUMS file. The other
# Qt libraries depend on it through qtbase-abi-5-15-15 and symbol versions,
# not an exact version, so the distro ones keep working beside it.
#
#   bash scripts/qtbase/build-debs.sh [out_dir]
#
# The version sorts above Debian's 5.15.15+dfsg-6+deb13u1 and below a future
# +deb13u2. Hold the package after installing it, or apt would replace it with
# the next Debian security update and the bug would come back.
set -euo pipefail

OUT="${1:-dist/qtbase}"
ARCH="armhf"

DEBIAN_VERSION="5.15.15+dfsg-6+deb13u1"
PKG_VERSION="${DEBIAN_VERSION}+lightspi1"
POOL="https://deb.debian.org/debian/pool/main/q/qtbase-opensource-src"
DSC="qtbase-opensource-src_${DEBIAN_VERSION}.dsc"
DSC_SHA256="9056413cc3ee9c5dc5d9accf2ccdfb9a28ca0ded825041de11593e855aa093e4"
ORIG="qtbase-opensource-src_5.15.15+dfsg.orig.tar.xz"
ORIG_SHA256="0710566cfa9d5d3b14f889cd60e02debd92bae2b831144460b1f952b096b7878"
DEBIAN_TAR="qtbase-opensource-src_${DEBIAN_VERSION}.debian.tar.xz"
DEBIAN_TAR_SHA256="a512e98926654c4586b064f1693b6af567dabc6ad108bdad03bb728296c642b0"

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
fetch "$DSC" "$DSC_SHA256"
fetch "$ORIG" "$ORIG_SHA256"
fetch "$DEBIAN_TAR" "$DEBIAN_TAR_SHA256"

# A per-architecture image repo: the shared debian:trixie tag holds whichever
# platform was pulled last, so --platform alone can silently build the wrong one.
echo "=== Building qtbase ${PKG_VERSION} for ${ARCH} (linux/arm/v7) ==="
docker run --rm --platform linux/arm/v7 \
  -v "$SRC:/src:ro" -v "$PATCHES:/patches:ro" -v "$OUT:/out" \
  -e PKG_VERSION="$PKG_VERSION" -e DSC="$DSC" -e ARCH="$ARCH" \
  arm32v7/debian:trixie bash -euo pipefail -c '
    export DEBIAN_FRONTEND=noninteractive
    [ "$(dpkg --print-architecture)" = "$ARCH" ] \
      || { echo "Container is $(dpkg --print-architecture), wanted $ARCH" >&2; exit 1; }
    apt-get update -qq
    apt-get install -y -qq --no-install-recommends \
      build-essential devscripts equivs ca-certificates >/dev/null
    mkdir -p /build && cd /build
    cp /src/* .
    dpkg-source -x "$DSC" src >/dev/null
    cd src
    for p in /patches/*.diff; do
      cp "$p" debian/patches/
      basename "$p" >> debian/patches/series
    done
    {
      echo "qtbase-opensource-src ($PKG_VERSION) trixie; urgency=medium"
      echo
      echo "  * Use futex_time64 when time_t is 64-bit on a 32-bit target, so"
      echo "    timed QSemaphore/QMutex waits sleep instead of busy-polling on"
      echo "    armhf (QTBUG-110429). Built for lights-pi."
      echo
      echo " -- lights-pi <noreply@lights-pi.invalid>  Sat, 12 Dec 2026 00:00:00 +0000"
      echo
      cat debian/changelog
    } > debian/changelog.new && mv debian/changelog.new debian/changelog
    # Apply the series now and check the patch landed. This has to happen
    # before the build: dpkg-source --after-build reverts the patches that
    # --before-build applied, so the source no longer shows it afterwards.
    dpkg-source --before-build .
    grep -q "QT_FUTEX_SYSCALL" src/corelib/thread/qfutex_p.h \
      || { echo "Patch not applied" >&2; exit 1; }
    mk-build-deps -i -r -t "apt-get -y -qq --no-install-recommends" \
      debian/control >/dev/null
    # -B: architecture-dependent packages only (skips the docs). nocheck: the
    # test suite needs a display and takes hours more under emulation.
    # -j (not -J) also exports MAKEFLAGS, so the bootstrap "make sub-corelib"
    # in debian/rules runs in parallel too; it is serial otherwise.
    DEB_BUILD_OPTIONS="nocheck nodoc" \
      dpkg-buildpackage -B -uc -us -j"$(nproc)" >/build/build.log 2>&1 \
      || { cp /build/build.log "/out/build-${ARCH}.log"; tail -60 /build/build.log; exit 1; }
    cp /build/build.log "/out/build-${ARCH}.log"
    cp "/build/libqt5core5t64_${PKG_VERSION}_${ARCH}.deb" /out/
  '

cd "$OUT"
shasum -a 256 libqt5core5t64_*.deb > SHA256SUMS
grep -m1 -A3 "^dpkg-deb: building package .libqt5core5t64" "build-${ARCH}.log" || true
cat SHA256SUMS
