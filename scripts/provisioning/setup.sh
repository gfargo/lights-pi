#!/usr/bin/env bash
set -euo pipefail

PI_HOST="${PI_HOST:-}"
PI_USER="${PI_USER:-pi}"

# Setup wifi (the one you're on now) + Studio wifi (where it will live)
WIFI1_SSID="${WIFI1_SSID:-}"
WIFI1_PSK="${WIFI1_PSK:-}"
WIFI2_SSID="${WIFI2_SSID:-}"
WIFI2_PSK="${WIFI2_PSK:-}"

PI_HOSTNAME="${PI_HOSTNAME:-lights}"
QLC_PORT="${QLC_PORT:-9999}"
PI_MODEL="${PI_MODEL:-}"      # 3, 4 or 5; empty reads it from the Pi
RTC_CHARGE="${RTC_CHARGE:-}"  # 1 charges a Pi 5's rechargeable clock battery
QLC_WEB_LAN="${QLC_WEB_LAN:-0}"  # 1 leaves QLC+'s web page (no login) open to the network

# Installs lights-pi's QLC+ build (trixie's 4.14.1 wedges after 30 web
# connections). Embedded in the SSH session below, so no extra login.
QLC_INSTALLER="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/qlcplus/install-on-pi.sh"
if [[ ! -f "$QLC_INSTALLER" ]]; then
  echo "Missing ${QLC_INSTALLER}" >&2
  exit 1
fi

# Model detection and RTC charging, embedded in the SSH session the same way.
PI_MODEL_LIB="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/pi_model.sh"
if [[ ! -f "$PI_MODEL_LIB" ]]; then
  echo "Missing ${PI_MODEL_LIB}" >&2
  exit 1
fi

# The rule that closes QLC+'s web port, shared with harden.sh.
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

$(cat "${PI_MODEL_LIB}")

$(cat "${QLC_GUARD_LIB}")

MODEL_NAME="\$(tr -d '\\0' < /proc/device-tree/model 2>/dev/null || true)"
DETECTED_MODEL="\$(pi_generation "\${MODEL_NAME}")"
PI_MODEL="${PI_MODEL}"
PI_MODEL="\${PI_MODEL:-\${DETECTED_MODEL}}"
RTC_CHARGE="${RTC_CHARGE}"

echo "Hardware: \${MODEL_NAME:-unknown}"
if [[ -n "\${DETECTED_MODEL}" && "\${PI_MODEL}" != "\${DETECTED_MODEL}" ]]; then
  echo "  PI_MODEL=\${PI_MODEL} was given, but this looks like a Pi \${DETECTED_MODEL}; using \${PI_MODEL}."
fi
# Checked before anything changes: a Pi 5 is only supported on a 64-bit OS.
if [[ "\${DETECTED_MODEL}" == "5" && "\$(dpkg --print-architecture)" != "arm64" ]]; then
  echo "This Pi 5 runs a 32-bit OS. Re-flash it with Raspberry Pi OS Lite (64-bit)."
  exit 1
fi

echo "[1/9] Hostname"
hostnamectl set-hostname "${PI_HOSTNAME}"

echo "[2/9] Packages"
apt-get update
apt-get -y upgrade
apt-get install -y avahi-daemon tmux htop git curl ca-certificates usbutils wpasupplicant iw nftables
# Audio reactivity support (issue #28): USB mic via ALSA and PortAudio
apt-get install -y portaudio19-dev
# Decoding songs attached to cue lists over MCP (#224); without it only WAV works
apt-get install -y --no-install-recommends ffmpeg

systemctl enable avahi-daemon
systemctl start avahi-daemon

# Scope mDNS announcements to the LAN interface only. Without this, Avahi
# publishes lights.local on every interface (including tailscale0), which
# advertises unreachable addresses to LAN clients.
AVAHI_CONF="/etc/avahi/avahi-daemon.conf"
if ! grep -q '^allow-interfaces=' "\${AVAHI_CONF}"; then
  sed -i 's/^\\[server\\]/[server]\\nallow-interfaces=wlan0/' "\${AVAHI_CONF}"
  systemctl restart avahi-daemon
fi

echo "[3/9] Configure Wi-Fi with two networks"
if systemctl is-active --quiet NetworkManager; then
  # Raspberry Pi OS Bookworm+ manages Wi-Fi with NetworkManager, which never
  # reads /etc/wpa_supplicant/wpa_supplicant.conf. Profiles must go through
  # nmcli or they do not exist after a reboot.
  echo "  NetworkManager active — writing persistent connection profiles"

  # The Pi 3's BCM43430 drops off the network under Wi-Fi power management.
  printf '[connection]\nwifi.powersave = 2\n' > /etc/NetworkManager/conf.d/wifi-powersave.conf
  systemctl reload NetworkManager || true

  nm_wifi_profile() {
    local ssid="\$1" psk="\$2" priority="\$3"
    if nmcli -t -f NAME connection show | grep -qx "\${ssid}"; then
      # modify, not delete+add: deleting the profile we are SSH'd in over drops the session
      nmcli connection modify "\${ssid}" wifi-sec.key-mgmt wpa-psk wifi-sec.psk "\${psk}" \
        connection.autoconnect yes connection.autoconnect-priority "\${priority}" \
        connection.autoconnect-retries 0 ipv4.dhcp-timeout 60
    else
      nmcli connection add type wifi con-name "\${ssid}" ifname wlan0 ssid "\${ssid}" \
        wifi-sec.key-mgmt wpa-psk wifi-sec.psk "\${psk}" \
        connection.autoconnect yes connection.autoconnect-priority "\${priority}" \
        connection.autoconnect-retries 0 ipv4.dhcp-timeout 60 >/dev/null
    fi
    echo "  profile: \${ssid} (priority \${priority})"
  }
  nm_wifi_profile "${WIFI2_SSID}" "${WIFI2_PSK}" 20
  nm_wifi_profile "${WIFI1_SSID}" "${WIFI1_PSK}" 10
else
WPA_CONF="/etc/wpa_supplicant/wpa_supplicant.conf"
cp -a "\${WPA_CONF}" "\${WPA_CONF}.bak.\$(date +%s)" || true

cat > "\${WPA_CONF}" <<WPA
ctrl_interface=DIR=/var/run/wpa_supplicant GROUP=netdev
update_config=1
country=US

# Prefer studio Wi-Fi when available
network={
  ssid="${WIFI2_SSID}"
  psk="${WIFI2_PSK}"
  priority=20
}

# Setup Wi-Fi (fallback)
network={
  ssid="${WIFI1_SSID}"
  psk="${WIFI1_PSK}"
  priority=10
}
WPA

chmod 600 "\${WPA_CONF}"
systemctl restart wpa_supplicant || true
fi

echo "[4/9] Waiting for network after Wi-Fi reconfiguration"
_dns_ok=0
for _cnt in 1 2 3 4 5 6 7 8 9 10 11 12; do
  if getent hosts deb.debian.org >/dev/null 2>&1; then
    echo "  DNS OK"
    _dns_ok=1
    break
  fi
  echo "  Waiting for network... (\${_cnt}/12)"
  sleep 5
done
if [[ \${_dns_ok} -eq 0 ]]; then
  echo "  DNS still failing; injecting fallback nameserver 1.1.1.1"
  grep -q 'nameserver 1.1.1.1' /etc/resolv.conf || echo 'nameserver 1.1.1.1' >> /etc/resolv.conf
  apt-get update -q
fi

echo "[5/9] Install QLC+ (best effort)"
cat > /tmp/qlcplus-install.sh <<'QLCINSTALL'
$(cat "${QLC_INSTALLER}")
QLCINSTALL
bash /tmp/qlcplus-install.sh || {
  echo "  Install failed; refreshing package lists and retrying..."
  apt-get update -q
  bash /tmp/qlcplus-install.sh || echo "  QLC+ install failed. Once the network is stable, run: ./lightsctl.sh update-qlc"
}
rm -f /tmp/qlcplus-install.sh

echo "[6/9] Create QLC+ systemd service (headless web UI)"
SERVICE_FILE="/etc/systemd/system/qlcplus-web.service"

cat > "\${SERVICE_FILE}" <<SERVICE
[Unit]
Description=QLC+ Headless Web Interface
After=network-online.target local-fs.target
Wants=network-online.target
# Give USB devices time to enumerate before starting
After=dev-bus-usb.device
StartLimitIntervalSec=120
StartLimitBurst=5

[Service]
Type=simple
User=${PI_USER}
Environment=HOME=/home/${PI_USER}
Environment=QT_QPA_PLATFORM=minimal
Environment=XDG_RUNTIME_DIR=/run/qlcplus
RuntimeDirectory=qlcplus
RuntimeDirectoryMode=0700
WorkingDirectory=/home/${PI_USER}
# Brief delay so USB DMX interface is fully enumerated
ExecStartPre=/bin/sleep 3
# --open loads the workspace; autostart.qxw symlink is a belt-and-suspenders backup
ExecStart=/usr/bin/qlcplus --nogui --web --web-port ${QLC_PORT} --open /home/${PI_USER}/.qlcplus/default.qxw
Restart=on-failure
RestartSec=5
# Don't restart if QLC+ exits cleanly (e.g. after scene inject restart)
SuccessExitStatus=0

[Install]
WantedBy=multi-user.target
SERVICE

systemctl daemon-reload
systemctl enable qlcplus-web.service

# Allow the lights-pi user to restart qlcplus-web.service without a password
# so the workspace-switching route can restart QLC+ after swapping default.qxw.
SUDOERS_DROP="/etc/sudoers.d/lights-pi-qlc"
cat > "\${SUDOERS_DROP}" <<SUDOERS
# Narrow NOPASSWD grant for lights-pi workspace switching
${PI_USER} ALL=(root) NOPASSWD: /bin/systemctl restart qlcplus-web.service
SUDOERS
chmod 0440 "\${SUDOERS_DROP}"
visudo -cf "\${SUDOERS_DROP}" && echo "  ✓ sudoers drop-in created" || { rm "\${SUDOERS_DROP}"; echo "  ✗ sudoers syntax error — removed, restart grant skipped"; }

# Create autostart.qxw symlink so QLC+ loads the workspace automatically.
# QLC+ checks for ~/.qlcplus/autostart.qxw on startup in --nogui --web mode.
# This is more reliable than the --open flag on some Pi builds.
QLCPLUS_DIR="/home/${PI_USER}/.qlcplus"
mkdir -p "\${QLCPLUS_DIR}"
chown ${PI_USER}:${PI_USER} "\${QLCPLUS_DIR}"
if [[ ! -e "\${QLCPLUS_DIR}/autostart.qxw" ]]; then
  if [[ -f "\${QLCPLUS_DIR}/default.qxw" ]]; then
    cp "\${QLCPLUS_DIR}/default.qxw" "\${QLCPLUS_DIR}/autostart.qxw"
    echo "  ✓ Created autostart.qxw (real copy of default.qxw)"
  else
    echo "  ℹ default.qxw not found yet; create it then run:"
    echo "    cp ~/.qlcplus/default.qxw ~/.qlcplus/autostart.qxw"
  fi
elif [[ -L "\${QLCPLUS_DIR}/autostart.qxw" ]]; then
  # Replace symlink with real file — QLC+ 4.14.1 doesn't follow symlinks for autostart
  cp "\${QLCPLUS_DIR}/default.qxw" "\${QLCPLUS_DIR}/autostart.qxw"
  echo "  ✓ Replaced symlink with real copy of default.qxw"
else
  echo "  ✓ autostart.qxw already exists"
fi

# Before QLC+ starts: its web page has no login and listens on every interface.
QLC_GUARD_FAILED=0
qlc_web_guard "${QLC_PORT}" "${QLC_WEB_LAN}" || QLC_GUARD_FAILED=1

systemctl restart qlcplus-web.service || true

echo "[7/9] System configuration"
# Persist journal logs across reboots
mkdir -p /etc/systemd/journald.conf.d
cat > /etc/systemd/journald.conf.d/persistent.conf <<JCONF
[Journal]
Storage=persistent
JCONF
systemctl restart systemd-journald
echo "  Journal storage set to persistent."

# ENTTEC USB access without sudo
usermod -aG dialout ${PI_USER}
echo "  ${PI_USER} added to dialout group (takes effect on next login)."

# USB audio / ALSA access without sudo (required for audio reactivity, issue #28)
usermod -aG audio ${PI_USER}
echo "  ${PI_USER} added to audio group (USB mic access for BPM detection)."

echo "[8/9] Pi model-specific optimizations"
if [[ "\${PI_MODEL}" == "3" ]]; then
  echo "  Applying Pi 3 performance optimizations..."
  
  # Reduce GPU memory (we don't need graphics)
  CONFIG_TXT="/boot/config.txt"
  if [[ -f /boot/firmware/config.txt ]]; then
    CONFIG_TXT="/boot/firmware/config.txt"
  fi
  
  # GPU memory reduction
  if ! grep -q "^gpu_mem=" "\${CONFIG_TXT}"; then
    echo "gpu_mem=16" >> "\${CONFIG_TXT}"
    echo "    ✓ Reduced GPU memory to 16MB (more RAM for QLC+)"
  fi
  
  # Disable Bluetooth (frees up resources)
  if ! grep -q "^dtoverlay=disable-bt" "\${CONFIG_TXT}"; then
    echo "dtoverlay=disable-bt" >> "\${CONFIG_TXT}"
    systemctl disable hciuart.service 2>/dev/null || true
    systemctl disable bluetooth.service 2>/dev/null || true
    echo "    ✓ Disabled Bluetooth (saves CPU and memory)"
  fi
  
  # Disable HDMI (saves power and memory)
  if ! grep -q "^hdmi_blanking=2" "\${CONFIG_TXT}"; then
    echo "hdmi_blanking=2" >> "\${CONFIG_TXT}"
    echo "    ✓ Disabled HDMI output (saves power)"
  fi
  
  # Optimize swap for low memory
  if [[ -f /etc/dphys-swapfile ]]; then
    sed -i 's/^CONF_SWAPSIZE=.*/CONF_SWAPSIZE=512/' /etc/dphys-swapfile
    dphys-swapfile setup 2>/dev/null || true
    dphys-swapfile swapon 2>/dev/null || true
    echo "    ✓ Increased swap to 512MB"
  fi
  
  # Cap the journal. The cap sets how far back logs go, not how much is
  # written, so it does nothing for SD card wear; 50M held barely a day,
  # too short to look back at an intermittent fault. 500M keeps weeks.
  mkdir -p /etc/systemd/journald.conf.d
  cat > /etc/systemd/journald.conf.d/pi3-optimize.conf <<JOPT
[Journal]
SystemMaxUse=500M
RuntimeMaxUse=50M
JOPT
  echo "    ✓ Limited journal size to 500MB (weeks of history)"
  
  # Disable unnecessary services
  for service in triggerhappy.service avahi-daemon.socket cups.service; do
    if systemctl is-enabled "\${service}" >/dev/null 2>&1; then
      systemctl disable "\${service}" 2>/dev/null || true
    fi
  done
  echo "    ✓ Disabled unnecessary services"
  
  # Set CPU governor to performance (better for real-time lighting)
  if [[ -f /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor ]]; then
    echo "performance" > /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor 2>/dev/null || true
    # Make it persistent
    cat > /etc/rc.local <<RCLOCAL
#!/bin/sh -e
echo performance > /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor
exit 0
RCLOCAL
    chmod +x /etc/rc.local
    echo "    ✓ Set CPU governor to performance mode"
  fi
  
  echo "  Pi 3 optimizations complete. Reboot to apply them: ./lightsctl.sh reboot"
else
  echo "  Standard configuration (the optimizations are for the Pi 3 only)"
fi

if [[ "\${RTC_CHARGE}" == "1" ]]; then
  if [[ "\${DETECTED_MODEL}" == "5" ]]; then
    BOOT_CONFIG="/boot/firmware/config.txt"
    [[ -f "\${BOOT_CONFIG}" ]] || BOOT_CONFIG="/boot/config.txt"
    enable_rtc_charging "\${BOOT_CONFIG}"
  else
    echo "  RTC_CHARGE=1 ignored: only the Pi 5 has a clock battery socket."
  fi
fi

echo "[9/9] Done"
echo "  ENTTEC check:  lsusb"
if [[ "${QLC_WEB_LAN}" == "1" ]]; then
  echo "  QLC+ web:      http://${PI_HOSTNAME}.local:${QLC_PORT} (open to the network, no login)"
else
  echo "  QLC+ web:      ./lightsctl.sh open-web (port ${QLC_PORT} is closed to the network)"
fi
systemctl status qlcplus-web.service --no-pager || true
if [[ "\${QLC_GUARD_FAILED}" == "1" ]]; then
  echo ""
  echo "WARNING: port ${QLC_PORT} could not be set up as asked. QLC+'s web page has no login."
  echo "  See the error above, then run: ./lightsctl.sh qlc-web close"
fi
EOF

echo ""
echo "Done. If you changed Wi-Fi settings, the Pi may switch networks when you move it."
