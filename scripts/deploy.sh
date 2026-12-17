#!/usr/bin/env bash
# deploy.sh — sync latest code to Pi and restart services
#
# Usage (from repo root on your Mac):
#   bash scripts/deploy.sh
#
# Or with explicit host:
#   PI_HOST=192.168.1.50 bash scripts/deploy.sh
#
# Ports come from the environment or .env, as for lightsctl.sh and the
# service installers: CONTROL_PORT (default 5000), QLC_PORT (QLC+'s web
# server, default 9999) and MCP_PORT (default 5001).

set -euo pipefail

# Save any explicitly-passed PI_HOST before sourcing .env
_EXPLICIT_PI_HOST="${PI_HOST:-}"

if [ -f ".env" ]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi

# Explicit CLI override takes priority over .env
PI_USER="${PI_USER:-riversway}"
if [ -n "$_EXPLICIT_PI_HOST" ]; then
  PI_HOST="$_EXPLICIT_PI_HOST"
else
  PI_HOST="${PI_HOST:-${TAILSCALE_HOST:-lights.local}}"
fi
PI_HOME="/home/${PI_USER}"
CONTROL_PORT="${CONTROL_PORT:-5000}"
QLC_PORT="${QLC_PORT:-9999}"
MCP_PORT="${MCP_PORT:-5001}"
# They go into commands run on the Pi, so only a plain port number will do.
for _port_var in CONTROL_PORT QLC_PORT MCP_PORT; do
  _port="${!_port_var}"
  if ! [[ "$_port" =~ ^[0-9]{1,5}$ ]] || [ "$_port" -lt 1 ] || [ "$_port" -gt 65535 ]; then
    echo "ERROR: ${_port_var} must be a port number (1-65535), not '${_port}'" >&2
    exit 1
  fi
done

SSH_OPTIONS=()
if [ -n "${SSH_KEY:-}" ]; then
  SSH_OPTIONS+=("-i" "$SSH_KEY" "-o" "IdentitiesOnly=yes")
fi
# bash 3.2 (macOS /bin/bash) treats an empty array as unset under set -u,
# so expand it only when it has elements.
SSH_CMD=(ssh ${SSH_OPTIONS[@]+"${SSH_OPTIONS[@]}"})
RSYNC_RSH="ssh ${SSH_OPTIONS[*]+${SSH_OPTIONS[*]}}"

echo "=== Deploying to ${PI_USER}@${PI_HOST} ==="

echo "--- Syncing files ---"
# Sync control-server and scripts; exclude venv, cache, .git, and .env
# .env lives on the Pi only (contains secrets) — never overwrite it
rsync -avz --delete -e "$RSYNC_RSH" \
  --exclude='__pycache__' \
  --exclude='*.pyc' \
  --exclude='.git' \
  --exclude='.env' \
  --exclude='.env.*' \
  --exclude='.pytest_cache' \
  --exclude='.ruff_cache' \
  --exclude='static/logo.*' \
  --exclude='static/theme.css' \
  --exclude='.deployed.json' \
  control-server/ "${PI_USER}@${PI_HOST}:${PI_HOME}/control-server/"

# What was deployed, for Diagnostics → Self-test (the Pi has no git checkout).
DEPLOY_DESCRIBE="$(git describe --tags --always --dirty 2>/dev/null || echo unknown)"
DEPLOY_COMMIT="$(git rev-parse HEAD 2>/dev/null || true)"
DEPLOY_BRANCH="$(git rev-parse --abbrev-ref HEAD 2>/dev/null || true)"
printf '{"describe": "%s", "commit": "%s", "branch": "%s", "deployed_at": %s}\n' \
  "$DEPLOY_DESCRIBE" "$DEPLOY_COMMIT" "$DEPLOY_BRANCH" "$(date +%s)" \
  | "${SSH_CMD[@]}" "${PI_USER}@${PI_HOST}" "cat > '${PI_HOME}/control-server/.deployed.json'"
echo "Deployed version: ${DEPLOY_DESCRIBE} (${DEPLOY_BRANCH})"

rsync -avz --delete -e "$RSYNC_RSH" \
  --exclude='__pycache__' \
  --exclude='*.pyc' \
  scripts/ "${PI_USER}@${PI_HOST}:${PI_HOME}/scripts/"

rsync -avz -e "$RSYNC_RSH" lightsctl.sh "${PI_USER}@${PI_HOST}:${PI_HOME}/lightsctl.sh"

echo ""
echo "--- Syncing Python dependencies ---"
# requirements.txt is part of the control-server/ sync above, but nothing
# actually installs it — a deploy that changes/adds a dependency (e.g. a new
# feature's import) would otherwise crash-loop the service on restart with
# no rsync-visible warning. pip install is idempotent/fast when nothing
# changed, so this runs on every deploy rather than only on first install.
# `set -e` so a failed install aborts the deploy before the restart.
"${SSH_CMD[@]}" "${PI_USER}@${PI_HOST}" "
  set -e
  ~/control-server-venv/bin/pip install -q -r ${PI_HOME}/control-server/requirements.txt
"

echo ""
echo "--- Checking QLC+ before restart ---"
# The control server holds the only QLC+ link. If QLC+'s web server is wedged
# (its port stops answering), restarting lighting-control drops that link.
if ! "${SSH_CMD[@]}" "${PI_USER}@${PI_HOST}" "curl -s -m 5 -o /dev/null http://localhost:${QLC_PORT}/"; then
  echo "WARNING: QLC+'s web server on :${QLC_PORT} is not answering (wedged)."
  echo "  Restarting lighting-control will drop the working QLC+ link."
  echo "  The control server's watchdog (v2.23) will restart QLC+ within ~2 minutes;"
  echo "  expect the lights to blink when it does."
else
  echo "✓ QLC+ web server answering on :${QLC_PORT}"
fi

echo ""
echo "--- Restarting control server ---"
# `systemctl is-active` 2s after restart says "active" even when the process
# is about to die on an import error (it took ~4s to crash on 2026-09-19).
# Poll /healthz instead and fail the deploy loudly if it never answers.
"${SSH_CMD[@]}" "${PI_USER}@${PI_HOST}" "
  set -e
  hz=\$(mktemp)
  trap 'rm -f \"\$hz\"' EXIT
  sudo systemctl restart lighting-control.service
  up=0
  for i in \$(seq 1 20); do
    # 503 is fine here: it means Flask is up but a subsystem (QLC+ ws) is red,
    # which is a rig problem, not a deploy failure. Only no-answer is a failure.
    code=\$(curl -s -o \"\$hz\" --max-time 3 -w '%{http_code}' http://localhost:${CONTROL_PORT}/healthz 2>/dev/null || true)
    if [ \"\$code\" = 200 ] || [ \"\$code\" = 503 ]; then
      up=1
      echo \"✓ lighting-control.service serving (/healthz \$code after \${i}s)\"
      break
    fi
    sleep 1
  done
  if [ \"\$up\" != 1 ]; then
    echo '✗ lighting-control.service did not become healthy within 20s'
    echo \"   state: \$(systemctl is-active lighting-control.service)\"
    journalctl -u lighting-control.service --since '30 sec ago' --no-pager | grep -v midi-listener | tail -25
    exit 1
  fi
  # HTTP being up is not success: wait (up to ~180s) for the QLC+ link itself.
  echo 'Waiting for /healthz to report qlc_ws: true (up to 180s)...'
  for i in \$(seq 1 90); do
    if curl -s --max-time 3 http://localhost:${CONTROL_PORT}/healthz 2>/dev/null | tr -d ' ' | grep -q '\"qlc_ws\":true'; then
      echo \"✓ QLC+ link up (qlc_ws: true after ~\$((i * 2))s)\"
      exit 0
    fi
    sleep 2
  done
  echo '✗ qlc_ws is still not true after ~180s: the control server is up but cannot reach QLC+.'
  echo \"   /healthz: \$(curl -s --max-time 3 http://localhost:${CONTROL_PORT}/healthz 2>/dev/null)\"
  exit 1
"

echo ""
echo "--- MCP server ---"
# Only on Pis where it was installed (./lightsctl.sh mcp-install, which also
# writes the unit and the venv). ~/mcp-server/.env holds its secrets and is
# never overwritten or deleted.
if "${SSH_CMD[@]}" "${PI_USER}@${PI_HOST}" "systemctl cat lighting-mcp.service >/dev/null 2>&1"; then
  rsync -avz --delete -e "$RSYNC_RSH" \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    --exclude='.env' \
    --exclude='.env.*' \
    mcp-server/ "${PI_USER}@${PI_HOST}:${PI_HOME}/mcp-server/"
  "${SSH_CMD[@]}" "${PI_USER}@${PI_HOST}" "
    set -e
    ~/mcp-server-venv/bin/pip install -q --disable-pip-version-check -r ${PI_HOME}/mcp-server/requirements.txt
    sudo systemctl restart lighting-mcp.service
    for i in \$(seq 1 30); do
      # Any HTTP answer means uvicorn is up (GET /mcp without a session is a 4xx).
      code=\$(curl -s -o /dev/null --max-time 3 -w '%{http_code}' http://localhost:${MCP_PORT}/mcp 2>/dev/null || true)
      if [ \"\$code\" != 000 ] && [ -n \"\$code\" ]; then
        echo \"✓ lighting-mcp.service answering on :${MCP_PORT} (HTTP \$code after \${i}s)\"
        exit 0
      fi
      sleep 1
    done
    echo '✗ lighting-mcp.service did not answer on :${MCP_PORT} within 30s'
    echo \"   state: \$(systemctl is-active lighting-mcp.service)\"
    journalctl -u lighting-mcp.service --since '45 sec ago' --no-pager | tail -25
    exit 1
  "
else
  echo "Not installed on this Pi; skipping (./lightsctl.sh mcp-install to add it)."
fi

echo ""
echo "=== Done ==="
echo "Control server: http://${PI_HOST}:${CONTROL_PORT}"
echo "QLC+ web:       http://${PI_HOST}:${QLC_PORT} is closed by default; use ./lightsctl.sh open-web"
