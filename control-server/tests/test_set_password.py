"""lightsctl set-password: the .env helper that runs on the Pi
(scripts/lib/env_file.py) and the workstation side (scripts/lib/password.sh),
run end to end against a fake Pi home directory."""
import importlib.util
import os
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
HELPER = REPO_ROOT / "scripts" / "lib" / "env_file.py"
PASSWORD_SH = REPO_ROOT / "scripts" / "lib" / "password.sh"

_spec = importlib.util.spec_from_file_location("env_file", HELPER)
env_file = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(env_file)


class TestPasswordProblem:
    @pytest.mark.parametrize("pw", ["correct horse", "abcdefgh", "p@$$w0rd#1", 'with"double'])
    def test_ok(self, pw):
        assert env_file.password_problem(pw) is None

    @pytest.mark.parametrize("pw,why", [
        ("short", "8 characters"),
        ("has'quote", "'"),
        (" leading-space", "spaces"),
        ("trailing-space ", "spaces"),
        ("café-latte", "ASCII"),
        ("tab\there-x", "ASCII"),
    ])
    def test_refused(self, pw, why):
        assert why in env_file.password_problem(pw)


class TestSetEnvValue:
    def test_replaces_in_place_and_keeps_the_rest(self):
        text = "# secrets\nAI_API_KEY=sk-1\nLIGHTS_PASSWORD=old\nPI_USER=pi\n"
        assert env_file.set_env_value(text, "LIGHTS_PASSWORD", "new pw$") == (
            "# secrets\nAI_API_KEY=sk-1\nLIGHTS_PASSWORD='new pw$'\nPI_USER=pi\n")

    def test_appends_when_missing(self):
        assert env_file.set_env_value("A=1", "LIGHTS_PASSWORD", "x" * 8) == (
            "A=1\nLIGHTS_PASSWORD='xxxxxxxx'\n")

    def test_drops_duplicates_and_export_form(self):
        text = "export LIGHTS_PASSWORD=a\nB=2\nLIGHTS_PASSWORD = b\n"
        assert env_file.set_env_value(text, "LIGHTS_PASSWORD", "c" * 8) == (
            "LIGHTS_PASSWORD='cccccccc'\nB=2\n")

    def test_remove(self):
        assert env_file.set_env_value("A=1\nLIGHTS_PASSWORD=x\n", "LIGHTS_PASSWORD", None) == "A=1\n"

    def test_leaves_a_commented_line_and_a_longer_key(self):
        text = "#LIGHTS_PASSWORD=x\nLIGHTS_PASSWORD_HINT=y\n"
        assert env_file.set_env_value(text, "LIGHTS_PASSWORD", None) == text

    def test_has_value(self):
        assert env_file.has_value("FLASK_SECRET_KEY=abc", "FLASK_SECRET_KEY")
        assert env_file.has_value("FLASK_SECRET_KEY='abc'", "FLASK_SECRET_KEY")
        assert not env_file.has_value("FLASK_SECRET_KEY=", "FLASK_SECRET_KEY")
        assert not env_file.has_value("FLASK_SECRET_KEY=''", "FLASK_SECRET_KEY")
        assert not env_file.has_value("# FLASK_SECRET_KEY=abc", "FLASK_SECRET_KEY")


def _pi_home(tmp_path, mcp=True, control_env="AI_PROVIDER=anthropic\n"):
    (tmp_path / "control-server").mkdir()
    if control_env is not None:
        (tmp_path / "control-server" / ".env").write_text(control_env)
    if mcp:
        (tmp_path / "mcp-server").mkdir()
        (tmp_path / "mcp-server" / ".env").write_text("CONTROL_URL=http://127.0.0.1:5000\n")
    return tmp_path


def _run_helper(home, stdin):
    return subprocess.run(
        ["python3", str(HELPER), "--password-files",
         str(home / "control-server/.env"), str(home / "mcp-server/.env"),
         "--secret-file", str(home / "control-server/.env")],
        input=stdin, capture_output=True, text=True)


class TestHelperCli:
    def test_sets_both_files_and_adds_a_secret_key(self, tmp_path):
        home = _pi_home(tmp_path)
        r = _run_helper(home, "brand new pw\n")
        assert r.returncode == 0, r.stderr
        control = (home / "control-server/.env").read_text()
        assert "AI_PROVIDER=anthropic\n" in control
        assert "LIGHTS_PASSWORD='brand new pw'\n" in control
        assert "FLASK_SECRET_KEY='" in control
        mcp = (home / "mcp-server/.env").read_text()
        assert "LIGHTS_PASSWORD='brand new pw'\n" in mcp and "FLASK_SECRET_KEY" not in mcp
        assert stat.S_IMODE(os.stat(home / "control-server/.env").st_mode) == 0o600
        assert "brand new pw" not in r.stdout

    def test_keeps_an_existing_secret_key(self, tmp_path):
        home = _pi_home(tmp_path, control_env="FLASK_SECRET_KEY=keep-me\n")
        _run_helper(home, "brand new pw\n")
        control = (home / "control-server/.env").read_text()
        assert control.count("FLASK_SECRET_KEY") == 1 and "keep-me" in control

    def test_clear(self, tmp_path):
        home = _pi_home(tmp_path, control_env="LIGHTS_PASSWORD=old-old-old\nB=1\n")
        (home / "mcp-server/.env").write_text("LIGHTS_PASSWORD=old-old-old\n")
        r = _run_helper(home, "\n")
        assert r.returncode == 0, r.stderr
        assert (home / "control-server/.env").read_text() == "B=1\n"
        assert (home / "mcp-server/.env").read_text() == ""

    def test_mcp_not_installed_is_skipped(self, tmp_path):
        home = _pi_home(tmp_path, mcp=False)
        r = _run_helper(home, "brand new pw\n")
        assert r.returncode == 0 and "skipped (not installed)" in r.stdout
        assert not (home / "mcp-server").exists()

    def test_bad_password_changes_nothing(self, tmp_path):
        home = _pi_home(tmp_path)
        r = _run_helper(home, "it's bad\n")
        assert r.returncode == 2 and "'" in r.stderr
        assert "LIGHTS_PASSWORD" not in (home / "control-server/.env").read_text()

    def test_no_control_server(self, tmp_path):
        r = _run_helper(tmp_path, "brand new pw\n")
        assert r.returncode == 1 and "control-install" in r.stderr


# ---------------------------------------------------------------------------
# Workstation side: password.sh with ssh replaced by a local shell whose HOME
# is a fake Pi, and run/run_sudo stubbed to log and fake the health checks.
# ---------------------------------------------------------------------------

_HARNESS = r"""
set -euo pipefail
SCRIPT_DIR="$1"; PI_HOME="$2"; SUDO_LOG="$3"; AUTH_CODE="$4"
PI_HOST=fake-pi; export SCRIPT_DIR PI_HOST
REMOTE_CMD=(env HOME="$PI_HOME" bash -c)
function run_sudo() { echo "sudo $*" >> "$SUDO_LOG"; }
function run() {
  case "$*" in
    *list-unit-files*) [[ -d "$PI_HOME/mcp-server" ]] ;;
    *healthz*) true ;;
    *auth/check*) cat "$AUTH_CODE" ;;
  esac
}
function sleep() { :; }
source "$SCRIPT_DIR/scripts/lib/password.sh"
shift 4
password_set "$@"
"""


def _run_sh(home, args=(), stdin="", auth_code="401"):
    log = home / "sudo.log"
    code = home / "auth_code"
    code.write_text(auth_code)
    return subprocess.run(
        ["bash", "-c", _HARNESS, "harness", str(REPO_ROOT), str(home), str(log), str(code), *args],
        input=stdin, capture_output=True, text=True), log


class TestPasswordSh:
    def test_set_restarts_both_services(self, tmp_path):
        home = _pi_home(tmp_path)
        r, log = _run_sh(home, stdin="studio-pass-9\n")
        assert r.returncode == 0, r.stderr + r.stdout
        assert "LIGHTS_PASSWORD='studio-pass-9'" in (home / "mcp-server/.env").read_text()
        assert log.read_text().splitlines() == [
            "sudo systemctl restart lighting-control", "sudo systemctl restart lighting-mcp"]
        assert "studio-pass-9" not in r.stdout + r.stderr
        assert "Password set" in r.stdout

    def test_clear_expects_open_mode(self, tmp_path):
        home = _pi_home(tmp_path, mcp=False, control_env="LIGHTS_PASSWORD=studio-pass-9\n")
        r, log = _run_sh(home, args=["--clear"], auth_code="204")
        assert r.returncode == 0, r.stderr + r.stdout
        assert "LIGHTS_PASSWORD" not in (home / "control-server/.env").read_text()
        assert log.read_text().splitlines() == ["sudo systemctl restart lighting-control"]

    def test_server_still_open_is_reported(self, tmp_path):
        home = _pi_home(tmp_path)
        r, _ = _run_sh(home, stdin="studio-pass-9\n", auth_code="204")
        assert r.returncode == 1 and "expected 401" in r.stderr

    def test_rejected_password_restarts_nothing(self, tmp_path):
        home = _pi_home(tmp_path)
        r, log = _run_sh(home, stdin="short\n")
        assert r.returncode == 1 and "8 characters" in r.stderr
        assert not log.exists()

    def test_empty_input_without_clear(self, tmp_path):
        home = _pi_home(tmp_path)
        r, log = _run_sh(home, stdin="")
        assert r.returncode == 1 and "--clear" in r.stderr and not log.exists()
