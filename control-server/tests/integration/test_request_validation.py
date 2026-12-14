"""Malformed request bodies get a 400 that says what's wrong, not a 500.

- A JSON body that doesn't parse, or isn't an object, is refused for every
  core /api/ route before the handler runs (app._require_json_object).
- Text fields of the wrong type are refused by the routes that read them
  (app._text_field).
- /api/scenes/save only takes a QLC+ <Function Type="Scene"> element; anything
  else would be appended to the workspace's Engine as it is.
"""
import json

import pytest


def _error(response, status=400):
    assert response.status_code == status, response.get_data(as_text=True)[:300]
    body = response.get_json()
    assert body["success"] is False and body["error"]
    return body["error"]


SAMPLE_ROUTES = [
    ("POST", "/api/blackout"),
    ("POST", "/api/action"),
    ("POST", "/api/batch"),
    ("POST", "/api/groups"),
    ("POST", "/api/cue_lists"),
    ("POST", "/api/snapshots"),
    ("POST", "/api/scenes/save"),
    ("POST", "/api/scenes/snapshot"),
    ("POST", "/api/stage_layout"),
    ("POST", "/api/osc/settings"),
    ("PATCH", "/api/scenes/1"),
    ("PUT", "/api/scenes/1/levels"),
]

BAD_BODIES = {
    "invalid JSON": ("{not json", "not valid JSON"),
    "an array": ("[1, 2]", "must be a JSON object"),
    "a string": ('"blackout"', "must be a JSON object"),
    "null": ("null", "must be a JSON object"),
}


@pytest.mark.parametrize("kind", sorted(BAD_BODIES))
@pytest.mark.parametrize("method,path", SAMPLE_ROUTES)
def test_a_body_that_is_not_a_json_object_is_refused(flask_client, method, path, kind):
    client, recorded = flask_client
    raw, message = BAD_BODIES[kind]
    r = client.open(path, method=method, data=raw, content_type="application/json")
    assert message in _error(r)
    assert recorded == []                  # nothing reached QLC+


def test_an_empty_json_body_still_reaches_the_route(flask_client):
    client, _ = flask_client
    r = client.post("/api/groups", data="", content_type="application/json")
    assert _error(r) == "name is required"


def test_a_body_over_the_app_limit_is_left_to_the_route(flask_client):
    """Routes that take a large JSON body (a song as base64) raise the limit
    before reading it, so the check must not read it first (that would be a
    413 from the app-wide 1 MB limit)."""
    client, _ = flask_client
    big = json.dumps(["x" * (1024 * 1024 + 10)])
    r = client.post("/api/cue_lists/999/audio/attach", data=big, content_type="application/json")
    assert r.status_code == 404, r.get_data(as_text=True)[:200]


@pytest.mark.parametrize("raw,expected", [
    (b"", None),
    (b"  \n", None),
    (b"{}", None),
    (b'{"a": 1}', None),
    (b"{", "The request body is not valid JSON"),
    (b"[]", "The request body must be a JSON object"),
    (b"3", "The request body must be a JSON object"),
])
def test_json_body_error(raw, expected):
    import app as app_module
    assert app_module._json_body_error(raw) == expected


@pytest.mark.parametrize("method,path,body,field", [
    ("POST", "/api/scenes/save", {"name": 5, "scene_xml": "<Function Type='Scene'/>"}, "name"),
    ("POST", "/api/scenes/save", {"name": "A", "path": 5, "snapshot": True}, "path"),
    ("POST", "/api/scenes/save", {"name": "A", "scene_xml": 5}, "scene_xml"),
    ("POST", "/api/scenes/snapshot", {"name": ["A"]}, "name"),
    ("POST", "/api/scenes/snapshot", {"name": "A", "path": 5}, "path"),
    ("PATCH", "/api/scenes/1", {"name": 5}, "name"),
    ("PATCH", "/api/scenes/1", {"path": {"a": 1}}, "path"),
    ("POST", "/api/scenes/1/duplicate", {"name": 5}, "name"),
    ("POST", "/api/groups", {"name": 5, "fixtures": [1]}, "name"),
    ("POST", "/api/groups", {"name": "Front", "fixtures": [1], "description": 5}, "description"),
    ("POST", "/api/cue_lists", {"name": 5, "cues": [{"at": "0:00", "action": "blackout"}]}, "name"),
    ("POST", "/api/cue_lists", {"name": "A", "description": 5,
                                "cues": [{"at": "0:00", "action": "blackout"}]}, "description"),
])
def test_text_fields_of_the_wrong_type_are_refused(flask_client, method, path, body, field):
    client, _ = flask_client
    r = client.open(path, method=method, json=body)
    assert _error(r) == f"{field} must be a string"


@pytest.mark.parametrize("field,value", [
    ("name", 5), ("name", ["A"]), ("description", 5), ("description", {"a": 1}),
    ("audio_file", 5), ("audio_file", True),
])
def test_cue_list_patch_text_fields_of_the_wrong_type_are_refused(flask_client, field, value):
    client, _ = flask_client
    made = client.post("/api/cue_lists", json={"name": "Patch me", "cues": [{"at": "0:00", "action": "blackout"}]})
    cl_id = made.get_json()["cue_list"]["id"]
    assert _error(client.patch(f"/api/cue_lists/{cl_id}", json={field: value})) == f"{field} must be a string"
    # Nothing was changed by the refused edit.
    after = client.get(f"/api/cue_lists/{cl_id}").get_json()["cue_list"]
    assert after["name"] == "Patch me" and not after.get("audio_file")


def test_cue_list_patch_still_takes_strings_and_null(flask_client):
    client, _ = flask_client
    made = client.post("/api/cue_lists", json={"name": "Patch ok", "cues": [{"at": "0:00", "action": "blackout"}]})
    cl_id = made.get_json()["cue_list"]["id"]
    r = client.patch(f"/api/cue_lists/{cl_id}", json={"name": " Renamed ", "description": None, "audio_file": None})
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    assert r.get_json()["cue_list"]["name"] == "Renamed"


def test_workspace_names_of_the_wrong_type_are_refused(flask_client, monkeypatch):
    import app as app_module
    monkeypatch.setattr(app_module, "IS_LOCAL", True)
    client, _ = flask_client
    assert _error(client.post("/api/workspaces", json={"name": 5})) == "name must be a string"
    assert _error(client.post("/api/workspaces", json={"name": "a", "copy_from": 5})) == "copy_from must be a string"


@pytest.mark.parametrize("path", ["/api/scenes/save", "/api/scenes/snapshot", "/api/groups/All/template"])
def test_a_form_post_gets_a_400_not_a_500(flask_client, path):
    client, _ = flask_client
    r = client.post(path, data={"name": "x"})
    assert r.status_code == 400, r.get_data(as_text=True)[:300]


# --- /api/scenes/save takes only a scene -------------------------------------

SCENE = ('<Function Type="Scene" Name="x" Path="Tests"><Speed FadeIn="0" FadeOut="0" Duration="0"/>'
         '<FixtureVal ID="1">0,200</FixtureVal></Function>')


@pytest.mark.parametrize("xml,fragment", [
    ("<Fixture><ID>9</ID></Fixture>", "not <Fixture>"),
    ('<Function Type="Chaser" Name="x"><Step Number="0">1</Step></Function>', 'not Type="Chaser"'),
    ("<Function Name='x'/>", 'not Type=""'),
    ("<Function Type='Scene'", "not valid XML"),
    ("just words", "not valid XML"),
    ('<Workspace xmlns="http://www.qlcplus.org/Workspace"><Engine/></Workspace>', "not <Workspace>"),
])
def test_scene_save_refuses_anything_but_a_scene(flask_client, xml, fragment):
    import app as app_module
    client, _ = flask_client
    before = app_module.WORKSPACE_PATH.read_bytes()
    r = client.post("/api/scenes/save", json={"name": "Bad", "scene_xml": xml})
    assert fragment in _error(r)
    assert app_module.WORKSPACE_PATH.read_bytes() == before


@pytest.mark.parametrize("xml", [
    SCENE,
    '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE Function>\n' + SCENE,
    SCENE.replace("<Function ", '<Function xmlns="http://www.qlcplus.org/Workspace" ', 1),
])
def test_scene_save_still_takes_a_scene(flask_client, xml):
    import app as app_module
    client, _ = flask_client
    r = client.post("/api/scenes/save", json={"name": "Good", "scene_xml": xml})
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    assert any(s["name"] == "Good" for s in app_module.get_workspace_scenes())
