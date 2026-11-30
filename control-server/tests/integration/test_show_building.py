"""Building a show between scenes: scene crossfades, saving and updating
scenes from the rig, cue list fades with palette and effect cues, and blind
editing. The test workspace has a dimmer on channel 1 (fixture 1) and an
RGB fixture on channels 2-4 (fixture 2)."""
import asyncio

import pytest

SCENE = ('<Function ID="0" Type="Scene" Name="placeholder" Path="Tests">'
         '<Speed FadeIn="{fade}" FadeOut="0" Duration="0"/>'
         '<FixtureVal ID="1">0,200</FixtureVal><FixtureVal ID="2">0,10,1,20,2,30</FixtureVal></Function>')


def _ok(response, status=200):
    assert response.status_code == status, response.get_data(as_text=True)[:400]
    return response.get_json()


class _H:
    def __init__(self, coro):
        self.coro = coro

    def cancel(self):
        return True

    def done(self):
        return False


@pytest.fixture
def rig(flask_client, monkeypatch):
    client, recorded = flask_client
    import app as app_module
    handles = []
    live = {1: 0, 2: 0, 3: 0, 4: 0}

    async def fetch(max_ch):
        return dict(live)

    monkeypatch.setattr(app_module, "_qlc_submit", lambda coro: handles.append(_H(coro)) or handles[-1])
    monkeypatch.setattr(app_module, "_fetch_channel_values", fetch)
    monkeypatch.setattr(app_module, "get_current_channel_values", lambda max_ch=None: dict(live))
    monkeypatch.setattr(app_module, "LOOK_FADE_FRAME_S", 0.002)
    monkeypatch.setattr(app_module, "_look_state", {"run": 0, "overridden": set(), "fading": False})
    monkeypatch.setattr(app_module, "_look_task", None)
    yield client, recorded, handles, live, app_module
    for h in handles:
        h.coro.close()


def _run(handle):
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(handle.coro)
    finally:
        loop.close()


def _seen(recorded, ch):
    return [int(c.split("|")[2]) for c in recorded if c.startswith(f"CH|{ch}|")]


def _save_scene(client, name, fade=0):
    return _ok(client.post("/api/scenes/save", json={"name": name, "path": "Tests", "scene_xml": SCENE.format(fade=fade)}))


class TestSceneFades:
    def test_the_scenes_own_fade_in_is_used(self, rig):
        client, recorded, handles, _, _ = rig
        _save_scene(client, "Slow warm", fade=60)
        sid = next(s for s in _ok(client.get("/api/scenes"))["scenes"] if s["name"] == "Slow warm")
        assert sid["fade_ms"] == 60
        recorded.clear()
        out = _ok(client.post(f"/api/scenes/{sid['id']}/activate"))
        assert "Fading" in out["output"] and len(handles) == 1
        _run(handles.pop())
        ch1 = _seen(recorded, 1)
        assert ch1[-1] == 200 and len(ch1) > 2 and ch1 == sorted(ch1)      # stepped up, not snapped

    def test_a_chosen_fade_and_a_snap(self, rig):
        client, recorded, handles, _, _ = rig
        _save_scene(client, "Warm", fade=5000)
        sid = next(s["id"] for s in _ok(client.get("/api/scenes"))["scenes"] if s["name"] == "Warm")
        recorded.clear()
        _ok(client.post(f"/api/scenes/{sid}/activate", json={"fade_ms": 0}))
        assert handles == [] and _seen(recorded, 1) == [200]                 # snap overrides the scene's 5 s
        _ok(client.post(f"/api/scenes/{sid}/activate", json={"fade": "0.05s"}))
        assert len(handles) == 1
        assert client.post(f"/api/scenes/{sid}/activate", json={"fade_ms": "soon"}).status_code == 400

    def test_a_hand_on_a_fader_and_blackout_win(self, rig):
        client, recorded, handles, _, app_module = rig
        _save_scene(client, "Warm")
        sid = next(s["id"] for s in _ok(client.get("/api/scenes"))["scenes"] if s["name"] == "Warm")
        _ok(client.post(f"/api/scenes/{sid}/activate", json={"fade_ms": 50}))
        app_module.set_channel_values([(2, 99)])                            # someone moves channel 2
        assert 2 in app_module._look_state["overridden"]
        recorded.clear()
        _run(handles.pop())
        assert _seen(recorded, 2) == [] and _seen(recorded, 1)[-1] == 200
        _ok(client.post(f"/api/scenes/{sid}/activate", json={"fade_ms": 50}))
        state = app_module._look_state
        _ok(client.post("/api/blackout", json={}))
        assert app_module._look_state is not state                           # the fade is cancelled

    def test_set_fade_and_update_from_the_rig(self, rig):
        client, _, _, live, app_module = rig
        _save_scene(client, "Warm")
        sid = next(s["id"] for s in _ok(client.get("/api/scenes"))["scenes"] if s["name"] == "Warm")
        assert _ok(client.patch(f"/api/scenes/{sid}", json={"fade_ms": 2500}))["scene"]["fade_ms"] == 2500
        live.update({1: 50, 2: 1, 3: 2, 4: 3})
        assert _ok(client.post(f"/api/scenes/{sid}/record"))["fixtures"] == 2
        scene = app_module._find_scene_element(sid)
        assert dict(app_module.scene_to_channel_values(scene)) == {1: 50, 2: 1, 3: 2, 4: 3}
        assert client.post("/api/scenes/999/record").status_code == 404


class TestCueListCues:
    def test_scene_fade_palette_and_effect_cues(self, rig):
        client, _, _, _, _ = rig
        _save_scene(client, "Warm")
        _ok(client.post("/api/palettes", json={"name": "Blue", "kind": "color", "values": {"4": 255}}))
        _ok(client.post("/api/effects", json={"name": "Wave", "type": "dimmer_wave", "fixtures": [1]}))
        cl = _ok(client.post("/api/cue_lists", json={"name": "Show", "cues": [
            {"at": "0:00", "scene": "Warm", "fade": "2s"},
            {"at": "0:05", "palette": "Blue", "fade": 500},
            {"at": "0:06", "action": "start_effect", "parameters": {"effect": "Wave"}},
            {"at": "0:09", "action": "stop_effect", "parameters": {}},
        ]}))
        cues = (cl.get("cue_list") or cl)["cues"]
        assert cues[0]["parameters"] == {"scene": "Warm", "fade_ms": 2000}
        assert cues[1]["action"] == "apply_palette" and cues[1]["parameters"]["fade_ms"] == 500
        bad = client.post("/api/cue_lists", json={"name": "Bad", "cues": [{"at": "0:00", "palette": "Nope"}]})
        assert bad.status_code == 400

    def test_cue_actions_fire(self, rig):
        client, recorded, handles, _, app_module = rig
        _save_scene(client, "Warm")
        _ok(client.post("/api/palettes", json={"name": "Blue", "kind": "color", "values": {"4": 255}}))
        recorded.clear()
        assert app_module.execute_lighting_action({"action": "apply_palette", "parameters": {"palette": "blue"}})["success"]
        assert _seen(recorded, 4) == [255]
        app_module.execute_lighting_action({"action": "apply_palette", "parameters": {"palette": "Blue", "fade_ms": 40}})
        app_module.execute_lighting_action({"action": "activate_scene", "parameters": {"scene": "Warm", "fade": "1s"}})
        assert len(handles) == 2
        assert not app_module.execute_lighting_action({"action": "apply_palette", "parameters": {"palette": "x"}})["success"]


class TestBlind:
    def test_save_record_and_show_blind_levels(self, rig):
        client, recorded, _, live, app_module = rig
        blind = {"1": 77, "2": 5, "3": 6, "4": 7}
        saved = _ok(client.post("/api/scenes/snapshot", json={"name": "Blind look", "values": blind}))
        scene = app_module._find_scene_element(saved["scene"]["id"])
        assert dict(app_module.scene_to_channel_values(scene)) == {1: 77, 2: 5, 3: 6, 4: 7}
        assert live == {1: 0, 2: 0, 3: 0, 4: 0}                              # the rig never changed

        stack = _ok(client.post("/api/cue_stacks", json={"name": "S", "cues": []}))["cue_stack"]
        cue = _ok(client.post(f"/api/cue_stacks/{stack['id']}/record", json={"values": blind}))["cue"]
        assert cue["look"]["values"] == blind
        assert client.post(f"/api/cue_stacks/{stack['id']}/record", json={"values": {"0": 1}}).status_code == 400

        recorded.clear()
        _ok(client.post("/api/channel_values", json={"values": blind}))
        assert _seen(recorded, 1) == [77]
        assert client.post("/api/channel_values", json={}).status_code == 400
