#!/usr/bin/env bash
# Run futex_test against Debian's stock libqt5core5t64 and then against the
# patched one, in an arm32v7/debian:trixie container (QEMU on a workstation).
#
#   bash scripts/qtbase/futex-test/run-in-docker.sh <libqt5core5t64_..._armhf.deb> [loop_ms] [loop_timeout_ms]
#
# Under QEMU the CPU figures are the emulator's host CPU, and strace usually
# can't attach, so the futex counts come from the test itself. On real armhf
# hardware run futex_test directly, with strace -f -c -e trace=futex,futex_time64.
set -euo pipefail

DEB="${1:?usage: run-in-docker.sh <patched libqt5core5t64 .deb> [loop_ms] [loop_timeout_ms]}"
LOOP_MS="${2:-2000}"
TIMEOUT_MS="${3:-40}"
HERE="$(cd "$(dirname "$0")" && pwd)"
DEB_DIR="$(cd "$(dirname "$DEB")" && pwd)"
DEB_NAME="$(basename "$DEB")"

docker run --rm --platform linux/arm/v7 \
  -v "$HERE:/test:ro" -v "$DEB_DIR:/debs:ro" \
  -e DEB_NAME="$DEB_NAME" -e LOOP_MS="$LOOP_MS" -e TIMEOUT_MS="$TIMEOUT_MS" \
  arm32v7/debian:trixie bash -euo pipefail -c '
    export DEBIAN_FRONTEND=noninteractive
    [ "$(dpkg --print-architecture)" = armhf ] || { echo "not armhf" >&2; exit 1; }
    apt-get update -qq
    apt-get install -y -qq --no-install-recommends \
      g++ pkg-config qtbase5-dev strace >/dev/null
    cd /tmp
    g++ -O2 -fPIC -rdynamic /test/futex_test.cpp -o futex_test \
      $(pkg-config --cflags --libs Qt5Core) -ldl -lpthread

    run() {
      echo "--- libqt5core5t64 $(dpkg-query -W -f="\${Version}" libqt5core5t64)"
      ./futex_test "$LOOP_MS" "$TIMEOUT_MS" || true
      echo "strace -f -c -e trace=futex,futex_time64 (1 s loop):"
      timeout 60 strace -f -c -e trace=futex,futex_time64 ./futex_test 1000 40 \
        >/dev/null 2>/tmp/strace.txt || true
      if grep -q "^100.00" /tmp/strace.txt; then tail -6 /tmp/strace.txt
      else echo "  (strace unavailable here: $(head -1 /tmp/strace.txt))"; fi
    }

    echo "=== before: Debian stock"
    run
    echo
    echo "=== after: $DEB_NAME"
    apt-get install -y -qq --no-install-recommends "/debs/$DEB_NAME" >/dev/null
    apt-get check
    run
  '
