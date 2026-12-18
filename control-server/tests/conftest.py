"""Pytest fixtures + sys.path setup for the control-server test suite.

The control server is a single-file Flask app (control-server/app.py) — to
import it from tests/, the parent directory needs to be on sys.path.
"""
import os
import sys
from pathlib import Path

import pytest

# Extension packages installed in a developer's venv must not change the
# suite (docs/EXTENSIONS.md). Set before any test imports app.py.
os.environ["LIGHTS_EXTENSIONS"] = "off"

# Add the control-server directory to sys.path so `import app` works
_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent))

# Nor may a QLC+ installed on this machine: with its library to check against,
# the server refuses test workspaces that use fixtures it doesn't have.
os.environ["QLC_SYSTEM_FIXTURE_DIR"] = str(_HERE / "no-qlc-library")


@pytest.fixture(autouse=True)
def _audio_settings_in_tmp(monkeypatch, tmp_path):
    """Audio routes save the mic settings; keep that out of ~/.qlcplus."""
    app = sys.modules.get("app")
    if app is not None and hasattr(app, "AUDIO_SETTINGS_FILE"):
        monkeypatch.setattr(app, "AUDIO_SETTINGS_FILE", tmp_path / "audio.json")


@pytest.fixture(autouse=True)
def _song_settings_in_tmp(monkeypatch, tmp_path):
    """The music folder setting: keep it out of ~/.qlcplus, and start with none
    (a desktop host would otherwise offer ~/Music)."""
    app = sys.modules.get("app")
    if app is not None and hasattr(app, "SONG_SETTINGS_FILE"):
        monkeypatch.setattr(app, "SONG_SETTINGS_FILE", tmp_path / "songs.json")
    monkeypatch.delenv("CUE_MUSIC_DIR", raising=False)


@pytest.fixture(autouse=True)
def _fresh_qlc_service_status():
    """/api/status keeps the QLC+ service check for a few seconds; one test's
    answer must not be the next one's."""
    app = sys.modules.get("app")
    if app is not None and hasattr(app, "_qlc_service_status_cache"):
        app._qlc_service_status_cache = None
