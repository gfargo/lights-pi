"""An effect that starts with a fade crossfades from what the lights show
into itself instead of switching at once: the pure blend, the virtual rig,
a cue's fade, and the start route."""
import app as app_module
import effects
from preview_sim import Sim


class TestFadeIn:
    def test_starts_at_the_base_and_lands_on_the_frame(self):
        frame, base = {1: 200, 2: 0}, {1: 0, 2: 100}
        assert effects.fade_in(frame, base, 0) == {1: 0, 2: 100}
        assert effects.fade_in(frame, base, 0.5) == {1: 100, 2: 50}
        assert effects.fade_in(frame, base, 1) == frame
        assert effects.fade_in(frame, base, 3) == frame

    def test_eased(self):
        assert effects.fade_in({1: 200}, {1: 0}, 0.25)[1] < 50       # slow out of the start

    def test_nothing_underneath_comes_up_from_zero(self):
        assert effects.fade_in({7: 255}, {}, 0.5)[7] in (127, 128)


def _cue(at_ms, *ops):
    return {"at_ms": at_ms, "action": "test", "parameters": {"ops": list(ops)}, "groups": None}


def _run(cues, end_ms, step_ms=500):
    return dict(Sim(lambda c, levels: c["parameters"]["ops"]).run(cues, start_ms=0, end_ms=end_ms, step_ms=step_ms))


RED = {"id": 9, "type": "color_cycle", "mode": "together", "colors": ["#ff0000", "#ff0000", "#ff0000"],
       "size": 1.0, "spread": 0.0, "beats": 4, "hold": 0.0, "speed": {"mode": "bpm", "bpm": 60}}
PLAN = [{"dimmer": None, "brightness": [], "rgb": (1, 2, 3)}]


class TestVirtualRig:
    def test_the_effect_fades_in_over_the_look(self):
        out = _run([_cue(0, ("set", [(1, 0), (2, 0), (3, 200)])), _cue(1000, ("effect", RED, PLAN, 2000))], 3000)
        assert (out[1000][1], out[1000][3]) == (0, 200)                 # the start: the look
        assert (out[2000][1], out[2000][3]) == (127, 100)               # half way
        assert (out[3000][1], out[3000][3]) == (255, 0)                 # the effect

    def test_no_fade_switches_at_once(self):
        out = _run([_cue(0, ("set", [(3, 200)])), _cue(1000, ("effect", RED, PLAN))], 1000)
        assert (out[1000][1], out[1000][3]) == (255, 0)

    def test_a_restart_does_not_fade(self):
        out = _run([_cue(0, ("effect", RED, PLAN)), _cue(1000, ("effect", RED, PLAN, 2000))], 1000)
        assert out[1000][1] == 255


class TestCue:
    def test_a_late_start_fades_for_what_is_left(self):
        action = {"action": "start_effect", "parameters": {"effect": "X", "fade_ms": 4000}}
        assert app_module._late_action(action, 1500)["parameters"]["fade_ms"] == 2500
        assert app_module._late_action(action, 9000)["parameters"]["fade_ms"] == 0

    def test_its_fade_counts_as_the_cue_landing(self):
        assert app_module._cue_fade_ms({"action": "start_effect", "parameters": {"effect": "X", "fade_ms": 3000}}) == 3000

    def test_the_fade_reaches_the_runner(self, monkeypatch):
        seen = {}
        monkeypatch.setattr(app_module, "_fx_start", lambda ref, fade_ms=0: seen.update(ref=ref, fade=fade_ms)
                            or {"name": ref})
        out = app_module.execute_lighting_action({"action": "start_effect",
                                                  "parameters": {"effect": "Storm", "fade": "2.5s"}})
        assert out["success"] and seen == {"ref": "Storm", "fade": 2500}


class TestFadeOut:
    def test_starts_at_the_frame_and_lands_on_the_look(self):
        frame, base = {1: 200, 2: 0}, {1: 0, 2: 100}
        assert effects.fade_out(frame, base, 0) == frame
        assert effects.fade_out(frame, base, 0.5) == {1: 100, 2: 50}
        assert effects.fade_out(frame, base, 1) == {1: 0, 2: 100}
        assert effects.fade_out(frame, base, 3) == {1: 0, 2: 100}

    def test_nothing_underneath_goes_down_to_zero(self):
        assert effects.fade_out({7: 255}, {}, 1) == {7: 0}


class TestVirtualRigFadeOut:
    def test_the_effect_fades_back_to_the_look(self):
        out = _run([_cue(0, ("set", [(1, 0), (2, 0), (3, 200)]), ("effect", RED, PLAN)),
                    _cue(1000, ("effect_stop", 9, 2000))], 3500)
        assert (out[1000][1], out[1000][3]) == (255, 0)                 # the stop: still the effect
        assert (out[2000][1], out[2000][3]) == (128, 100)               # half way
        assert (out[3000][1], out[3000][3]) == (0, 200)                 # the look
        assert (out[3500][1], out[3500][3]) == (0, 200)

    def test_stop_all_fades_too(self):
        out = _run([_cue(0, ("set", [(1, 0), (2, 0), (3, 200)]), ("effect", RED, PLAN)), _cue(1000, ("effect_stop", None, 2000))], 2000)
        assert (out[2000][1], out[2000][3]) == (128, 100)

    def test_no_fade_switches_at_once(self):
        out = _run([_cue(0, ("set", [(1, 0), (2, 0), (3, 200)]), ("effect", RED, PLAN)), _cue(1000, ("effect_stop", 9))], 1000)
        assert (out[1000][1], out[1000][3]) == (0, 200)

    def test_a_start_after_it_faded_out_fades_in_again(self):
        out = _run([_cue(0, ("set", [(1, 0), (2, 0), (3, 200)]), ("effect", RED, PLAN)), _cue(500, ("effect_stop", 9, 500)),
                    _cue(2000, ("effect", RED, PLAN, 2000))], 3000)
        assert (out[2000][1], out[2000][3]) == (0, 200)
        assert (out[3000][1], out[3000][3]) == (127, 100)


class TestStop:
    def test_a_fade_marks_the_effect_and_keeps_it_running(self, monkeypatch):
        run = {"effect": {"id": 3, "name": "Storm"}, "channels": [1, 2, 3]}
        monkeypatch.setattr(app_module, "_fx_running", {3: run})
        monkeypatch.setattr(app_module, "_fx_base", {1: 10})
        assert app_module._fx_stop("Storm", fade_ms=1500) == ["Storm"]
        now = app_module._fx_running[3]
        assert now["stop_ms"] == 1500 and now["effect"] is run["effect"]
        assert app_module._fx_base == {1: 10}                   # the look underneath stays for the fade

    def test_the_finish_stops_it_unless_it_was_restarted(self, monkeypatch):
        writes = []
        monkeypatch.setattr(app_module, "set_channel_values", writes.append)
        run = {"effect": {"id": 3, "name": "Storm"}, "channels": [1], "stop_ms": 1000, "stop_at": 0}
        monkeypatch.setattr(app_module, "_fx_running", {3: {**run}})
        monkeypatch.setattr(app_module, "_fx_base", {1: 10})
        app_module._fx_finish_stop(3, run)                       # not the running one: a restart
        assert 3 in app_module._fx_running
        app_module._fx_finish_stop(3, app_module._fx_running[3])
        assert app_module._fx_running == {} and app_module._fx_base == {} and writes == []

    def test_a_cue_passes_its_fade(self, monkeypatch):
        seen = {}
        monkeypatch.setattr(app_module, "_fx_stop", lambda ref=None, fade_ms=0, **kw: seen.update(ref=ref, fade=fade_ms)
                            or ["Storm"])
        out = app_module.execute_lighting_action({"action": "stop_effect", "parameters": {"effect": "Storm", "fade": "3s"}})
        assert out["success"] and seen == {"ref": "Storm", "fade": 3000} and out["output"].startswith("Fading out")

    def test_late_and_landing(self):
        action = {"action": "stop_effect", "parameters": {"fade_ms": 4000}}
        assert app_module._late_action(action, 1000)["parameters"]["fade_ms"] == 3000
        assert app_module._cue_fade_ms(action) == 4000
        assert app_module._validate_cue_action({"action": "stop_effect", "parameters": {"fade": "soon"}})


class TestEffectDefaults:
    """An effect's own fade_in_ms / fade_out_ms, for starts and stops that
    don't give a fade."""

    def test_saved_with_the_effect(self):
        out, err = effects.normalize({"name": "Glow", "type": "dimmer_wave", "fade_in_ms": 2000, "fade_out_ms": 4500})
        assert err is None and (out["fade_in_ms"], out["fade_out_ms"]) == (2000, 4500)
        out, _ = effects.normalize({"name": "Glow"})
        assert (out["fade_in_ms"], out["fade_out_ms"]) == (0, 0)
        assert effects.normalize({"name": "Glow", "fade_out_ms": -1})[1]
        assert effects.normalize({"name": "Glow", "fade_in_ms": 4_000_000})[1]

    def test_a_patch_keeps_them(self):
        old, _ = effects.normalize({"name": "Glow", "fade_out_ms": 3000})
        out, _ = effects.normalize({"size": 0.5}, existing={"id": 4, **old})
        assert out["fade_out_ms"] == 3000

    def test_times_in_a_body(self):
        body, err = app_module._fx_body_fades({"name": "Glow", "fade_in": "2s", "fade_out": "1.5s"})
        assert err is None and (body["fade_in_ms"], body["fade_out_ms"]) == (2000, 1500)
        assert app_module._fx_body_fades({"fade_out": "soon"})[1]

    def test_a_stop_without_a_fade_uses_each_effects_own(self, monkeypatch):
        slow = {"effect": {"id": 1, "name": "Slow", "fade_out_ms": 1500}, "channels": [1]}
        cut = {"effect": {"id": 2, "name": "Cut"}, "channels": [2]}
        monkeypatch.setattr(app_module, "_fx_running", {1: slow, 2: cut})
        monkeypatch.setattr(app_module, "_fx_base", {1: 0, 2: 40})
        writes = []
        monkeypatch.setattr(app_module, "set_channel_values", writes.append)
        assert sorted(app_module._fx_stop(None, fade_ms=None)) == ["Cut", "Slow"]
        assert list(app_module._fx_running) == [1] and app_module._fx_running[1]["stop_ms"] == 1500
        assert writes == [[(2, 40)]]                                    # the cut one is back on the look

    def test_a_given_fade_wins_and_internal_stops_stay_instant(self, monkeypatch):
        run = {"effect": {"id": 1, "name": "Slow", "fade_out_ms": 1500}, "channels": [1]}
        monkeypatch.setattr(app_module, "_fx_running", {1: {**run}})
        monkeypatch.setattr(app_module, "_fx_base", {1: 0})
        monkeypatch.setattr(app_module, "set_channel_values", lambda v: None)
        app_module._fx_stop(1, fade_ms=4000)
        assert app_module._fx_running[1]["stop_ms"] == 4000
        monkeypatch.setattr(app_module, "_fx_running", {1: {**run}})
        app_module._fx_stop(1)                                           # blackout, delete, ...: at once
        assert app_module._fx_running == {}

    def test_timeline_timing(self, monkeypatch):
        saved = [{"id": 1, "name": "Slow", "fade_in_ms": 3000, "fade_out_ms": 8000},
                 {"id": 2, "name": "Other", "fade_out_ms": 60000}]
        monkeypatch.setattr(app_module, "_load_effects", lambda: {"effects": saved, "next_id": 3})
        start = {"at_ms": 1000, "action": "start_effect", "parameters": {"effect": "Slow"}}
        stop_all = {"at_ms": 5000, "action": "stop_effect", "parameters": {}}
        assert app_module._cue_fade_ms(start) == 3000
        assert app_module._cue_fade_ms({"action": "stop_effect", "parameters": {"effect": "Slow"}}) == 8000
        # A stop of all counts only what the timeline started, not every saved effect.
        assert app_module._cue_fades_end_ms([start, stop_all]) == 13000
        late = app_module._late_action(start, 1000)
        assert late["parameters"]["fade_ms"] == 2000

    def test_the_virtual_rig_fades_each_by_its_own(self):
        slow = {**RED, "fade_out_ms": 2000}
        out = _run([_cue(0, ("set", [(1, 0), (2, 0), (3, 200)]), ("effect", slow, PLAN)),
                    _cue(1000, ("effect_stop", None, None))], 2000)
        assert (out[2000][1], out[2000][3]) == (128, 100)
