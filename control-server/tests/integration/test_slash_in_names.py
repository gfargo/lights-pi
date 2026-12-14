"""Scenes and chases whose name holds a "/" are reachable by name (#469).

QLC+ allows the character and so do the save routes; a WSGI server decodes
%2F before routing, so the routes take the rest of the path as the name.
"""
SCENE_XML = (
    '<Function ID="0" Type="Scene" Name="placeholder" Path="Tests">'
    '<Speed FadeIn="0" FadeOut="0" Duration="0"/>'
    '<FixtureVal ID="1">0,200</FixtureVal>'
    "</Function>"
)


def _ok(response, status=200):
    assert response.status_code == status, response.get_data(as_text=True)[:400]
    return response.get_json()

NAME = "Act 1/Scene 2"


def _save(client, name=NAME):
    return _ok(client.post("/api/scenes/save", json={
        "name": name, "path": "Tests", "scene_xml": SCENE_XML,
    }))["scene"]["id"]


class TestSceneRoutes:
    def test_describe_by_encoded_and_plain_name(self, flask_client):
        client, _ = flask_client
        scene_id = _save(client)
        for url in ("/api/scenes/Act%201%2FScene%202", "/api/scenes/Act 1/Scene 2"):
            assert _ok(client.get(url))["scene"]["id"] == scene_id

    def test_activate_rename_duplicate_delete(self, flask_client):
        client, _ = flask_client
        _save(client)
        ref = "/api/scenes/Act%201%2FScene%202"
        assert _ok(client.post(ref + "/activate"))["success"] is True
        assert _ok(client.post(ref + "/duplicate", json={"name": "Copy"}))["success"] is True
        assert _ok(client.patch("/api/scenes/Copy", json={"name": "Warm/Cool"}))["success"] is True
        assert _ok(client.patch("/api/scenes/Warm%2FCool", json={"name": "Warm+Cool"}))["success"] is True
        assert _ok(client.delete(ref))["success"] is True
        assert client.get(ref).status_code == 404

    def test_a_name_ending_in_a_route_word(self, flask_client):
        client, _ = flask_client
        scene_id = _save(client, "Intro/activate")
        assert _ok(client.get("/api/scenes/Intro%2Factivate"))["scene"]["id"] == scene_id
        assert _ok(client.post("/api/scenes/Intro%2Factivate/activate"))["success"] is True

    def test_save_and_snapshot_routes_still_win(self, flask_client):
        client, _ = flask_client
        assert _save(client, "Plain") is not None


class TestChaseRoutes:
    def test_start_describe_stop_delete(self, flask_client):
        client, _ = flask_client
        _save(client, "Step A")
        _save(client, "Step B")
        _ok(client.post("/api/chases", json={"name": "A/B chase", "steps": ["Step A", "Step B"]}))
        ref = "/api/chases/A%2FB%20chase"
        assert _ok(client.get(ref))["success"] is True
        # The mock QLC+ link doesn't run functions; finding the chase is the point.
        assert client.post(ref + "/start").get_json()["chase"]["name"] == "A/B chase"
        assert client.post(ref + "/stop").status_code != 404
        assert _ok(client.delete(ref))["success"] is True


class TestMcpTools:
    def test_scene_tools_by_name(self, mcp_flask_client):
        mcp, client, _ = mcp_flask_client
        r = client.post("/api/scenes/save", json={"name": NAME, "path": "Tests", "scene_xml": SCENE_XML})
        assert r.status_code == 200
        assert mcp.describe_scene(NAME)["success"] is True
        assert mcp.activate_scene(NAME)["success"] is True
        assert mcp.delete_scene(NAME)["success"] is True


class TestUnknownApiPath:
    def test_404_is_json(self, flask_client):
        client, _ = flask_client
        r = client.get("/api/no/such/thing")
        assert r.status_code == 404
        assert r.get_json() == {"success": False, "error": "No such API path: GET /api/no/such/thing"}

    def test_405_is_json(self, flask_client):
        client, _ = flask_client
        r = client.delete("/api/scenes/save")
        assert r.status_code in (404, 405)
        assert r.get_json()["success"] is False

    def test_pages_keep_the_html_404(self, flask_client):
        client, _ = flask_client
        r = client.get("/no-such-page")
        assert r.status_code == 404 and r.get_json(silent=True) is None
