"""Templates and the offline mock, built by the server itself (no lightsctl)."""
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

CONTROL_SERVER = Path(__file__).resolve().parents[2]


@pytest.fixture
def on_the_pi(flask_client, monkeypatch):
    """(client, recorded, app module), local to QLC+ and unable to run commands."""
    import app as app_module

    def no_commands(command):
        raise AssertionError(f"ran a command: {command}")

    monkeypatch.setattr(app_module, "IS_LOCAL", True)
    monkeypatch.setattr(app_module, "execute_command", no_commands)
    client, recorded = flask_client
    return client, recorded, app_module


def channels(recorded) -> set:
    return {int(c.split("|")[1]) for c in recorded if c.startswith("CH|")}


def act(client, action, parameters, **extra):
    return client.post("/api/action", json={"action": action, "parameters": parameters, **extra}).get_json()


def test_template_on_the_whole_rig(on_the_pi):
    client, recorded, _ = on_the_pi
    made = act(client, "apply_template", {"template": "work-light"})
    assert made["success"], made
    assert channels(recorded)


def test_template_on_a_group_and_on_picked_fixtures(on_the_pi):
    """Group ids saved by the UI are numbers; the group's fixtures must match."""
    client, recorded, app_module = on_the_pi
    app_module._save_groups({"back": {"fixtures": [2], "description": ""}})

    assert act(client, "apply_template", {"template": "work-light"}, groups=["back"])["success"]
    by_group = channels(recorded)
    recorded.clear()
    assert act(client, "apply_template", {"template": "work-light"}, fixtures=[2])["success"]
    assert channels(recorded) == by_group
    recorded.clear()
    assert act(client, "apply_template", {"template": "work-light"})["success"]
    assert by_group < channels(recorded)

    recorded.clear()
    r = client.post("/api/groups/back/template", json={"template": "work-light"}).get_json()
    assert r["success"], r
    assert channels(recorded) == by_group


def test_template_errors(on_the_pi):
    client, recorded, _ = on_the_pi
    assert "Unknown template" in act(client, "apply_template", {"template": "disco"})["error"]
    r = client.post("/api/groups/nobody/template", json={"template": "party"}).get_json()
    assert not r["success"] and "nobody" in r["error"]
    assert not channels(recorded)


def test_no_ai_set_up_gives_the_mock_scene(on_the_pi, monkeypatch):
    client, recorded, app_module = on_the_pi
    monkeypatch.setattr(app_module, "_generate_scene_xml", lambda *a, **k: {
        "success": False, "error": "no key", "code": app_module.scene_gen.NO_AI})
    made = act(client, "generate_scene", {"description": "red alert"})
    assert made["success"], made
    assert 'Name="AI: red alert"' in made["scene_xml"]
    assert channels(recorded)


@pytest.mark.parametrize("action,parameters", [("apply_template", {"template": "party"}),
                                               ("generate_scene", {"description": "dusk"})])
def test_away_from_qlc_without_lightsctl(flask_client, monkeypatch, tmp_path, action, parameters):
    import app as app_module

    monkeypatch.setattr(app_module, "IS_LOCAL", False)
    monkeypatch.setattr(app_module, "LIGHTSCTL", tmp_path / "lightsctl.sh")
    client, _ = flask_client
    made = act(client, action, parameters)
    assert not made["success"] and made["error"].startswith("No workspace at ")


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
def test_server_runs_without_lightsctl(tmp_path):
    """A copy of control-server/ on its own, as a packaged install is."""
    code = tmp_path / "control-server"
    shutil.copytree(CONTROL_SERVER, code, ignore=shutil.ignore_patterns("tests", "__pycache__", ".*"))
    data = tmp_path / "data"
    data.mkdir()
    shutil.copy(CONTROL_SERVER / "tests" / "fixtures" / "sample.qxw", data / "default.qxw")
    drop = ("QLC_WORKSPACE", "CHAT_DB_PATH", "CONTROL_PORT", "LIGHTS_PASSWORD", "OSC_ENABLED")
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env.update(HOME=str(tmp_path), LIGHTS_DATA_DIR=str(data), MOCK_DMX="1", LIGHTS_HOST="mock",
               LIGHTS_EXTENSIONS="off", PYTHONWARNINGS="ignore", PYTHONUNBUFFERED="1")
    log = tmp_path / "server.log"
    with open(log, "w") as out:
        server = subprocess.Popen([sys.executable, str(code / "serve.py")], env=env, stdout=out,
                                  stderr=subprocess.STDOUT)
    try:
        deadline = time.monotonic() + 60
        port = None
        while port is None:
            assert server.poll() is None and time.monotonic() < deadline, log.read_text()[-3000:]
            port = next((int(x.split("=")[1]) for x in log.read_text().splitlines()
                         if x.startswith("READY port=")), None)
            time.sleep(0.1)
        body = json.dumps({"action": "apply_template", "parameters": {"template": "party"}}).encode()
        request = urllib.request.Request(f"http://127.0.0.1:{port}/api/action", data=body,
                                         headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=30) as response:
            made = json.load(response)
        assert made["success"], made
        assert not (tmp_path / ".qlcplus").exists()
        server.send_signal(signal.SIGTERM)
        assert server.wait(timeout=15) == 0
    finally:
        if server.poll() is None:
            server.kill()
