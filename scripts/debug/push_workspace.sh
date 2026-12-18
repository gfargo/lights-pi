#!/usr/bin/env bash
# push_workspace.sh
#
# Sends studio.qxw to the control server on the Pi (lightsctl.sh
# set-default-workspace), which writes it as both default.qxw AND autostart.qxw
# (real files, not symlinks: QLC+ 4.14.1 doesn't follow symlinks for
# autostart) and restarts QLC+. Never copies into ~/.qlcplus behind the
# server's back. Then verifies fixtures loaded.
#
# Usage (from repo root):
#   bash scripts/debug/push_workspace.sh

set -euo pipefail

PI_USER="${PI_USER:-riversway}"
PI_HOST="${PI_HOST:-lights.local}"
QLC_PORT="${QLC_PORT:-9999}"
WORKSPACE="studio.qxw"

if [ -f ".env" ]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi

SSH_OPTIONS=()
if [ -n "${SSH_KEY:-}" ]; then
  SSH_OPTIONS+=("-i" "$SSH_KEY" "-o" "IdentitiesOnly=yes")
fi
# bash 3.2 (macOS /bin/bash) treats an empty array as unset under set -u,
# so expand it only when it has elements.
SSH_CMD=(ssh ${SSH_OPTIONS[@]+"${SSH_OPTIONS[@]}"})

if [ ! -f "$WORKSPACE" ]; then
  echo "✗ $WORKSPACE not found. Run from repo root."
  exit 1
fi

echo "=== Pushing workspace to ${PI_USER}@${PI_HOST} ==="
echo ""

# The control server saves it, checks its fixture definitions and restarts QLC+
echo "--- Sending the workspace through the control server ---"
# 2: switched but QLC+ didn't restart; 3: switched, but the boot unit doesn't
# open default.qxw. Both are worth reading about, not stopping for: the checks
# below show what state QLC+ is in.
send_status=0
bash ./lightsctl.sh set-default-workspace "$WORKSPACE" || send_status=$?
case "$send_status" in
  0) echo "✓ Workspace sent" ;;
  2|3) echo "! Workspace sent, with a warning above (exit $send_status). Checking anyway." ;;
  *) echo "✗ The workspace was not sent (exit $send_status)."; exit "$send_status" ;;
esac
sleep 6   # QLC+ restarts after the switch

# Verify on Pi
"${SSH_CMD[@]}" "${PI_USER}@${PI_HOST}" "
  echo ''
  echo '--- Files on Pi ---'
  ls -la ~/.qlcplus/*.qxw
  echo ''
  echo '--- Fixture count in autostart.qxw ---'
  python3 -c \"
import xml.etree.ElementTree as ET
tree = ET.parse('/home/${PI_USER}/.qlcplus/autostart.qxw')
root = tree.getroot()
ns = 'http://www.qlcplus.org/Workspace'
fixtures = list(root.iter('{' + ns + '}Fixture'))
print(f'  {len(fixtures)} fixtures found')
for f in fixtures:
    name = f.find('{' + ns + '}Name')
    addr = f.find('{' + ns + '}Address')
    chs  = f.find('{' + ns + '}Channels')
    print(f'    - {name.text}  addr={addr.text}  ch={chs.text}')
\"
  echo ''
  echo '--- QLC+ service ---'
  systemctl is-active qlcplus-web.service && echo '✓ Service active' || echo '✗ Service failed'
  echo ''
  echo '--- Checking journalctl for workspace load ---'
  journalctl -u qlcplus-web.service -n 20 --no-pager
"

echo ""
echo "--- Probing WebSocket for channel values ---"
# Run on the Pi: QLC+'s web port is closed to the network.
# shellcheck disable=SC2016  # $py is the Pi's to expand
"${SSH_CMD[@]}" "${PI_USER}@${PI_HOST}" \
  'py=~/control-server-venv/bin/python; [ -x "$py" ] || py=python3; "$py" -' <<PYEOF
import asyncio, sys
try:
    import websockets
except ImportError:
    print("websockets not installed on the Pi, skipping probe")
    sys.exit(0)

async def probe():
    url = "ws://localhost:${QLC_PORT}/qlcplusWS"
    try:
        async with websockets.connect(url, open_timeout=6) as ws:
            await ws.send("QLC+API|getChannelsValues|1|1|32")
            import time
            deadline = time.time() + 4
            while time.time() < deadline:
                try:
                    msg = await asyncio.wait_for(ws.recv(), timeout=0.5)
                    if "getChannelsValues" in msg:
                        parts = msg.split("|")
                        count = (len(parts) - 3) // 3
                        print(f"✓ Got response with {count} channel entries")
                        if count > 0:
                            print("  Fixtures are loaded!")
                        else:
                            print("  ✗ Zero channels — workspace still not loading")
                        return
                except asyncio.TimeoutError:
                    break
            print("✗ No response from QLC+ WebSocket")
    except Exception as e:
        print(f"✗ WebSocket error: {e}")

asyncio.run(probe())
PYEOF

echo ""
echo "=== Done ==="
echo "To look: ./lightsctl.sh open-web, then add /simpleDesk to the address"
