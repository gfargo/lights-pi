#!/usr/bin/env bash
# lightsctl.sh set-password: set or clear the shared LIGHTS_PASSWORD on the Pi.
#
# The control server and the MCP server must hold the same value (the MCP
# server sends it to Flask as a bearer token), so this writes both .env files
# and restarts both services. The password goes over ssh on stdin, never on a
# command line.
#
# Requires: REMOTE_CMD, run, run_sudo, SCRIPT_DIR (set by lightsctl.sh).

# shellcheck disable=SC2088  # the ~ is meant to expand on the Pi, not here
function password_set() {
  local clear=0 a
  for a in "$@"; do
    case "$a" in
      --clear) clear=1 ;;
      *) echo "Usage: lightsctl.sh set-password [--clear]" >&2; return 2 ;;
    esac
  done

  local password=""
  if [[ $clear == 0 ]]; then
    if [[ -t 0 ]]; then
      local again
      read -rs -p "New password: " password; echo
      read -rs -p "Again: " again; echo
      if [[ "$password" != "$again" ]]; then
        echo "The two entries differ; password not changed." >&2
        return 1
      fi
    else
      IFS= read -r password || true
    fi
    if [[ -z "$password" ]]; then
      echo "Empty password; nothing changed. Use --clear to turn the password off." >&2
      return 1
    fi
  fi

  # Send the helper as base64 in argv (it holds no secrets) so stdin is free
  # for the password, and so it needn't already be on the Pi.
  local helper_b64
  helper_b64="$(base64 < "${SCRIPT_DIR}/scripts/lib/env_file.py" | tr -d '\n')"
  echo "Updating .env files on ${PI_HOST}..."
  if ! printf '%s\n' "$password" | "${REMOTE_CMD[@]}" \
      "python3 -c \"\$(printf %s '${helper_b64}' | base64 -d)\" \
        --password-files ~/control-server/.env ~/mcp-server/.env \
        --secret-file ~/control-server/.env"; then
    return 1
  fi
  password=""

  local control_port="${CONTROL_PORT:-5000}"
  echo "Restarting lighting-control..."
  run_sudo systemctl restart lighting-control
  if run "systemctl list-unit-files lighting-mcp.service --no-legend 2>/dev/null | grep -q lighting-mcp"; then
    echo "Restarting lighting-mcp..."
    run_sudo systemctl restart lighting-mcp
  fi

  # Wait for the control server, then ask it whether a login is now needed.
  local _ code=""
  for _ in $(seq 1 30); do
    if run "curl -fsS -o /dev/null http://127.0.0.1:${control_port}/healthz" 2>/dev/null; then
      code="$(run "curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:${control_port}/api/auth/check")"
      break
    fi
    sleep 2
  done
  local want=401
  [[ $clear == 1 ]] && want=204
  if [[ "$code" != "$want" ]]; then
    echo "⚠ The control server answered ${code:-nothing} to /api/auth/check (expected ${want})." >&2
    echo "  Check it with: ./lightsctl.sh control-logs" >&2
    return 1
  fi

  echo ""
  if [[ $clear == 1 ]]; then
    echo "✓ Password removed: anyone on this network can control the lights."
  else
    echo "✓ Password set. Everyone signed in is signed out and needs the new password."
    echo "  MCP clients (Claude Desktop, Cursor...) need it as their bearer token too."
    echo "  Your workstation .env was not changed; if you ever push it to the Pi with"
    echo "  --force, add the same LIGHTS_PASSWORD line to it first."
  fi
}

export -f password_set
