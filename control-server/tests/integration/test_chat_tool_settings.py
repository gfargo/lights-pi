"""Chat tools setting routes (#201): GET/PUT /api/chat/tools, what the
agent is actually given, password mode and the legacy names."""
import chat_tools
import pytest

PASSWORD = "show-night"


def _ok(r):
    body = r.get_json()
    assert r.status_code == 200, body
    return body


@pytest.fixture
def client(flask_client):
    return flask_client[0]


class TestRoutes:
    def test_default_is_operator(self, client):
        view = _ok(client.get("/api/chat/tools"))
        assert view["preset"] == "operator" and view["preset_label"] == "Operator"
        assert view["count"] == len(chat_tools.operator_tools())
        assert view["total"] == len(chat_tools.TOOLS)
        assert [s["key"] for s in view["sections"]][0] == "discovery"

    def test_save_builder_persists(self, client):
        import app as app_module
        view = _ok(client.put("/api/chat/tools", json={"preset": "builder"}))
        assert view["count"] == view["total"]
        assert '"builder"' in app_module.CHAT_TOOLS_FILE.read_text()
        assert _ok(client.get("/api/chat/tools"))["preset"] == "builder"

    def test_custom(self, client):
        view = _ok(client.put("/api/chat/tools", json={
            "preset": "custom", "tools": {"create_effect": True, "blackout": False}}))
        tools = {t["name"]: t for s in view["sections"] for t in s["tools"]}
        assert tools["create_effect"]["enabled"] and not tools["blackout"]["enabled"]

    def test_bad_input(self, client):
        assert client.put("/api/chat/tools", json={"preset": "all"}).status_code == 400
        assert client.put("/api/chat/tools", json={"preset": "custom", "tools": ["x"]}).status_code == 400
        r = client.put("/api/chat/tools", json={"preset": "custom", "tools": {"rm_rf": True}})
        assert r.status_code == 400 and "rm_rf" in r.get_json()["error"]

    def test_corrupt_file_reads_as_operator(self, client):
        import app as app_module
        app_module.CHAT_TOOLS_FILE.write_text("{not json")
        assert _ok(client.get("/api/chat/tools"))["preset"] == "operator"


class TestWhatTheAgentGets:
    def test_follows_the_saved_setting(self, client):
        import app as app_module
        names = {t["name"] for t in app_module._build_chat_tools()}
        assert "create_effect" not in names and "start_effect" in names
        _ok(client.put("/api/chat/tools", json={"preset": "builder"}))
        names = {t["name"] for t in app_module._build_chat_tools()}
        assert {"create_effect", "update_effect", "describe_effect", "reshuffle_effect", "tap_tempo"} <= names

    def test_aliases_only_for_conversations_that_used_them(self, client):
        import app as app_module
        assert not {"save_palette", "update_scene_from_rig"} & {t["name"] for t in app_module._build_chat_tools()}
        history = [{"role": "assistant", "content": [
            {"type": "tool_use", "id": "1", "name": "save_palette", "input": {}}]}]
        # create_palette is off under Operator, so its old name is too.
        assert "save_palette" not in {t["name"] for t in app_module._build_chat_tools(history=history)}
        names = {t["name"] for t in app_module._build_chat_tools({"preset": "builder"}, history=history)}
        assert "save_palette" in names and "update_scene_from_rig" not in names

    def test_alias_still_works(self, client):
        import app as app_module
        history = [{"role": "assistant", "content": [
            {"type": "tool_use", "id": "1", "name": "save_palette", "input": {}}]}]
        tools = {t["name"]: t for t in app_module._build_chat_tools({"preset": "builder"}, history=history)}
        result = tools["save_palette"]["handler"]({"name": "Warm", "kind": "look"})
        assert result.get("success") is True
        assert any(p["name"] == "Warm" for p in _ok(client.get("/api/palettes"))["palettes"])

    def test_catalog_tool_runs_in_process(self, client):
        """A tool new to Chat in #201, running its MCP code over _call_self."""
        import app as app_module
        tools = {t["name"]: t for t in app_module._build_chat_tools({"preset": "builder"})}
        made = tools["create_effect"]["handler"]({"name": "Drift", "type": "color_cycle",
                                                  "colors": ["#ff0000", "#0000ff"], "ignored": 1})
        assert made.get("success") is True, made
        described = tools["describe_effect"]["handler"]({"effect": "Drift"})
        assert described["effect"]["type"] == "color_cycle"

    def test_password_mode_wins(self, patched_app, monkeypatch, client):
        import app as app_module
        monkeypatch.setattr(app_module, "LIGHTS_PASSWORD", PASSWORD)
        everything = {"preset": "custom", "tools": dict.fromkeys(chat_tools.TOOLS, True)}
        for settings in ({"preset": "builder"}, everything):
            names = {t["name"] for t in app_module._build_chat_tools(settings)}
            assert not names & chat_tools.PASSWORD_BLOCKED
        view = app_module._chat_tool_settings_view({"preset": "builder"})
        assert view["password_mode"] is True
        assert view["count"] == len(chat_tools.TOOLS) - len(chat_tools.PASSWORD_BLOCKED)
