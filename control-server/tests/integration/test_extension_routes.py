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
        return register


def test_settings_round_trip(flask_client, monkeypatch, tmp_path):
    import app as app_module

    registry = ext.load_all(Flask("scratch"), ext.Core(data_dir=tmp_path), {}, entry_points=[_EP()])
    monkeypatch.setattr(app_module, "EXTENSIONS", registry)
    client, _ = flask_client

    body = client.get("/api/extensions/hello/settings").get_json()
    assert body["values"] == {"greeting": "Hello", "loud": False}
    assert [s["key"] for s in body["settings"]] == ["greeting", "loud"]

    r = client.put("/api/extensions/hello/settings", json={"loud": True})
    assert r.status_code == 200 and r.get_json()["values"] == {"greeting": "Hello", "loud": True}
    assert (tmp_path / "hello.settings.json").exists()

    r = client.put("/api/extensions/hello/settings", json={"loud": "very"})
    assert r.status_code == 400 and "loud" in r.get_json()["error"]
    assert client.get("/api/extensions/hello/settings").get_json()["values"]["loud"] is True

    r = client.put("/api/extensions/hello/settings", data="not json", content_type="text/plain")
    assert r.status_code == 400

    manifest = client.get("/api/extensions").get_json()
    assert manifest["extensions"][0]["name"] == "hello"
