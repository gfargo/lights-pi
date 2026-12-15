#!/usr/bin/env bash
# Closes QLC+'s own web page (port 9999) to the network. It has no login,
# drives DMX directly and listens on every interface with no option to bind
# elsewhere, so a firewall rule is the only thing that can close it.
#
# setup.sh, harden.sh and `lightsctl.sh qlc-web` send this file to the Pi and
# run qlc_web_guard there as root. Nothing runs when it is sourced.
#
# The rule is an nftables table of its own for that one port, IPv4 and IPv6, on
# every interface but loopback (so the control server still reaches QLC+ on
# localhost, and nginx can proxy it). It sets no default policy and touches no
# other table: SSH, the other servers, OSC, mDNS, Art-Net/sACN, Tailscale and
# any rules you added yourself are as they were. A refusal here holds even
# where another table accepts the packet (ufw, or Tailscale's own accept for
# tailscale0). A oneshot service puts the table back at every boot.

# qlc_web_guard <port> <QLC_WEB_LAN: 1 leaves the port open>
# LIGHTS_ROOT prefixes the paths written; only the tests set it.
# Every step is checked by hand: callers use `qlc_web_guard ... || ...`, which
# turns `set -e` off in here.
qlc_web_guard() {
  local port="$1" lan="${2:-0}"
  local name="lights-qlc-web-guard.service"
  local rules="${LIGHTS_ROOT:-}/etc/lights-pi/qlc-web-guard.nft"
  local unit="${LIGHTS_ROOT:-}/etc/systemd/system/${name}"

  case "$port" in
    ''|*[!0-9]*) echo "  QLC+ web port '${port}' is not a port number." >&2; return 1 ;;
  esac
  if [ "$port" -lt 1 ] || [ "$port" -gt 65535 ] || [ "$port" -eq 22 ]; then
    echo "  QLC+ web port '${port}' is not usable (22 is SSH)." >&2
    return 1
  fi

  if [ "$lan" = "1" ]; then
    if [ -f "$unit" ]; then
      systemctl disable --now "$name" || return 1
      rm -f "$unit" "$rules" || return 1
      systemctl daemon-reload || return 1
    fi
    if command -v nft >/dev/null 2>&1; then
      nft delete table inet lights_qlc_web 2>/dev/null || true
    fi
    # ufw, where it is on, closes everything it wasn't told to open.
    if command -v ufw >/dev/null 2>&1; then
      case "$(ufw status 2>/dev/null)" in
        *"Status: active"*) ufw allow "${port}/tcp" comment 'QLC+ web UI (no login)' || return 1 ;;
      esac
    fi
    echo "  QLC+ web page open to the network on ${port} (QLC_WEB_LAN=1). It has no login."
    return 0
  fi

  if ! command -v nft >/dev/null 2>&1; then
    apt-get install -y -q nftables || return 1
  fi

  mkdir -p "$(dirname "$rules")" "$(dirname "$unit")" || return 1
  # Declare, delete, define: loading this twice replaces the table in one go.
  cat > "${rules}.new" <<NFT || return 1
# Managed by lights-pi (scripts/provisioning/qlc_web_guard.sh). QLC+'s web page
# has no login. To open it to the network: ./lightsctl.sh qlc-web open
table inet lights_qlc_web
delete table inet lights_qlc_web
table inet lights_qlc_web {
	chain input {
		type filter hook input priority filter; policy accept;
		iifname != "lo" tcp dport ${port} counter reject with tcp reset
	}
}
NFT
  nft -c -f "${rules}.new" || { rm -f "${rules}.new"; return 1; }
  mv "${rules}.new" "$rules" || return 1

  # Loaded before the network comes up. Restarting or reloading nftables.service
  # flushes every table, so this one follows it.
  cat > "$unit" <<UNIT || return 1
[Unit]
Description=Close QLC+'s web port to the network (it has no login)
DefaultDependencies=no
After=local-fs.target nftables.service
Before=network-pre.target shutdown.target
Wants=network-pre.target
Conflicts=shutdown.target
PartOf=nftables.service
ReloadPropagatedFrom=nftables.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/nft -f ${rules}
ExecReload=/usr/sbin/nft -f ${rules}
ExecStop=-/usr/sbin/nft delete table inet lights_qlc_web

[Install]
WantedBy=sysinit.target
UNIT
  systemctl daemon-reload || return 1
  systemctl enable "$name" || return 1
  systemctl reload-or-restart "$name" || return 1
  nft list table inet lights_qlc_web >/dev/null || return 1
  echo "  QLC+ web page (${port}) closed to the network: it has no login."
  echo "  Reach it with ./lightsctl.sh open-web, or set QLC_WEB_LAN=1 to leave it open."
}
