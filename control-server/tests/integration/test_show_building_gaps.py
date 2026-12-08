"""Gaps found building a show over MCP: text that was silently cut short,
no bulk palette create, and generate_scene always lighting the rig."""
import pytest

SCENE_XML = (
    '<Function ID="0" Type="Scene" Name="gen" Path="Tests">'
    '<FixtureVal ID="1">0,200</FixtureVal>'
    '<FixtureVal ID="2">0,10,1,20,2,30</FixtureVal>'
    "</Function>"
)


def _ok(response, status=200):
    assert response.status_code == status, response.get_data(as_text=True)[:400]
    return response.get_json()


class TestTextLimits:
    def test_snapshot_name_and_note(self, flask_client):
        client, _ = flask_client
        r = client.post("/api/snapshots", json={"name": "Show", "note": "x" * 1001})
        assert r.status_code == 400 and "1000" in r.get_json()["error"]
        r = client.post("/api/snapshots", json={"name": "n" * 61})
        assert r.status_code == 400 and "60" in r.get_json()["error"]
        note = "Before Shadow World. Cue 104 uses the pulse stand-in.\nRevisit after #222 ships." * 3
        snap = _ok(client.post("/api/snapshots", json={"name": "Before Shadow World", "note": note}))["snapshot"]
        listed = _ok(client.get("/api/snapshots"))["snapshots"]
        assert snap["file"] in [s["file"] for s in listed]
        assert next(s for s in listed if s["file"] == snap["file"])["note"] == note.strip()

    def test_cue_stack_description_and_cue_text(self, flask_client):
        client, _ = flask_client
        long_desc = "d" * 1000
        stack = _ok(client.post("/api/cue_stacks", json={"name": "Shadow World", "description": long_desc}))
        assert stack["cue_stack"]["description"] == long_desc
        sid = stack["cue_stack"]["id"]
        r = client.patch(f"/api/cue_stacks/{sid}", json={"description": "d" * 1001})
        assert r.status_code == 400 and "1000" in r.get_json()["error"]
        r = client.post("/api/cue_stacks", json={"name": "n" * 81})
        assert r.status_code == 400 and "80" in r.get_json()["error"]
        r = client.patch(f"/api/cue_stacks/{sid}", json={"cues": [
            {"number": 1, "label": "l" * 201, "look": {"values": {"1": 1}}}]})
        assert r.status_code == 400 and "label is longer than 200" in r.get_json()["error"]

    def test_palette_name_and_note(self, flask_client):
        client, _ = flask_client
        r = client.post("/api/palettes", json={"name": "p" * 61, "values": {"1": 255}})
        assert r.status_code == 400 and "60" in r.get_json()["error"]
        r = client.post("/api/palettes", json={"name": "Blue", "values": {"1": 255}, "note": "n" * 1001})
        assert r.status_code == 400 and "1000" in r.get_json()["error"]


class TestBatchPalettes:
    def test_all_or_none(self, mcp_flask_client):
        mcp, _, recorded = mcp_flask_client
        recorded.clear()
        made = mcp.create_palettes([
            {"name": f"Look {i}", "values": {"2": i, "3": 255 - i}, "note": f"scene {i}"} for i in range(42)
        ])
        assert made["success"] and made["created"] == 42
        assert not [c for c in recorded if c.startswith("CH|")]          # nothing sent to the rig
        names = {p["name"] for p in mcp.list_palettes()["palettes"]}
        assert {"Look 0", "Look 41"} <= names

        bad = mcp.create_palettes([
            {"name": "Fresh", "values": {"2": 1}},
            {"name": "Look 3", "values": {"2": 1}},              # taken
            {"name": "Twice", "values": {"2": 1}},
            {"name": "twice", "values": {"2": 1}},               # repeated in the batch
            {"name": "No values"},
            "not an object",
        ])
        assert not bad["success"] and bad["created"] == 0
        assert [e["index"] for e in bad["errors"]] == [1, 3, 4, 5]
        assert "Fresh" not in {p["name"] for p in mcp.list_palettes()["palettes"]}

    def test_limits(self, flask_client):
        client, _ = flask_client
        assert client.post("/api/palettes/batch", json={"palettes": []}).status_code == 400
        r = client.post("/api/palettes/batch", json={"palettes": [{"name": f"p{i}", "values": {"1": 1}}
                                                                  for i in range(201)]})
        assert r.status_code == 400 and "200" in r.get_json()["error"]


class TestGenerateWithoutApplying:
    @pytest.fixture
    def ai(self, monkeypatch):
        """Script the scene generator; returns the inventories it was given."""
        import app as app_module
        asked = []

        def fake_generate(description, style, fixtures, timeout=60):
            asked.append(fixtures)
            return {"success": True, "scene_xml": SCENE_XML, "provider": "anthropic", "model": "m",
                    "provider_meta": None}

        monkeypatch.setattr(app_module, "IS_LOCAL", True)
        monkeypatch.setattr(app_module, "_generate_scene_xml", fake_generate)
        return asked

    def test_apply_false_leaves_the_rig_alone(self, mcp_flask_client, ai):
        mcp, _, recorded = mcp_flask_client
        recorded.clear()
        r = mcp.generate_scene("warm sunset", apply=False)
        assert r["success"] and r["applied"] is False
        assert "FixtureVal" in r["scene_xml"]
        assert r["values"] == {"1": 200, "2": 10, "3": 20, "4": 30}
        assert not [c for c in recorded if c.startswith("CH|")]
        # The levels go straight into a palette.
        assert mcp.create_palettes([{"name": "Sunset", "values": r["values"]}])["success"]

    def test_groups_return_a_scene_each(self, mcp_flask_client, ai):
        mcp, _, recorded = mcp_flask_client
        assert mcp.create_group("All Lights", [1, 2])["success"]
        assert mcp.create_group("Work Light", [2])["success"]
        recorded.clear()
        r = mcp.generate_scene("cold moon", groups=["All Lights", "Work Light"], apply=False)
        assert r["success"] and [s["group"] for s in r["scenes"]] == ["All Lights", "Work Light"]
        assert not [c for c in recorded if c.startswith("CH|")]
        # Each group's generator saw, and its scene sets, only that group's fixtures.
        assert [[f["id"] for f in inv["fixtures"]] for inv in ai] == [[1, 2], [2]]
        assert 'FixtureVal ID="1"' not in r["scenes"][1]["scene_xml"]

    def test_default_still_applies(self, mcp_flask_client, ai):
        mcp, _, recorded = mcp_flask_client
        recorded.clear()
        r = mcp.generate_scene("warm sunset")
        assert r["success"] and r["scene_xml"]
        assert [c for c in recorded if c.startswith("CH|")]
