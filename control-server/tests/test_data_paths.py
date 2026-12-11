"""LIGHTS_DATA_DIR (data_paths.py)."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import data_paths
import fixture_definitions
import integrity
import pytest

CONTROL_SERVER = Path(__file__).resolve().parent.parent
REPO = CONTROL_SERVER.parent


def test_default_is_dot_qlcplus_in_home():
    assert data_paths.data_dir({}) == Path.home() / ".qlcplus"
    assert data_paths.data_dir({"LIGHTS_DATA_DIR": "  "}) == Path.home() / ".qlcplus"
    assert data_paths.data_path("audio.json", env={}) == Path.home() / ".qlcplus" / "audio.json"


def test_env_moves_it(tmp_path):
    env = {"LIGHTS_DATA_DIR": str(tmp_path)}
    assert data_paths.data_dir(env) == tmp_path
    assert data_paths.data_path("fixtures", "a.qxf", env=env) == tmp_path / "fixtures" / "a.qxf"
    assert data_paths.data_dir({"LIGHTS_DATA_DIR": "~/lights"}) == Path.home() / "lights"
    assert data_paths.data_dir({"LIGHTS_DATA_DIR": "rel"}) == Path.cwd() / "rel"


def test_display():
    assert data_paths.display(Path.home() / ".qlcplus") == "~/.qlcplus"
    assert data_paths.display(Path("/srv/lights")) == "/srv/lights"


def test_the_moved_aside_message_names_the_directory(monkeypatch):
    monkeypatch.delenv("LIGHTS_DATA_DIR", raising=False)
    [finding] = integrity.check_quarantined(["effects.json.corrupt-20261120-193045"])
    assert "delete it from ~/.qlcplus." in json.dumps(finding)


def test_only_data_paths_builds_the_default_directory():
    """A new store must go through data_paths, or LIGHTS_DATA_DIR misses it."""
    built = re.compile(r"""["']\.qlcplus["'/]|~/\.qlcplus/[^\s"']*["']\)""")
    sources = [*CONTROL_SERVER.glob("*.py"), *(REPO / "mcp-server").glob("*.py")]
    offenders = [p.name for p in sources if p.name != "data_paths.py" and built.search(p.read_text())]
    assert offenders == []


_REPORT = """
import json, app, fixture_definitions
names = [n for n in vars(app) if n.endswith(("_FILE", "_DIR", "_PATH")) and n not in
         ("SCRIPT_DIR", "VENDOR_DIR", "STATIC_JS_DIR", "DEPLOY_STAMP_FILE", "_WS_DIR")]
paths = {n: str(getattr(app, n)) for n in names if hasattr(getattr(app, n), "parts")}
paths["USER_FIXTURE_DIR"] = str(fixture_definitions.USER_FIXTURE_DIR)
print("PATHS " + json.dumps(paths))
"""


def _app_paths(home: Path, **extra) -> dict:
    """The paths a freshly imported app.py uses, in its own process."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("LIGHTS_DATA_DIR", "QLC_WORKSPACE", "CHAT_DB_PATH", "LIGHTS_EXTENSIONS_DATA_DIR",
                        "MOCK_DMX", "QLC_FIXTURE_DIR")}
    env.update(HOME=str(home), LIGHTS_HOST="mock", **extra)
    done = subprocess.run([sys.executable, "-c", _REPORT], cwd=CONTROL_SERVER, env=env,
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    [line] = [x for x in done.stdout.splitlines() if x.startswith("PATHS ")]
    return {name: Path(value) for name, value in json.loads(line[6:]).items()}


@pytest.mark.parametrize("moved", [False, True])
def test_every_store_follows_the_data_directory(tmp_path, moved):
    home = tmp_path / "home"
    home.mkdir()
    expected = tmp_path / "data" if moved else home / ".qlcplus"
    paths = _app_paths(home, **({"LIGHTS_DATA_DIR": str(expected)} if moved else {}))

    assert paths["CHAT_DB_PATH"] == expected / "chat_history.db"
    assert paths["WORKSPACE_PATH"] == expected / "default.qxw"
    assert paths["SNAPSHOT_DIR"] == expected / "snapshots"
    # QLC+ owns this one and reads nowhere else, so it stays put.
    fixtures = paths.pop("USER_FIXTURE_DIR")
    assert fixtures == fixture_definitions.user_fixture_dir({}, sys.platform, home)
    assert paths["EXTENSIONS_DATA_DIR"] == expected / "extensions"
    outside = {name: p for name, p in paths.items() if p != expected and expected not in p.parents}
    assert outside == {}
    assert (expected / "chat_history.db").is_file()
    if moved:
        assert not (home / ".qlcplus").exists()
