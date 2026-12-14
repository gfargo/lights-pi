#!/usr/bin/env bash
# lighting-backup.sh — on-Pi backup script run by lighting-backup.timer
# Creates a daily snapshot of QLC+ + control-server config, prunes old
# snapshots (7 daily / 4 weekly / 6 monthly), and optionally pushes to a
# remote (s3://, user@host:/path, or rclone:remote/path).
# Exit 75 (EX_TEMPFAIL) means the local snapshot succeeded but the remote
# push failed — distinct from a hard local failure.
set -euo pipefail

LOG_TAG="lighting-backup"
BACKUP_DIR="${BACKUP_DIR:-${HOME}/lights-pi-backups}"
BACKUP_REMOTE="${BACKUP_REMOTE:-}"
BACKUP_RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-7}"
# .env holds production secrets (ANTHROPIC_API_KEY, OPENAI_API_KEY, ...). Local
# snapshots on the Pi are the same trust domain, but BACKUP_REMOTE may point at
# an S3 bucket, NAS share, or rclone remote with broader access — so .env only
# joins the archive when explicitly opted in.
BACKUP_INCLUDE_ENV="${BACKUP_INCLUDE_ENV:-0}"

log() { logger -t "$LOG_TAG" "$*"; echo "$(date '+%Y-%m-%d %H:%M:%S') [$LOG_TAG] $*" >&2; }

# ---------------------------------------------------------------------------
# create_snapshot — tar the QLC+ dirs + control-server config into BACKUP_DIR
# ---------------------------------------------------------------------------
create_snapshot() {
  local date_str
  date_str="$(date +%F)"
  local snapshot="${BACKUP_DIR}/lights-pi-backup-${date_str}.tar.gz"

  mkdir -p "$BACKUP_DIR"

  # Collect directories that exist
  local dirs=()
  for d in ".config/qlcplus" ".qlcplus"; do
    [[ -e "${HOME}/${d}" ]] && dirs+=("${d}")
  done
  # Control-server config (scenes / groups / cue lists live here)
  [[ -e "${HOME}/control-server" ]] && dirs+=("control-server")

  # .env holds production secrets — only archived when explicitly opted in.
  # That covers both copies: ~/.env and the service's ~/control-server/.env
  # (plus the .env.new / .env.bak files left beside it).
  local excludes=()
  if [[ "$BACKUP_INCLUDE_ENV" != "1" ]]; then
    excludes+=(--exclude='control-server/.env' --exclude='control-server/.env.*')
  fi
  if [[ "$BACKUP_INCLUDE_ENV" == "1" && ( -e "${HOME}/.env" || -e "${HOME}/control-server/.env" ) ]]; then
    [[ -e "${HOME}/.env" ]] && dirs+=(".env")
    if [[ -n "$BACKUP_REMOTE" ]]; then
      log "WARN: BACKUP_INCLUDE_ENV=1 and BACKUP_REMOTE is set — this snapshot's .env (production secrets) will be pushed unencrypted to ${BACKUP_REMOTE}"
    fi
  fi

  if [[ ${#dirs[@]} -eq 0 ]]; then
    log "WARN: nothing to back up under ${HOME}"
    return 0
  fi

  local tmp="${snapshot}.tmp"
  log "INFO: creating snapshot ${snapshot}"
  # ${arr[@]+...}: an empty array is "unbound" under set -u on older bash.
  # Each step says so when it fails: main reads this function's output in a
  # $(...), where bash switches set -e off, so a failed tar used to go on to
  # be renamed, counted by retention and pushed as a good snapshot (#474).
  if ! tar -czf "${tmp}" -C "${HOME}" ${excludes[@]+"${excludes[@]}"} "${dirs[@]}"; then
    log "ERROR: tar failed; no snapshot written (disk full, or a file that can't be read?)"
    rm -f "${tmp}"
    return 1
  fi
  if ! gzip -t "${tmp}"; then
    log "ERROR: the new archive doesn't read back; no snapshot written"
    rm -f "${tmp}"
    return 1
  fi
  mv -f "${tmp}" "${snapshot}" || return 1
  log "INFO: snapshot created ($(du -sh "${snapshot}" | cut -f1))"
  echo "${snapshot}"
}

# ---------------------------------------------------------------------------
# _snapshot_in_list — true if $1 appears among the remaining args
# ---------------------------------------------------------------------------
_snapshot_in_list() {
  local needle="$1"; shift
  local x
  for x in "$@"; do
    [[ "$x" == "$needle" ]] && return 0
  done
  return 1
}

# ---------------------------------------------------------------------------
# prune_retention — grandfather-father-son: keep the newest N daily, the
# most recent 4 Sundays (weekly), and the most recent 6 month-firsts
# (monthly) that fall outside the daily window.
# ---------------------------------------------------------------------------
prune_retention() {
  local daily_keep="${BACKUP_RETENTION_DAYS}"
  local weekly_keep=4
  local monthly_keep=6

  # List snapshots oldest-first
  local -a snapshots=()
  # (while-read rather than `mapfile`, which bash 3.2 on macOS lacks.)
  local line
  while IFS= read -r line; do
    [[ -n "$line" ]] && snapshots+=("$line")
  done < <(ls -1 "${BACKUP_DIR}"/lights-pi-backup-*.tar.gz 2>/dev/null | sort)
  local total=${#snapshots[@]}
  [[ $total -le $daily_keep ]] && return 0

  # Newest-first order for keep-slot assignment
  local -a newest_first=()
  while IFS= read -r line; do
    newest_first+=("$line")
  done < <(printf '%s\n' "${snapshots[@]}" | sort -r)

  local -a keep=()
  local -a daily_picks=()

  # Daily: the N most recent snapshots
  for (( i = 0; i < total && i < daily_keep; i++ )); do
    keep+=("${newest_first[$i]}")
    daily_picks+=("${newest_first[$i]}")
  done

  # Weekly: most recent Sundays outside the daily window, up to weekly_keep.
  # ${daily_picks[@]+"${daily_picks[@]}"} expands to nothing (not an unbound-
  # variable error) when daily_picks is empty, regardless of bash version.
  local weekly_count=0
  for f in "${newest_first[@]}"; do
    [[ $weekly_count -ge $weekly_keep ]] && break
    _snapshot_in_list "$f" ${daily_picks[@]+"${daily_picks[@]}"} && continue
    local fname snap_date dow
    fname="$(basename "$f")"
    snap_date="${fname#lights-pi-backup-}"
    snap_date="${snap_date%.tar.gz}"
    dow="$(date -d "$snap_date" +%u 2>/dev/null || date -j -f '%Y-%m-%d' "$snap_date" '+%u' 2>/dev/null || echo 0)"
    if [[ "$dow" == "7" ]]; then
      keep+=("$f")
      (( weekly_count++ )) || true
    fi
  done

  # Monthly: most recent month-firsts outside the daily+weekly picks, up to
  # monthly_keep. Skips against `keep` (not just daily_picks) so a snapshot
  # that is both a Sunday and a month-first is claimed by one tier only,
  # letting the monthly tier reach further back instead of double-counting it.
  local monthly_count=0
  for f in "${newest_first[@]}"; do
    [[ $monthly_count -ge $monthly_keep ]] && break
    _snapshot_in_list "$f" ${keep[@]+"${keep[@]}"} && continue
    local fname snap_date dom
    fname="$(basename "$f")"
    snap_date="${fname#lights-pi-backup-}"
    snap_date="${snap_date%.tar.gz}"
    dom="${snap_date##*-}"
    if [[ "$dom" == "01" ]]; then
      keep+=("$f")
      (( monthly_count++ )) || true
    fi
  done

  # Delete anything not in keep list
  for f in "${snapshots[@]}"; do
    if ! _snapshot_in_list "$f" ${keep[@]+"${keep[@]}"}; then
      log "INFO: pruning ${f}"
      rm -f "$f"
    fi
  done
}

# ---------------------------------------------------------------------------
# push_remote — push a local snapshot file to the configured remote
# ---------------------------------------------------------------------------
push_remote() {
  local snapshot="$1"
  [[ -z "$BACKUP_REMOTE" ]] && return 0

  log "INFO: pushing $(basename "${snapshot}") to ${BACKUP_REMOTE}"

  # push_remote is invoked from `if ! push_remote ...` in main(), and bash's
  # `set -e` does not propagate out of a function called in a conditional
  # context — so a failing transfer command below would otherwise be
  # swallowed and this function would still return 0. Check each command's
  # exit status explicitly instead of relying on -e.
  local rc=0
  if [[ "$BACKUP_REMOTE" == s3://* ]]; then
    if ! command -v aws >/dev/null 2>&1; then
      log "ERROR: 'aws' CLI not found — install awscli on the Pi to use S3 remote"
      return 1
    fi
    aws s3 cp "${snapshot}" "${BACKUP_REMOTE%/}/$(basename "${snapshot}")" || rc=$?

  elif [[ "$BACKUP_REMOTE" == rclone:* ]]; then
    if ! command -v rclone >/dev/null 2>&1; then
      log "ERROR: 'rclone' not found — install rclone on the Pi to use rclone remote"
      return 1
    fi
    local remote_path="${BACKUP_REMOTE#rclone:}"
    rclone copy "${snapshot}" "${remote_path}" || rc=$?

  else
    # scp-style: user@host:/path
    if ! command -v scp >/dev/null 2>&1; then
      log "ERROR: 'scp' not found"
      return 1
    fi
    scp -o BatchMode=yes -o StrictHostKeyChecking=accept-new \
      "${snapshot}" "${BACKUP_REMOTE%/}/$(basename "${snapshot}")" || rc=$?
  fi

  if [[ "$rc" != 0 ]]; then
    log "ERROR: remote push failed (exit ${rc})"
    return "$rc"
  fi

  log "INFO: remote push complete"
}

# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
main() {
  log "INFO: starting backup"

  local snapshot
  if ! snapshot="$(create_snapshot)"; then
    log "ERROR: backup failed; earlier snapshots are untouched"
    exit 1
  fi

  [[ -n "$snapshot" ]] && prune_retention

  local push_failed=0
  if [[ -n "$snapshot" ]]; then
    if ! push_remote "$snapshot"; then
      log "WARN: remote push failed — local snapshot retained at ${snapshot}"
      push_failed=1
    fi
  fi

  log "INFO: backup complete"
  # Exit 75 (EX_TEMPFAIL) when the local snapshot succeeded but the remote
  # push failed, so systemd/journal failure state is distinguishable from a
  # hard local failure — the backup itself is not lost.
  if [[ "$push_failed" == 1 ]]; then
    exit 75
  fi
}

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  main "$@"
fi
