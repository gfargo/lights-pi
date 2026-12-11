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


def test_color_cycle_from_colours_and_palettes(rig):
    client, recorded, submitted, app_module = rig
    made = _ok(client.post("/api/effects", json={
        "name": "Sea", "type": "color_cycle", "fixtures": [2], "hold": 0,
        "colors": ["#0030ff", "#00a0a0", "#00ff40"], "speed": {"mode": "time", "seconds": 0.5}}))["effect"]
    assert made["type_label"] == "Colour cycle" and made["speed"]["seconds"] == 0.5
    started = _ok(client.post("/api/effects/sea/start"))["started"]
    assert started["channels"] == 3
    assert app_module._fx_running[made["id"]]["steps"] == 3
    recorded.clear()
    _run_frames(submitted[0], seconds=0.3)
    writes = _writes(recorded)
    assert set(writes) == {2, 3, 4} and writes[2] == [0] * len(writes[2])   # red stays off: blues and greens
    assert len(set(writes[3])) > 3                                           # green moves through the loop
    _ok(client.post("/api/effects/stop"))

    # Colours from palettes: stored as ids, so renaming a palette keeps the effect.
    blue = _ok(client.post("/api/palettes", json={"name": "Blue", "kind": "color",
                                                  "values": {"2": 0, "3": 40, "4": 255}}))["palette"]
    _ok(client.post("/api/palettes", json={"name": "Green", "kind": "color", "values": {"2": 0, "3": 255, "4": 60}}))
    _ok(client.post("/api/palettes", json={"name": "Teal", "kind": "color", "values": {"2": 0, "3": 160, "4": 160}}))
    assert "Palette not found" in _ok(client.post("/api/effects", json={
        "name": "Bad", "type": "color_cycle", "palettes": ["Blue", "Nope"]}), status=400)["error"]
    pal = _ok(client.post("/api/effects", json={"name": "Palette sea", "type": "color_cycle", "fixtures": [2],
                                                 "palettes": ["blue", "Teal", "Green"]}))["effect"]
    assert pal["palettes"] == [str(blue["id"]), str(blue["id"] + 2), str(blue["id"] + 1)]
    _ok(client.patch(f"/api/palettes/{blue['id']}", json={"name": "Deep blue"}))
    # Started from a cue list action, as a timeline would.
    assert app_module.execute_lighting_action({"action": "start_effect",
                                               "parameters": {"effect": "Palette sea"}})["success"]
    run = app_module._fx_running[pal["id"]]
    assert run["plan"][0]["cycle"] == [(0, 40, 255), (0, 160, 160), (0, 255, 60)]
    app_module.execute_lighting_action({"action": "stop_effect", "parameters": {}})

    # And from a cue stack cue.
    stack = _ok(client.post("/api/cue_stacks", json={"name": "Cyc", "cues": [
        {"number": 1, "look": {"values": {"1": 255}}, "effects_start": ["Palette sea"]}]}))["cue_stack"]
    _ok(client.post(f"/api/cue_stacks/{stack['id']}/go"))
    assert list(app_module._fx_running) == [pal["id"]]

    # A palette cycle with fewer than two usable colours can't start.
    _ok(client.post("/api/palettes", json={"name": "Dim", "kind": "intensity", "values": {"1": 200}}))
    _ok(client.post("/api/effects", json={"name": "Thin", "type": "color_cycle", "fixtures": [2],
                                           "palettes": ["Deep blue", "Dim"]}))
    assert "two colour palettes" in _ok(client.post("/api/effects/thin/start"), status=400)["error"]


def test_color_cycle_random_mode_keeps_its_seed_until_reshuffled(rig):
    client, _, _, app_module = rig
    made = _ok(client.post("/api/effects", json={
        "name": "Drift", "type": "color_cycle", "mode": "random", "fixtures": [2],
        "colors": ["#0030ff", "#00a0a0", "#00ff40"], "speed": {"mode": "time", "seconds": 60}}))["effect"]
    seed = made["seed"]
    assert isinstance(seed, int) and seed > 0
    saved = _ok(client.patch("/api/effects/drift", json={"hold": 0.4}))["effect"]
    assert saved["seed"] == seed                                 # a save doesn't reshuffle
    _ok(client.post("/api/effects/drift/start"))
    fixture = app_module._fx_running[made["id"]]["plan"][0]
    assert fixture["id"] == 2 and 0.8 <= fixture["pace"] <= 1.2 and len(fixture["cycle"]) == 3
    before = (fixture["cycle"], fixture["pace"])
    _ok(client.post("/api/effects/drift/start"))                 # a restart: same loop
    again = app_module._fx_running[made["id"]]["plan"][0]
    assert (again["cycle"], again["pace"]) == before
    new = _ok(client.patch("/api/effects/drift", json={"reshuffle": True}))["effect"]
    assert new["seed"] != seed and new["running"]


def test_audio_speed_follows_the_mic_beat_clock(rig, monkeypatch):
    """With the mic's beat clock running, an audio-speed effect counts its
    cycles from the beat it started on, so its pulses land on the beats."""
    import time

    import beat_clock
    client, _, submitted, app_module = rig
    _ok(client.post("/api/effects", json={"name": "Pulse", "type": "dimmer_pulse", "fixtures": [1], "beats": 2,
                                           "speed": {"mode": "audio", "bpm": 60}}))
    snap = (time.monotonic() - 3.3, 0.0, 0.5, 0.0)        # 120 BPM, beat 0 was 3.3 s ago
    monkeypatch.setattr(app_module._audio_engine, "beat_snapshot", lambda: (snap, 0.5))
    monkeypatch.setattr(app_module, "FX_BEAT_LEAD_S", 0.0)
    seen = []
    real_frame = app_module.effects.frame

    def frame(effect, plan, base, cycles):
        seen.append((time.monotonic(), cycles))
        return real_frame(effect, plan, base, cycles)
    monkeypatch.setattr(app_module.effects, "frame", frame)
    _ok(client.post("/api/effects/pulse/start"))
    _run_frames(submitted[0], seconds=0.1)
    assert len(seen) >= 3
    anchor = int(beat_clock.position_at(snap, seen[0][0]))
    for t, cycles in seen:
        assert cycles * 2 == pytest.approx(beat_clock.position_at(snap, t) - anchor, abs=0.01)
    _ok(client.post("/api/effects/stop"))


def test_tap_sets_the_phase(rig, monkeypatch):
    """Taps give the phase too: the last tap is a beat."""
    import time

    import beat_clock
    client, _, _, app_module = rig
    monkeypatch.setattr(app_module, "_fx_taps", [])
    monkeypatch.setattr(app_module, "_fx_tap_clock", beat_clock.BeatClock(min_bpm=10, max_bpm=300))
    t0 = time.monotonic()       # effects keep time on a monotonic clock, not the time of day
    for k in range(4):
        with monkeypatch.context() as m:
            m.setattr(app_module, "_fx_clock", lambda k=k: t0 + 0.6 * k + (0.02 if k == 2 else 0.0))
            last = _ok(client.post("/api/effects/tap"))
    assert last["tap_bpm"] == 100
    snap = app_module._fx_tap_clock.snapshot()
    pos = beat_clock.position_at(snap, t0 + 1.8 + 0.6 * 3)
    assert abs(pos - round(pos)) < 1e-6


def test_list_colors_for_swatch_pickers(rig):
    """?colors=1 gives each effect a "swatch": the colours it runs through,
    a palette step as the palette's colour on the rig."""
    client, _recorded, _submitted, _app = rig
    _ok(client.post("/api/palettes", json={"name": "Blue", "kind": "color", "values": {"2": 0, "3": 40, "4": 255}}))
    _ok(client.post("/api/palettes", json={"name": "Green", "kind": "color", "values": {"2": 0, "3": 255, "4": 60}}))
    _ok(client.post("/api/effects", json={"name": "Fade", "type": "two_color", "colors": ["#FF3000", "#0040ff"]}))
    _ok(client.post("/api/effects", json={"name": "Pals", "type": "color_cycle", "palettes": ["Blue", "Green"]}))
    _ok(client.post("/api/effects", json={"name": "Wave", "type": "dimmer_wave"}))
    by_name = {e["name"]: e for e in _ok(client.get("/api/effects?colors=1"))["effects"]}
    assert by_name["Fade"]["swatch"] == ["#ff3000", "#0040ff"]
    assert by_name["Pals"]["swatch"] == ["#0028ff", "#00ff3c"]
    assert by_name["Wave"]["swatch"] == []


def test_preview_stops_an_effect_a_stop_before_the_palette_would_have(rig):
    # SW Review 7: effect on, stop it, palette a few ms later. Preview on the
    # rig used to apply only the palette, so the effect kept running over it.
    client, recorded, _, app_module = rig
    _ok(client.post("/api/effects", json={"name": "Party", "type": "rainbow", "fixtures": [2]}))
    _ok(client.post("/api/palettes", json={"name": "Playful", "kind": "look",
                                            "values": {"2": 10, "3": 20, "4": 30}}))
    cl_id = _ok(client.post("/api/cue_lists", json={"name": "Frog", "cues": [
        {"at_ms": 1000, "action": "start_effect", "parameters": {"effect": "Party"}},
        {"at_ms": 2000, "action": "stop_effect", "parameters": {"effect": "Party"}},
        {"at_ms": 2005, "action": "apply_palette", "parameters": {"palette": "Playful", "fade_ms": 2000}},
    ]}))["cue_list"]["id"]

    _ok(client.post(f"/api/cue_lists/{cl_id}/preview", json={"at_ms": 1500}))
    assert list(app_module._fx_running) == [1]

    recorded.clear()
    body = _ok(client.post(f"/api/cue_lists/{cl_id}/preview", json={"at_ms": 2500}))
    assert body["applied"]["action"] == "apply_palette"
    assert app_module._fx_running == {}
    writes = _writes(recorded)
    assert writes[2][-1] == 10 and writes[3][-1] == 20 and writes[4][-1] == 30   # snapped, not faded


def test_preview_backwards_stops_an_effect_started_later(rig):
    client, _, _, app_module = rig
    _ok(client.post("/api/effects", json={"name": "Party", "type": "rainbow", "fixtures": [2]}))
    cl_id = _ok(client.post("/api/cue_lists", json={"name": "Back", "cues": [
        {"at_ms": 0, "action": "blackout"},
        {"at_ms": 5000, "action": "start_effect", "parameters": {"effect": "Party"}},
    ]}))["cue_list"]["id"]
    _ok(client.post(f"/api/cue_lists/{cl_id}/preview", json={"at_ms": 6000}))
    assert list(app_module._fx_running) == [1]
    _ok(client.post(f"/api/cue_lists/{cl_id}/preview", json={"at_ms": 1000}))
    assert app_module._fx_running == {}


def test_stopping_an_effect_leaves_a_running_palette_fade_its_channels(rig):
    # The stop's restore used to count as a hand on the fader, so the fade
    # let go and the lights kept the effect's colours.
    client, recorded, _, app_module = rig
    _ok(client.post("/api/effects", json={"name": "Party", "type": "rainbow", "fixtures": [2], "start": True}))
    assert set(app_module._fx_base) == {2, 3, 4}
    fade = {"run": 1, "overridden": set(), "fading": True, "target": {2, 3, 4}}
    app_module._look_state = fade
    try:
        recorded.clear()
        _ok(client.post("/api/effects/stop"))
        assert app_module._fx_running == {}
        assert not ({2, 3, 4} & set(_writes(recorded)))      # no restore over the fade
        assert fade["overridden"] == set()                    # the fade still owns them
    finally:
        app_module._look_state = {"run": 0, "overridden": set(), "fading": False}


def test_start_with_a_fade_crossfades_from_the_look(rig):
    client, recorded, submitted, app_module = rig
    _ok(client.post("/api/effects", json={"name": "Rainbow", "type": "rainbow", "fixtures": [2],
                                           "speed": {"bpm": 240}, "beats": 1}))
    assert client.post("/api/effects/Rainbow/start", json={"fade": "soon"}).status_code == 400
    _ok(client.post("/api/effects/Rainbow/start", json={"fade": "30s"}))
    assert app_module._fx_running[1]["fade_ms"] == 30000
    _run_frames(submitted[0])
    # A few frames into a 30 s fade the lights still show the look underneath.
    writes = _writes(recorded)
    base = app_module._fx_base
    assert writes and all(abs(vals[-1] - base.get(ch, 0)) <= 2 for ch, vals in writes.items())
    # A restart while it runs doesn't fade again.
    _ok(client.post("/api/effects/Rainbow/start", json={"fade_ms": 5000}))
    assert app_module._fx_running[1]["fade_ms"] == 0
