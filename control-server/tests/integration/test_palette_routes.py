"""#145 through the routes: palettes captured from the output, cue stack
cues that use them, and the acceptance case: change "Warm wash" once and
every cue using it plays the new colour on its next GO.

The test workspace has a dimmer on channel 1 and an RGB fixture on 2-4."""
import asyncio

import pytest


def _ok(response, status=200):
    assert response.status_code == status, response.get_data(as_text=True)[:400]
    return response.get_json()


class _Handle:
    def __init__(self, coro):
        self.coro = coro

    def cancel(self):
        return True


@pytest.fixture
def rig(flask_client, monkeypatch):
    client, recorded = flask_client
    import app as app_module
    handles = []
    live = {}

    async def fetch(max_ch):
        return dict(live)

    monkeypatch.setattr(app_module, "_qlc_submit", lambda coro: handles.append(_Handle(coro)) or handles[-1])
    monkeypatch.setattr(app_module, "_fetch_channel_values", fetch)
    monkeypatch.setattr(app_module, "CUE_STACK_FRAME_S", 0.001)
    monkeypatch.setattr(app_module, "_stack_task", None)
    monkeypatch.setattr(app_module, "_stack_rt", {
        "stack_id": None, "index": None, "cue_id": None, "run": 0,
        "fade": None, "following": False, "levels": {}, "overridden": set(), "blackout": False})
    output = {1: 0, 2: 0, 3: 0, 4: 0}
    monkeypatch.setattr(app_module, "get_current_channel_values", lambda max_ch=None: dict(output))
    yield client, recorded, handles, output
    for h in handles:
        h.coro.close()


def _run_last(handles):
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(handles.pop().coro)
    finally:
        loop.close()


def _last_levels(recorded):
    out = {}
    for cmd in recorded:
        if cmd.startswith("CH|"):
            _, ch, val = cmd.split("|")
            out[int(ch)] = int(val)
    return out


def test_capture_kinds_from_the_output(rig):
    client, _, _, output = rig
    output.update({1: 200, 2: 255, 3: 120, 4: 10})
    color = _ok(client.post("/api/palettes", json={"name": "Warm wash", "kind": "color"}))["palette"]
    assert color["values"] == {"2": 255, "3": 120, "4": 10} and color["kind_label"] == "Colour"
    intensity = _ok(client.post("/api/palettes", json={"name": "Half", "kind": "intensity", "fixtures": [1]}))
    assert intensity["palette"]["values"] == {"1": 200}
    assert client.post("/api/palettes", json={"name": "warm WASH", "kind": "color"}).status_code == 409
    assert client.post("/api/palettes", json={"name": "Nope", "kind": "gobo"}).status_code == 400


def test_change_once_every_cue_follows(rig):
    client, recorded, handles, _ = rig
    warm = _ok(client.post("/api/palettes", json={"name": "Warm wash", "kind": "color",
                                                   "values": {"2": 255, "3": 140, "4": 40}}))["palette"]
    _ok(client.post("/api/palettes", json={"name": "Full", "kind": "intensity", "values": {"1": 255}}))
    stack = _ok(client.post("/api/cue_stacks", json={"name": "Act 1", "cues": [
        {"number": 1, "palette": "Warm wash", "fade": 0},
        {"number": 2, "palettes": ["warm wash", "Full"], "fade": 0},
    ]}))["cue_stack"]
    # Names are stored as ids, so a rename doesn't break the cues.
    assert stack["cues"][0]["look"] == {"palettes": [str(warm["id"])]}
    assert stack["cues"][1]["look_label"] == "Palette: Warm wash + Full"
    used = _ok(client.get(f"/api/palettes/{warm['id']}"))["palette"]["used_by"]
    assert [u["cue"] for u in used] == [1, 2]

    _ok(client.post(f"/api/cue_stacks/{stack['id']}/go"))
    _run_last(handles)
    assert _last_levels(recorded) == {2: 255, 3: 140, 4: 40}

    # Change the palette once (and rename it): the next GO plays the new colour.
    _ok(client.patch(f"/api/palettes/{warm['id']}", json={"name": "Amber wash", "values": {"2": 255, "3": 90, "4": 0}}))
    recorded.clear()
    _ok(client.post(f"/api/cue_stacks/{stack['id']}/go"))
    _run_last(handles)
    assert _last_levels(recorded) == {1: 255, 2: 255, 3: 90, 4: 0}
    assert _ok(client.get(f"/api/cue_stacks/{stack['id']}"))["cue_stack"]["cues"][0]["look_label"] == "Palette: Amber wash"


def test_record_apply_and_delete(rig):
    client, recorded, _, output = rig
    p = _ok(client.post("/api/palettes", json={"name": "Blue back", "kind": "color", "values": {"4": 255}}))["palette"]
    output.update({2: 1, 3: 2, 4: 3})
    rec = _ok(client.post(f"/api/palettes/{p['id']}/record"))["palette"]
    assert rec["values"] == {"2": 1, "3": 2, "4": 3}                 # its kind's channels, re-captured
    applied = _ok(client.post("/api/palettes/blue back/apply"))
    assert applied["channels"] == 3 and _last_levels(recorded) == {2: 1, 3: 2, 4: 3}

    _ok(client.post("/api/cue_stacks", json={"name": "S", "cues": [{"number": 1, "palette": "Blue back"}]}))
    refused = _ok(client.delete(f"/api/palettes/{p['id']}"), status=409)
    assert refused["used_by"][0]["stack"] == "S"
    _ok(client.delete(f"/api/palettes/{p['id']}?force=1"))
    stack = _ok(client.get("/api/cue_stacks/S"))["cue_stack"]
    assert stack["cues"][0]["look_label"].startswith("Missing palette")
    assert client.get(f"/api/palettes/{p['id']}").status_code == 404
