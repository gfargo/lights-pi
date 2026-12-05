#!/usr/bin/env bash
# Refresh control-server/static/vendor/three/: the three.js ES module build
# and OrbitControls, for the virtual rig preview's 3D view. Vendored (not
# loaded from a CDN) because the studio's internet is unreliable; the Pi
# serves them like the fonts, and the browser only fetches them when 3D is
# chosen in the preview drawer.
#
#   bash scripts/vendor_three.sh                    # pinned version below
#   THREE_VERSION=0.188.0 bash scripts/vendor_three.sh
#
# Uses `npm pack` (downloads the published tarball; runs no install
# scripts). Runs on the workstation, never on the Pi.
set -euo pipefail
THREE_VERSION="${THREE_VERSION:-0.187.0}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT="$ROOT/control-server/static/vendor/three"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

cd "$WORK"
npm pack --silent "three@$THREE_VERSION" >/dev/null
tar xzf "three-$THREE_VERSION.tgz"
mkdir -p "$OUT"
cp package/build/three.module.js package/build/three.core.js package/LICENSE "$OUT/"
# OrbitControls imports the bare specifier 'three', which needs an import
# map; point it at the local build instead.
sed "s#from 'three';#from './three.module.js';#" \
    package/examples/jsm/controls/OrbitControls.js > "$OUT/OrbitControls.js"
grep -q "from './three.module.js';" "$OUT/OrbitControls.js"
echo "$THREE_VERSION" > "$OUT/VERSION"
ls -l "$OUT"
