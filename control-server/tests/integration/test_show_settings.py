"""Show mode's settings: set on the Settings tab, read by Show mode with the
page and with its 10 s restart check. Show mode itself never changes them."""
import json

import pytest


@pytest.fixture
def settings_client(flask_client, monkeypatch):
    client, _recorded = flask_client
    import app as app_module
    monkeypatch.setattr(app_module, "_show_settings_cache", None)
    return client, app_module


def test_the_waveform_is_on_until_turned_off(settings_client):
    client, app_module = settings_client
    assert client.get("/api/show/settings").get_json() == {"success": True, "settings": {"waveform": True}}
    assert 'data-waveform="on"' in client.get("/show").get_data(as_text=True)


def test_turning_it_off_is_kept_and_reaches_show_mode(settings_client, monkeypatch):
    client, app_module = settings_client
    r = client.post("/api/show/settings", json={"waveform": False})
    assert r.status_code == 200 and r.get_json()["settings"] == {"waveform": False}
    assert json.loads(app_module.SHOW_SETTINGS_FILE.read_text()) == {"waveform": False}

    # An open Show mode page sees it with the restart check it already makes.
    assert client.get("/api/show/resume").get_json()["show_settings"] == {"waveform": False}
    # A new page starts with it off.
    assert 'data-waveform="off"' in client.get("/show").get_data(as_text=True)
    # A restart reads it back from the file.
    monkeypatch.setattr(app_module, "_show_settings_cache", None)
    assert client.get("/api/show/settings").get_json()["settings"] == {"waveform": False}


@pytest.mark.parametrize("body, error", [
    ([True], "JSON object"),
    ({"waveform": "no"}, "true or false"),
    ({"waveform": 0}, "true or false"),
    ({"colour": True}, "Unknown"),
])
def test_bad_bodies_change_nothing(settings_client, body, error):
    client, app_module = settings_client
    r = client.post("/api/show/settings", json=body)
    assert r.status_code == 400 and error in r.get_json()["error"]
    assert not app_module.SHOW_SETTINGS_FILE.exists()
    assert client.get("/api/show/settings").get_json()["settings"] == {"waveform": True}


def test_a_broken_settings_file_falls_back_to_the_defaults(settings_client):
    client, app_module = settings_client
    app_module.SHOW_SETTINGS_FILE.write_text('{"waveform": "maybe", "junk": 1')
    assert client.get("/api/show/settings").get_json()["settings"] == {"waveform": True}
    app_module._show_settings_cache = None
    app_module.SHOW_SETTINGS_FILE.write_text('{"waveform": "maybe", "junk": 1}')
    assert client.get("/api/show/settings").get_json()["settings"] == {"waveform": True}
