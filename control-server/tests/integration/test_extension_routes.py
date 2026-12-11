"""/api/extensions and /api/extensions/<name>/settings (docs/EXTENSIONS.md).

The suite runs with LIGHTS_EXTENSIONS=off (tests/conftest.py), which is also
what an install with no extensions looks like from the page.
"""
import extensions as ext
from flask import Flask


def test_manifest_with_no_extensions(flask_client):
    client, _ = flask_client
    body = client.get("/api/extensions").get_json()
    assert body["extensions"] == [] and body["panels"] == [] and body["flags"] == {}
    assert body["api_version"] == ext.API_VERSION


def test_no_extension_routes_without_extensions(flask_client):
    import app as app_module

    assert not [r.rule for r in app_module.app.url_map.iter_rules() if r.rule.startswith("/api/ext/")]


def test_settings_unknown_extension_is_404(flask_client):
    client, _ = flask_client
    assert client.get("/api/extensions/nope/settings").status_code == 404
    assert client.put("/api/extensions/nope/settings", json={"a": 1}).status_code == 404


class _EP:
    name = "hello"
    dist = None

    @staticmethod
    def load():
        def register(ctx):
            ctx.add_setting("greeting", label="Greeting", default="Hello")
            ctx.add_setting("loud", label="Loud", type="bool", default=False)
            ctx.add_setting("level", label="Level", type="number", default=1)
        return register


def test_settings_round_trip(flask_client, monkeypatch, tmp_path):
    import app as app_module

    registry = ext.load_all(Flask("scratch"), ext.Core(data_dir=tmp_path), {}, entry_points=[_EP()])
    monkeypatch.setattr(app_module, "EXTENSIONS", registry)
    client, _ = flask_client

    body = client.get("/api/extensions/hello/settings").get_json()
    assert body["values"] == {"greeting": "Hello", "loud": False, "level": 1}
    assert [s["key"] for s in body["settings"]] == ["greeting", "loud", "level"]

    r = client.put("/api/extensions/hello/settings", json={"loud": True})
    assert r.status_code == 200 and r.get_json()["values"] == {"greeting": "Hello", "loud": True, "level": 1}
    assert (tmp_path / "hello.settings.json").exists()

    r = client.put("/api/extensions/hello/settings", json={"loud": "very"})
    assert r.status_code == 400 and "loud" in r.get_json()["error"]
    assert client.get("/api/extensions/hello/settings").get_json()["values"]["loud"] is True

    r = client.put("/api/extensions/hello/settings", data='{"level": ' + "9" * 400 + "}",
                   content_type="application/json")
    assert r.status_code == 400 and "level" in r.get_json()["error"]

    r = client.put("/api/extensions/hello/settings", data="not json", content_type="text/plain")
    assert r.status_code == 400

    manifest = client.get("/api/extensions").get_json()
    assert manifest["extensions"][0]["name"] == "hello"


def test_call_core_methods_and_status(flask_client, tmp_path):
    """ctx.call_core as app.py wires it, from a fake extension."""
    import app as app_module

    seen = {}

    class Fake:
        name = "caller"
        dist = None

        @staticmethod
        def load():
            return lambda ctx: seen.update(ctx=ctx)

    core = ext.Core(data_dir=tmp_path, call_core=app_module.EXTENSIONS.core.call_core)
    ext.load_all(Flask("scratch"), core, {}, entry_points=[Fake()])
    call = seen["ctx"].call_core

    put = call("PUT", "/api/chat/tools", {"preset": "builder"})
    assert put["status_code"] == 200 and call("GET", "/api/chat/tools")["preset"] == "builder"
    assert call("PUT", "/api/chat/tools", {"preset": "nope"})["status_code"] == 400
    assert call("GET", "/api/scenes")["status_code"] == 200
    assert call("DELETE", "/api/groups/nope")["status_code"] == 404
    assert call("GET", "/no/such/route") == {"status_code": 404}      # not JSON
    assert call("TRACE", "/api/scenes")["status_code"] == 405
    assert call("GET", "/api/conversations/search") == []             # a list stays a list


def test_chat_tools_calls_keep_their_shape(flask_client):
    import app as app_module

    assert "status_code" not in app_module._call_self("GET", "/api/scenes")
