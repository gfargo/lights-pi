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
