#!/usr/bin/env bash
# Install lights-pi's QLC+ build on the Pi. Run as root ON the Pi.
#
# Debian and Raspberry Pi OS trixie ship QLC+ 4.14.1, whose web server stops
# accepting connections after its 30th, which wedges the control server until
# QLC+ restarts. This installs QLC+ 4.14.4 built for trixie by
# scripts/qlcplus/build-debs.sh, from the lights-pi GitHub release below,
# checks the SHA-256 of each package, and holds the packages so a routine
# `apt upgrade` can't swap them back.
#
# Does nothing if the installed qlcplus is already this build or newer. If the
# download fails and QLC+ isn't installed at all, falls back to the distro
# package so the rig still works, and says so.
#
# setup.sh embeds this file in its SSH session; `lightsctl.sh update-qlc`
# copies it to the Pi and runs it.
set -euo pipefail

QLC_BUILD="4.14.4-0+lightspi1"
QLC_RELEASE_URL="${QLC_RELEASE_URL:-https://github.com/gfargo/lights-pi/releases/download/qlcplus-4.14.4-lightspi1}"
# Written by build-debs.sh (SHA256SUMS) and pinned here.
QLC_SHA256SUMS='
2fa79058646e89a00a38508faefd0adae88db7a25d916ddcf052adbc666e1288  qlcplus_4.14.4-0+lightspi1_arm64.deb
2be5a4e7eb464d6f40795310a62c146aa9e4611f381ae4c12ff0104453bbb561  qlcplus_4.14.4-0+lightspi1_armhf.deb
f6f68dd42873941c10be0f53523b7bc4eba843fbf46595c37f8cb4c28c3d4ee6  qlcplus-data_4.14.4-0+lightspi1_all.deb
'

warn_distro() {
  echo "  WARNING: QLC+ from the distro is 4.14.1 on trixie. Its web server stops"
  echo "  accepting connections after 30; restart qlcplus-web if the UI hangs,"
  echo "  and run ./lightsctl.sh update-qlc once the Pi can reach GitHub."
}

fallback() {
  echo "  $1"
  if dpkg-query -W -f='${Status}' qlcplus 2>/dev/null | grep -q "ok installed"; then
    echo "  Keeping the installed qlcplus $(dpkg-query -W -f='${Version}' qlcplus)."
    exit 1
  fi
  echo "  Installing qlcplus from apt instead."
  apt-get install -y qlcplus && warn_distro && exit 0
  exit 1
}

installed="$(dpkg-query -W -f='${Version}' qlcplus 2>/dev/null || true)"
if [[ -n "$installed" ]] && dpkg --compare-versions "$installed" ge "$QLC_BUILD"; then
  echo "  qlcplus ${installed} is already installed (>= ${QLC_BUILD}); nothing to do."
  exit 0
fi

arch="$(dpkg --print-architecture)"
case "$arch" in
  armhf|arm64) ;;
  *) fallback "No lights-pi QLC+ build for ${arch}." ;;
esac

main_deb="qlcplus_${QLC_BUILD}_${arch}.deb"
data_deb="qlcplus-data_${QLC_BUILD}_all.deb"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

for f in "$data_deb" "$main_deb"; do
  curl -fsSL --retry 3 -o "${tmp}/${f}" "${QLC_RELEASE_URL}/${f}" \
    || fallback "Could not download ${f}."
  sum="$(printf '%s\n' "$QLC_SHA256SUMS" | awk -v f="$f" '$2 == f {print $1}')"
  [[ -n "$sum" ]] || fallback "No pinned checksum for ${f}."
  echo "${sum}  ${tmp}/${f}" | sha256sum -c --quiet - \
    || fallback "Checksum mismatch for ${f}; not installing it."
done

echo "  Installing qlcplus ${QLC_BUILD} (${arch})"
apt-mark unhold qlcplus qlcplus-data >/dev/null 2>&1 || true
DEBIAN_FRONTEND=noninteractive apt-get install -y \
  "${tmp}/${data_deb}" "${tmp}/${main_deb}"
apt-mark hold qlcplus qlcplus-data >/dev/null
echo "  qlcplus ${QLC_BUILD} installed and held."
