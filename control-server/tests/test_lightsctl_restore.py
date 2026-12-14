"""./lightsctl.sh restore checks the backup before it touches the Pi, moves the
live folders aside, and starts the services again however it ends (#473).

ssh, scp, sudo and systemctl are stubs: "the Pi" is a folder here, and the
script lightsctl sends over ssh really runs against it."""
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
LIGHTSCTL = ROOT / "lightsctl.sh"
BASH = shutil.which("bash") or "/bin/bash"


def _bash_is_new_enough() -> bool:
    """lightsctl.sh needs bash 4.2 ([[ -v ]]); macOS ships 3.2 as /bin/bash."""
    done = subprocess.run([BASH, "-c", "[[ -v HOME ]]"], capture_output=True)
    return done.returncode == 0


pytestmark = pytest.mark.skipif(not _bash_is_new_enough(), reason="lightsctl.sh needs bash 4.2 or newer")

# ssh <options> user@host <command...>: run the command here.
SSH = """#!/bin/sh
while [ $# -gt 0 ]; do case "$1" in *@*) shift; break ;; esac; shift; done
[ -n "${SSH_FAILS:-}" ] && exit 255
# A dropped connection: the far end's output is closed after its first line.
[ -n "${SSH_DROPS:-}" ] && { sh -c "$*" | { IFS= read -r line; echo "$line"; }; exit 255; }
exec sh -c "$*"
"""
# scp <options> <src> user@host:<dest>
SCP = """#!/bin/sh
[ -n "${SCP_FAILS:-}" ] && exit 1
for a in "$@"; do src="$dst"; dst="$a"; done
[ -n "${SCP_TRUNCATES:-}" ] && { head -c 40 "$src" > "${dst#*:}"; exit 0; }
cp "$src" "${dst#*:}"
"""
SUDO = """#!/bin/sh
exec "$@"
"""
SYSTEMCTL = """#!/bin/sh
printf '%s\\n' "$*" >> "$STUB_LOG"
exit 0
"""


@pytest.fixture()
def pi(tmp_path):
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for name, body in (("ssh", SSH), ("scp", SCP), ("sudo", SUDO), ("systemctl", SYSTEMCTL)):
        (stubs / name).write_text(body)
        (stubs / name).chmod(0o755)
    home = tmp_path / "pi-home"
    (home / ".qlcplus").mkdir(parents=True)
    (home / ".qlcplus" / "cue_stacks.json").write_text("tonight")
    (home / ".config" / "qlcplus").mkdir(parents=True)
    (home / ".config" / "qlcplus" / "qlcplus.conf").write_text("live conf")
    work = tmp_path / "work"
    work.mkdir()
    log = tmp_path / "systemctl.log"

    def restore(archive, *args, stdin=None, **extra):
        env = {"PATH": f"{stubs}:/usr/bin:/bin", "HOME": str(tmp_path), "STUB_LOG": str(log),
               "PI_HOST": "pi.test", "PI_USER": "nobody", "PI_HOME": str(home), "USER": os.environ.get("USER", ""),
               **extra}
        result = subprocess.run([BASH, str(LIGHTSCTL), "restore", str(archive), *args], cwd=work, env=env,
                                capture_output=True, text=True, timeout=60,
                                **({"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}))
        return result, (log.read_text().split("\n")[:-1] if log.exists() else [])

    return type("Pi", (), {"home": home, "restore": staticmethod(restore), "tmp": tmp_path})


def _archive(tmp_path, files: dict, name="backup.tar.gz", prefix=""):
    src = tmp_path / f"src-{name}"
    for rel, text in files.items():
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_text(text)
    path = tmp_path / name
    with tarfile.open(path, "w:gz") as tar:
        for top in sorted({Path(rel).parts[0] for rel in files}):
            tar.add(src / top, arcname=prefix + top)
    return path


def _live(pi):
    return (pi.home / ".qlcplus" / "cue_stacks.json").read_text()


def _aside(pi):
    return sorted(p.name for p in pi.home.iterdir() if ".pre-restore-" in p.name)


STOPS = ["stop qlcplus-web.service", "stop lighting-control.service"]
STARTS = ["start qlcplus-web.service", "start lighting-control.service"]


def test_a_good_backup_replaces_the_data_and_keeps_the_old_copy(pi):
    backup = _archive(pi.tmp, {".qlcplus/cue_stacks.json": "last week", ".config/qlcplus/qlcplus.conf": "old conf"})
    result, calls = pi.restore(backup, "--yes")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _live(pi) == "last week"
    assert (pi.home / ".config" / "qlcplus" / "qlcplus.conf").read_text() == "old conf"
    [kept] = _aside(pi)
    assert (pi.home / kept / "cue_stacks.json").read_text() == "tonight"
    assert calls[:4] == STOPS + STARTS
    assert "Previous copy kept at" in result.stdout


@pytest.mark.parametrize("prefix", ["", "./"])
def test_either_spelling_of_the_paths_in_the_archive(pi, prefix):
    backup = _archive(pi.tmp, {".qlcplus/cue_stacks.json": "last week"}, prefix=prefix)
    result, _calls = pi.restore(backup, "--yes")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _live(pi) == "last week"
    # Only what the archive holds is replaced.
    assert (pi.home / ".config" / "qlcplus" / "qlcplus.conf").read_text() == "live conf"


@pytest.mark.parametrize("make", ["garbage", "zip", "no-show-data"])
def test_a_wrong_file_is_refused_before_anything_stops(pi, make):
    if make == "garbage":
        backup = pi.tmp / "bad.tar.gz"
        backup.write_bytes(b"not a tarball at all")
    elif make == "zip":
        backup = pi.tmp / "snapshot.zip"
        backup.write_bytes(b"PK\x03\x04" + b"\0" * 64)
    else:
        backup = _archive(pi.tmp, {"control-server/app.py": "code"})
    result, calls = pi.restore(backup, "--yes")
    assert result.returncode == 1
    assert "Nothing on the Pi was changed" in result.stderr
    assert calls == [] and _live(pi) == "tonight" and _aside(pi) == []


def test_a_failed_upload_stops_nothing(pi):
    backup = _archive(pi.tmp, {".qlcplus/cue_stacks.json": "last week"})
    result, calls = pi.restore(backup, "--yes", SCP_FAILS="1")
    assert result.returncode == 1 and "Upload failed" in result.stderr
    assert calls == [] and _live(pi) == "tonight"


def test_an_upload_that_arrives_damaged_stops_nothing(pi):
    backup = _archive(pi.tmp, {".qlcplus/cue_stacks.json": "last week"})
    result, calls = pi.restore(backup, "--yes", SCP_TRUNCATES="1")
    assert result.returncode == 1
    assert calls == [] and _live(pi) == "tonight" and _aside(pi) == []


def test_a_failed_extract_puts_the_data_back_and_restarts(pi):
    backup = _archive(pi.tmp, {".qlcplus/cue_stacks.json": "last week"})
    tar = pi.tmp / "bin" / "tar"
    # Lists fine, refuses to extract: a disk that fills up, or a bad member.
    tar.write_text('#!/bin/sh\ncase "$1" in -x*) echo "tar: write error" >&2; exit 2 ;; esac\nexec /usr/bin/tar "$@"\n')
    tar.chmod(0o755)
    result, calls = pi.restore(backup, "--yes")
    assert result.returncode == 1 and "Restore failed" in result.stderr
    assert _live(pi) == "tonight" and _aside(pi) == []
    assert calls[:4] == STOPS + STARTS


def test_a_timer_archive_restores_only_the_show_data(pi):
    backup = _archive(pi.tmp, {".qlcplus/cue_stacks.json": "last week", "control-server/app.py": "old code"})
    result, _calls = pi.restore(backup, "--yes")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _live(pi) == "last week" and not (pi.home / "control-server").exists()


def test_the_newest_three_earlier_copies_are_kept(pi):
    """Restoring a second backup to undo a wrong one must not delete the copy
    of what was live before the first (#483)."""
    for day in ("01", "02", "03", "04"):
        (pi.home / f".qlcplus.pre-restore-202501{day}T000000Z").mkdir()
    backup = _archive(pi.tmp, {".qlcplus/cue_stacks.json": "last week"})
    result, _calls = pi.restore(backup, "--yes")
    assert result.returncode == 0, result.stdout + result.stderr
    kept = _aside(pi)
    assert len(kept) == 3 and kept[:2] == [".qlcplus.pre-restore-20250103T000000Z",
                                           ".qlcplus.pre-restore-20250104T000000Z"]
    assert (pi.home / kept[2] / "cue_stacks.json").read_text() == "tonight"


def test_a_download_that_fails_is_not_replaced_by_an_old_file(pi):
    """The scp stub fails, as a dropped connection would (#474)."""
    result, calls = pi.restore("backup@nas.test:/backups/lights-pi-backup-2026-12-13.tar.gz", "--yes",
                               SCP_FAILS="1")
    assert result.returncode == 1 and "Could not download" in result.stderr
    assert calls == [] and _live(pi) == "tonight"


def _backup(pi, **extra):
    env = {"PATH": f"{pi.tmp / 'bin'}:/usr/bin:/bin", "HOME": str(pi.tmp), "STUB_LOG": str(pi.tmp / "log"),
           "PI_HOST": "pi.test", "PI_USER": "nobody", "BACKUP_STORAGE": str(pi.tmp / "backups"), **extra}
    return subprocess.run([BASH, str(LIGHTSCTL), "backup"], cwd=pi.tmp / "work", env=env,
                          capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)


def test_backup_says_so_when_the_pi_cant_be_reached(pi):
    result = _backup(pi, SSH_FAILS="1")
    assert result.returncode == 1 and "Can't reach" in result.stderr
    assert not (pi.tmp / "backups").exists() or not list((pi.tmp / "backups").iterdir())


def test_backup_with_nothing_to_back_up_is_not_a_success(pi):
    # /home/nobody has no QLC+ folders on the machine the stub ssh runs on.
    result = _backup(pi)
    assert result.returncode == 1 and "No backup was made" in result.stderr


def test_without_yes_and_without_a_terminal_it_does_not_run(pi):
    backup = _archive(pi.tmp, {".qlcplus/cue_stacks.json": "last week"})
    result, calls = pi.restore(backup)
    assert result.returncode == 1 and "--yes" in result.stderr
    assert "This replaces" in result.stdout
    assert calls == [] and _live(pi) == "tonight"


def test_a_connection_dropped_mid_restore_still_finishes_and_restarts(pi):
    backup = _archive(pi.tmp, {".qlcplus/cue_stacks.json": "last week"})
    result, calls = pi.restore(backup, "--yes", SSH_DROPS="1")
    assert result.returncode == 1 and "Lost the connection" in result.stderr
    assert "previous show data is back" not in result.stderr
    assert _live(pi) == "last week"                 # the restore ran to its end on the Pi
    [kept] = _aside(pi)
    assert (pi.home / kept / "cue_stacks.json").read_text() == "tonight"
    assert calls[:4] == STOPS + STARTS


def test_a_folder_that_could_not_be_moved_aside_is_left_alone(pi):
    backup = _archive(pi.tmp, {".qlcplus/cue_stacks.json": "last week", ".config/qlcplus/qlcplus.conf": "old conf"})
    mv = pi.tmp / "bin" / "mv"
    # Moving .config/qlcplus aside fails (after .qlcplus moved, or before it).
    mv.write_text('#!/bin/sh\ncase "$1" in .config/qlcplus) echo "mv: busy" >&2; exit 1 ;; esac\nexec /bin/mv "$@"\n')
    mv.chmod(0o755)
    result, calls = pi.restore(backup, "--yes")
    assert result.returncode == 1
    assert _live(pi) == "tonight" and _aside(pi) == []
    assert (pi.home / ".config" / "qlcplus" / "qlcplus.conf").read_text() == "live conf"
    assert calls[:4] == STOPS + STARTS
