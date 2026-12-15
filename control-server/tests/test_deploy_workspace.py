"""`lightsctl.sh deploy-workspace` goes through the control server: it uploads
with POST /api/workspaces/import, switches with POST /api/workspaces/<name>/load,
prints what the server says when it refuses, and never touches the QLC+ unit.

ssh and scp are stubs: scp does nothing, ssh logs the command and its stdin
and answers like the control server, from STUB_IMPORT / STUB_LOAD ("code|body").
Nothing here talks to a real Pi."""
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent.parent
CTL = REPO / "lightsctl.sh"
BASH = shutil.which("bash")  # lightsctl.sh needs bash 4.2+; the stub PATH would find the system 3.2

SSH_STUB = """#!/bin/sh
printf '%s\\n' "$*" >> "$STUB_LOG"
stdin="$(cat)"
[ -n "$stdin" ] && printf 'STDIN: %s\\n' "$stdin" >> "$STUB_LOG"
case "$*" in
  *api/workspaces/import*) reply="$STUB_IMPORT" ;;
  *api/workspaces/*/load*) reply="$STUB_LOAD" ;;
  *"systemctl cat"*) printf '%s\\n' "$STUB_UNIT"; exit 0 ;;
  *) exit 0 ;;
esac
printf '%s\\n%s' "${reply#*|}" "${reply%%|*}"
exit 0
"""
SCP_STUB = """#!/bin/sh
printf 'scp %s\\n' "$*" >> "$STUB_LOG"
exit 0
"""

OK_IMPORT = '201|{"success": true, "name": "show", "missing_fixtures": []}'
OK_LOAD = '200|{"success": true, "name": "show", "restarted": true}'


GOOD_UNIT = "ExecStart=/usr/bin/qlcplus --nogui --web --web-port 9999 --open /home/pi/.qlcplus/default.qxw"


def _deploy(tmp_path, import_reply=OK_IMPORT, load_reply=OK_LOAD, password="", extra_args=(),
            command="deploy-workspace", unit=GOOD_UNIT):
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "ssh").write_text(SSH_STUB)
    (stubs / "scp").write_text(SCP_STUB)
    for name in ("ssh", "scp"):
        (stubs / name).chmod(0o755)
    work = tmp_path / "work"
    work.mkdir()
    (work / "show.qxw").write_text("<Workspace/>")
    log = tmp_path / "remote.log"
    env = {"PATH": f"{stubs}:/usr/bin:/bin", "HOME": str(tmp_path), "STUB_LOG": str(log),
           "STUB_IMPORT": import_reply, "STUB_LOAD": load_reply, "STUB_UNIT": unit,
           "PI_HOST": "pi.test", "PI_USER": "pi"}
    if password:
        env["LIGHTS_PASSWORD"] = password
    result = subprocess.run([BASH, str(CTL), command, str(work / "show.qxw"), *extra_args],
                            cwd=work, env=env, capture_output=True, text=True,
                            stdin=subprocess.DEVNULL, timeout=60)
    return result, (log.read_text() if log.exists() else "")


def test_good_workspace_is_imported_then_loaded_and_the_unit_is_left_alone(tmp_path):
    result, remote = _deploy(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "api/workspaces/import" in remote
    assert "api/workspaces/show/load" in remote
    assert remote.index("api/workspaces/import") < remote.index("api/workspaces/show/load")
    assert "sed" not in remote and "systemctl" not in remote and "qlcplus-web.service" not in remote
    assert "is now the active workspace" in result.stdout


def test_missing_definition_is_refused_with_the_servers_message(tmp_path):
    msg = "Missing fixture definition: Acme Par. Switching to it would leave QLC+ stuck at start-up."
    result, remote = _deploy(tmp_path, load_reply=f'409|{{"success": false, "error": "{msg}"}}')
    assert result.returncode != 0
    assert msg in result.stderr
    assert "not switched to" in result.stderr
    assert "systemctl" not in remote and "sed" not in remote
    assert "is now the active workspace" not in result.stdout


def test_refused_upload_stops_before_the_load(tmp_path):
    result, remote = _deploy(tmp_path, import_reply='409|{"success": false, "error": "Workspace \'show.qxw\' already exists"}')
    assert result.returncode != 0
    assert "already exists" in result.stderr
    assert "/load" not in remote


def test_password_goes_on_stdin_not_in_the_command(tmp_path):
    result, remote = _deploy(tmp_path, password="s3cret")
    assert result.returncode == 0, result.stderr
    assert "STDIN: header = \"Authorization: Bearer s3cret\"" in remote
    assert all("s3cret" not in line for line in remote.splitlines() if not line.startswith("STDIN:"))


def test_the_cli_names_itself_so_its_wrong_passwords_are_counted_apart(tmp_path):
    """The control server keys the login lockout by X-Lights-Client for
    loopback callers, so the CLI can't lock the MCP server out (#453)."""
    result, remote = _deploy(tmp_path, password="s3cret")
    assert result.returncode == 0, result.stderr
    assert 'header = "X-Lights-Client: lightsctl"' in remote


def test_unauthorized_hints_at_the_password(tmp_path):
    result, _ = _deploy(tmp_path, import_reply='401|{"error": "unauthorized"}')
    assert result.returncode != 0
    assert "unauthorized" in result.stderr and "LIGHTS_PASSWORD" in result.stderr


def test_name_argument_overrides_the_file_name(tmp_path):
    result, remote = _deploy(tmp_path, import_reply='201|{"success": true, "name": "friday"}',
                             load_reply='200|{"success": true}', extra_args=("friday",))
    assert result.returncode == 0, result.stderr
    assert "name=friday" in remote and "api/workspaces/friday/load" in remote


# ---- scene save (generate-scene --add-to-workspace and friends) -------------

def _save_scene(tmp_path, reply, password=""):
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "ssh").write_text(SSH_STUB.replace("*api/workspaces/import*", "*api/scenes/save*"))
    (stubs / "ssh").chmod(0o755)
    log = tmp_path / "remote.log"
    env = {"PATH": f"{stubs}:/usr/bin:/bin", "HOME": str(tmp_path), "STUB_LOG": str(log),
           "STUB_IMPORT": reply, "STUB_LOAD": "500|{}", "PI_HOST": "pi.test", "PI_USER": "pi"}
    if password:
        env["LIGHTS_PASSWORD"] = password
    script = f'source "{REPO}/scripts/lib/qlc.sh"; run() {{ ssh pi@pi.test "$@"; }}; qlc_save_scene "$1"'
    xml = '<Function ID="0" Type="Scene" Name="Warm \\"wash\\"" Path="AI Generated"><Speed/></Function>'
    result = subprocess.run([BASH, "-c", script, "x", xml], env=env, capture_output=True, text=True,
                            stdin=subprocess.DEVNULL, timeout=60)
    return result, (log.read_text() if log.exists() else "")


def test_scene_save_posts_the_scene_and_does_not_touch_workspaces(tmp_path):
    result, remote = _save_scene(tmp_path, '200|{"success": true, "message": "Scene \'x\' saved (ID 7)"}',
                                 password="s3cret")
    assert result.returncode == 0, result.stderr
    assert "api/scenes/save" in remote
    assert "api/workspaces" not in remote and "systemctl" not in remote
    assert "Scene 'x' saved (ID 7)" in result.stdout
    # the body and the password travel on stdin, not in the command line
    assert 'data-binary = "{' in remote and "Bearer s3cret" in remote
    command = remote.split("STDIN:")[0]
    assert "s3cret" not in command and "Warm" not in command


def test_scene_save_failure_prints_the_server_error_and_fails(tmp_path):
    result, _ = _save_scene(tmp_path, '400|{"success": false, "error": "scene XML has no channels"}')
    assert result.returncode != 0
    assert "scene XML has no channels" in result.stderr


# ── set-default-workspace (#436): the same import and switch, plus a check ──

def _no_unit_edits(remote):
    assert "sed" not in remote and "python3 -" not in remote and "daemon-reload" not in remote
    assert "systemctl restart" not in remote
    assert remote.count("scp ") == 1                 # only the upload to /tmp
    assert ".qlcplus/default.qxw" not in remote.split("systemctl cat")[0]


def test_set_default_imports_then_switches_and_only_reads_the_unit(tmp_path):
    result, remote = _deploy(tmp_path, command="set-default-workspace")
    assert result.returncode == 0, result.stderr
    assert remote.index("api/workspaces/import") < remote.index("api/workspaces/show/load") < remote.index("systemctl cat")
    _no_unit_edits(remote)
    assert "is now the active workspace" in result.stdout
    assert "QLC+ opens it at boot" in result.stdout


def test_set_default_warns_when_the_unit_opens_something_else(tmp_path):
    unit = "ExecStart=/usr/bin/qlcplus --nogui --web --web-port 9999 --open /home/pi/old.qxw"
    result, remote = _deploy(tmp_path, command="set-default-workspace", unit=unit)
    assert result.returncode == 3       # it won't be what QLC+ loads at boot
    assert "doesn't open ~/.qlcplus/default.qxw" in result.stderr and "fix_qlc_service.sh" in result.stderr
    _no_unit_edits(remote)


def test_set_default_stops_when_the_server_refuses(tmp_path):
    msg = "Missing fixture definition: Acme Par."
    result, remote = _deploy(tmp_path, command="set-default-workspace",
                             load_reply=f'409|{{"success": false, "error": "{msg}"}}')
    assert result.returncode != 0 and msg in result.stderr
    assert "systemctl cat" not in remote
    _no_unit_edits(remote)


def test_set_default_again_on_the_same_name_says_how(tmp_path):
    result, remote = _deploy(tmp_path, command="set-default-workspace",
                             import_reply='409|{"success": false, "error": "Workspace \'show.qxw\' already exists"}')
    assert result.returncode != 0
    assert "set-default-workspace show.qxw <name>" in result.stderr
    assert "api/workspaces/show/load" not in remote


@pytest.mark.parametrize("load, code", [
    ('200|{"success": true, "name": "show", "restarted": false, "needs_manual_restart": true}', 2),
    (OK_LOAD, 0),
])
def test_a_switch_without_a_qlc_restart_says_so(tmp_path, load, code):
    result, _ = _deploy(tmp_path, load_reply=load)
    assert result.returncode == code, result.stderr
    assert ("QLC+ didn't restart" in result.stderr) is bool(code)


def test_set_default_without_a_qlc_restart_still_checks_the_unit_then_fails(tmp_path):
    result, remote = _deploy(tmp_path, command="set-default-workspace",
                             load_reply='200|{"success": true, "needs_manual_restart": true}')
    assert result.returncode == 2
    assert "systemctl cat" in remote and "QLC+ opens it at boot" in result.stdout

def test_a_load_that_couldnt_restart_qlc_fails_and_says_so(tmp_path):
    """The server switched, but QLC+ still runs the old workspace: not a success."""
    result, _ = _deploy(tmp_path, load_reply='200|{"success": true, "needs_manual_restart": true}')
    assert result.returncode == 2
    assert "is now the active workspace" not in result.stdout
    assert "didn't restart" in result.stderr


def test_the_curl_has_a_time_limit_and_the_name_is_sent_as_a_plain_string(tmp_path):
    result, remote = _deploy(tmp_path, extra_args=("@etc",),
                             import_reply='201|{"success": true, "name": "@etc"}',
                             load_reply='200|{"success": true}')
    assert result.returncode == 0, result.stderr
    assert "--max-time" in remote
    assert "--form-string name=@etc" in remote or "--form-string 'name=@etc'" in remote


def test_scene_name_from_the_xml_is_unescaped_before_the_server_escapes_it(tmp_path):
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "ssh").write_text(SSH_STUB.replace("*api/workspaces/import*", "*api/scenes/save*"))
    (stubs / "ssh").chmod(0o755)
    log = tmp_path / "remote.log"
    env = {"PATH": f"{stubs}:/usr/bin:/bin", "HOME": str(tmp_path), "STUB_LOG": str(log),
           "STUB_IMPORT": '200|{"success": true}', "STUB_LOAD": "500|{}",
           "PI_HOST": "pi.test", "PI_USER": "pi"}
    script = f'source "{REPO}/scripts/lib/qlc.sh"; run() {{ ssh pi@pi.test "$@"; }}; qlc_save_scene "$1"'
    xml = '<Function ID="0" Type="Scene" Name="Sunset &amp; Fire" Path="AI"><Speed/></Function>'
    result = subprocess.run([BASH, "-c", script, "x", xml], env=env, capture_output=True, text=True,
                            stdin=subprocess.DEVNULL, timeout=60)
    assert result.returncode == 0, result.stderr
    assert '\\"name\\": \\"Sunset & Fire\\"' in log.read_text()


def test_pull_workspace_prefers_the_file_qlc_opens_over_an_old_workspace_flag(tmp_path):
    """--open is the file the control server writes; a --workspace path is
    left over from the old deploy-workspace."""
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "ssh").write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$STUB_LOG\"\n"
                               "case \"$*\" in *grep*ExecStart*) echo 'ExecStart=/usr/bin/qlcplus "
                               "--workspace /old/stale.qxw --open /home/pi/.qlcplus/default.qxw';; esac\nexit 0\n")
    (stubs / "ssh").chmod(0o755)
    (stubs / "scp").write_text(SCP_STUB)
    (stubs / "scp").chmod(0o755)
    log = tmp_path / "remote.log"
    env = {"PATH": f"{stubs}:/usr/bin:/bin", "HOME": str(tmp_path), "STUB_LOG": str(log),
           "PI_HOST": "pi.test", "PI_USER": "pi"}
    out = tmp_path / "pulled.qxw"
    script = (f'SCRIPT_DIR="{tmp_path}"; source "{REPO}/scripts/lib/qlc.sh"; '
              'run() { ssh pi@pi.test "$@"; }; run_sudo() { ssh pi@pi.test "$@"; }; '
              f'SCP_CMD=(scp); qlc_pull_workspace "{out}"')
    subprocess.run([BASH, "-c", script], env=env, capture_output=True, text=True,
                   stdin=subprocess.DEVNULL, timeout=60)
    remote = log.read_text()
    assert "scp pi@pi.test:/home/pi/.qlcplus/default.qxw" in remote
    assert "/old/stale.qxw" not in remote
