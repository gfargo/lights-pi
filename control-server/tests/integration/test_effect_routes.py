"""#146 through the routes: saving effects, running them on top of the
look, two at once, stopping back to the look, blackout, and the cue
triggers. The test workspace has a dimmer on channel 1 (fixture 1) and an
RGB fixture on channels 2-4 (fixture 2)."""
import asyncio

import pytest


def _ok(response, status=200):
    assert response.status_code == status, response.get_data(as_text=True)[:400]
    return response.get_json()


@pytest.fixture
def rig(flask_client, monkeypatch):
    client, recorded = flask_client
    import app as app_module
    submitted = []
    output = {1: 180, 2: 200, 3: 100, 4: 0}

    class _H:
        def __init__(self, coro):
            self.coro = coro

        def done(self):
            return False

        def cancel(self):
            return True

    monkeypatch.setattr(app_module, "_qlc_submit", lambda coro: submitted.append(_H(coro)) or submitted[-1])
    monkeypatch.setattr(app_module, "get_current_channel_values", lambda max_ch=None: dict(output))
    monkeypatch.setattr(app_module, "_fx_running", {})
    monkeypatch.setattr(app_module, "_fx_base", {})
    monkeypatch.setattr(app_module, "_fx_task", None)
    monkeypatch.setattr(app_module, "EFFECTS_FRAME_S", 0.005)
    yield client, recorded, submitted, app_module
    for h in submitted:
        h.coro.close()


def _run_frames(handle, seconds=0.08):
    """Run the effects runner for a moment and return what it wrote."""
    async def go():
        try:
            await asyncio.wait_for(handle.coro, timeout=seconds)
        except TimeoutError:
            pass
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(go())
    finally:
        loop.close()


def _writes(recorded):
    out = {}
    for cmd in recorded:
        if cmd.startswith("CH|"):
            _, ch, val = cmd.split("|")
            out.setdefault(int(ch), []).append(int(val))
    return out


def test_create_start_two_at_once_and_stop_back_to_the_look(rig):
    client, recorded, submitted, app_module = rig
    _ok(client.post("/api/effects", json={"name": "Dim wave", "type": "dimmer_wave", "fixtures": [1],
                                           "speed": {"bpm": 240}, "beats": 1}))
    _ok(client.post("/api/effects", json={"name": "Rainbow", "type": "rainbow", "fixtures": [2],
                                           "speed": {"bpm": 240}, "beats": 1}))
    assert client.post("/api/effects", json={"name": "dim WAVE"}).status_code == 409

    started = _ok(client.post("/api/effects/dim-wave/start"))["started"]
    assert started["channels"] == 1
    _ok(client.post("/api/effects/Rainbow/start"))
    assert len(submitted) == 1                                   # one runner for every effect
    assert sorted(r["name"] for r in _ok(client.get("/api/effects"))["running"]) == ["Dim wave", "Rainbow"]

    recorded.clear()
    _run_frames(submitted[0])
    writes = _writes(recorded)
    assert len(set(writes[1])) > 2 and max(writes[1]) <= 180     # the dimmer moves, never above the look
    assert set(writes) >= {1, 2, 3, 4}                           # both effects ran at once

    recorded.clear()
    stopped = _ok(client.post("/api/effects/dim-wave/stop"))["stopped"]
    assert stopped == ["Dim wave"]
    assert _writes(recorded) == {1: [180]}                       # back to the look underneath
    assert [r["name"] for r in _ok(client.get("/api/effects"))["running"]] == ["Rainbow"]
    _ok(client.post("/api/effects/stop"))
    assert app_module._fx_running == {} and app_module._fx_base == {}


def test_look_changes_underneath_and_blackout_stops_everything(rig):
    client, recorded, submitted, app_module = rig
    _ok(client.post("/api/effects", json={"name": "W", "type": "dimmer_wave", "fixtures": [1], "start": True}))
    app_module.set_channel_values([(1, 90)])                     # a scene changes the look underneath
    assert app_module._fx_base[1] == 90
    recorded.clear()
    _ok(client.post("/api/blackout", json={}))
    assert app_module._fx_running == {}
    assert _writes(recorded).get(1) == [0]                       # blackout wins; no restore


def test_errors(rig):
    client, *_ = rig
    assert client.post("/api/effects/nope/start").status_code == 404
    _ok(client.post("/api/effects", json={"name": "Colour on a dimmer", "type": "rainbow", "fixtures": [1]}))
    assert "RGB" in _ok(client.post("/api/effects/colour-on-a-dimmer/start"), status=400)["error"]
    assert client.post("/api/effects", json={"name": "X", "type": "laser"}).status_code == 400


def test_cue_list_action_and_cue_stack_triggers(rig):
    client, _, _, app_module = rig
    _ok(client.post("/api/effects", json={"name": "Wave", "type": "dimmer_wave", "fixtures": [1]}))
    _ok(client.post("/api/effects", json={"name": "Colours", "type": "rainbow", "fixtures": [2]}))
    assert app_module.execute_lighting_action({"action": "start_effect", "parameters": {"effect": "Wave"}})["success"]
    assert list(app_module._fx_running) == [1]
    app_module.execute_lighting_action({"action": "stop_effect", "parameters": {}})
    assert app_module._fx_running == {}

    stack = _ok(client.post("/api/cue_stacks", json={"name": "FX", "cues": [
        {"number": 1, "look": {"values": {"1": 255}}, "effects_start": ["Wave", "Colours"]},
        {"number": 2, "look": {"values": {"1": 100}}, "effects_stop": ["wave"]},
        {"number": 3, "look": {"values": {"1": 0}}, "effects_stop": "all"},
    ]}))["cue_stack"]
    assert stack["cues"][0]["effects_start"] == ["Wave", "Colours"]
    _ok(client.post(f"/api/cue_stacks/{stack['id']}/go"))
    assert sorted(app_module._fx_running) == [1, 2]
    _ok(client.post(f"/api/cue_stacks/{stack['id']}/go"))
    assert sorted(app_module._fx_running) == [2]
    _ok(client.post(f"/api/cue_stacks/{stack['id']}/go"))
    assert app_module._fx_running == {}


def test_osc_midi_and_tap(rig):
    client, _, _, app_module = rig
    _ok(client.post("/api/effects", json={"name": "Pulse", "type": "dimmer_pulse", "fixtures": [1],
                                           "speed": {"mode": "tap", "bpm": 60}}))
    actions = app_module._OscActions()
    actions.effect_start("pulse")
    assert list(app_module._fx_running) == [1]
    actions.effect_stop(None)
    app_module._midi_effect_toggle("1")
    assert list(app_module._fx_running) == [1]
    app_module._midi_effect_toggle("Pulse")
    assert app_module._fx_running == {}
    for _ in range(3):
        last = _ok(client.post("/api/effects/tap"))
    assert last["taps"] == 3 and last["tap_bpm"] is not None
