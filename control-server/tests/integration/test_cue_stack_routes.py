"""Cue stacks (#140) through the real routes: storage, GO / Back / jump,
fades written to QLC+, follows, record, release and blackout.

The test workspace has a dimmer on channel 1 and an RGB fixture on 2-4.
Fade tasks that would run on the QLC+ loop are captured and run here on a
private event loop, so each test sees exactly the frames written.
"""
import asyncio

import pytest

SCENE_XML = (
    '<Function ID="0" Type="Scene" Name="placeholder" Path="Tests">'
    '<Speed FadeIn="0" FadeOut="0" Duration="0"/>'
    '<FixtureVal ID="1">0,200</FixtureVal>'
    '<FixtureVal ID="2">0,10,1,20,2,30</FixtureVal>'
    "</Function>"
)


def _ok(response, status=200):
    assert response.status_code == status, response.get_data(as_text=True)[:400]
    return response.get_json()


class _Handle:
    def __init__(self, coro):
        self.coro = coro
        self.cancelled = False

    def cancel(self):
        self.cancelled = True
        return True


@pytest.fixture
def rig(flask_client, monkeypatch):
    """(client, recorded CH commands, captured fade handles, live levels)."""
    client, recorded = flask_client
    import app as app_module

    handles: list[_Handle] = []
    live: dict = {}

    def submit(coro):
        handle = _Handle(coro)
        handles.append(handle)
        return handle

    async def fetch(max_ch):
        return dict(live)

    monkeypatch.setattr(app_module, "_qlc_submit", submit)
    monkeypatch.setattr(app_module, "_fetch_channel_values", fetch)
    monkeypatch.setattr(app_module, "CUE_STACK_FRAME_S", 0.005)
    monkeypatch.setattr(app_module, "_stack_task", None)
    monkeypatch.setattr(app_module, "_stack_rt", {
        "stack_id": None, "index": None, "cue_id": None, "run": 0,
        "fade": None, "following": False, "levels": {}, "overridden": set(), "blackout": False,
    })
    yield client, recorded, handles, live
    # Fades a test never ran would warn "coroutine ... was never awaited";
    # close() is a no-op for ones that already finished.
    for handle in handles:
        handle.coro.close()


def _run(handle):
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(handle.coro)
    finally:
        loop.close()


def _levels(recorded):
    """Last value written per channel."""
    out = {}
    for cmd in recorded:
        if cmd.startswith("CH|"):
            _, ch, val = cmd.split("|")
            out[int(ch)] = int(val)
    return out


def _values_seen(recorded, channel):
    return [int(c.split("|")[2]) for c in recorded if c.startswith(f"CH|{channel}|")]


def _make(client, cues, name="Act 1"):
    return _ok(client.post("/api/cue_stacks", json={"name": name, "cues": cues}))["cue_stack"]


LOOKS = [
    {"number": 1, "label": "Preset", "look": {"values": {"1": 100, "2": 0}}, "fade_ms": 0},
    {"number": 2, "label": "Warm", "look": {"values": {"1": 255, "2": 200}}, "fade_ms": 60},
    {"number": 3, "label": "Out", "look": {"values": {"1": 0, "2": 0}}, "fade": "0s"},
]


class TestStorage:
    def test_create_list_describe_patch_delete(self, rig):
        client, *_ = rig
        stack = _make(client, LOOKS)
        assert [c["number_text"] for c in stack["cues"]] == ["1", "2", "3"]
        assert stack["cues"][0]["look_label"] == "Recorded look (2 channels)"

        listed = _ok(client.get("/api/cue_stacks"))
        assert listed["cue_stacks"][0]["cue_count"] == 3 and "cues" not in listed["cue_stacks"][0]

        cues = stack["cues"]
        cues[1]["number"] = 2.5
        patched = _ok(client.patch(f"/api/cue_stacks/{stack['id']}", json={"name": "Act One", "cues": cues}))
        assert patched["cue_stack"]["name"] == "Act One"
        assert [c["number"] for c in patched["cue_stack"]["cues"]] == [1, 2.5, 3]
        assert _ok(client.get("/api/cue_stacks/act one"))["cue_stack"]["id"] == stack["id"]

        _ok(client.delete(f"/api/cue_stacks/{stack['id']}"))
        assert client.get(f"/api/cue_stacks/{stack['id']}").status_code == 404

    def test_list_colors_for_swatch_pickers(self, rig):
        client, *_ = rig
        _make(client, LOOKS)
        plain = _ok(client.get("/api/cue_stacks"))["cue_stacks"][0]
        assert "colors" not in plain                               # opt-in: GO paths don't pay for it
        colors = _ok(client.get("/api/cue_stacks?colors=1"))["cue_stacks"][0]["colors"]
        assert len(colors) == 3                                    # one per cue, in cue order
        assert colors[0] == "#646464"                              # Preset: the dimmer at 100, RGB dark
        assert colors[1] == "#ffffff"                              # Warm: dimmer full ties red 200; first wins
        assert colors[2] is None                                   # Out: dark

    def test_validation(self, rig):
        client, *_ = rig
        assert client.post("/api/cue_stacks", json={"cues": []}).status_code == 400          # no name
        bad = _ok(client.post("/api/cue_stacks", json={"name": "X", "cues": [{"number": 1}]}), status=400)
        assert bad["cue_errors"][0]["index"] == 0
        _make(client, [], name="Dup")
        assert client.post("/api/cue_stacks", json={"name": "dup"}).status_code == 409

    def test_scene_look_is_resolved_at_go(self, rig):
        client, recorded, handles, _ = rig
        _ok(client.post("/api/scenes/save", json={"name": "Stack Warm", "path": "Tests", "scene_xml": SCENE_XML}))
        stack = _make(client, [{"number": 1, "scene": "Stack Warm", "fade_ms": 0}])
        assert stack["cues"][0]["look_label"] == "Scene: Stack Warm"
        _ok(client.post(f"/api/cue_stacks/{stack['id']}/go"))
        _run(handles[-1])
        assert _levels(recorded) == {1: 200, 2: 10, 3: 20, 4: 30}


class TestTransport:
    def test_go_fades_to_each_cue_and_reports_position(self, rig):
        client, recorded, handles, live = rig
        stack = _make(client, LOOKS)
        sid = stack["id"]

        state = _ok(client.post(f"/api/cue_stacks/{sid}/go"))["state"]
        assert state["current"]["number"] == 1 and state["next"]["number"] == 2
        _run(handles[-1])
        assert _levels(recorded) == {1: 100, 2: 0}

        live.update({1: 100, 2: 0})
        recorded.clear()
        _ok(client.post(f"/api/cue_stacks/{sid}/go"))
        _run(handles[-1])
        steps = _values_seen(recorded, 1)
        assert steps[-1] == 255 and len(steps) > 2          # faded, not snapped
        assert steps == sorted(steps)                        # only ever going up
        assert _ok(client.get("/api/cue_stacks/active"))["current"]["label"] == "Warm"

    def test_back_jump_and_the_ends(self, rig):
        client, _, handles, _ = rig
        sid = _make(client, LOOKS)["id"]
        assert client.post(f"/api/cue_stacks/{sid}/back").status_code == 409   # nothing to go back to
        for _ in range(3):
            _ok(client.post(f"/api/cue_stacks/{sid}/go"))
        end = _ok(client.post(f"/api/cue_stacks/{sid}/go"), status=409)
        assert "last cue" in end["error"] and end["state"]["current"]["number"] == 3

        back = _ok(client.post(f"/api/cue_stacks/{sid}/back"))["state"]
        assert back["current"]["number"] == 2
        jump = _ok(client.post(f"/api/cue_stacks/{sid}/go", json={"cue": 1}))["state"]
        assert jump["current"]["number"] == 1 and jump["next"]["number"] == 2
        assert client.post(f"/api/cue_stacks/{sid}/go", json={"cue": 9}).status_code == 404

    def test_a_new_go_cancels_the_running_fade(self, rig):
        client, _, handles, _ = rig
        sid = _make(client, LOOKS)["id"]
        _ok(client.post(f"/api/cue_stacks/{sid}/go"))
        first = handles[-1]
        _ok(client.post(f"/api/cue_stacks/{sid}/go"))
        assert first.cancelled and not handles[-1].cancelled
        first.coro.close()

    def test_position_follows_the_cue_through_renumbering(self, rig):
        client, _, _, _ = rig
        stack = _make(client, LOOKS)
        _ok(client.post(f"/api/cue_stacks/{stack['id']}/go"))
        _ok(client.post(f"/api/cue_stacks/{stack['id']}/go"))            # on "Warm" (2)
        cues = stack["cues"]
        cues[1]["number"] = 10                                           # Warm moves to the end
        state = _ok(client.patch(f"/api/cue_stacks/{stack['id']}", json={"cues": cues}))["state"]
        assert state["current"]["label"] == "Warm" and state["next"] is None

    def test_follow_goes_on_by_itself(self, rig):
        client, recorded, handles, _ = rig
        cues = [dict(LOOKS[0], follow_ms=0), LOOKS[1], LOOKS[2]]
        sid = _make(client, cues)["id"]
        _ok(client.post(f"/api/cue_stacks/{sid}/go"))
        _run(handles[-1])
        assert len(handles) == 2                                         # cue 2 started on its own
        assert _ok(client.get("/api/cue_stacks/active"))["current"]["number"] == 2

    def test_a_cue_with_no_look_is_refused(self, rig):
        client, *_ = rig
        sid = _make(client, [{"number": 1, "scene": "Nope"}])["id"]
        err = _ok(client.post(f"/api/cue_stacks/{sid}/go"), status=400)
        assert "Missing scene" in err["error"]

    def test_release_and_blackout_stop_the_fade(self, rig):
        client, _, handles, _ = rig
        sid = _make(client, LOOKS)["id"]
        _ok(client.post(f"/api/cue_stacks/{sid}/go"))
        _ok(client.post("/api/blackout", json={}))
        assert handles[-1].cancelled
        handles[-1].coro.close()

        _ok(client.post(f"/api/cue_stacks/{sid}/go"))
        released = _ok(client.post(f"/api/cue_stacks/{sid}/release"))["state"]
        assert handles[-1].cancelled and released["active"] is False
        handles[-1].coro.close()

    def test_hand_moved_channels_leave_the_fade(self, rig):
        client, recorded, handles, _ = rig
        import app as app_module
        sid = _make(client, [{"number": 1, "look": {"values": {"1": 255, "2": 255}}, "fade_ms": 50}])["id"]
        _ok(client.post(f"/api/cue_stacks/{sid}/go"))
        app_module._stack_rt["fade"] = {"cue_id": "x"}                 # as if mid-fade
        app_module.set_channel_values([(2, 7)])                          # someone moves channel 2
        assert 2 in app_module._stack_rt["overridden"]

    @pytest.mark.parametrize("waiting", [True, False])
    def test_the_state_answers_mid_fade(self, rig, waiting):
        """The fade record carries the channels it drives as a frozenset (#456);
        the state, its event and /active must still serialise."""
        client, *_ = rig
        import app as app_module
        sid = _make(client, LOOKS)["id"]
        _ok(client.post(f"/api/cue_stacks/{sid}/go"))
        app_module._stack_rt["fade"] = {"cue_id": "x", "started_at": app_module._transport_now(),
                                        "duration_ms": 0 if waiting else 2000, "delay_ms": 500 if waiting else 0,
                                        "waiting": waiting, "channels": frozenset({1, 2})}
        state = _ok(client.get("/api/cue_stacks/active"))
        assert state["fade"]["waiting"] is waiting and "channels" not in state["fade"]
        app_module._emit_cue_stack_state()                               # the event says the same
        app_module._stack_rt["fade"] = None


class TestRecord:
    def test_record_appends_then_replaces_by_number(self, rig, monkeypatch):
        client, *_ = rig
        import app as app_module
        monkeypatch.setattr(app_module, "get_current_channel_values", lambda max_ch=None: {1: 90, 2: 1, 3: 2, 4: 3})
        sid = _make(client, [])["id"]

        first = _ok(client.post(f"/api/cue_stacks/{sid}/record", json={"label": "Look A", "fade": "5s"}))
        assert first["cue"]["number"] == 1 and first["cue"]["fade_ms"] == 5000
        assert first["cue"]["look"] == {"values": {"1": 90, "2": 1, "3": 2, "4": 3}}
        assert _ok(client.post(f"/api/cue_stacks/{sid}/record", json={}))["cue"]["number"] == 2

        monkeypatch.setattr(app_module, "get_current_channel_values", lambda max_ch=None: {1: 10})
        again = _ok(client.post(f"/api/cue_stacks/{sid}/record", json={"number": 1}))
        assert again["replaced"] and again["cue"]["id"] == first["cue"]["id"]
        assert again["cue"]["label"] == "Look A" and again["cue"]["fade_ms"] == 5000
        assert again["cue"]["look"]["values"]["1"] == 10

    def test_record_needs_fixtures(self, rig):
        client, *_ = rig
        sid = _make(client, [])["id"]
        assert client.post(f"/api/cue_stacks/{sid}/record", json={"groups": ["nobody"]}).status_code == 400


class TestShowMode:
    """#141: the locked show page and the blackout flag it shows."""

    def test_show_page_is_its_own_locked_page(self, rig):
        client, *_ = rig
        page = client.get("/show")
        assert page.status_code == 200
        html = page.get_data(as_text=True)
        assert 'id="goBtn"' in html and 'id="exitBtn"' in html
        for editing in ("stkSave", "Record current look", "deleteCueStack", "+ Add cue"):
            assert editing not in html

    def test_blackout_is_flagged_until_go(self, rig):
        client, _, handles, _ = rig
        sid = _make(client, LOOKS)["id"]
        assert _ok(client.get("/api/cue_stacks/active"))["blackout"] is False
        _ok(client.post(f"/api/cue_stacks/{sid}/go"))
        _ok(client.post("/api/blackout", json={}))
        state = _ok(client.get("/api/cue_stacks/active"))
        assert state["blackout"] is True and state["current"]["number"] == 1   # position kept
        restored = _ok(client.post(f"/api/cue_stacks/{sid}/go", json={"cue": state["current"]["id"]}))["state"]
        assert restored["blackout"] is False and restored["current"]["number"] == 1
        for h in handles:
            h.coro.close()

    def test_a_group_blackout_is_not_a_show_blackout(self, rig):
        client, *_ = rig
        import app as app_module
        app_module._do_blackout(["somebody"])
        assert _ok(client.get("/api/cue_stacks/active"))["blackout"] is False

    def test_any_light_coming_back_ends_the_blackout(self, rig):
        client, *_ = rig
        import app as app_module
        _ok(client.post("/api/blackout", json={}))
        assert _ok(client.get("/api/cue_stacks/active"))["blackout"] is True
        app_module.set_channel_values([(1, 0)])
        assert app_module._stack_rt["blackout"] is True                  # zeros keep it dark
        app_module.set_channel_values([(1, 120)])
        assert _ok(client.get("/api/cue_stacks/active"))["blackout"] is False

    def test_release_clears_the_flag(self, rig):
        client, _, handles, _ = rig
        sid = _make(client, LOOKS)["id"]
        _ok(client.post(f"/api/cue_stacks/{sid}/go"))
        _ok(client.post("/api/blackout", json={}))
        assert _ok(client.post(f"/api/cue_stacks/{sid}/release"))["state"]["blackout"] is False
        for h in handles:
            h.coro.close()


class TestFromCueList:
    def _cue_list(self, client, name, cues):
        return _ok(client.post("/api/cue_lists", json={"name": name, "cues": cues}))["cue_list"]

    def test_timeline_becomes_a_stack_in_time_order(self, rig):
        client, *_ = rig
        _ok(client.post("/api/scenes/save", json={"name": "Stack Warm", "path": "Tests", "scene_xml": SCENE_XML}))
        cl = self._cue_list(client, "Shadow World", [
            {"at_ms": 10000, "action": "stop_effect", "parameters": {}},
            {"at_ms": 5000, "action": "activate_scene", "parameters": {"scene": "Stack Warm", "fade_ms": 2000}},
            {"at_ms": 0, "action": "activate_scene", "parameters": {"scene": "Stack Warm"}},
        ])
        body = _ok(client.post(f"/api/cue_lists/{cl['id']}/to_cue_stack"))
        stack = body["cue_stack"]
        assert stack["name"] == "Shadow World"
        assert [c["number"] for c in stack["cues"]] == [1, 2]
        assert [c["fade_ms"] for c in stack["cues"]] == [0, 2000]
        assert stack["cues"][0]["look_label"] == "Scene: Stack Warm"
        assert len(body["left_out"]) == 1 and "stop effect" in body["left_out"][0]
        # The timeline itself is untouched, and a second copy gets a new name.
        assert len(_ok(client.get(f"/api/cue_lists/{cl['id']}"))["cue_list"]["cues"]) == 3
        again = _ok(client.post(f"/api/cue_lists/{cl['id']}/to_cue_stack"))
        assert again["cue_stack"]["name"] == "Shadow World 2"

    def test_nothing_to_convert_and_unknown_list(self, rig):
        client, *_ = rig
        cl = self._cue_list(client, "Effects only", [
            {"at_ms": 0, "action": "stop_effect", "parameters": {}}])
        body = _ok(client.post(f"/api/cue_lists/{cl['id']}/to_cue_stack"), status=400)
        assert body["left_out"]
        assert client.post("/api/cue_lists/9999/to_cue_stack").status_code == 404


class TestAudioReactCues:
    @pytest.fixture
    def react(self, rig, monkeypatch):
        import app as app_module
        monkeypatch.setattr(app_module, "_audio_react", None)
        monkeypatch.setattr(app_module, "_audio_react_task", None)
        monkeypatch.setattr(app_module, "_audio_capture_on", lambda *a, **k: True)
        return app_module

    def test_go_starts_and_a_later_cue_stops_it(self, rig, react):
        client, _, handles, _ = rig
        stack = _make(client, [
            {"number": 1, "look": {"values": {"1": 100}}, "audio_react": {"effect": "flash", "react_to": "kick",
                                                                          "decay_ms": 150}},
            {"number": 2, "look": {"values": {"1": 40}}, "audio_react_stop": True},
        ])
        assert stack["cues"][0]["audio_react"]["react_to"] == "kick"
        _ok(client.post(f"/api/cue_stacks/{stack['id']}/go"))
        state = react._audio_react_state()
        assert state["effect"] == "flash" and state["react_to"] == "kick" and state["decay_ms"] == 150
        _run(handles[-1])
        _ok(client.post(f"/api/cue_stacks/{stack['id']}/go"))
        assert react._audio_react is None

    def test_a_cue_can_vibrate(self, rig, react):
        client, *_ = rig
        stack = _make(client, [
            {"number": 1, "look": {"values": {"1": 100}},
             "audio_react": {"effect": "flash", "react_to": "kick", "decay_ms": 600,
                             "decay_style": "vibrate", "vibrate_hz": 40, "strobe": True}},
        ])
        saved = stack["cues"][0]["audio_react"]
        assert saved["decay_style"] == "vibrate" and saved["vibrate_hz"] == 15 and saved["strobe"] is True
        _ok(client.post(f"/api/cue_stacks/{stack['id']}/go"))
        state = react._audio_react_state()
        assert state["decay_style"] == "vibrate" and state["vibrate_hz"] == 15 and state["strobe"] is True
        bad = client.post("/api/cue_stacks", json={"name": "Bad vibrate", "cues": [
            {"number": 1, "look": {"values": {"1": 100}},
             "audio_react": {"effect": "flash", "decay_style": "wobble"}}]})
        assert bad.status_code == 400 and "decay_style" in bad.get_data(as_text=True)

    def test_a_timeline_action_can_vibrate(self, rig, react):
        client, *_ = rig
        cl = _ok(client.post("/api/cue_lists", json={"name": "Angels", "cues": [
            {"at_ms": 0, "action": "audio_react",
             "parameters": {"effect": "flash", "react_to": "kick", "decay_ms": 600, "decay_style": "vibrate"}},
        ]}))["cue_list"]
        params = cl["cues"][0]["parameters"]
        assert params["decay_style"] == "vibrate"
        result = react.execute_lighting_action({"action": "audio_react", "parameters": params},
                                               from_cue_list=True)
        assert result["success"], result
        assert "vibrate" in result["output"]
        assert react._audio_react_state()["decay_style"] == "vibrate"
        bad = client.post("/api/cue_lists", json={"name": "Bad", "cues": [
            {"at_ms": 0, "action": "audio_react", "parameters": {"effect": "flash", "decay_style": "wobble"}}]})
        assert bad.status_code == 400 and "decay_style" in bad.get_data(as_text=True)

    def test_the_fade_goes_under_audio_react(self, rig, react):
        client, recorded, handles, live = rig
        stack = _make(client, [{"number": 1, "look": {"values": {"1": 200, "2": 50}}, "fade_ms": 0,
                                "audio_react": {"effect": "flash"}}])
        _ok(client.post(f"/api/cue_stacks/{stack['id']}/go"))
        base = react._audio_react["base"]
        assert 1 in base
        recorded.clear()
        _run(handles[-1])
        # Channels audio react drives become the look it falls back to; the
        # fade doesn't fight it by writing them itself.
        assert base[1] == 200
        assert not [c for c in recorded if c.startswith("CH|1|")]

    def test_no_microphone_still_goes(self, rig, react, monkeypatch):
        client, recorded, handles, _ = rig
        monkeypatch.setattr(react, "_audio_capture_on", lambda *a, **k: False)
        stack = _make(client, [{"number": 1, "look": {"values": {"1": 90}}, "audio_react": {"effect": "amplitude"}}])
        _ok(client.post(f"/api/cue_stacks/{stack['id']}/go"))
        _run(handles[-1])
        assert react._audio_react is None and _levels(recorded)[1] == 90

    def test_bad_settings_are_refused(self, rig, react):
        client, _, _, _ = rig
        r = client.post("/api/cue_stacks", json={"name": "X", "cues": [
            {"number": 1, "look": {"values": {"1": 1}}, "audio_react": {"effect": "laser"}}]})
        assert r.status_code == 400 and "audio_react" in r.get_json()["error"]

    def test_timeline_actions(self, rig, react):
        client, _, _, _ = rig
        r = _ok(client.post("/api/action", json={"action": "audio_react",
                                                 "parameters": {"effect": "flash", "react_to": "snare"}}))
        assert r["success"] and react._audio_react_state()["react_to"] == "snare"
        r = _ok(client.post("/api/action", json={"action": "audio_react_stop"}))
        assert r["success"] and react._audio_react is None
        r = client.post("/api/action", json={"action": "audio_react", "parameters": {}})
        assert not r.get_json()["success"]
        bad = client.post("/api/cue_lists", json={"name": "T", "cues": [
            {"at": "0s", "action": "audio_react", "parameters": {"effect": "laser"}}]})
        assert bad.status_code == 400
        good = client.post("/api/cue_lists", json={"name": "T", "cues": [
            {"at": "0s", "action": "audio_react", "parameters": {"effect": "flash", "react_to": "kick"}},
            {"at": "4s", "action": "audio_react_stop"}]})
        assert good.status_code in (200, 201), good.get_data(as_text=True)[:300]


class TestFiredCount:
    """``fired`` in the state: how a listener tells a GO from an update."""

    def test_every_go_counts_including_a_jump_to_the_current_cue(self, rig):
        client, _recorded, handles, _live = rig
        stack = _make(client, LOOKS)
        url = f"/api/cue_stacks/{stack['id']}"

        def fired(response):
            return _ok(response)["state"]["fired"]

        assert _ok(client.get("/api/cue_stacks/active"))["fired"] == 0
        assert fired(client.post(f"{url}/go", json={})) == 1
        _run(handles[-1])                                   # the fade ending is not a fire
        assert _ok(client.get("/api/cue_stacks/active"))["fired"] == 1
        assert fired(client.post(f"{url}/go", json={"cue": 1})) == 2
        assert fired(client.post(f"{url}/go", json={})) == 3
        assert fired(client.post(f"{url}/back", json={})) == 4
        assert fired(client.post(f"{url}/release", json={})) == 4
