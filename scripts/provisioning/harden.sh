#!/usr/bin/env bash
# Security hardening for the lights Pi.
# Run via: ./lightsctl.sh harden  (or as part of setup-full)
set -euo pipefail

PI_HOST="${PI_HOST:-}"
PI_USER="${PI_USER:-pi}"
QLC_PORT="${QLC_PORT:-9999}"
CONTROL_PORT="${CONTROL_PORT:-5000}"
OSC_LISTEN_PORT="${OSC_LISTEN_PORT:-8000}"
# QLC+'s own web page (port 9999) has no login and drives DMX directly, past
# the control server's password, strobe cap and logs. It stays closed to the
# network unless QLC_WEB_LAN=1. The control server reaches it on localhost;
# `lightsctl.sh open-web` reaches it over SSH.
QLC_WEB_LAN="${QLC_WEB_LAN:-0}"

# The rule that closes it, shared with setup.sh.
QLC_GUARD_LIB="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/qlc_web_guard.sh"
if [[ ! -f "$QLC_GUARD_LIB" ]]; then
  echo "Missing ${QLC_GUARD_LIB}" >&2
  exit 1
fi

if [[ -z "$PI_HOST" ]]; then
  echo "Set PI_HOST to the Pi's IP or hostname (e.g., 192.168.1.50)."
  exit 1
fi

ssh "${PI_USER}@${PI_HOST}" "sudo bash -s" <<EOF
set -euo pipefail

$(cat "${QLC_GUARD_LIB}")

echo "[1/4] Firewall (ufw)"
apt-get install -y -q ufw
# No 'ufw reset': it would drop the rules other installers add (control
# server, MCP server, OSC). Re-running this script only adds and tidies.
ufw default deny incoming
ufw default allow outgoing
ufw allow 22/tcp   comment 'SSH'
ufw allow 5353/udp comment 'mDNS (Avahi - lights.local)'
ufw allow 80/tcp   comment 'HTTP landing page'
ufw allow 443/tcp  comment 'HTTPS (nginx)'
ufw allow ${CONTROL_PORT}/tcp comment 'Control Server'
ufw allow ${OSC_LISTEN_PORT}/udp comment 'OSC (TouchOSC, QLab)'
if [[ "${QLC_WEB_LAN}" == "1" ]]; then
  ufw allow ${QLC_PORT}/tcp comment 'QLC+ web UI (no login)'
else
  ufw delete allow ${QLC_PORT}/tcp >/dev/null 2>&1 || true
fi
# Accept IGMP. ufw drops it by default, so the Pi never answers the
# router's membership queries; routers with IGMP snooping then stop
# forwarding mDNS (224.0.0.251) to it and lights.local stops resolving.
# 'ufw reset' above restores the stock before.rules, so re-add it here.
if ! grep -q -- '-p igmp -j ACCEPT' /etc/ufw/before.rules; then
  sed -i '/^# allow dhcp client to work/i # allow IGMP so mDNS keeps working behind IGMP-snooping routers\n-A ufw-before-input -p igmp -j ACCEPT\n' /etc/ufw/before.rules
fi
ufw --force enable
ufw status verbose
# Also needed with ufw on: Tailscale accepts its own traffic before ufw sees it.
if ! qlc_web_guard "${QLC_PORT}" "${QLC_WEB_LAN}"; then
  echo "  WARNING: the rule for QLC+'s web port failed; over Tailscale it may still be open."
fi

echo "[2/4] Unattended security upgrades"
apt-get install -y -q unattended-upgrades
DEBIAN_FRONTEND=noninteractive dpkg-reconfigure -plow unattended-upgrades
echo "  Security-only upgrades configured."

echo "[3/4] Hardware watchdog"
# Enable BCM watchdog in boot config (path varies by Pi OS version)
BOOT_CONFIG=""
if [[ -f /boot/firmware/config.txt ]]; then
  BOOT_CONFIG="/boot/firmware/config.txt"
elif [[ -f /boot/config.txt ]]; then
  BOOT_CONFIG="/boot/config.txt"
fi
if [[ -n "\${BOOT_CONFIG}" ]]; then
  if ! grep -q 'dtparam=watchdog=on' "\${BOOT_CONFIG}"; then
    echo 'dtparam=watchdog=on' >> "\${BOOT_CONFIG}"
    echo "  dtparam=watchdog=on added to \${BOOT_CONFIG}"
  else
    echo "  watchdog already enabled in \${BOOT_CONFIG}"
  fi
fi
# Have systemd kick the hardware watchdog — no extra daemon needed
if grep -q '^#RuntimeWatchdogSec' /etc/systemd/system.conf; then
  sed -i 's/^#RuntimeWatchdogSec=.*/RuntimeWatchdogSec=15/' /etc/systemd/system.conf
elif ! grep -q '^RuntimeWatchdogSec' /etc/systemd/system.conf; then
  echo 'RuntimeWatchdogSec=15' >> /etc/systemd/system.conf
fi
systemctl daemon-reload
echo "  systemd RuntimeWatchdogSec=15 set."

echo "[4/4] udev rule for ENTTEC DMX USB Pro"
cat > /etc/udev/rules.d/99-enttec-dmx.rules <<'UDEV'
# ENTTEC DMX USB Pro — stable symlink at /dev/dmx0
# Vendor 0403 = FTDI, Product 6001 = FT232 serial (used by ENTTEC Pro)
SUBSYSTEM=="tty", ATTRS{idVendor}=="0403", ATTRS{idProduct}=="6001", SYMLINK+="dmx0", MODE="0660", GROUP="dialout"
UDEV
udevadm control --reload-rules
udevadm trigger
echo "  udev rule installed. ENTTEC will appear at /dev/dmx0 after replug."

EOF

echo ""
echo "Hardening complete."
echo "A reboot is needed to activate the hardware watchdog: ./lightsctl.sh reboot"
