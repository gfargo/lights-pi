"""Virtual rig preview: the pure simulator (preview_sim) and the read-only
POST /api/preview/frames endpoint that drives it."""
import hashlib
import xml.etree.ElementTree as ET

import app
import preview_sim
import pytest
import song_library
from preview_sim import Sim, compress, fixture_frame


def cue(at_ms, *ops):
    return {"at_ms": at_ms, "action": "test", "parameters": {"ops": list(ops)}, "groups": None}


def by_ops(c, levels):
    """A resolver whose cues carry their ops directly."""
    return c["parameters"]["ops"]


def run(cues, end_ms, step_ms=100, **kw):
    return dict(Sim(by_ops, **kw).run(cues, start_ms=0, end_ms=end_ms, step_ms=step_ms))


# ── simulator ────────────────────────────────────────────────────────────

class TestSet:
    def test_dark_until_first_cue(self):
        out = run([cue(500, ("set", [(1, 255)]))], 1000)
        assert out[400].get(1, 0) == 0
        assert out[500][1] == 255

    def test_cue_on_a_sample_fires_before_it(self):
        out = run([cue(200, ("set", [(1, 9)]))], 200)
        assert out[200][1] == 9

    def test_last_writer_wins(self):
        out = run([cue(0, ("set", [(1, 100)])), cue(100, ("set", [(1, 50)]))], 200)
        assert out[0][1] == 100 and out[100][1] == 50

    def test_same_time_keeps_list_order(self):
        out = run([cue(100, ("set", [(1, 1)])), cue(100, ("set", [(1, 2)]))], 100)
        assert out[100][1] == 2

    def test_levels_clamped(self):
        out = run([cue(0, ("set", [(1, 999), (2, -4)]))], 0)
        assert out[0][1] == 255 and out[0][2] == 0

    def test_resolver_sees_levels_at_fire_time(self):
        seen = []

        def resolve(c, levels):
            seen.append(dict(levels))
            return c["parameters"]["ops"]
        list(Sim(resolve).run([cue(0, ("look", [(1, 200)], 1000)), cue(500, ("set", []))],
                              start_ms=0, end_ms=500, step_ms=100))
        assert seen[1][1] == 100            # half way through the fade

    def test_bad_cue_becomes_a_note(self):
        def resolve(c, levels):
            raise ValueError("boom")
        sim = Sim(resolve)
        list(sim.run([cue(0)], start_ms=0, end_ms=0, step_ms=100))
        assert "boom" in sim.events[0]["notes"][0]


class TestLookFade:
    def test_linear_crossfade(self):
        out = run([cue(0, ("look", [(1, 200)], 1000))], 1500)
        assert out[0][1] == 0
        assert out[500][1] == 100
        assert out[1000][1] == 200 and out[1500][1] == 200

    def test_fades_from_where_the_channel_is(self):
        out = run([cue(0, ("set", [(1, 100)])), cue(0, ("look", [(1, 200)], 1000))], 500)
        assert out[500][1] == 150

    def test_new_look_stops_the_old_fade_where_it_got_to(self):
        # Like app._look_fade: the old fade is cancelled, its other channels hold.
        out = run([cue(0, ("look", [(1, 200), (2, 200)], 1000)),
                   cue(500, ("look", [(1, 0)], 0))], 1500)
        assert out[500][1] == 0
        assert out[1500][2] == 100

    def test_instant_write_overrides_a_fading_channel_only(self):
        out = run([cue(0, ("look", [(1, 200), (2, 200)], 1000)), cue(500, ("set", [(1, 7)]))], 1000)
        assert out[1000][1] == 7
        assert out[1000][2] == 200

    def test_zero_fade_snaps(self):
        out = run([cue(0, ("look", [(1, 80)], 0))], 0)
        assert out[0][1] == 80


class TestBrightnessFadeAndBlackout:
    def test_fade_runs_alongside_the_look(self):
        out = run([cue(0, ("look", [(1, 200), (2, 200)], 0)), cue(0, ("fade", [(1, 0)], 1000))], 1000)
        assert out[500][1] == 100 and out[500][2] == 200
        assert out[1000][1] == 0

    def test_full_blackout_stops_fades_and_effects(self):
        effect = {"id": 1, "type": "dimmer_wave", "size": 1.0, "spread": 0.0, "beats": 1,
                  "speed": {"mode": "bpm", "bpm": 60}}
        plan = [{"dimmer": 1, "brightness": [1], "rgb": None}]
        out = run([cue(0, ("look", [(2, 200)], 2000), ("effect", effect, plan)),
                   cue(1000, ("blackout", [(1, 0), (2, 0)], True))], 2000)
        assert out[2000][1] == 0 and out[2000][2] == 0

    def test_group_blackout_leaves_effects(self):
        effect = {"id": 1, "type": "dimmer_wave", "size": 1.0, "spread": 0.0, "beats": 1,
                  "speed": {"mode": "bpm", "bpm": 60}}
        plan = [{"dimmer": 1, "brightness": [1], "rgb": None}]
        out = run([cue(0, ("effect", effect, plan)), cue(100, ("blackout", [(2, 0)], False))], 500)
        assert out[500][1] == 255            # half a cycle: wave at the top


class TestEffects:
    def plan(self):
        return [{"dimmer": None, "brightness": [], "rgb": (1, 2, 3)}]

    def test_rainbow_moves_with_time(self):
        effect = {"id": 3, "type": "rainbow", "size": 1.0, "spread": 0.0, "beats": 4,
                  "speed": {"mode": "bpm", "bpm": 60}}
        out = run([cue(0, ("effect", effect, self.plan()))], 4000, step_ms=1000)
        assert (out[0][1], out[0][2], out[0][3]) == (255, 0, 0)
        assert (out[2000][1], out[2000][2], out[2000][3]) == (0, 255, 255)

    def test_bpm_override_for_tap_speed(self):
        effect = {"id": 3, "type": "rainbow", "size": 1.0, "spread": 0.0, "beats": 4,
                  "speed": {"mode": "tap", "bpm": 60}}
        out = run([cue(0, ("effect", effect, self.plan()))], 1000, step_ms=1000, bpm=120)
        assert (out[1000][1], out[1000][2], out[1000][3]) == (0, 255, 255)

    def test_tempo_map_drives_tap_and_audio_speed(self):
        # 4 beats a cycle; 60 BPM for the first second, then 120 BPM: after
        # 2 s, 1 + 2 = 3 beats, three quarters of the way round.
        effect = {"id": 3, "type": "rainbow", "size": 1.0, "spread": 0.0, "beats": 4,
                  "speed": {"mode": "audio", "bpm": 60}}
        mapped = run([cue(0, ("effect", effect, self.plan()))], 2000, step_ms=1000,
                     bpm=60, tempo_map=[(1000, 120), (0, 60)])
        flat = run([cue(0, ("effect", {**effect, "speed": {"mode": "audio", "bpm": 60}}, self.plan()))],
                   3000, step_ms=1000, bpm=60)
        assert mapped[2000] == flat[3000]

    def test_tempo_map_leaves_fixed_bpm_effects_alone(self):
        effect = {"id": 3, "type": "rainbow", "size": 1.0, "spread": 0.0, "beats": 4,
                  "speed": {"mode": "bpm", "bpm": 60}}
        a = run([cue(0, ("effect", effect, self.plan()))], 2000, step_ms=1000, tempo_map=[(0, 200)])
        b = run([cue(0, ("effect", effect, self.plan()))], 2000, step_ms=1000)
        assert a == b

    def test_beat_map_counts_from_the_beat_it_starts_on(self):
        # Beats every 500 ms from 300 ms. An audio-speed effect started at
        # 1000 ms (between beats) counts from the beat before (800 ms), so
        # its cycle starts land on beats: at 1800 ms it has run 2 beats,
        # half of its 4-beat cycle, as a 120 BPM effect started on a beat.
        effect = {"id": 3, "type": "rainbow", "size": 1.0, "spread": 0.0, "beats": 4,
                  "speed": {"mode": "audio", "bpm": 60}}
        beats = [300 + 500 * k for k in range(20)]
        locked = run([cue(1000, ("effect", effect, self.plan()))], 1800, step_ms=100,
                     bpm=60, tempo_map=[(0, 60)], beat_map={"beats": beats, "downbeats": []})
        flat = run([cue(0, ("effect", effect, self.plan()))], 1000, step_ms=100, bpm=120)
        assert locked[1800] == flat[1000]

    def test_beat_map_whole_bar_cycles_start_on_the_bar(self):
        bm = preview_sim.BeatMap([300 + 500 * k for k in range(20)], downbeats=[800 + 2000 * k for k in range(5)])
        assert bm.anchor(2400, 4) == 1        # beat 4 (2300 ms) is in the bar from beat 1 (800 ms)
        assert bm.anchor(2400, 2) == 4        # half-bar cycles: the beat before
        assert bm.anchor(2400, 8) == 1

    def test_beat_map_position_runs_through_gaps_and_past_the_ends(self):
        bm = preview_sim.BeatMap([0, 500, 1000, 1500, 4000, 4500])   # no beats 1500–4000
        assert bm.position(250) == pytest.approx(0.5)
        assert bm.position(4000) == pytest.approx(8)                 # the gap counts 5 beats at 500 ms
        assert bm.position(-500) == pytest.approx(-1)
        assert bm.position(5500) == pytest.approx(11)
        assert not preview_sim.BeatMap([100])

    def test_colour_cycle_cycle_is_every_colour_as_on_the_rig(self):
        # Two colours, 2 beats each, 120 BPM: back to the first colour after
        # 4 beats (2 s), not after 2 beats.
        effect = {"id": 4, "type": "color_cycle", "size": 1.0, "spread": 0.0, "beats": 2, "hold": 1.0,
                  "speed": {"mode": "bpm", "bpm": 120}}
        plan = [{"dimmer": None, "brightness": [], "rgb": (1, 2, 3), "cycle": [(255, 0, 0), (0, 0, 255)]}]
        out = run([cue(0, ("effect", effect, plan))], 3000, step_ms=500)
        assert out[0][1] == 255 and out[1000][3] == 255 and out[2000][1] == 255

    def test_stop_returns_to_the_look(self):
        effect = {"id": 3, "type": "rainbow", "size": 1.0, "spread": 0.0, "beats": 4,
                  "speed": {"mode": "bpm", "bpm": 60}}
        out = run([cue(0, ("set", [(1, 10), (2, 20), (3, 30)]), ("effect", effect, self.plan())),
                   cue(1000, ("effect_stop", None))], 1000)
        assert (out[1000][1], out[1000][2], out[1000][3]) == (10, 20, 30)


class TestChases:
    def steps(self):
        return [{"pairs": [(1, 100)], "fade_ms": 0, "hold_ms": 1000},
                {"pairs": [(1, 200)], "fade_ms": 0, "hold_ms": 1000}]

    def test_steps_on_time_and_loops(self):
        order = iter([0, 1, 0, 1])
        out = run([cue(0, ("chase", "7", self.steps(), order))], 3000, step_ms=500)
        assert [out[t][1] for t in (0, 500, 1000, 1500, 2000, 3000)] == [100, 100, 200, 200, 100, 200]

    def test_single_shot_ends_and_holds(self):
        out = run([cue(0, ("chase", "7", self.steps(), iter([0, 1])))], 5000, step_ms=1000)
        assert out[5000][1] == 200

    def test_stop(self):
        out = run([cue(0, ("chase", "7", self.steps(), iter([0, 1, 0, 1]))),
                   cue(500, ("chase_stop", "7"))], 2000, step_ms=500)
        assert out[2000][1] == 100

    def test_zero_length_steps_cannot_run_away(self):
        steps = [{"pairs": [(1, 1)], "fade_ms": 0, "hold_ms": 0}]

        def forever():
            while True:
                yield 0
        out = run([cue(0, ("chase", "x", steps, forever()))], 1000)
        assert out[1000][1] == 1

    def test_step_fade(self):
        steps = [{"pairs": [(1, 200)], "fade_ms": 1000, "hold_ms": 0}]
        out = run([cue(0, ("chase", "x", steps, iter([0])))], 500)
        assert out[500][1] == 100


class TestFrames:
    def test_fixture_frame_grey_for_no_colour_role(self):
        assert fixture_frame([{"rgb": None, "level": 90}], [0.0]) == [[90, 90, 90, 90, 0.0]]

    def test_fixture_frame_off(self):
        assert fixture_frame([{"rgb": None, "level": 0}], [0.0]) == [[0, 0, 0, 0, 0.0]]

    def test_compress_marks_repeats(self):
        assert compress([[1], [1], [2], [2], [1]]) == [[1], None, [2], None, [1]]

    def test_notes_kept_on_events(self):
        sim = Sim(by_ops)
        list(sim.run([cue(0, ("note", "not shown"))], start_ms=0, end_ms=0, step_ms=100))
        assert sim.events == [{"at_ms": 0.0, "index": 0, "notes": ["not shown"]}]


def test_strobe_hz_inverts_strobe_dmx_value():
    for hz in (1, 5, 10, 20):
        assert app._strobe_hz(app._strobe_dmx_value(hz)) == pytest.approx(hz, abs=0.1)
    assert app._strobe_hz(5) == 0.0


# ── endpoint: never touches the rig ──────────────────────────────────────

FIXTURES = [
    # 3-channel RGB par (heuristic roles: red/green/blue)
    {"id": 0, "name": "Left par", "manufacturer": "Generic", "model": "RGB", "mode": "",
     "universe": 0, "address": 0, "channels": 3},
    # SlimPAR Pro H 7ch: dimmer, R, G, B, amber, macro, strobe
    {"id": 1, "name": "Pro H", "manufacturer": "Test", "model": "SlimPAR Pro H", "mode": "",
     "universe": 0, "address": 7, "channels": 7},
]

SCENE = ET.fromstring(
    '<Function ID="5" Type="Scene" Name="Red wash"><Speed FadeIn="0"/>'
    '<FixtureVal ID="0">0,255,1,0,2,0</FixtureVal>'
    '<FixtureVal ID="1">0,255,1,255,2,0,3,0</FixtureVal></Function>')


@pytest.fixture
def client(monkeypatch, tmp_path):
    def tripwire(*a, **k):
        raise AssertionError("the preview must not write to the rig")

    def emit(event_type, data):
        # Saving show files (the tests' own setup) says so; nothing else may be published.
        if event_type != "show_changed":
            tripwire()
    for name in ("set_channel_values", "_look_fade", "_qlc_submit", "_qlc_run",
                 "set_function_status", "_fx_start", "_fx_stop", "execute_lighting_action",
                 "get_current_channel_values"):
        monkeypatch.setattr(app, name, tripwire)
    monkeypatch.setattr(app, "_emit", emit)
    monkeypatch.setattr(app, "get_workspace_fixtures", lambda root=None: [dict(f) for f in FIXTURES])
    monkeypatch.setattr(app.fixture_definitions, "get_mode", lambda *a: None)
    monkeypatch.setattr(app, "_find_scene_element", lambda ref: SCENE if str(ref) in ("5", "Red wash") else None)
    monkeypatch.setattr(app, "STAGE_LAYOUT_FILE", tmp_path / "stage_layout.json")
    monkeypatch.setattr(app, "GROUPS_FILE", tmp_path / "groups.json")
    with app.app.test_client() as c:
        yield c


def post(client, body):
    r = client.post("/api/preview/frames", json=body)
    return r.status_code, r.get_json()


def frame_at(data, ms):
    i = int((ms - data["start_ms"]) // data["step_ms"])
    for j in range(i, -1, -1):
        if data["frames"][j] is not None:
            return data["frames"][j]
    raise AssertionError("no frame")


class TestEndpoint:
    def test_scene_fade_colours_both_fixtures(self, client):
        code, data = post(client, {"cues": [{"at": 1000, "scene": "Red wash", "fade": 1000}],
                                   "end_ms": 3000, "step_ms": 100})
        assert code == 200 and data["success"]
        assert [f["id"] for f in data["fixtures"]] == [0, 1]
        assert frame_at(data, 500) == [[0, 0, 0, 0, 0.0], [0, 0, 0, 0, 0.0]]
        assert frame_at(data, 2000)[0][:3] == [255, 0, 0]
        assert frame_at(data, 2000)[1][:3] == [255, 0, 0]
        mid = frame_at(data, 1500)[0][0]
        assert 100 < mid < 160
        assert data["events"][0]["at"] == "0:01.000"

    def test_colour_and_strobe_actions(self, client):
        code, data = post(client, {"cues": [
            {"at": 0, "action": "adjust_color", "parameters": {"color": "blue", "intensity": "100%"}},
            {"at": 500, "action": "strobe", "parameters": {"rate": 10}}], "end_ms": 1000})
        assert code == 200
        assert frame_at(data, 0)[0][:3] == [0, 0, 255]
        assert frame_at(data, 1000)[1][4] == pytest.approx(10, abs=0.1)
        # No strobe channel: it flashes its colour channels at the same rate.
        assert frame_at(data, 1000)[0][4] == pytest.approx(10, abs=0.1)
        assert frame_at(data, 1000)[0][:3] == [0, 0, 255]   # the look underneath stays

    def test_strobe_off_stops_the_flash_and_a_group_limits_it(self, client):
        app._save_groups({"Left": {"fixtures": [0], "description": ""}})
        _, data = post(client, {"cues": [
            {"at": 0, "action": "adjust_color", "parameters": {"color": "blue", "intensity": "100%"}},
            {"at": 200, "action": "strobe", "parameters": {"rate": 12}, "groups": ["Left"]},
            {"at": 600, "action": "strobe", "parameters": {"rate": "off"}, "groups": ["Left"]}],
            "end_ms": 1000, "step_ms": 100})
        assert frame_at(data, 400)[0][4] == pytest.approx(12, abs=0.1)
        assert frame_at(data, 400)[1][4] == 0.0              # not in the group
        assert frame_at(data, 800)[0][4] == 0.0
        assert not any("strobe" in n for e in data["events"] for n in e.get("notes", []))

    def test_blackout(self, client):
        _, data = post(client, {"cues": [{"at": 0, "scene": "Red wash"}, {"at": 500, "action": "blackout"}],
                                "end_ms": 1000})
        assert frame_at(data, 1000) == [[0, 0, 0, 0, 0.0], [0, 0, 0, 0, 0.0]]

    def test_ai_scene_is_a_note_not_an_error(self, client):
        _, data = post(client, {"cues": [{"at": 0, "action": "generate_scene",
                                          "parameters": {"description": "moody"}}]})
        assert data["success"]
        assert "nothing to show" in data["events"][0]["notes"][0]

    def test_vibrating_audio_react_says_so(self, client):
        _, data = post(client, {"cues": [
            {"at": 0, "action": "audio_react", "parameters": {"effect": "flash", "decay_style": "vibrate"}},
            {"at": 500, "action": "audio_react", "parameters": {"effect": "flash"}}]})
        notes = [e["notes"][0] for e in data["events"]]
        assert "vibrates as it fades" in notes[0] and "microphone" in notes[0]
        assert "vibrates" not in notes[1]

    def test_missing_scene_noted(self, client):
        _, data = post(client, {"cues": [{"at": 0, "scene": "Nope"}]})
        assert data["events"][0]["notes"] == ["scene not found: Nope"]

    def test_bad_cues_reported_but_rest_previewed(self, client):
        _, data = post(client, {"cues": [{"at": "soon", "scene": "Red wash"}, {"at": 0, "scene": "Red wash"}]})
        assert data["success"] and data["cue_errors"][0]["index"] == 0
        assert len(data["events"]) == 1

    def test_default_range_and_frame_cap(self, client):
        _, data = post(client, {"cues": [{"at": "1:00:00", "action": "blackout"}], "step_ms": 20})
        assert data["end_ms"] == 3_605_000
        assert len(data["frames"]) <= app.PREVIEW_MAX_FRAMES

    def test_unplaced_fixtures_line_up_at_the_back(self, client):
        _, data = post(client, {"cues": []})
        assert all(not f["placed"] and f["z"] == app.PREVIEW_DEFAULT_HEIGHT_M for f in data["fixtures"])
        assert data["room"] == {"width": 10.0, "height": 6.0}

    def test_positions_from_the_stage_plan(self, client):
        app._save_stage_layout({"room": {"width": 8, "height": 5},
                                "positions": {"1": {"x": 2.0, "y": 3.0, "rotation": 90}}})
        _, data = post(client, {"cues": []})
        # Stage order: the placed fixture comes first, the unplaced after.
        pro = data["fixtures"][0]
        assert pro["id"] == 1 and pro["stage_label"] == ""
        assert (pro["x"], pro["y"], pro["rotation"], pro["placed"]) == (2.0, 3.0, 90, True)
        assert data["room"] == {"width": 8.0, "height": 5.0}
        assert data["stage_edge"] is None

    def test_stage_edge_from_the_stage_plan(self, client):
        app._save_stage_layout({"room": {"width": 8, "height": 5}, "positions": {}, "stage_edge": 3.5})
        _, data = post(client, {"cues": []})
        assert data["stage_edge"] == 3.5

    @pytest.mark.parametrize("body,msg", [
        ([], "JSON object"),
        ({}, "cues or a cue_list"),
        ({"cues": "x"}, "array"),
        ({"cues": [], "bpm": 999}, "bpm"),
        ({"cues": [], "tempo_map": "fast"}, "tempo_map"),
        ({"cues": [], "tempo_map": [{"at_ms": 0}]}, "at_ms and bpm"),
        ({"cues": [], "tempo_map": [{"at_ms": -5, "bpm": 120}]}, "0 or more"),
        ({"cues": [], "tempo_map": [{"at_ms": 0, "bpm": 999}]}, "tempo_map bpm"),
        ({"cues": [], "tempo_map": [{"at_ms": i, "bpm": 120} for i in range(65)]}, "at most"),
        ({"cues": [], "beat_map": [1, 2]}, "beat_map must be"),
        ({"cues": [], "beat_map": {"beats": "x"}}, "beat_map.beats"),
        ({"cues": [], "beat_map": {"beats": [0, "a"]}}, "numbers"),
        ({"cues": [], "beat_map": {"beats": [0, True]}}, "numbers"),
        ({"cues": [], "beat_map": {"beats": [-1, 500]}}, "0 or more"),
        ({"cues": [], "beat_map": {"beats": list(range(20001))}}, "at most"),
        ({"cues": [], "start_ms": 5000, "end_ms": 1000}, "before"),
        ({"cues": [], "end_ms": "3:00:00"}, "two hours"),
    ])
    def test_rejects(self, client, body, msg):
        code, data = post(client, body)
        assert code == 400 and msg in data["error"]

    def test_unknown_cue_list(self, client, monkeypatch):
        monkeypatch.setattr(app, "_find_cue_list", lambda ref: (None, None))
        code, _ = post(client, {"cue_list": 99})
        assert code == 404


def test_beats_between():
    tm = [(0.0, 60.0), (10000.0, 120.0)]
    assert preview_sim.beats_between(tm, 0, 10000) == pytest.approx(10)
    assert preview_sim.beats_between(tm, 5000, 15000) == pytest.approx(5 + 10)
    assert preview_sim.beats_between([(5000.0, 90.0)], 0, 2000) == pytest.approx(3)  # first tempo holds before it
    assert preview_sim.beats_between([], 0, 1000) == 0
    assert preview_sim.beats_between(tm, 2000, 1000) == 0


def test_parse_beat_map_sorts_and_accepts_empty():
    assert app._parse_beat_map(None) == (None, None)
    assert app._parse_beat_map({}) == (None, None)
    assert app._parse_beat_map({"beats": [500]}) == (None, None)
    assert app._parse_beat_map({"beats": [900, 400], "downbeats": [400]}) == (
        {"beats": [400.0, 900.0], "downbeats": [400.0]}, None)


def test_parse_tempo_map_sorts_and_accepts_empty():
    assert app._parse_tempo_map(None) == (None, None)
    assert app._parse_tempo_map([]) == (None, None)
    assert app._parse_tempo_map([{"at_ms": 9000, "bpm": 100}, {"at_ms": 0, "bpm": 132.5}]) == ([(0.0, 132.5), (9000.0, 100.0)], None)


def test_min_step_constant_matches_mock_chase():
    assert preview_sim.MIN_CHASE_STEP_MS == app._MOCK_CHASE_MIN_STEP_S * 1000


class TestCuts:
    def test_cue_and_chase_step_times(self):
        steps = [{"pairs": [(1, 1)], "fade_ms": 0, "hold_ms": 500}]
        sim = Sim(by_ops)
        list(sim.run([cue(100, ("set", [(1, 5)])), cue(200, ("chase", "c", steps, iter([0, 0, 0])))],
                     start_ms=0, end_ms=1500, step_ms=100))
        assert sim.cuts == [100.0, 200.0, 700.0, 1200.0]

    def test_same_time_once(self):
        sim = Sim(by_ops)
        list(sim.run([cue(100), cue(100)], start_ms=0, end_ms=100, step_ms=100))
        assert sim.cuts == [100.0]

    def test_endpoint_returns_cuts_in_range(self, client):
        _, data = post(client, {"cues": [{"at": 500, "scene": "Red wash"}, {"at": 9000, "action": "blackout"}],
                                "start_ms": 1000, "end_ms": 10000})
        assert data["cuts"] == [9000.0]


# ── per-frame fixture colours: worked out once per channel values ────────

# Every colour path of _fixture_values_to_rgb: RGB, dimmer + RGBA (with a
# strobe), dimmer + warm/cool/amber, dimmer + RGBW, and an 8th fixture on a
# second universe with str-keyed ids.
BIG_RIG = [
    {"id": i, "name": f"Fixture {i}", "manufacturer": "Test", "model": model, "mode": "",
     "universe": universe, "address": address, "channels": channels}
    for i, (model, channels, universe, address) in enumerate([
        ("RGB", 3, 0, 0), ("SlimPAR Pro H", 7, 0, 3), ("SlimPAR Pro W", 9, 0, 10),
        ("RGBW par", 8, 0, 19), ("RGB", 3, 0, 27), ("SlimPAR Pro H", 7, 0, 30),
        ("SlimPAR Pro W", 9, 0, 37), ("RGBW par", 8, 1, 0)])
]


def _big_scene(scene_id, seed):
    rows = []
    for f in BIG_RIG:
        vals = ",".join(f"{o},{(seed * 37 + f['id'] * 53 + o * 91) % 256}" for o in range(f["channels"]))
        rows.append(f'<FixtureVal ID="{f["id"]}">{vals}</FixtureVal>')
    return ET.fromstring(f'<Function ID="{scene_id}" Type="Scene" Name="Look {scene_id}">'
                         f'<Speed FadeIn="0"/>{"".join(rows)}</Function>')


class TestFixtureColours:
    @pytest.fixture
    def rig(self, client, monkeypatch):
        scenes = {str(i): _big_scene(i, i + 1) for i in range(6)}
        monkeypatch.setattr(app, "get_workspace_fixtures", lambda root=None: [dict(f) for f in BIG_RIG])
        monkeypatch.setattr(app, "_find_scene_element", lambda ref: scenes.get(str(ref)))
        monkeypatch.setattr(app, "_load_palettes", lambda: {"palettes": [
            {"id": 1, "name": "Amber", "values": {"11": 255, "12": 200, "15": 180}},
            {"id": 2, "name": "Blue", "values": {"1": 0, "2": 0, "3": 255, "28": 0, "29": 0, "30": 255}}]})
        rainbow, _ = app.effects.normalize({"name": "Rainbow", "type": "rainbow",
                                            "speed": {"mode": "bpm", "bpm": 120}})
        wave, _ = app.effects.normalize({"name": "Wave", "type": "dimmer_wave",
                                         "speed": {"mode": "bpm", "bpm": 90}})
        monkeypatch.setattr(app, "_load_effects", lambda: {"effects": [{**rainbow, "id": 1}, {**wave, "id": 2}]})
        return client

    TIMELINE = [
        {"at": 0, "scene": "0", "fade": 0},
        {"at": 1000, "scene": "1", "fade": 2000},
        {"at": 3500, "action": "apply_palette", "parameters": {"palette": "Amber", "fade_ms": 500}},
        {"at": 4000, "action": "start_effect", "parameters": {"effect": "Rainbow"}},
        {"at": 6000, "action": "adjust_color", "parameters": {"color": "blue", "intensity": "80%"}},
        {"at": 6500, "action": "stop_effect", "parameters": {"effect": "Rainbow"}},
        {"at": 7000, "scene": "2", "fade": 1500},
        {"at": 8000, "action": "strobe", "parameters": {"rate": 8}},
        {"at": 9000, "action": "strobe", "parameters": {"rate": "off"}},
        {"at": 9500, "action": "start_effect", "parameters": {"effect": "Wave"}},
        {"at": 11000, "action": "color_temperature", "parameters": {"kelvin": 3200}},
        {"at": 12000, "action": "apply_palette", "parameters": {"palette": "Blue"}},
        {"at": 13000, "action": "stop_effect", "parameters": {"effect": "all"}},
        {"at": 13500, "scene": "3", "fade": 0},
        {"at": 14000, "action": "fade", "parameters": {"target": 0, "duration": 2}},
        {"at": 17000, "scene": "4", "fade": 1000},
        {"at": 19000, "action": "blackout"},
    ]

    def test_whole_reply_matches_the_per_frame_path(self, rig, monkeypatch):
        body = {"cues": self.TIMELINE, "end_ms": 21000, "step_ms": 50, "bpm": 120}
        code, new = post(rig, body)
        assert code == 200 and new["success"]
        # Non-trivial: fades, effects and holds give many different frames,
        # and many frames repeat one before them.
        frames = new["frames"]
        assert len(frames) == 421
        assert 150 < sum(f is not None for f in frames) < 421
        assert {px[0] for f in frames if f for px in f} > {0, 255}
        assert not any(n for e in new["events"] for n in e.get("notes", []))

        # The same request through _live_fixture_colors, once per frame, as before.
        monkeypatch.setattr(app, "_preview_fixture_colors", lambda fixtures, info: lambda values:
                            app._live_fixture_colors(fixtures, values, lambda f: info[str(f["id"])]))
        code, old = post(rig, body)
        assert code == 200
        assert new == old

    def test_colours_are_kept_by_channel_values(self, rig, monkeypatch):
        calls = []
        real = app._fixture_values_to_rgb
        monkeypatch.setattr(app, "_fixture_values_to_rgb", lambda ch: calls.append(1) or real(ch))
        _, data = post(rig, {"cues": [{"at": 0, "scene": "0"}], "end_ms": 5000, "step_ms": 50})
        assert len(data["frames"]) == 101
        assert len(calls) == len(BIG_RIG)          # once per fixture, not once per frame (808)

    def test_matches_live_colours_for_any_values(self, monkeypatch):
        monkeypatch.setattr(app.fixture_definitions, "get_mode", lambda *a: None)
        info = {str(f["id"]): app._fixture_channels_info(f) for f in BIG_RIG}
        colours = app._preview_fixture_colors(BIG_RIG, info)
        live = lambda values: app._live_fixture_colors(BIG_RIG, values, lambda f: info[str(f["id"])])  # noqa: E731
        cases = [
            {},
            {1: 255, 2: 10.7, 4: 200, 5: 0, 11: 128, 12: 255, 13: 3, 513: 200, 514: 255},
            {"1": 255, "4": "200", "11": None, "12": "x", 513: 90, "514": 255},   # str keys, as the API sends
            {1: 255, "1": 10, 4: -5},                                           # both forms of one channel
        ]
        for values in cases * 2:                    # twice: the second pass comes from the memo
            assert colours(values) == live(values)


# ── vendored three.js: gzipped once, cached ──────────────────────────────

class TestVendorStatic:
    @pytest.fixture
    def vclient(self, monkeypatch, tmp_path):
        (tmp_path / "lib").mkdir()
        (tmp_path / "lib" / "big.js").write_text("export const x = 1;\n" * 500)
        (tmp_path / "lib" / "LICENSE").write_text("MIT")
        monkeypatch.setattr(app, "VENDOR_DIR", tmp_path)
        app._vendor_gz_cache.clear()
        with app.app.test_client() as c:
            yield c

    def test_gzipped_when_accepted(self, vclient):
        import gzip
        r = vclient.get("/static/vendor/lib/big.js", headers={"Accept-Encoding": "gzip"})
        assert r.status_code == 200 and r.headers["Content-Encoding"] == "gzip"
        assert gzip.decompress(r.data).startswith(b"export const x")
        assert r.mimetype == "text/javascript" and "max-age=86400" in r.headers["Cache-Control"]
        assert len(app._vendor_gz_cache) == 1

    def test_not_modified(self, vclient):
        etag = vclient.get("/static/vendor/lib/big.js", headers={"Accept-Encoding": "gzip"}).headers["ETag"]
        r = vclient.get("/static/vendor/lib/big.js", headers={"Accept-Encoding": "gzip", "If-None-Match": etag})
        assert r.status_code == 304

    def test_plain_without_gzip(self, vclient):
        r = vclient.get("/static/vendor/lib/big.js", headers={"Accept-Encoding": "identity"})
        assert r.status_code == 200 and "Content-Encoding" not in r.headers
        assert r.data.startswith(b"export const x")

    def test_other_files_plain(self, vclient):
        r = vclient.get("/static/vendor/lib/LICENSE", headers={"Accept-Encoding": "gzip"})
        assert r.status_code == 200 and r.data == b"MIT"

    @pytest.mark.parametrize("name", ["lib/missing.js", "../app.py", "lib/../../x.js"])
    def test_outside_or_missing(self, vclient, name):
        assert vclient.get(f"/static/vendor/{name}").status_code == 404


def test_real_three_is_served_gzipped():
    app._vendor_gz_cache.clear()
    with app.app.test_client() as c:
        r = c.get("/static/vendor/three/three.module.js", headers={"Accept-Encoding": "gzip"})
    assert r.status_code == 200 and r.headers["Content-Encoding"] == "gzip"
    assert len(r.data) < 250_000


WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + bytes(200)
MP3 = b"ID3\x04\x00" + bytes(300)


class TestSniffAudio:
    @pytest.mark.parametrize("head,ext", [
        (WAV[:16], "wav"), (MP3[:16], "mp3"), (b"\xff\xfb\x90\x00", "mp3"), (b"\xff\xf1\x50\x80", "aac"),
        (b"fLaC\x00\x00", "flac"), (b"OggS\x00\x02", "ogg"), (b"\x00\x00\x00\x20ftypM4A ", "m4a"),
        (b"\x1a\x45\xdf\xa3\x01", "webm"),
        (b"<!doctype html>", None), (b"", None), (b"\x7fELF\x02\x01", None),
    ])
    def test_formats(self, head, ext):
        assert app._sniff_audio(head) == ext


class TestCueListAudio:
    """/api/cue_lists/<id>/audio: the song stored on the Pi for the drawer to
    play along (on any device, after a reload too)."""

    @pytest.fixture
    def store(self, monkeypatch, client, tmp_path):
        audio_dir = tmp_path / "audio"
        audio_dir.mkdir()
        monkeypatch.setattr(app, "CUE_AUDIO_DIR", audio_dir)
        monkeypatch.setattr(app, "SNAPSHOT_DIR", tmp_path / "snapshots")
        monkeypatch.setattr(app, "CUE_LISTS_FILE", tmp_path / "cue_lists.json")
        monkeypatch.setattr(app, "_stop_cue_list", lambda *a, **k: None)
        app._save_cue_lists({"next_id": 4, "cue_lists": [
            {"id": 3, "name": "Song", "description": "", "duration_ms": 0, "cues": [], "audio_file": "take 1.wav"}]})
        return audio_dir

    def cl(self):
        return app._load_cue_lists()["cue_lists"][0]

    @staticmethod
    def named(content, ext):
        return f"song_{hashlib.sha256(content).hexdigest()}.{ext}"

    @staticmethod
    def songs(store):
        return sorted(p.name for p in store.iterdir() if song_library.is_stored_name(p.name))

    def put(self, client, body):
        return client.put("/api/cue_lists/3/audio", data=body, content_type="application/octet-stream")

    def test_upload_then_serve_with_ranges(self, client, store):
        r = self.put(client, WAV)
        assert r.status_code == 200, r.get_json()
        assert r.get_json()["format"] == "wav" and r.get_json()["bytes"] == len(WAV)
        assert (store / self.named(WAV, "wav")).read_bytes() == WAV
        assert self.cl()["audio_stored"] == self.named(WAV, "wav")
        assert self.cl()["audio_file"] == "take 1.wav"           # the name the timeline shows is kept
        r = client.get("/api/cue_lists/3/audio")
        assert r.status_code == 200 and r.data == WAV and r.mimetype.startswith("audio/")
        assert r.headers["Cache-Control"] == "no-cache"
        r = client.get("/api/cue_lists/3/audio", headers={"Range": "bytes=4-7"})
        assert r.status_code == 206 and r.data == WAV[4:8]
        assert not list(store.glob(".upload-*"))

    def test_bigger_than_the_1mb_request_limit(self, client, store):
        big = WAV + bytes(3 * 1024 * 1024)
        assert self.put(client, big).status_code == 200
        assert (store / self.named(big, "wav")).stat().st_size == len(big)

    def test_replacing_with_another_format_drops_the_old_file(self, client, store):
        self.put(client, WAV)
        assert self.put(client, MP3).status_code == 200
        assert self.songs(store) == [self.named(MP3, "mp3")]
        assert client.get("/api/cue_lists/3/audio").data == MP3

    def test_not_audio_is_refused(self, client, store):
        r = self.put(client, b"<!doctype html><script>alert(1)</script>")
        assert r.status_code == 415
        assert not self.songs(store)
        assert "audio_stored" not in self.cl()

    def test_too_big_is_refused_before_reading(self, monkeypatch, client, store):
        monkeypatch.setattr(app, "CUE_AUDIO_MAX_BYTES", 100)
        assert self.put(client, WAV).status_code == 413
        assert not self.songs(store)

    def test_not_enough_space(self, monkeypatch, client, store):
        monkeypatch.setattr(app.shutil, "disk_usage", lambda p: type("U", (), {"free": 1024})())
        assert self.put(client, WAV).status_code == 507
        assert not self.songs(store)

    def test_delete_keeps_the_waveform_name(self, client, store):
        self.put(client, WAV)
        assert client.delete("/api/cue_lists/3/audio").status_code == 200
        assert not self.songs(store)
        assert self.cl()["audio_file"] == "take 1.wav" and "audio_stored" not in self.cl()
        assert client.get("/api/cue_lists/3/audio").status_code == 404

    def test_detaching_or_a_new_song_drops_the_stored_one(self, client, store):
        self.put(client, WAV)
        wave = {"audio_file": "take 2.wav", "resolution_ms": 50, "peaks": [[0.5, 0.2]]}
        assert client.put("/api/cue_lists/3/waveform", json=wave).status_code == 200
        assert not self.songs(store)
        self.put(client, WAV)
        wave["resolution_ms"] = 100                               # same song, new waveform: kept
        client.put("/api/cue_lists/3/waveform", json=wave)
        assert self.songs(store) == [self.named(WAV, "wav")]
        assert client.delete("/api/cue_lists/3/waveform").status_code == 200
        assert not self.songs(store)

    def test_renaming_the_audio_or_deleting_the_list_drops_it(self, client, store):
        self.put(client, WAV)
        client.patch("/api/cue_lists/3", json={"audio_file": "other.mp3"})
        assert not self.songs(store)
        self.put(client, WAV)
        assert client.delete("/api/cue_lists/3").status_code == 200
        assert not self.songs(store)

    def test_waveform_reports_the_song_version(self, client, store):
        client.put("/api/cue_lists/3/waveform", json={"audio_file": "take 1.wav", "resolution_ms": 50, "peaks": [[0.5, 0.2]]})
        assert client.get("/api/cue_lists/3/waveform").get_json()["audio_version"] is None
        self.put(client, WAV)
        v1 = client.get("/api/cue_lists/3/waveform").get_json()["audio_version"]
        self.put(client, WAV + b"x")
        assert v1 and client.get("/api/cue_lists/3/waveform").get_json()["audio_version"] not in (None, v1)

    def test_a_file_placed_by_hand_is_served(self, client, store):
        (store / "take 1.wav").write_bytes(WAV)
        assert client.get("/api/cue_lists/3/audio").data == WAV

    def test_none_or_unknown_list_is_404(self, client, store):
        assert client.get("/api/cue_lists/3/audio").status_code == 404
        assert client.get("/api/cue_lists/9/audio").status_code == 404
        assert self.put(client, b"").status_code in (400, 411)

    def test_paths_outside_the_audio_dir_are_refused(self, client, store, tmp_path):
        data = app._load_cue_lists()
        data["cue_lists"][0]["audio_file"] = "../secret.wav"
        data["cue_lists"][0]["audio_stored"] = "../secret.wav"
        app._save_cue_lists(data)
        (tmp_path / "secret.wav").write_bytes(WAV)
        assert client.get("/api/cue_lists/3/audio").status_code == 404


class TestInitialLiveLook:
    """initial: "live" starts the preview from the rig's levels: read once,
    never written. The other tripwires stay armed throughout."""

    BLUE = {1: 0, 2: 0, 3: 255, 8: 255, 9: 0, 10: 0, 11: 255}    # both fixtures blue, Pro H dimmer up

    @pytest.fixture
    def live(self, monkeypatch, client):
        reads = []

        def read(max_ch=None):
            reads.append(max_ch)
            return dict(self.BLUE)
        monkeypatch.setattr(app, "get_current_channel_values", read)
        monkeypatch.setattr(app, "_qlc_consecutive_timeouts", 0)
        return reads

    def test_dark_by_default_and_the_rig_is_not_read(self, client):
        code, data = post(client, {"cues": [], "end_ms": 1000})
        assert code == 200 and data["initial"] == "dark" and data["initial_note"] is None
        assert frame_at(data, 0) == [[0, 0, 0, 0, 0.0], [0, 0, 0, 0, 0.0]]

    def test_starts_from_the_live_look(self, client, live):
        code, data = post(client, {"cues": [], "end_ms": 1000, "initial": "live"})
        assert code == 200 and data["initial"] == "live" and data["initial_note"] is None
        assert frame_at(data, 0)[0][:3] == [0, 0, 255]
        assert frame_at(data, 0)[1][:3] == [0, 0, 255]
        assert live == [None]                                     # read once per preview

    def test_a_fade_starts_from_the_live_look(self, client, live):
        code, data = post(client, {"cues": [{"at": 1000, "scene": "Red wash", "fade": 1000}],
                                   "end_ms": 3000, "initial": "live"})
        assert code == 200
        r, g, b = frame_at(data, 1500)[0][:3]
        assert 100 < r < 160 and 100 < b < 160 and g == 0       # halfway from blue to red
        assert frame_at(data, 2500)[0][:3] == [255, 0, 0]

    def test_qlc_not_answering_starts_dark_without_reading(self, monkeypatch, client):
        monkeypatch.setattr(app, "_qlc_consecutive_timeouts", 3)  # the tripwire on the read stays armed
        code, data = post(client, {"cues": [], "end_ms": 1000, "initial": "live"})
        assert code == 200 and data["initial"] == "dark" and "isn't answering" in data["initial_note"]
        assert frame_at(data, 0)[0][:3] == [0, 0, 0]

    def test_a_failed_read_starts_dark(self, monkeypatch, client, live):
        monkeypatch.setattr(app, "get_current_channel_values", lambda max_ch=None: {})
        code, data = post(client, {"cues": [], "end_ms": 1000, "initial": "live"})
        assert data["initial"] == "dark" and "Couldn't read" in data["initial_note"]

    def test_bad_initial_is_refused(self, client):
        code, data = post(client, {"cues": [], "initial": "yesterday"})
        assert code == 400 and "initial" in data["error"]


# ── cue stacks: GO in the drawer without going live (#204) ──────────────────

def stack_cue(cid, pairs, fade=0, out=None, delay=0, follow=None, fx=None, note=None):
    return {"id": cid, "pairs": dict(pairs), "fade_ms": fade, "fade_out_ms": out, "delay_ms": delay,
            "follow_ms": follow, "fx_ops": fx or [], "note": note}


def run_stack(stack, gos, end_ms, step_ms=50, **kw):
    sim = Sim(by_ops, **kw)
    sim.set_stack(stack)
    cues = [{"at_ms": at, "stack_go": i} for at, i in gos]
    return sim, dict(sim.run(cues, start_ms=0, end_ms=end_ms, step_ms=step_ms))


class TestStackSim:
    def test_go_fades_in(self):
        _, out = run_stack([stack_cue("a", {1: 200}, fade=1000)], [(0, 0)], 1500)
        assert out[0][1] == 0 and out[500][1] == 100 and out[1000][1] == 200

    def test_fade_out_time_for_channels_going_down(self):
        stack = [stack_cue("a", {1: 200}), stack_cue("b", {1: 0, 2: 200}, fade=2000, out=0)]
        _, out = run_stack(stack, [(0, 0), (1000, 1)], 3500)
        assert out[1000][1] == 0                 # down: the fade-out time (a snap)
        assert out[2000][2] == 100               # up: the fade time
        assert out[3000][2] == 200

    def test_delay_waits_before_the_fade(self):
        _, out = run_stack([stack_cue("a", {1: 255}, delay=500)], [(0, 0)], 1000)
        assert out[450].get(1, 0) == 0 and out[500][1] == 255

    def test_follow_goes_on_by_itself(self):
        stack = [stack_cue("a", {1: 200}, fade=1000, follow=500), stack_cue("b", {2: 255})]
        sim, out = run_stack(stack, [(0, 0)], 2500)
        assert out[1450].get(2, 0) == 0 and out[1500][2] == 255
        assert [(e["at_ms"], e["cue"], e["via"]) for e in sim.events] == [(0, 0, "go"), (1500, 1, "follow")]

    def test_a_go_stops_the_fade_where_it_got_to(self):
        stack = [stack_cue("a", {1: 200}, fade=1000), stack_cue("b", {2: 255})]
        _, out = run_stack(stack, [(0, 0), (500, 1)], 2000)
        assert out[2000][1] == 100 and out[2000][2] == 255

    def test_a_go_cancels_a_waiting_follow_and_delay(self):
        stack = [stack_cue("a", {1: 200}, fade=1000, follow=500), stack_cue("b", {2: 255}),
                 stack_cue("c", {3: 255}, delay=1000)]
        sim, out = run_stack(stack, [(0, 0), (1200, 2), (1300, 0)], 4000)
        assert [e["via"] for e in sim.events] == ["go", "go", "go", "follow"]   # only cue a's second follow
        assert out[4000].get(3, 0) == 0          # c's delayed fade never came

    def test_a_cue_without_a_look_does_nothing(self):
        stack = [stack_cue("a", {1: 200}), stack_cue("b", {}, note="Cue 2 has no look: Missing scene 9")]
        sim, out = run_stack(stack, [(0, 0), (500, 1)], 1000)
        assert out[1000][1] == 200
        assert sim.events[1]["moved"] is False and "no look" in sim.events[1]["notes"][0]

    def test_effects_stop_then_start_on_the_go(self):
        fx = [("note", "stopped all"), ("note", "started wave")]
        sim, _ = run_stack([stack_cue("a", {1: 1}, fx=fx)], [(0, 0)], 100)
        assert sim.events[0]["notes"] == ["stopped all", "started wave"]

    def test_cuts_at_the_go_and_the_fade_start(self):
        sim, _ = run_stack([stack_cue("a", {1: 255}, delay=250)], [(0, 0)], 500)
        assert sim.cuts == [0, 250]


STACK = [
    {"id": "c1", "number": 1, "label": "Red", "look": {"scene_id": "5"}, "fade_ms": 1000, "follow_ms": 500},
    {"id": "c2", "number": 2, "label": "Dark", "look": {"values": {"1": 0, "2": 0, "3": 0}}, "fade_ms": 0},
    {"id": "c3", "number": 3, "label": "Gone", "look": {"scene_id": "99"}},
]


class TestStackEndpoint:
    def test_go_and_follow(self, client):
        code, data = post(client, {"stack": {"cues": STACK}, "gos": [{"at_ms": 0, "cue": "c1"}],
                                   "end_ms": 3000, "step_ms": 100})
        assert code == 200, data
        assert [c["id"] for c in data["stack"]] == ["c1", "c2", "c3"]
        # Each cue's look per fixture, for the Jump to… swatch picker.
        colors = [c["colors"] for c in data["stack"]]
        assert colors[0] and colors[0][0] == "#ff0000"
        assert colors[2] == []                                    # missing scene: nothing to show
        assert 120 < frame_at(data, 500)[0][0] < 136              # halfway into the 1 s fade
        assert frame_at(data, 1400)[0][:3] == [255, 0, 0]
        assert frame_at(data, 1500)[0][:3] == [0, 0, 0]          # cue 2 followed at 1 s + 0.5 s
        assert [(e["cue"], e["via"]) for e in data["events"]] == [(0, "go"), (1, "follow")]

    def test_a_missing_scene_is_a_note_and_the_go_does_nothing(self, client):
        gos = [{"at_ms": 0, "cue": 2}, {"at_ms": 500, "cue": "c3"}]
        code, data = post(client, {"stack": {"cues": STACK}, "gos": gos, "end_ms": 1000})
        ev = data["events"][-1]
        assert ev["moved"] is False and "no look" in ev["notes"][0]

    def test_bad_gos_are_reported(self, client):
        gos = [{"at_ms": 0, "cue": "nope"}, {"cue": "c1"}]
        code, data = post(client, {"stack": {"cues": STACK}, "gos": gos, "end_ms": 1000})
        assert code == 200 and len(data["cue_errors"]) == 2 and not data["events"]

    def test_stored_stack(self, client, monkeypatch, tmp_path):
        monkeypatch.setattr(app, "CUE_STACKS_FILE", tmp_path / "cue_stacks.json")
        app._save_cue_stacks({"next_id": 2, "stacks": [{"id": 1, "name": "Act 1", "cues": STACK}]})
        code, data = post(client, {"cue_stack": "Act 1", "gos": [{"at_ms": 0, "cue": 2}], "end_ms": 500})
        assert code == 200 and data["events"][0]["cue"] == 1
        assert post(client, {"cue_stack": "Nope", "gos": []})[0] == 404

    def test_cues_and_a_stack_together_is_refused(self, client):
        assert post(client, {"cues": [], "stack": {"cues": STACK}})[0] == 400
