"""Reads a screen opening mid-show uses to see the real state: running
chases, the scene last activated, and each group's level."""
import app as app_module
import pytest


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(app_module, "_emit", lambda *a, **k: None)
    monkeypatch.setattr(app_module, "_tap_runners", {})
    monkeypatch.setattr(app_module, "_qlc_started_chases", set())
    monkeypatch.setattr(app_module, "_active_audio_chases", {})
    monkeypatch.setattr(app_module, "_active_scene", None)
    return app_module.app.test_client()


def _chases(monkeypatch, ids):
    monkeypatch.setattr(app_module, "get_workspace_chases",
                        lambda: [{"id": i, "name": f"c{i}"} for i in ids])


def test_chase_running_flags(client, monkeypatch):
    _chases(monkeypatch, [3, 4, 5, 6])
    app_module._qlc_started_chases.add(3)
    app_module._tap_runners["4"] = object()
    app_module._active_audio_chases["5"] = {"running": True}
    app_module._active_audio_chases["6"] = {"running": False}
    got = {c["id"]: c["running"] for c in client.get("/api/chases").get_json()["chases"]}
    assert got == {3: True, 4: True, 5: True, 6: False}


def test_chase_not_running_by_default(client, monkeypatch):
    _chases(monkeypatch, [3])
    assert client.get("/api/chases").get_json()["chases"][0]["running"] is False


def test_active_scene_none_until_activated(client):
    assert client.get("/api/scenes/active").get_json() == {"scene": None}


def test_active_scene_set_by_activation_and_cleared_by_blackout(client, monkeypatch):
    scene = app_module.ET.fromstring('<Function ID="7" Type="Scene" Name="Warm"/>')
    monkeypatch.setattr(app_module, "_find_scene_element", lambda ref: scene)
    monkeypatch.setattr(app_module, "scene_to_channel_values", lambda s: [(1, 255)])
    monkeypatch.setattr(app_module, "_scene_fade_in_ms", lambda s: 0)
    monkeypatch.setattr(app_module, "set_channel_values", lambda u: True)
    assert client.post("/api/scenes/7/activate").status_code == 200
    assert client.get("/api/scenes/active").get_json() == {"scene": {"id": "7", "name": "Warm"}}

    monkeypatch.setattr(app_module, "_target_fixtures", lambda g: [])
    monkeypatch.setattr(app_module, "_qlc_started_chases", set())
    monkeypatch.setattr(app_module, "_stop_qlc_chases", lambda: [])
    assert client.post("/api/blackout", json={"groups": ["x"]}).status_code in (200, 502)
    assert client.get("/api/scenes/active").get_json()["scene"] is not None  # group blackout keeps it
    assert client.post("/api/blackout").status_code == 200
    assert client.get("/api/scenes/active").get_json() == {"scene": None}


def test_failed_activation_leaves_active_scene(client, monkeypatch):
    scene = app_module.ET.fromstring('<Function ID="7" Type="Scene" Name="Warm"/>')
    monkeypatch.setattr(app_module, "_find_scene_element", lambda ref: scene)
    monkeypatch.setattr(app_module, "scene_to_channel_values", lambda s: [(1, 255)])
    monkeypatch.setattr(app_module, "_scene_fade_in_ms", lambda s: 0)
    monkeypatch.setattr(app_module, "set_channel_values", lambda u: False)
    client.post("/api/scenes/7/activate")
    assert client.get("/api/scenes/active").get_json() == {"scene": None}


def test_group_brightness_is_brightest_channel():
    fixtures = [{"id": 1, "universe": 0, "address": 0, "channels": 2, "model": "", "manufacturer": ""},
                {"id": 2, "universe": 0, "address": 10, "channels": 2, "model": "", "manufacturer": ""}]
    roles = {"brightness": [0]}
    orig = app_module._fixture_roles
    app_module._fixture_roles = lambda f: roles
    try:
        a = app_module._absolute_channel
        values = {a(fixtures[0], 0): 40, a(fixtures[1], 0): 200}
        assert app_module._group_brightness(fixtures, [1], values) == 40
        assert app_module._group_brightness(fixtures, ["1", 2], values) == 200
        assert app_module._group_brightness(fixtures, [9], values) is None
        assert app_module._group_brightness(fixtures, [1], {}) is None
    finally:
        app_module._fixture_roles = orig


def test_groups_brightness_opt_in(client, monkeypatch):
    fx = [{"id": 1, "universe": 0, "address": 0, "channels": 1}]
    monkeypatch.setattr(app_module, "_load_groups", lambda: {"Wash": {"fixtures": [1]}})
    monkeypatch.setattr(app_module, "get_workspace_fixtures", lambda *a, **k: fx)
    monkeypatch.setattr(app_module, "_fixture_roles", lambda f: {"brightness": [0]})
    reads = []
    monkeypatch.setattr(app_module, "get_current_channel_values",
                        lambda *a: reads.append(1) or {app_module._absolute_channel(fx[0], 0): 128})
    plain = client.get("/api/groups").get_json()["groups"][0]
    assert "brightness" not in plain and not reads
    got = client.get("/api/groups?brightness=1").get_json()["groups"][0]
    assert got["brightness"] == 128 and len(reads) == 1


def test_groups_brightness_null_when_qlc_unreachable(client, monkeypatch):
    monkeypatch.setattr(app_module, "_load_groups", lambda: {"Wash": {"fixtures": [1]}})
    monkeypatch.setattr(app_module, "get_workspace_fixtures", lambda *a, **k: [])
    monkeypatch.setattr(app_module, "get_current_channel_values", lambda *a: {})
    assert client.get("/api/groups?brightness=1").get_json()["groups"][0]["brightness"] is None
