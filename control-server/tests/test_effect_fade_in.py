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
