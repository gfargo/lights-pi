#!/usr/bin/env bash
# Post-deploy check for lightsctl.sh
set -euo pipefail

# After a deploy: is the Pi serving what was deployed, and is it healthy?
# Gathers everything in one SSH session and hands it to deploy_check.py,
# which prints one line per check and decides the exit code.
#
#   lightsctl.sh deploy-check [--commit <sha>] [--guards] [--no-preshow]
#
# --commit     the commit the Pi should run (default: this checkout's HEAD)
# --guards     also press GO and Back on the active cue stack naming a cue that
#              does not exist; the server must refuse both (409) and stay put.
#              Off by default: a server from before the guard (v2.48.0 or
#              older) would move a cue.
# --no-preshow skip the pre-show check (it writes a test level to one unused
#              DMX channel and puts it back, as the page's "Run check" does)
#
# Exit code: 0 = passed (warnings allowed), 1 = a check failed.

function deploy_check() {
  local commit="" guards=0 preshow=1
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --commit) commit="${2:-}"; shift 2 ;;
      --guards) guards=1; shift ;;
      --no-preshow) preshow=0; shift ;;
      *) echo "deploy-check: unknown option $1" >&2; return 2 ;;
    esac
  done
  if [[ -z "$commit" ]]; then
    commit="$(git -C "${SCRIPT_DIR}" rev-parse HEAD 2>/dev/null || true)"
  fi

  local port="${CONTROL_PORT:-5000}"
  local base="http://127.0.0.1:${port}"
  echo "=== Deploy check: ${PI_USER}@${PI_HOST} (control server :${port}) ==="
  echo ""

  # Read into a variable first: bash 3.2 (macOS) misparses a here-document
  # inside $( ).
  local remote=""
  IFS= read -r -d '' remote <<'REMOTE' || true
get() { # get <section> <path> [curl args...]: prints "@@section <http code>" then the body
  local section="$1" path="$2"; shift 2
  local body; body="$(mktemp)"
  local code; code="$(curl -s -o "$body" --max-time 60 -w '%{http_code}' "$@" "${BASE}${path}" 2>/dev/null || true)"
  echo "@@${section} ${code}"
  cat "$body"; echo
  rm -f "$body"
}

echo "@@services"
for unit in lighting-control qlcplus-web lighting-mcp; do
  state="$(systemctl is-active "$unit" 2>/dev/null || true)"
  if [ "$state" = "inactive" ] && ! systemctl cat "$unit" >/dev/null 2>&1; then state="not-found"; fi
  printf '%s=%s ' "$unit" "${state:-unknown}"
done
echo

get healthz /healthz

echo "@@deployed"
cat "$HOME/control-server/.deployed.json" 2>/dev/null || true
echo

if [ "$PRESHOW" = "1" ]; then
  get preshow /api/preshow
fi

echo "@@usb"
if command -v lsusb >/dev/null 2>&1; then lsusb -d 0403:6001 2>/dev/null | wc -l | tr -d ' '; else echo "none"; fi

if [ "$GUARDS" = "1" ]; then
  state="$(curl -s --max-time 10 "${BASE}/api/cue_stacks/active" 2>/dev/null || true)"
  stack_id="$(printf '%s' "$state" | python3 -c 'import json,sys
try:
    s = json.load(sys.stdin)
    print(s["stack"]["id"] if s.get("active") and s.get("stack") else "")
except Exception:
    print("")' 2>/dev/null || true)"
  if [ -z "$stack_id" ]; then
    echo "@@guard_skip"
    echo "no cue stack is active"
  else
    echo "@@stack_before"; printf '%s\n' "$state"
    get guard_go "/api/cue_stacks/${stack_id}/go" -X POST -H 'Content-Type: application/json' -d '{"from": "__deploy_check__"}'
    get guard_back "/api/cue_stacks/${stack_id}/back" -X POST -H 'Content-Type: application/json' -d '{"from": "__deploy_check__"}'
    echo "@@stack_after"; curl -s --max-time 10 "${BASE}/api/cue_stacks/active" 2>/dev/null || true; echo
  fi
fi

echo "@@logs"
since="$(systemctl show lighting-control -p ActiveEnterTimestamp --value 2>/dev/null || true)"
journalctl -u lighting-control -u qlcplus-web -u lighting-mcp --since "${since:-1 hour ago}" -p warning --no-pager -q 2>/dev/null | tail -40 || true

echo "@@end"
REMOTE

  local gathered
  gathered="$(printf '%s' "$remote" | run "GUARDS=${guards} PRESHOW=${preshow} BASE='${base}' bash -s" || true)"

  printf '%s\n' "$gathered" | python3 "${SCRIPT_DIR}/scripts/lib/deploy_check.py" --commit "$commit"
}
