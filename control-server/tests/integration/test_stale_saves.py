"""Editors send back the cues version they loaded (#416). A save from a stale
base gets a 409 with the current copy instead of silently replacing cues
someone else saved meanwhile (another device, chat, the MCP server). Without
a base the save overwrites, as before (MCP, chat and scripts don't send one)."""
import pytest

CUES_A = [{"at": "0:00", "action": "blackout"}, {"at": "0:10", "action": "blackout"}]
CUES_B = [{"at": "0:00", "action": "blackout"}, {"at": "0:20", "action": "blackout"}]
CUES_C = [{"at": "0:00", "action": "blackout"}, {"at": "0:30", "action": "blackout"}]


def _ok(r, status=200):
    assert r.status_code == status, r.get_data(as_text=True)[:300]
    return r.get_json()


@pytest.fixture
def timeline(flask_client):
    client, _ = flask_client
    cl = _ok(client.post("/api/cue_lists", json={"name": "Stale TL", "cues": CUES_A}))["cue_list"]
    return client, cl["id"]


def _times(client, cl_id):
    return [c["at_ms"] for c in _ok(client.get(f"/api/cue_lists/{cl_id}"))["cue_list"]["cues"]]


def test_a_cue_list_carries_its_cues_version(timeline):
    client, cl_id = timeline
    got = _ok(client.get(f"/api/cue_lists/{cl_id}"))["cue_list"]
    assert isinstance(got["cues_version"], str) and got["cues_version"]


def test_a_save_from_the_current_version_goes_through_and_returns_the_new_one(timeline):
    client, cl_id = timeline
    v1 = _ok(client.get(f"/api/cue_lists/{cl_id}"))["cue_list"]["cues_version"]
    saved = _ok(client.patch(f"/api/cue_lists/{cl_id}", json={"cues": CUES_B, "base_cues_version": v1}))["cue_list"]
    assert saved["cues_version"] != v1
    assert _times(client, cl_id) == [0, 20_000]


def test_a_save_from_a_stale_version_is_refused_with_the_current_copy(timeline):
    client, cl_id = timeline
    v1 = _ok(client.get(f"/api/cue_lists/{cl_id}"))["cue_list"]["cues_version"]
    _ok(client.patch(f"/api/cue_lists/{cl_id}", json={"cues": CUES_B}))          # another device, no base
    r = client.patch(f"/api/cue_lists/{cl_id}", json={"cues": CUES_C, "base_cues_version": v1, "name": "Not this"})
    body = _ok(r, 409)
    assert body["stale"] is True and body["success"] is False
    assert [c["at_ms"] for c in body["cue_list"]["cues"]] == [0, 20_000]
    assert _times(client, cl_id) == [0, 20_000]                                  # nothing changed
    assert _ok(client.get(f"/api/cue_lists/{cl_id}"))["cue_list"]["name"] == "Stale TL"
    # Saving over it on purpose: send the current version.
    _ok(client.patch(f"/api/cue_lists/{cl_id}", json={"cues": CUES_C, "base_cues_version": body["cue_list"]["cues_version"]}))
    assert _times(client, cl_id) == [0, 30_000]


def test_changes_besides_the_cues_are_not_a_conflict(timeline):
    client, cl_id = timeline
    v1 = _ok(client.get(f"/api/cue_lists/{cl_id}"))["cue_list"]["cues_version"]
    _ok(client.patch(f"/api/cue_lists/{cl_id}", json={"name": "Renamed", "audio_offset_ms": 1500}))
    _ok(client.patch(f"/api/cue_lists/{cl_id}", json={"cues": CUES_B, "base_cues_version": v1}))
    assert _times(client, cl_id) == [0, 20_000]


def test_a_base_that_is_not_a_string_is_a_400(timeline):
    client, cl_id = timeline
    r = client.patch(f"/api/cue_lists/{cl_id}", json={"cues": CUES_B, "base_cues_version": 5})
    assert r.status_code == 400 and "base_cues_version" in r.get_json()["error"]


def test_cue_stacks_get_the_same_guard(flask_client):
    client, _ = flask_client
    _ok(client.post("/api/cue_lists", json={"name": "Stack TL", "cues": CUES_A}))
    stack = _ok(client.post("/api/cue_stacks", json={"name": "Stale Stack", "cues": [{"number": 1, "cue_list": "Stack TL"}]}))["cue_stack"]
    sid, v1 = stack["id"], stack["cues_version"]
    assert v1
    mine = [{"number": 1, "cue_list": "Stack TL", "label": "mine"}]
    theirs = [{"number": 1, "cue_list": "Stack TL", "label": "theirs"}]
    _ok(client.patch(f"/api/cue_stacks/{sid}", json={"cues": theirs}))
    body = _ok(client.patch(f"/api/cue_stacks/{sid}", json={"cues": mine, "base_cues_version": v1}), 409)
    assert body["stale"] is True and body["cue_stack"]["cues"][0]["label"] == "theirs"
    saved = _ok(client.patch(f"/api/cue_stacks/{sid}", json={"cues": mine, "base_cues_version": body["cue_stack"]["cues_version"]}))
    assert saved["cue_stack"]["cues"][0]["label"] == "mine"
