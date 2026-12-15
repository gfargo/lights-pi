#!/usr/bin/env bash
# QLC+ utility functions for lightsctl.sh
set -euo pipefail

# Show QLC+ version
function qlc_show_version() {
  if run env QT_QPA_PLATFORM=minimal qlcplus --version 2>&1; then
    :
  else
    echo "qlcplus not installed on ${PI_HOST}, install it manually or rerun the setup script."
  fi
}

# Configure QLC+ for headless operation
function qlc_configure_headless() {
  local script_local="${SCRIPT_DIR}/scripts/provisioning/configure_qlc_headless.sh"
  local script_remote="/tmp/configure_qlc_headless.sh"
  if [[ ! -f "$script_local" ]]; then
    echo "configure_qlc_headless.sh not found at ${script_local}" >&2
    return 1
  fi
  "${SCP_CMD[@]}" "$script_local" "${PI_USER}@${PI_HOST}:${script_remote}"
  run sudo bash "${script_remote}"
  run rm -f "${script_remote}"
}

# List fixture definitions
function qlc_list_fixtures() {
  echo "=== System Fixture Definitions ==="
  run find /usr/share/qlcplus/fixtures -name "*.qxf" -type f 2>/dev/null | run sort || echo "No system fixtures found"
  
  echo ""
  echo "=== User Fixture Definitions ==="
  local user_fixtures="/home/${PI_USER}/.qlcplus/fixtures"
  if run test -d "$user_fixtures" 2>/dev/null; then
    run find "$user_fixtures" -name "*.qxf" -type f 2>/dev/null | run sort || echo "No user fixtures found"
  else
    echo "User fixtures directory does not exist"
  fi
  
  echo ""
  echo "Total fixtures:"
  local system_count user_count
  system_count=$(run find /usr/share/qlcplus/fixtures -name "*.qxf" -type f 2>/dev/null | run wc -l || echo "0")
  user_count=$(run find "/home/${PI_USER}/.qlcplus/fixtures" -name "*.qxf" -type f 2>/dev/null | run wc -l || echo "0")
  echo "  System: ${system_count}"
  echo "  User:   ${user_count}"
}

# Install a fixture definition
function qlc_install_fixture() {
  local fixture_file="${1:-}"
  if [[ -z "$fixture_file" ]]; then
    echo "Usage: install-fixture <path/to/fixture.qxf>" >&2
    return 1
  fi
  if [[ ! -f "$fixture_file" ]]; then
    echo "Fixture file not found: ${fixture_file}" >&2
    return 1
  fi
  
  # Validate it's a .qxf file
  if [[ ! "$fixture_file" =~ \.qxf$ ]]; then
    echo "Error: File must have .qxf extension" >&2
    return 1
  fi
  
  local filename remote_dir remote_path
  filename="$(basename "$fixture_file")"
  remote_dir="/home/${PI_USER}/.qlcplus/fixtures"
  remote_path="${remote_dir}/${filename}"
  
  echo "Installing fixture: ${filename}"
  
  # Create fixtures directory if it doesn't exist
  run mkdir -p "$remote_dir"
  
  # Upload the fixture file
  "${SCP_CMD[@]}" "$fixture_file" "${PI_USER}@${PI_HOST}:${remote_path}"
  
  # Fix ownership
  run chown "${PI_USER}:${PI_USER}" "$remote_path"
  run chmod 644 "$remote_path"
  
  echo "Fixture installed to: ${remote_path}"
  echo ""
  echo "Note: Restart QLC+ or reload the workspace to use the new fixture"
  echo "Run: ./lightsctl.sh restart"
}

# Test DMX output capability
function qlc_test_dmx() {
  echo "=== DMX Output Test ==="
  echo "Testing ENTTEC USB and DMX capability..."
  echo ""
  
  # Test 1: Check USB device
  echo "--- USB Device Detection ---"
  printf '%-30s' "ENTTEC USB Pro:"
  if run lsusb 2>/dev/null | grep -qi "FTDI\|0403:6001"; then
    echo "✓ detected"
    run lsusb 2>/dev/null | grep -iE "FTDI|0403:6001"
  else
    echo "✗ not found"
    echo ""
    echo "ENTTEC USB Pro not detected. Check:"
    echo "  • USB cable is connected"
    echo "  • Device is powered"
    echo "  • Try different USB port"
    return 1
  fi
  
  echo ""
  echo "--- Device Permissions ---"
  printf '%-30s' "User in dialout group:"
  if run groups "${PI_USER}" 2>/dev/null | grep -q dialout; then
    echo "✓ yes"
  else
    echo "✗ no"
    echo "Add user to dialout group: sudo usermod -a -G dialout ${PI_USER}"
    echo "Then reboot or log out/in"
  fi
  
  # Check for udev rule
  printf '%-30s' "udev rule for /dev/dmx0:"
  if run test -f /etc/udev/rules.d/99-dmx.rules 2>/dev/null; then
    echo "✓ exists"
    if run test -e /dev/dmx0 2>/dev/null; then
      echo "                              /dev/dmx0 symlink: ✓ present"
    else
      echo "                              /dev/dmx0 symlink: ✗ missing (replug USB)"
    fi
  else
    echo "⚠ not found"
    echo "Run 'harden' to create udev rule for stable /dev/dmx0 symlink"
  fi
  
  echo ""
  echo "--- QLC+ Configuration ---"
  printf '%-30s' "QLC+ service:"
  if run systemctl is-active --quiet "${SERVICE}" 2>/dev/null; then
    echo "✓ running"
  else
    echo "✗ not running"
    echo "Start with: ./lightsctl.sh restart"
  fi
  
  printf '%-30s' "DMX USB plugin:"
  if run test -f /usr/lib/*/qt5/plugins/qlcplus/libdmxusb.so 2>/dev/null; then
    echo "✓ installed"
  else
    echo "⚠ not found (may be in different location)"
  fi
  
  echo ""
  echo "--- DMX Output Test ---"
  echo "To verify DMX output is working:"
  echo ""
  echo "1. Open QLC+ web UI:"
  echo "   ./lightsctl.sh open-web"
  echo ""
  echo "2. Go to Inputs/Outputs tab"
  echo ""
  echo "3. Check that 'DMX USB' appears in the output list"
  echo ""
  echo "4. Enable output for Universe 1 (or your universe)"
  echo ""
  echo "5. In Simple Desk, move a slider and check if your fixture responds"
  echo ""
  echo "If fixtures don't respond:"
  echo "  • Verify fixture DMX address matches QLC+ configuration"
  echo "  • Check DMX cable connections"
  echo "  • Ensure fixtures are powered and in DMX mode"
  echo "  • Try different DMX cable (check for shorts/breaks)"
  echo "  • Verify DMX terminator on last fixture (120Ω resistor)"
  
  echo ""
  echo "Hardware test complete. Use web UI to test actual DMX output."
}

# Ask the control server (on the Pi, over localhost) something with curl and
# print the body, then a last line with the HTTP status. The shared password,
# when LIGHTS_PASSWORD is set, goes to curl on stdin as a config file so it
# never shows in a process list; so does a JSON body given as
# `--json <one-line body>` (first two arguments). The other arguments are
# curl's, URL last.
function _qlc_control_curl() {
  local pw="${LIGHTS_PASSWORD:-}" json="" cmd arg cfg=""
  if [[ "${1:-}" == "--json" ]]; then
    json="$2"
    shift 2
  fi
  # --max-time: a load restarts QLC+ (up to about a minute on the Pi); a
  # wedged server mustn't hang the CLI for ever.
  cmd="curl -sS --connect-timeout 5 --max-time ${LIGHTS_CURL_MAX_TIME:-120} -K - -w '\\n%{http_code}'"
  for arg in "$@"; do
    cmd+=" $(printf '%q' "$arg")"
  done
  if [[ -n "$pw" ]]; then
    pw="${pw//\\/\\\\}"
    pw="${pw//\"/\\\"}"
    cfg+="header = \"Authorization: Bearer ${pw}\""$'\n'
  fi
  # Named, so wrong passwords from here are counted apart from the MCP
  # server's, which calls from the same address (#453).
  cfg+='header = "X-Lights-Client: lightsctl"'$'\n'
  if [[ -n "$json" ]]; then
    json="${json//\\/\\\\}"
    json="${json//\"/\\\"}"
    cfg+="header = \"Content-Type: application/json\""$'\n'
    cfg+="data-binary = \"${json}\""$'\n'
  fi
  printf '%s' "$cfg" | run "$cmd"
}

# Print the error text from a control-server JSON body (stdin).
function _qlc_json_error() {
  python3 -c '
import json, sys
raw = sys.stdin.read()
try:
    d = json.loads(raw)
    print(d.get("error") or d.get("message") or raw.strip())
except ValueError:
    print(raw.strip()[:300])
'
}

# Deploy a workspace through the control server: upload it as a named
# workspace (POST /api/workspaces/import), then switch to it (POST
# /api/workspaces/<name>/load). The server refuses a workspace that uses a
# fixture definition QLC+ doesn't have, and does the switch the way the UI
# does. Nothing here touches the QLC+ systemd unit.
# Usage: qlc_deploy_workspace <file.qxw> [name] [--no-load]
# With --no-load it only uploads; the active workspace stays as it is.
function qlc_deploy_workspace() {
  local workspace="${1:-}" name="${2:-}" no_load=false
  [[ "${3:-}" == "--no-load" ]] && no_load=true
  if [[ -z "$workspace" ]]; then
    echo "Usage: deploy-workspace <path/to/file.qxw> [name]" >&2
    return 1
  fi
  if [[ ! -f "$workspace" ]]; then
    echo "Workspace file not found: ${workspace}" >&2
    return 1
  fi
  local filename remote_tmp out code body base
  filename="$(basename "$workspace")"
  [[ -n "$name" ]] || name="${filename%.qxw}"
  remote_tmp="/tmp/lights-deploy-$$.qxw"
  base="http://127.0.0.1:${CONTROL_PORT:-5000}/api/workspaces"

  "${SCP_CMD[@]}" "$workspace" "${PI_USER}@${PI_HOST}:${remote_tmp}"

  out="$(_qlc_control_curl -X POST -F "workspace=@${remote_tmp};filename=${name}.qxw" --form-string "name=${name}" "${base}/import")" || true
  run rm -f "$remote_tmp" || true
  code="${out##*$'\n'}"
  body="${out%$'\n'*}"
  if [[ "$code" != 201 ]]; then
    echo "Workspace not deployed: the control server refused the upload (HTTP ${code:-none})." >&2
    printf '%s' "$body" | _qlc_json_error >&2
    case "$code" in
      401) echo "It wants the shared password: set LIGHTS_PASSWORD (in .env or the environment) and retry." >&2 ;;
      409) echo "The server never overwrites a workspace. Pass another name: ${QLC_DEPLOY_COMMAND:-deploy-workspace} ${filename} <name>, or delete '${name}' in the UI first." >&2 ;;
    esac
    return 1
  fi
  name="$(printf '%s' "$body" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("name",""))')" || name=""
  [[ -n "$name" ]] || name="${filename%.qxw}"
  echo "Uploaded ${filename} as workspace '${name}'"
  if [[ "$no_load" == true ]]; then
    local missing
    missing="$(printf '%s' "$body" | python3 -c 'import json,sys; print(len(json.load(sys.stdin).get("missing_fixtures") or []))' 2>/dev/null || echo 0)"
    [[ "$missing" != 0 ]] && echo "Note: it uses ${missing} fixture definition(s) this Pi doesn't have; the server will refuse to switch to it until they are added." >&2
    echo "The active workspace is unchanged; switch to '${name}' in the UI when you want it."
    return 0
  fi

  out="$(_qlc_control_curl -X POST "${base}/${name}/load")" || true
  code="${out##*$'\n'}"
  body="${out%$'\n'*}"
  if [[ "$code" != 200 ]]; then
    echo "Workspace '${name}' was uploaded but not switched to (HTTP ${code:-none}); the active workspace is unchanged." >&2
    printf '%s' "$body" | _qlc_json_error >&2
    return 1
  fi
  if printf '%s' "$body" | python3 -c 'import json,sys; sys.exit(0 if json.load(sys.stdin).get("needs_manual_restart") else 1)' 2>/dev/null; then
    # The server switched to it, but QLC+ didn't restart: QLC+ still runs the
    # old workspace while the server already describes the new one.
    echo "Workspace '${name}' is the active workspace, but QLC+ didn't restart, so it's still running the old one." >&2
    echo "Restart QLC+ (Settings, or: ./lightsctl.sh restart) before using it." >&2
    return 2
  fi
  echo "Workspace '${name}' is now the active workspace"
}

# Save a generated scene into the Pi's active workspace through the control
# server (POST /api/scenes/save), the way the UI does. It adds a scene; the
# server doesn't check names, so saving twice makes two scenes of that name.
# Usage: qlc_save_scene <scene_xml> [name]   (name defaults to the XML's Name)
function qlc_save_scene() {
  local scene_xml="${1:-}" name="${2:-}" body out code resp
  if [[ -z "$scene_xml" ]]; then
    echo "Usage: qlc_save_scene <scene_xml> [name]" >&2
    return 1
  fi
  body="$(printf '%s' "$scene_xml" | python3 -c '
import json, re, sys
xml, name = sys.stdin.read(), sys.argv[1]
if not name:
    import html
    m = re.search(r"<Function\b[^>]*\bName=\"([^\"]*)\"", xml)
    # The attribute is XML-escaped; the server escapes the name again.
    name = html.unescape(m.group(1)) if m else "AI Generated Scene"
print(json.dumps({"name": name, "scene_xml": xml}))
' "$name")" || { echo "Could not build the scene request" >&2; return 1; }
  out="$(_qlc_control_curl --json "$body" -X POST "http://127.0.0.1:${CONTROL_PORT:-5000}/api/scenes/save")" || true
  code="${out##*$'\n'}"
  resp="${out%$'\n'*}"
  if [[ "$code" != 200 ]]; then
    echo "Scene not saved: the control server refused it (HTTP ${code:-none})." >&2
    printf '%s' "$resp" | _qlc_json_error >&2
    [[ "$code" == 401 ]] && echo "It wants the shared password: set LIGHTS_PASSWORD (in .env or the environment) and retry." >&2
    return 1
  fi
  printf '%s' "$resp" | _qlc_json_error
}

# Set the workspace QLC+ opens at boot: the same import and switch as
# deploy-workspace. The control server's switch copies it over default.qxw
# and autostart.qxw, which the qlcplus-web unit opens, so this never edits
# the unit (it only checks it). Usage: qlc_set_default_workspace <file.qxw> [name]
function qlc_set_default_workspace() {
  local workspace="${1:-}" name="${2:-}" exec_line status=0
  if [[ -z "$workspace" ]]; then
    echo "Usage: set-default-workspace <path/to/file.qxw> [name]" >&2
    return 1
  fi
  # 2: switched, but QLC+ didn't restart. Still check the unit, then fail.
  QLC_DEPLOY_COMMAND=set-default-workspace qlc_deploy_workspace "$workspace" "$name" || status=$?
  [[ "$status" == 0 || "$status" == 2 ]] || return "$status"

  # Read-only: does QLC+ open the file the server just switched?
  exec_line="$("${REMOTE_CMD[@]}" "systemctl cat ${SERVICE:-qlcplus-web} 2>/dev/null | grep '^ExecStart=' | tail -1" 2>/dev/null)" || exec_line=""
  if [[ -z "$exec_line" ]]; then
    echo "Couldn't read the ${SERVICE:-qlcplus-web} unit to check what QLC+ opens at boot." >&2
    [[ "$status" == 0 ]] && status=3
  elif [[ "$exec_line" != *"--open /home/${PI_USER}/.qlcplus/default.qxw"* ]]; then
    echo "Note: the ${SERVICE:-qlcplus-web} unit doesn't open ~/.qlcplus/default.qxw at boot:" >&2
    echo "  ${exec_line}" >&2
    echo "  Run scripts/debug/fix_qlc_service.sh to rewrite it the way provisioning does." >&2
    [[ "$status" == 0 ]] && status=3
  else
    echo "QLC+ opens it at boot (~/.qlcplus/default.qxw)."
  fi
  return "$status"
}

# Pull workspace from Pi
function qlc_pull_workspace() {
  local output="${1:-}"
  local service_file="/etc/systemd/system/qlcplus-web.service"
  
  # The file QLC+ opens (--open) is the one the control server writes. A
  # --workspace path is left over from the old deploy-workspace, which
  # edited the unit; it's stale once the server has saved anything.
  local remote_workspace
  remote_workspace=$(run_sudo grep "ExecStart=" "$service_file" | tail -1 | sed -n 's/.*--open \([^ ]*\).*/\1/p')
  if [[ -z "$remote_workspace" ]]; then
    remote_workspace=$(run_sudo grep "ExecStart=" "$service_file" | tail -1 | sed -n 's/.*--workspace \([^ ]*\).*/\1/p')
  fi
  if [[ -z "$remote_workspace" ]]; then
    remote_workspace="/home/${PI_USER}/.qlcplus/default.qxw"
  fi
  
  if [[ -z "$remote_workspace" ]]; then
    echo "No workspace configured in service file" >&2
    echo "Service is running without a specific workspace" >&2
    return 1
  fi
  
  # Check if the workspace file exists on the Pi
  if ! run test -f "$remote_workspace" 2>/dev/null; then
    echo "Workspace file not found on Pi: ${remote_workspace}" >&2
    return 1
  fi
  
  # Determine output filename
  if [[ -z "$output" ]]; then
    local filename
    filename="$(basename "$remote_workspace")"
    output="${SCRIPT_DIR}/workspaces/${filename}"
  fi
  
  # Create workspaces directory if it doesn't exist
  mkdir -p "$(dirname "$output")"
  
  # Download the workspace
  echo "Downloading ${remote_workspace} from Pi..."
  "${SCP_CMD[@]}" "${PI_USER}@${PI_HOST}:${remote_workspace}" "$output"
  
  echo "Workspace saved to: ${output}"
  
  # Show file info
  if [[ -f "$output" ]]; then
    local size
    size=$(ls -lh "$output" | awk '{print $5}')
    echo "Size: ${size}"
  fi
}

# Open a URL in the default browser, where there is a way to.
function qlc_browse() {
  if command -v open >/dev/null 2>&1; then
    open "$1"
  elif command -v xdg-open >/dev/null 2>&1; then
    xdg-open "$1"
  fi
}

# Open QLC+ web UI. Its port is closed to the network (it has no login), so
# unless it was left open (QLC_WEB_LAN=1) this forwards it over SSH and holds
# the connection until Ctrl-C. QLC_TUNNEL_PORT picks the port on this machine.
function qlc_open_web() {
  local url="http://${PI_HOSTNAME}.local:${QLC_PORT}"
  if curl -s -o /dev/null --max-time 3 "http://${PI_HOST}:${QLC_PORT}/"; then
    echo "Headless UI: ${url}"
    echo "Direct IP:   http://${PI_HOST}:${QLC_PORT}"
    qlc_browse "$url"
    return
  fi

  local local_port="${QLC_TUNNEL_PORT:-${QLC_PORT}}"
  url="http://localhost:${local_port}"
  echo "Port ${QLC_PORT} isn't open to the network (QLC+'s page has no login); going over SSH."
  ssh ${SSH_OPTIONS[@]+"${SSH_OPTIONS[@]}"} -o ExitOnForwardFailure=yes -N \
    -L "127.0.0.1:${local_port}:127.0.0.1:${QLC_PORT}" "${PI_USER}@${PI_HOST}" &
  local tunnel=$! tries=0
  # A script's background job ignores Ctrl-C, so end it from here.
  # shellcheck disable=SC2064  # the pid is read now, on purpose
  trap "kill ${tunnel} 2>/dev/null || true" EXIT
  trap 'exit 130' INT TERM
  while ! curl -s -o /dev/null --max-time 2 "http://127.0.0.1:${local_port}/"; do
    if ! kill -0 "$tunnel" 2>/dev/null; then
      echo "SSH couldn't forward the port. If ${local_port} is in use here (a QLC+ of your own?)," >&2
      echo "pick another: QLC_TUNNEL_PORT=19999 ./lightsctl.sh open-web" >&2
      return 1
    fi
    tries=$((tries + 1))
    if [[ $tries -ge 30 ]]; then
      echo "QLC+ hasn't answered yet; check it with ./lightsctl.sh status" >&2
      break
    fi
    sleep 1
  done
  echo "QLC+: ${url}   (Ctrl-C to close)"
  qlc_browse "$url"
  wait "$tunnel" || true
}

# Export functions
export -f qlc_show_version
export -f qlc_configure_headless
export -f qlc_list_fixtures
export -f qlc_install_fixture
export -f qlc_test_dmx
export -f qlc_deploy_workspace
export -f qlc_save_scene
export -f qlc_set_default_workspace
export -f qlc_pull_workspace
export -f qlc_browse
export -f qlc_open_web
