"""Names with "/" are refused when saved.

Groups, cue lists, cue stacks, effects and palettes are addressed by name in
their URLs (/api/groups/<name>, ...). A "/" decodes back into a path
separator before Flask routes the request, even when the MCP server sends it
as %2F, so an item named "Front/Back" could be created but never reached.
"""
import pytest


def _bad(resp):
    assert resp.status_code == 400, resp.get_json()
    assert '"/"' in resp.get_json()["error"]


@pytest.mark.parametrize("path,body", [
    ("/api/groups", {"name": "Front/Back", "fixtures": [1]}),
    ("/api/cue_lists", {"name": "Act 1/2", "cues": [{"at_ms": 0, "action": "blackout"}]}),
    ("/api/cue_stacks", {"name": "Act 1/2", "cues": []}),
    ("/api/effects", {"name": "Wave/fast", "type": "dimmer_wave", "fixtures": [1]}),
    ("/api/palettes", {"name": "Warm/cool", "kind": "intensity", "values": {"1": 128}}),
])
def test_create_refuses_slash(flask_client, path, body):
    client, _ = flask_client
    _bad(client.post(path, json=body))


def test_renames_refuse_slash(flask_client):
    client, _ = flask_client

    assert client.post("/api/groups", json={"name": "front", "fixtures": [1]}).status_code == 200
    _bad(client.patch("/api/groups/front", json={"name": "front/back"}))

    cl = client.post("/api/cue_lists", json={
        "name": "Show", "cues": [{"at_ms": 0, "action": "blackout"}]}).get_json()["cue_list"]
    _bad(client.patch(f"/api/cue_lists/{cl['id']}", json={"name": "Show/2"}))

    st = client.post("/api/cue_stacks", json={"name": "Stack", "cues": []}).get_json()["cue_stack"]
    _bad(client.patch(f"/api/cue_stacks/{st['id']}", json={"name": "Stack/2"}))

    fx = client.post("/api/effects", json={
        "name": "Wave", "type": "dimmer_wave", "fixtures": [1]}).get_json()["effect"]
    _bad(client.patch(f"/api/effects/{fx['id']}", json={"name": "Wave/2"}))

    pal = client.post("/api/palettes", json={
        "name": "Half", "kind": "intensity", "values": {"1": 128}}).get_json()["palette"]
    _bad(client.patch(f"/api/palettes/{pal['id']}", json={"name": "Half/2"}))

    # Names without "/" still save, and a PATCH that doesn't rename is fine.
    assert client.patch(f"/api/palettes/{pal['id']}", json={"note": "ok"}).status_code == 200
    assert client.patch("/api/groups/front", json={"name": "front-wash"}).status_code == 200
