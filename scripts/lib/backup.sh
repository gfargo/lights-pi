#!/usr/bin/env bash
# Backup and restore utility functions for lightsctl.sh
set -euo pipefail

# Create backup of QLC+ configuration
# Pass --auto to also push the resulting archive to BACKUP_REMOTE (if set).
function backup_create() {
  local auto=false
  for arg in "$@"; do
    [[ "$arg" == "--auto" ]] && auto=true
  done

  local stamp remote_tmp local_target dirs
  stamp="$(date -u +"%Y%m%dT%H%M%SZ")"
  remote_tmp="/tmp/qlcplus-backup-${stamp}.tar.gz"
  local_target="${BACKUP_STORAGE}/qlcplus-backup-${stamp}.tar.gz"
  # A Pi that can't be reached reads as "the folder isn't there" below, and
  # that used to end as "nothing to back up", exit 0 (#474).
  if ! run_sudo true; then
    echo "Can't reach ${PI_USER}@${PI_HOST} (or sudo failed there). No backup was made." >&2
    return 1
  fi
  dirs=()
  for entry in ".config/qlcplus" ".qlcplus"; do
    if run_sudo test -e "/home/${PI_USER}/${entry}"; then
      dirs+=("${entry}")
    fi
  done
  if [[ ${#dirs[@]} -eq 0 ]]; then
    echo "No QLC+ configuration found under /home/${PI_USER} on ${PI_HOST}. No backup was made." >&2
    return 1
  fi
  mkdir -p "${BACKUP_STORAGE}"
  run_sudo tar -czf "${remote_tmp}" -C "/home/${PI_USER}" "${dirs[@]}"
  "${SCP_CMD[@]}" "${PI_USER}@${PI_HOST}:${remote_tmp}" "${local_target}"
  run_sudo rm -f "${remote_tmp}"
  echo "Backup saved to ${local_target}"

  # --auto: push to BACKUP_REMOTE if set
  if [[ "$auto" == true ]]; then
    local backup_remote="${BACKUP_REMOTE:-}"
    if [[ -z "$backup_remote" ]]; then
      echo "BACKUP_REMOTE not set — skipping remote push"
      return 0
    fi
    echo "Pushing to remote: ${backup_remote}"
    _push_to_remote "${local_target}" "${backup_remote}"
    echo "Remote push complete"
  fi
}

# Push a local file to BACKUP_REMOTE (s3://, rclone:, or scp-style).
# Used by backup_create --auto (workstation side, not on-Pi side).
function _push_to_remote() {
  local file="$1" remote="$2"
  if [[ "$remote" == s3://* ]]; then
    aws s3 cp "${file}" "${remote%/}/$(basename "${file}")"
  elif [[ "$remote" == rclone:* ]]; then
    rclone copy "${file}" "${remote#rclone:}"
  else
    scp "${file}" "${remote%/}/$(basename "${file}")"
  fi
}

# Fetch a backup URI (s3://, rclone:, or user@host:/path/file.tar.gz) to a
# local tmp path and echo the resulting local path. Leaves non-URI args
# (plain local paths) untouched. Does not check existence — callers verify.
# A download that fails returns non-zero and prints no path. Each download
# goes to a new folder, so an earlier restore's file of the same name is
# never picked up in place of one that didn't arrive (#474).
function _fetch_from_remote() {
  local backup_file="$1"
  local local_file="$backup_file"
  local tmp_dir="" tmp_file=""
  if [[ "$backup_file" == s3://* || "$backup_file" == rclone:* || "$backup_file" == *@*:* ]]; then
    tmp_dir="$(mktemp -d "${TMPDIR:-/tmp}/lights-restore.XXXXXX")" || return 1
  fi

  # Transfer commands' stdout is discarded below — this function's own stdout
  # is the caller's `local_file="$(_fetch_from_remote ...)"` capture, and e.g.
  # `aws s3 cp` prints a "download: ..." completion line to stdout by default,
  # which would otherwise get appended into the returned path.
  if [[ "$backup_file" == s3://* ]]; then
    tmp_file="${tmp_dir}/restore-$(basename "${backup_file}")"
    echo "Downloading from S3: ${backup_file}" >&2
    aws s3 cp "${backup_file}" "${tmp_file}" >/dev/null || { rm -rf "$tmp_dir"; return 1; }
    local_file="$tmp_file"
  elif [[ "$backup_file" == rclone:* ]]; then
    tmp_file="${tmp_dir}/restore-$(basename "${backup_file}")"
    echo "Downloading via rclone: ${backup_file#rclone:}" >&2
    rclone copyto "${backup_file#rclone:}" "$tmp_file" >/dev/null || { rm -rf "$tmp_dir"; return 1; }
    local_file="$tmp_file"
  elif [[ "$backup_file" == *@*:* ]]; then
    tmp_file="${tmp_dir}/restore-$(basename "${backup_file##*:}")"
    echo "Downloading via scp: ${backup_file}" >&2
    scp "${backup_file}" "${tmp_file}" >/dev/null || { rm -rf "$tmp_dir"; return 1; }
    local_file="$tmp_file"
  fi

  echo "$local_file"
}

# The show-data folders a restore replaces, relative to the Pi user's home.
RESTORE_DIRS=(".qlcplus" ".config/qlcplus")

# Which of RESTORE_DIRS a backup archive holds, one per line, spelled as the
# archive spells them ("./.qlcplus" or ".qlcplus"). Fails when the file is not
# a readable .tar.gz. Reads the listing only: nothing is extracted.
function _restore_members() {
  local file="$1" listing dir prefix pattern
  listing="$(tar -tzf "$file" 2>/dev/null)" || return 1
  for dir in "${RESTORE_DIRS[@]}"; do
    for prefix in "" "./"; do
      pattern="${prefix}${dir}"
      if grep -q -E "^${pattern//./\\.}(/|\$)" <<<"$listing"; then
        echo "${prefix}${dir}"
        break
      fi
    done
  done
}

# Restore QLC+ configuration from backup
# Accepts a local path or a remote URI (s3://, rclone:, or user@host:/path/file.tar.gz).
#
# Order matters (#473): the archive is checked and uploaded before anything on
# the Pi is touched; the live folders are moved aside, not deleted, and moved
# back if the extract fails; and the services are started again however it
# ends. The Pi-side steps run as one script there, read whole before any of it
# runs, and it ignores the hang-up and the closed output a dropped connection
# brings, so a drop can't leave them half done.
function backup_restore() {
  local backup_file="" yes=false arg
  for arg in "$@"; do
    case "$arg" in
      --yes|-y) yes=true ;;
      *) [[ -z "$backup_file" ]] && backup_file="$arg" ;;
    esac
  done
  if [[ -z "$backup_file" ]]; then
    echo "Usage: restore <path/to/backup.tar.gz> [--yes]" >&2
    echo "" >&2
    echo "Available backups in ${BACKUP_STORAGE}:" >&2
    if [[ -d "$BACKUP_STORAGE" ]]; then
      ls -1t "${BACKUP_STORAGE}"/*.tar.gz 2>/dev/null | head -5 || echo "  (none found)"
    else
      echo "  (backup directory does not exist)"
    fi
    return 1
  fi

  local local_file
  if ! local_file="$(_fetch_from_remote "$backup_file")"; then
    echo "Could not download ${backup_file}. Nothing on the Pi was changed." >&2
    return 1
  fi
  if [[ "$local_file" != "$backup_file" ]]; then
    # The downloaded copy goes when this function ends, however it ends.
    # shellcheck disable=SC2064
    trap "rm -rf '$(dirname "$local_file")'; trap - RETURN" RETURN
  fi

  if [[ ! -f "$local_file" ]]; then
    echo "Backup file not found: ${local_file}" >&2
    return 1
  fi

  # 1. Look inside before touching the Pi.
  local members=() member
  if ! tar -tzf "$local_file" >/dev/null 2>&1; then
    echo "Not a readable .tar.gz backup: ${local_file}" >&2
    echo "Nothing on the Pi was changed. (A show snapshot .zip is restored from the web UI, not here.)" >&2
    return 1
  fi
  while IFS= read -r member; do
    [[ -n "$member" ]] && members+=("$member")
  done < <(_restore_members "$local_file")
  if [[ ${#members[@]} -eq 0 ]]; then
    echo "This archive holds no QLC+ show data (${RESTORE_DIRS[*]}): ${local_file}" >&2
    echo "Nothing on the Pi was changed." >&2
    return 1
  fi

  local home="${PI_HOME:-/home/${PI_USER}}"
  echo "This replaces, on ${PI_HOST}:"
  for member in "${members[@]}"; do
    echo "  ${home}/${member#./}"
  done
  echo "with the copy in $(basename "$local_file"). Anything newer on the Pi (cues, songs, show"
  echo "snapshots, chat history) is moved aside, not deleted. Only these folders are restored;"
  echo "anything else in the archive is left out."
  if [[ "$yes" != true ]]; then
    if [[ ! -t 0 ]]; then
      echo "Not run: pass --yes to go ahead without a prompt." >&2
      return 1
    fi
    local answer
    read -r -p "Type yes to restore: " answer
    if [[ "$answer" != "yes" ]]; then
      echo "Not restored."
      return 1
    fi
  fi

  # 2. Upload while everything is still running.
  local remote_tmp="/tmp/qlcplus-restore-$$.tar.gz"
  local stamp
  stamp="$(date -u +"%Y%m%dT%H%M%SZ")"
  echo "Uploading backup to Pi..."
  if ! "${SCP_CMD[@]}" "$local_file" "${PI_USER}@${PI_HOST}:${remote_tmp}"; then
    echo "Upload failed. Nothing on the Pi was changed." >&2
    return 1
  fi

  # 3. The swap, as one script on the Pi.
  local remote
  IFS= read -r -d '' remote <<'REMOTE' || true
set -u
# A dropped connection closes this script's output (there is no terminal, so
# no HUP is sent): without PIPE ignored, the next echo would kill it between
# moving the folders aside and starting the services again.
trap '' HUP PIPE
{                                # read the whole script before running any of it
cd "$HOME_DIR" || { echo "No such folder: $HOME_DIR"; exit 1; }
if ! tar -tzf "$ARCHIVE" >/dev/null 2>&1; then
  echo "The uploaded file did not arrive whole. Nothing was changed."
  rm -f "$ARCHIVE"
  exit 1
fi
started=false
start_services() {
  $started && return
  started=true
  echo "Starting services..."
  sudo systemctl start "$SERVICE" || echo "WARNING: could not start $SERVICE"
  sudo systemctl start "$CONTROL_SERVICE" 2>/dev/null || true
}
trap start_services EXIT
echo "Stopping services..."
sudo systemctl stop "$SERVICE" || true
sudo systemctl stop "$CONTROL_SERVICE" 2>/dev/null || true

moved=""
absent=""
put_back() {
  echo "Putting the previous show data back..."
  for m in $MEMBERS; do
    d="${m#./}"
    case " $moved " in
      *" $d "*) sudo rm -rf "$d"; sudo mv "$d.pre-restore-$STAMP" "$d" ;;
      *) case " $absent " in *" $d "*) sudo rm -rf "$d" ;; esac ;;   # only what the extract made
    esac
  done
}
for m in $MEMBERS; do
  d="${m#./}"
  [ -e "$d" ] || absent="$absent $d"
done
for m in $MEMBERS; do
  d="${m#./}"
  if [ -e "$d" ]; then
    if sudo mv "$d" "$d.pre-restore-$STAMP"; then
      moved="$moved $d"
    else
      echo "Could not move $HOME_DIR/$d aside."
      put_back
      exit 1
    fi
  fi
done
echo "Extracting backup..."
# shellcheck disable=SC2086
if ! sudo tar -xzf "$ARCHIVE" -C "$HOME_DIR" $MEMBERS; then
  echo "The backup did not extract."
  put_back
  rm -f "$ARCHIVE"
  exit 1
fi
for m in $MEMBERS; do
  d="${m#./}"
  sudo chown -R "$OWNER:$OWNER" "$d" 2>/dev/null || true
done
rm -f "$ARCHIVE"
# Keep the newest $KEEP earlier copies, this restore's among them. Only the
# last one used to stay, so restoring a second backup to undo a wrong one
# deleted the only copy of the data that was live before the first (#483).
for m in $MEMBERS; do
  d="${m#./}"
  # The stamp sorts by time, newest first here.
  ls -1d "$d".pre-restore-* 2>/dev/null | sort -r | tail -n +$((KEEP + 1)) | while IFS= read -r old; do
    sudo rm -rf "$old"
  done
done
for d in $moved; do
  echo "Previous copy kept at $HOME_DIR/$d.pre-restore-$STAMP"
done
exit 0
}
REMOTE

  local status=0
  printf '%s' "$remote" | run "HOME_DIR='${home}' ARCHIVE='${remote_tmp}' STAMP='${stamp}' KEEP='${RESTORE_KEEP_COPIES:-3}' OWNER='${PI_USER}' SERVICE='${SERVICE}' CONTROL_SERVICE='lighting-control.service' MEMBERS='${members[*]}' bash -s" || status=$?
  if [[ $status -eq 255 ]]; then
    echo "" >&2
    echo "Lost the connection to ${PI_HOST}. If the restore had started, it carries on there and" >&2
    echo "starts the services again when it ends; check with ./lightsctl.sh status in a minute." >&2
    return 1
  fi
  if [[ $status -ne 0 ]]; then
    echo "" >&2
    echo "Restore failed. The previous show data is back in place and the services were started again." >&2
    return 1
  fi

  echo ""
  echo "Restore complete."
  echo ""

  run_sudo systemctl status "${SERVICE}" --no-pager || true
}

# ── Automated backup timer install/manage ────────────────────────────────────

function backup_timer_install() {
  local backup_script="${SCRIPT_DIR}/scripts/services/lighting-backup.sh"
  if [[ ! -f "$backup_script" ]]; then
    echo "Error: lighting-backup.sh not found at ${backup_script}" >&2
    return 1
  fi

  echo "Installing automated backup timer on ${PI_HOST}..."

  "${SCP_CMD[@]}" "$backup_script" "${PI_USER}@${PI_HOST}:/tmp/lighting-backup.sh"
  run_sudo mv /tmp/lighting-backup.sh /usr/local/bin/lighting-backup.sh
  run_sudo chmod +x /usr/local/bin/lighting-backup.sh

  # systemd service (reads env from ~/.env on the Pi)
  run_sudo tee /etc/systemd/system/lighting-backup.service >/dev/null <<EOF
[Unit]
Description=Lighting controller — daily config backup
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=${PI_USER}
EnvironmentFile=-/home/${PI_USER}/.env
ExecStart=/usr/local/bin/lighting-backup.sh
EOF

  # systemd timer — 4am daily, Persistent so a missed run fires on next boot
  run_sudo tee /etc/systemd/system/lighting-backup.timer >/dev/null <<'EOF'
[Unit]
Description=Run lighting-backup daily at 04:00

[Timer]
OnCalendar=*-*-* 04:00:00
Persistent=true
AccuracySec=60

[Install]
WantedBy=timers.target
EOF

  run_sudo systemctl daemon-reload
  run_sudo systemctl enable --now lighting-backup.timer

  echo ""
  echo "✓ Automated backup timer installed"
  echo "  Runs daily at 04:00 Pi local time"
  echo "  Snapshots stored in ~/lights-pi-backups/ on the Pi"
  echo "  Set BACKUP_REMOTE in ~/.env on the Pi for remote push"
  echo "  Snapshots exclude ~/.env and ~/control-server/.env by default — set BACKUP_INCLUDE_ENV=1 in"
  echo "  ~/.env to include it (secrets then travel unencrypted to BACKUP_REMOTE)"
  echo ""
  echo "  Status:  ./lightsctl.sh backup-timer-status"
  echo "  Logs:    ./lightsctl.sh backup-timer-logs"
  echo "  Remove:  ./lightsctl.sh backup-timer-uninstall"
}

function backup_timer_status() {
  echo "=== Backup Timer Status ==="
  if run_sudo systemctl cat lighting-backup.timer &>/dev/null; then
    run_sudo systemctl status lighting-backup.timer --no-pager || true
  else
    echo "Timer not installed"
  fi
  echo ""
  echo "--- Last run ---"
  if run_sudo systemctl cat lighting-backup.service &>/dev/null; then
    run_sudo systemctl status lighting-backup.service --no-pager || true
  else
    echo "Service not installed"
  fi
}

function backup_timer_logs() {
  run_sudo journalctl -u lighting-backup.service -n 50 --no-pager
}

function backup_timer_uninstall() {
  echo "Removing automated backup timer..."
  run_sudo systemctl disable --now lighting-backup.timer 2>/dev/null || true
  run_sudo rm -f \
    /etc/systemd/system/lighting-backup.service \
    /etc/systemd/system/lighting-backup.timer \
    /usr/local/bin/lighting-backup.sh
  run_sudo systemctl daemon-reload
  echo "✓ Automated backup timer removed"
}

# System update
function system_update() {
  run_sudo apt update
  run_sudo apt -y upgrade
}

# Export functions
export -f backup_create
export -f _fetch_from_remote
export -f backup_restore
export -f backup_timer_install
export -f backup_timer_status
export -f backup_timer_logs
export -f backup_timer_uninstall
export -f system_update
export -f _push_to_remote
