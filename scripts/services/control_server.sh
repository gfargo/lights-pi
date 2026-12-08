#!/usr/bin/env bash
# Install and configure the Natural Language Control Server

set -euo pipefail

# Allow script to be sourced or run directly
if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
  CONTROL_DIR="${SCRIPT_DIR}/control-server"
  SERVICE_NAME="lighting-control.service"
  CONTROL_PORT="${CONTROL_PORT:-5000}"
else
  # Being sourced by lightsctl.sh - variables already set
  CONTROL_DIR="${SCRIPT_DIR}/control-server"
  SERVICE_NAME="lighting-control.service"
  CONTROL_PORT="${CONTROL_PORT:-5000}"
fi

function install_control_server() {
  echo "Installing Natural Language Control Server on Pi..."
  
  # Check if pip3 is installed, install if needed
  echo "Checking Python dependencies..."
  if ! "${REMOTE_CMD[@]}" "which pip3 >/dev/null 2>&1"; then
    echo "Installing pip3..."
    run_sudo apt-get update -qq
    run_sudo apt-get install -y python3-pip python3-venv
  fi
  
  # ffmpeg decodes songs attached to cue lists over MCP (#224); without it
  # only WAV songs get a waveform. Idempotent, so re-running control-install
  # adds it to a Pi provisioned before it was needed.
  if ! "${REMOTE_CMD[@]}" "command -v ffmpeg >/dev/null 2>&1"; then
    echo "Installing ffmpeg..."
    run_sudo apt-get update -qq
    run_sudo apt-get install -y --no-install-recommends ffmpeg
  fi

  # On a 64-bit OS, pip has no wheel for numpy 1.x or python-rtmidi on Python
  # 3.13 and builds both here. (A 32-bit Pi gets wheels from piwheels.)
  local build_deps="python3-dev build-essential pkg-config libasound2-dev"
  if [[ "$("${REMOTE_CMD[@]}" "dpkg --print-architecture")" == "arm64" ]] \
      && ! "${REMOTE_CMD[@]}" "dpkg -s ${build_deps} >/dev/null 2>&1"; then
    echo "Installing build tools (the first install then takes a while)..."
    run_sudo apt-get update -qq
    run_sudo apt-get install -y ${build_deps}
  fi

  # Create virtual environment on Pi
  echo "Setting up Python virtual environment..."
  "${REMOTE_CMD[@]}" "python3 -m venv ~/control-server-venv || true"
  
  # Copy control server files to Pi. rsync keeps per-install files (logo,
  # theme, .env) and does not delete anything on the Pi.
  echo "Copying control server files to Pi..."
  local rsync_rsh="ssh ${SSH_OPTIONS[*]}"
  "${REMOTE_CMD[@]}" "mkdir -p ~/control-server"
  rsync -az -e "$rsync_rsh" \
    --exclude='__pycache__' --exclude='*.pyc' --exclude='.git' \
    --exclude='.env' --exclude='.env.new' \
    --exclude='.pytest_cache' --exclude='.ruff_cache' \
    --exclude='static/logo.*' --exclude='static/theme.css' \
    "${CONTROL_DIR}/" "${PI_USER}@${PI_HOST}:~/control-server/"

  # Copy lightsctl.sh and scripts to Pi
  echo "Copying lightsctl.sh and scripts to Pi..."
  "${SCP_CMD[@]}" "${SCRIPT_DIR}/lightsctl.sh" "${PI_USER}@${PI_HOST}:~/"
  "${SCP_CMD[@]}" -r "${SCRIPT_DIR}/scripts" "${PI_USER}@${PI_HOST}:~/"
  "${REMOTE_CMD[@]}" "chmod +x ~/lightsctl.sh"
  
  # Copy .env file (never clobbers an existing one without --force / FORCE=1)
  if [[ -f "${SCRIPT_DIR}/.env" ]]; then
    source "${SCRIPT_DIR}/scripts/lib/env_push.sh"
    push_env_file "${SCRIPT_DIR}/.env" ""
    push_env_file "${SCRIPT_DIR}/.env" "control-server"
  fi

  # Install Python dependencies (after the copy, so requirements.txt exists
  # and is current)
  echo "Installing Python dependencies..."
  "${REMOTE_CMD[@]}" "~/control-server-venv/bin/pip install -r ~/control-server/requirements.txt"
  
  # Create systemd service
  echo "Creating systemd service..."
  cat > /tmp/${SERVICE_NAME} <<EOF
[Unit]
Description=Lighting Control Server
After=network.target qlcplus-web.service

[Service]
Type=simple
User=${PI_USER}
WorkingDirectory=/home/${PI_USER}/control-server
Environment="PATH=/home/${PI_USER}/control-server-venv/bin:/usr/local/bin:/usr/bin:/bin"
Environment="CONTROL_PORT=${CONTROL_PORT}"
Environment="PYTHONUNBUFFERED=1"
EnvironmentFile=/home/${PI_USER}/control-server/.env
ExecStart=/home/${PI_USER}/control-server-venv/bin/gunicorn -k eventlet -w 1 -b [::]:${CONTROL_PORT} -c /home/${PI_USER}/control-server/gunicorn.conf.py app:app
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

  "${SCP_CMD[@]}" /tmp/${SERVICE_NAME} "${PI_USER}@${PI_HOST}:/tmp/"
  rm /tmp/${SERVICE_NAME}
  
  run_sudo mv /tmp/${SERVICE_NAME} /etc/systemd/system/${SERVICE_NAME}
  run_sudo systemctl daemon-reload
  run_sudo systemctl enable ${SERVICE_NAME}
  run_sudo systemctl start ${SERVICE_NAME}
  
  # Add firewall rule for control server port
  echo "Configuring firewall..."
  run_sudo ufw allow ${CONTROL_PORT}/tcp comment "'Control Server'"
  # OSC input (TouchOSC, QLab) listens on UDP; without this rule only
  # Tailscale peers can reach it. See docs/OSC.md.
  run_sudo ufw allow ${OSC_LISTEN_PORT:-8000}/udp comment "'OSC (TouchOSC, QLab)'"
  
  echo "✓ Control server installed and started"
  echo ""
  echo "Access at: http://lights.local:${CONTROL_PORT}"

  # Open mode is the default, so say what it means at install time.
  if ! "${REMOTE_CMD[@]}" "grep -Eq '^LIGHTS_PASSWORD=.+' ~/control-server/.env 2>/dev/null"; then
    echo ""
    echo "⚠ No LIGHTS_PASSWORD is set: anyone on this network can control the lights."
    echo "  To add one: ./lightsctl.sh set-password"
  fi
}

function uninstall_control_server() {
  echo "Uninstalling Natural Language Control Server..."
  
  run_sudo systemctl stop ${SERVICE_NAME} || true
  run_sudo systemctl disable ${SERVICE_NAME} || true
  run_sudo rm -f /etc/systemd/system/${SERVICE_NAME}
  run_sudo systemctl daemon-reload
  
  # Remove firewall rule
  echo "Removing firewall rule..."
  run_sudo ufw delete allow ${CONTROL_PORT}/tcp || true
  
  echo "✓ Control server uninstalled"
}

function status_control_server() {
  run_sudo systemctl status ${SERVICE_NAME} --no-pager
}

function logs_control_server() {
  run_sudo journalctl -u ${SERVICE_NAME} -n 50 --no-pager
}

function restart_control_server() {
  run_sudo systemctl restart ${SERVICE_NAME}
  echo "✓ Control server restarted"
}

# Main command dispatcher (only when run directly, not sourced)
if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  case "${1:-}" in
    install)
      shift; source "${SCRIPT_DIR}/scripts/lib/env_push.sh"; parse_force_flag "$@"
      install_control_server
      ;;
    uninstall)
      uninstall_control_server
      ;;
    status)
      status_control_server
      ;;
    logs)
      logs_control_server
      ;;
    restart)
      restart_control_server
      ;;
    *)
      echo "Usage: $0 {install|uninstall|status|logs|restart}"
      exit 1
      ;;
  esac
fi
