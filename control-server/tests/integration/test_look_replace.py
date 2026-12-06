"""POST /api/looks/replace (#258): an existing scene or palette takes another
look's levels and keeps its name. The test workspace has a dimmer on
channel 1 (fixture 1) and an RGB fixture on channels 2-4 (fixture 2)."""

SCENE = ('<Function ID="0" Type="Scene" Name="placeholder" Path="Tests">'
         '<Speed FadeIn="{fade}" FadeOut="0" Duration="0"/>{vals}</Function>')
PINK = '<FixtureVal ID="1">0,200</FixtureVal><FixtureVal ID="2">0,255,1,0,2,200</FixtureVal>'
GREEN = '<FixtureVal ID="2">0,40,1,255,2,60</FixtureVal>'


def _ok(response, status=200):
    assert response.status_code == status, response.get_data(as_text=True)[:400]
    return response.get_json()


def _scene(client, name, vals, fade=0):
    _ok(client.post("/api/scenes/save", json={"name": name, "path": "Tests",
                                               "scene_xml": SCENE.format(fade=fade, vals=vals)}))


def _levels(name):
    import app as app_module
    return dict(app_module.scene_to_channel_values(app_module._find_scene_element(name)))


def _replace(client, target, source, status=200):
    return _ok(client.post("/api/looks/replace", json={"target": target, "source": source}), status)


class TestSceneTarget:
    def test_scene_from_scene_keeps_name_and_fade(self, flask_client):
        client, _ = flask_client
        _scene(client, "SW Finale", PINK, fade=1500)
        _scene(client, "Finale Green", GREEN)
        out = _replace(client, {"kind": "scene", "name": "SW Finale"}, {"kind": "scene", "name": "Finale Green"})
        assert out["fixtures"] == 1
        assert _levels("SW Finale") == {2: 40, 3: 255, 4: 60}
        finale = next(s for s in _ok(client.get("/api/scenes"))["scenes"] if s["name"] == "SW Finale")
        assert finale["fade_ms"] == 1500
        assert _levels("Finale Green") == {2: 40, 3: 255, 4: 60}       # the source is untouched

    def test_scene_from_palette(self, flask_client):
        client, _ = flask_client
        _scene(client, "SW Finale", PINK)
        _ok(client.post("/api/palettes", json={"name": "Sunlight", "kind": "look",
                                                "values": {"1": 255, "2": 255, "3": 200, "4": 90}}))
        out = _replace(client, {"kind": "scene", "name": "SW Finale"}, {"kind": "palette", "name": "Sunlight"})
        assert out["fixtures"] == 2
        assert _levels("SW Finale") == {1: 255, 2: 255, 3: 200, 4: 90}


class TestPaletteTarget:
    def test_palette_from_palette_takes_kind_and_scope(self, flask_client):
        client, _ = flask_client
        _ok(client.post("/api/palettes", json={"name": "Pink", "kind": "look", "values": {"2": 255, "4": 200}}))
        _ok(client.post("/api/palettes", json={"name": "Green", "kind": "color", "groups": ["front"],
                                                "values": {"3": 255}}))
        _replace(client, {"kind": "palette", "name": "Pink"}, {"kind": "palette", "name": "Green"})
        pink = _ok(client.get("/api/palettes/Pink"))["palette"]
        assert pink["name"] == "Pink" and pink["values"] == {"3": 255} and pink["kind"] == "color"

    def test_palette_from_scene_is_a_full_look(self, flask_client):
        client, _ = flask_client
        _scene(client, "Finale Green", GREEN)
        _ok(client.post("/api/palettes", json={"name": "Pink", "kind": "color", "values": {"2": 255}}))
        _replace(client, {"kind": "palette", "name": "Pink"}, {"kind": "scene", "name": "Finale Green"})
        pink = _ok(client.get("/api/palettes/Pink"))["palette"]
        assert pink["values"] == {"2": 40, "3": 255, "4": 60} and pink["kind"] == "look"


class TestErrors:
    def test_bad_bodies(self, flask_client):
        client, _ = flask_client
        assert "target" in _replace(client, None, {"kind": "scene", "name": "x"}, 400)["error"]
        assert _replace(client, {"kind": "scene", "name": "A"}, {"kind": "scene", "name": "a"}, 400)["error"] \
            == "target and source are the same"

    def test_missing_looks(self, flask_client):
        client, _ = flask_client
        _scene(client, "SW Finale", PINK)
        assert _replace(client, {"kind": "scene", "name": "SW Finale"},
                        {"kind": "palette", "name": "Nope"}, 404)["error"] == "Palette not found: Nope"
        assert _replace(client, {"kind": "scene", "name": "Gone"},
                        {"kind": "scene", "name": "SW Finale"}, 404)["error"] == "Scene not found: Gone"
        assert _replace(client, {"kind": "palette", "name": "Gone"},
                        {"kind": "scene", "name": "SW Finale"}, 404)["success"] is False


class TestSceneLevels:
    def test_put_levels_rewrites_the_scene(self, flask_client):
        client, _ = flask_client
        _scene(client, "SW Finale", PINK, fade=800)
        out = _ok(client.put("/api/scenes/SW%20Finale/levels", json={"values": {"2": 10, "3": 250, "4": 0}}))
        assert out["fixtures"] == 1
        assert _levels("SW Finale") == {2: 10, 3: 250, 4: 0}               # fixture 1 dropped out
        finale = next(s for s in _ok(client.get("/api/scenes"))["scenes"] if s["name"] == "SW Finale")
        assert finale["fade_ms"] == 800

    def test_errors(self, flask_client):
        client, _ = flask_client
        _scene(client, "SW Finale", PINK)
        assert client.put("/api/scenes/SW%20Finale/levels", json={"values": {}}).status_code == 400
        assert client.put("/api/scenes/SW%20Finale/levels", json={"values": {"99": 5}}).status_code == 400
        assert client.put("/api/scenes/Gone/levels", json={"values": {"1": 5}}).status_code == 404
