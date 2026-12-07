"""A timeline runs until its last fade lands, and a cue replayed part-way
through (Go from the middle, a jump, a resume) only fades for what's left."""
import asyncio

import app as app_module
import pytest
from app import _cue_fade_ms, _cue_fades_end_ms, _cue_list_length_ms, _late_action
from cue_stack import timeline_length_ms


def pal(at, fade=None, name="Blue"):
    params = {"palette": name}
    if fade is not None:
        params["fade_ms"] = fade
    return {"at_ms": at, "action": "apply_palette", "parameters": params}


def scene(at, fade=None, name="Warm"):
    params = {"scene": name}
    if fade is not None:
        params["fade"] = fade
    return {"at_ms": at, "action": "activate_scene", "parameters": params}


class TestCueFade:
    @pytest.mark.parametrize("cue, ms", [
        (pal(0, 12000), 12000),
        (pal(0, "12s"), 12000),
        (pal(0), 0),
        (scene(0, "0:03"), 3000),
        ({"at_ms": 0, "action": "fade", "parameters": {"duration": "2.5", "target": "0"}}, 2500),
        ({"at_ms": 0, "action": "fade", "parameters": {"duration": "nope"}}, 3000),
        ({"at_ms": 0, "action": "strobe", "parameters": {"rate": 5}}, 0),
    ])
    def test_fades(self, cue, ms):
        assert _cue_fade_ms(cue) == ms

    def test_a_scene_without_its_own_fade_uses_the_scenes(self):
        assert _cue_fade_ms(scene(0), lambda ref: 4000 if ref == "Warm" else 0) == 4000
        assert _cue_fade_ms(scene(0, 0), lambda ref: 4000) == 0          # its own 0 wins

    def test_the_last_fade_to_land(self):
        cues = [pal(0, 30000), pal(10000, 1000), pal(298000, 12000)]
        assert _cue_fades_end_ms(cues) == 310000

    def test_an_early_long_fade_can_end_last(self):
        assert _cue_fades_end_ms([pal(0, 50000), pal(20000, 0)]) == 50000


class TestLength:
    def test_the_fade_outlasts_the_song(self):
        # The song ends at 4:59; the blackout at 4:58 fades for 12 s.
        assert timeline_length_ms(298000, 299000, 310000) == 310000

    def test_the_song_outlasts_the_fade(self):
        assert timeline_length_ms(100000, 200000, 112000) == 200000

    def test_a_cue_list_without_a_song(self):
        cl = {"id": 999999, "duration_ms": 298000, "cues": [pal(0, 1000), pal(298000, 12000)]}
        assert _cue_list_length_ms(cl) == 310000


class TestLateAction:
    def test_part_way_through_a_fade_only_the_rest_runs(self):
        out = _late_action(pal(0, 4000), 1500)
        assert out["parameters"]["fade_ms"] == 2500

    def test_after_the_fade_it_snaps(self):
        out = _late_action(pal(0, 3750), 48000)
        assert out["parameters"]["fade_ms"] == 0

    def test_a_scene_with_its_scene_fade(self):
        out = _late_action(scene(0), 1000, lambda ref: 3000)
        assert out["parameters"]["fade_ms"] == 2000 and "fade" not in out["parameters"]

    def test_a_brightness_fade(self):
        cue = {"at_ms": 0, "action": "fade", "parameters": {"duration": "4", "target": "0"}}
        assert _late_action(cue, 1000)["parameters"]["duration"] == 3.0

    def test_on_time_and_other_actions_are_untouched(self):
        cue = pal(0, 4000)
        assert _late_action(cue, 0) is cue
        strobe = {"at_ms": 0, "action": "strobe", "parameters": {"rate": 5}}
        assert _late_action(strobe, 5000) is strobe

    def test_the_cue_itself_is_not_changed(self):
        cue = pal(0, 4000)
        _late_action(cue, 1000)
        assert cue["parameters"]["fade_ms"] == 4000


class TestStartPartWay:
    """Go from the middle: the look at that point arrives without fading in again."""

    def _run(self, monkeypatch, cues, at_ms):
        fired = []

        def record(action_data, target_groups=None, **kw):
            fired.append((action_data["parameters"].get("palette"), action_data["parameters"].get("fade_ms")))

        monkeypatch.setattr(app_module, "execute_lighting_action", record)
        virtual = [0.0]

        def now():
            return virtual[0]

        async def sleep(seconds):
            virtual[0] += max(seconds, 0.01)
            if virtual[0] > 600:
                raise RuntimeError("runaway test clock")

        entry = {"clock": app_module.cue_transport.new_clock(at_ms, 0.0), "end_ms": 0}
        asyncio.run(app_module._run_cue_list_async(41, cues, now=now, sleep=sleep, entry=entry))
        return fired

    def test_well_after_the_cue_it_snaps(self, monkeypatch):
        fired = self._run(monkeypatch, [pal(0, 3750, "Dark"), pal(60000, 12000, "Black")], 48000)
        assert fired[0] == ("Dark", 0)
        assert fired[1] == ("Black", 12000)          # the next cue still fades as written

    def test_inside_the_fade_it_finishes_on_time(self, monkeypatch):
        fired = self._run(monkeypatch, [pal(0, 4000, "Dark")], 1000)
        assert fired == [("Dark", 3000)]

    def test_from_the_top_it_fades_as_written(self, monkeypatch):
        fired = self._run(monkeypatch, [pal(0, 4000, "Dark")], 0)
        assert fired == [("Dark", 4000)]
