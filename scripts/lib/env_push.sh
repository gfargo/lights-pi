#!/usr/bin/env bash
# Helper: push the workstation .env to the Pi without clobbering secrets.
#
# The Pi's .env is the only copy of its secrets, so an existing remote file is
# never overwritten unless FORCE=1 (or the caller passed --force). Otherwise
# the local file is copied beside it as .env.new for the user to diff/merge.
#
# Requires: SCP_CMD, REMOTE_CMD, PI_USER, PI_HOST (set by lightsctl.sh).

# shellcheck disable=SC2088  # the ~ is meant to expand on the Pi, not here
# push_env_file <local_env> <remote_dir>   (remote_dir relative to ~, e.g. "" or "control-server")
function push_env_file() {
  local local_env="$1" remote_dir="${2:-}"
  local remote_prefix="~/"
  if [[ -n "$remote_dir" ]]; then remote_prefix="~/${remote_dir}/"; fi

  if [[ "${FORCE:-0}" == "1" ]] || ! "${REMOTE_CMD[@]}" "test -f ${remote_prefix}.env" 2>/dev/null; then
    "${SCP_CMD[@]}" "$local_env" "${PI_USER}@${PI_HOST}:${remote_prefix}.env"
    echo "✓ Copied .env to ${remote_prefix}"
  else
    "${SCP_CMD[@]}" "$local_env" "${PI_USER}@${PI_HOST}:${remote_prefix}.env.new"
    echo "! ${remote_prefix}.env already exists on the Pi; left untouched."
    echo "  Wrote your local copy to ${remote_prefix}.env.new instead — diff and merge it,"
    echo "  or re-run with --force (FORCE=1) to overwrite the Pi's .env."
  fi
}

# parse_force_flag "$@" — sets FORCE=1 if --force is among the args
function parse_force_flag() {
  local a
  for a in "$@"; do
    if [[ "$a" == "--force" ]]; then export FORCE=1; fi
  done
  return 0
}
