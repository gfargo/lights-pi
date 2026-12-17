"""The flash limits' decisions (flash_limits.py), with no server around them."""
import math
from pathlib import Path

import fixture_definitions
import flash_limits as fl
import pytest

DIMMER = fl.Light("Front", dimmers=(1,))
PAR = fl.Light("Par", dimmers=(1,), colours=(2, 3, 4))


def effect(**kw):
    return {"id": 1, "name": "E", "type": "dimmer_pulse", "spread": 0.0, "beats": 1.0, "size": 1.0,
            "speed": {"mode": "bpm", "bpm": 120}, **kw}


def plan(light, n=1):
    return [{"id": i, "dimmer": light.dimmers[0] if light.dimmers else None, "brightness": [],
             "rgb": light.colours[:3] or None} for i in range(n)]


def job(*cues, **kw):
    return {"cues": [{"at_ms": at, "ops": list(ops)} for at, *ops in cues], **kw}


def blink(period_ms, n=40, ch=1, start=0, top=255, bottom=0):
    return job(*((start + i * period_ms / 2, ("set", [(ch, bottom if i % 2 else top)])) for i in range(n)))


def check(*jobs, lights=(DIMMER,), **kw):
    return fl.simulate(list(jobs), list(lights), 3.0, **kw)


class TestOrigins:
    def test_local_has_none_ai_and_the_unknown_do(self):
        assert fl.limits_for("local") is None
        assert fl.limits_for("ai").max_hz == 3
        assert fl.limits_for("remote").max_hz == 3


class TestStrobe:
    @pytest.mark.parametrize("rate,hz", [(12, 12), ("12hz", 12), (" 2.5 ", 2.5), ("off", 0), (None, 0), (-4, 0),
                                         (float("nan"), 0), ([], 0), (True, 1)])
    def test_rate(self, rate, hz):
        assert fl.parse_rate(rate) == hz

    def test_levels(self):
        assert fl.strobe_level_hz(0) == fl.strobe_level_hz(9) == 0
        assert fl.strobe_level_hz(255) == 20
        assert fl.strobe_level_cap(3) == 46 and fl.strobe_level_hz(46) <= 3

    @pytest.mark.parametrize("level,out", [(0, 0), (9, 9), (30, 30), (46, 46), (47, 47), (48, 46), (255, 46), (999, 46)])
    def test_clamp(self, level, out):
        assert fl.clamp_strobe(level, 3) == out

    def test_the_apps_three_hz_is_allowed(self):
        import app
        assert fl.clamp_strobe(app._strobe_dmx_value(3), 3) == app._strobe_dmx_value(3)

    def test_an_open_shutter_is_not_a_strobe(self):
        assert fl.clamp_strobe(255, 3, steady=((250, 255),)) == 255
        assert fl.clamp_strobe(249, 3, steady=((250, 255),)) == 46

    def test_fast_to_slow(self):
        assert fl.clamp_strobe(10, 3, fast_first=True) == fl.strobe_level_cap(3, True) == 217
        assert fl.clamp_strobe(230, 3, fast_first=True) == 230
        assert fl.strobe_level_hz(217, (), True) <= 3


class TestSwings:
    def flips(self, tracker, n, gap):
        out = []
        for i in range(n):
            pairs = [(1, 0 if i % 2 else 255)]
            out.append(tracker.check(pairs, i * gap))
            if out[-1] is None:
                tracker.add(pairs, i * gap)
        return out

    def test_three_up_then_no_more(self):
        assert self.flips(fl.SwingTracker(), 8, 0.05) == [None] * 6 + [1, None]

    def test_three_a_second_for_ever(self):
        assert set(self.flips(fl.SwingTracker(), 60, 0.1671)) == {None}

    def test_small_steps_are_not_swings(self):
        t = fl.SwingTracker()
        for i in range(50):
            assert t.check([(1, 100 + 20 * (i % 2))], 0) is None
            t.add([(1, 100 + 20 * (i % 2))], 0)

    def test_a_slow_climb_in_small_steps_is_one_swing(self):
        c = fl.FlashCounter()
        assert sum(c.add(v, 0) for v in range(0, 256, 5)) == 1

    def test_channels_are_counted_apart(self):
        t = fl.SwingTracker()
        for ch in range(1, 30):
            assert t.check([(ch, 255)], 0) is None
            t.add([(ch, 255)], 0)


class TestSimulation:
    def test_blinking(self):
        assert "more than 3 times in a second" in check(blink(200))
        assert check(blink(340)) is None and check(blink(1000)) is None

    def test_exactly_three_a_second_is_allowed(self):
        assert check(blink(1000 / 3)) is None

    def test_a_shallow_blink_is_not_a_flash(self):
        assert check(blink(100, top=255, bottom=235)) is None

    def test_colour_changes_count_like_level(self):
        red, blue = ("set", [(2, 255), (4, 0)]), ("set", [(2, 0), (4, 255)])
        fast = job(*((i * 80, red if i % 2 else blue) for i in range(60)))
        assert check(fast, lights=[PAR])
        assert check(job((0, ("set", [(1, 0)])), *((c["at_ms"] + 1, *c["ops"]) for c in fast["cues"])),
                     lights=[PAR]) is None, "the dimmer is down: nothing to see"

    def test_a_strobe_level_and_a_dimmer_strobe(self):
        light = fl.Light("S", dimmers=(1,), strobe=5)
        assert "Hz" in check(job((0, ("set", [(5, 200)]))), lights=[light])
        assert check(job((0, ("set", [(5, 40)]))), lights=[light]) is None
        assert check(job((0, ("flash", [1], 12.0))))
        assert check(job((0, ("flash", [1], 3.02)))) is None

    def test_a_chase(self):
        def chase(hold):
            steps = [{"pairs": [(1, v)], "fade_ms": 0, "hold_ms": hold} for v in (255, 0)]
            return job((0, ("chase", "1", steps, iter([0, 1] * 500))))
        assert check(chase(60)) and check(chase(500)) is None

    def test_only_the_window_asked_for(self):
        late = blink(100, start=30_000)
        assert check(late) is None and check({**late, "start_ms": 29_000})


class TestEffects:
    @pytest.mark.parametrize("beats,stopped", [(0.25, True), (0.5, True), (1, False), (4, False)])
    def test_speed(self, beats, stopped):
        assert bool(check(job((0, ("effect", effect(beats=beats), plan(DIMMER), 0))))) is stopped

    def test_a_pulse_between_two_samples_is_still_found(self):
        fast = effect(beats=0.0625, speed={"mode": "bpm", "bpm": 187.5})       # 50 Hz: every sample alike
        assert "50 times" in check(job((0, ("effect", fast, plan(DIMMER), 0))))

    def test_a_colour_cycle_flashes_once_for_two_colours(self):
        cycle = effect(type="color_cycle", colors=["#ff0000", "#0000ff", "#00ff00", "#ffffff"], size=1.0)
        fx = [{**plan(PAR)[0], "cycle": [(255, 0, 0), (0, 0, 255)]}]
        assert fl.effect_hz({**cycle, "speed": {"mode": "time", "bpm": 120, "seconds": 0.5}}, None, 4) == pytest.approx(1)
        assert check(job((0, ("effect", {**cycle, "speed": {"mode": "time", "bpm": 120, "seconds": 0.1}}, fx, 0))), lights=[PAR])

    def test_two_slow_ones_add_up(self):
        one = ("effect", effect(id=1, type="dimmer_wave", beats=1.2), plan(PAR), 0)  # 1.7 Hz on the dimmer
        two = ("effect", effect(id=2, type="color_cycle", colors=["#ff0000", "#0000ff"], hold=1.0,
                                speed={"mode": "time", "bpm": 120, "seconds": 0.25}),
               [{**plan(PAR)[0], "cycle": [(255, 0, 0), (0, 0, 255)]}], 0)        # 2 Hz of colour
        assert check(job((0, one)), lights=[PAR]) is None and check(job((0, two)), lights=[PAR]) is None
        assert check(job((0, one, two)), lights=[PAR])

    def test_no_speed_at_all_is_fast(self):
        assert fl.effect_hz(effect(beats=0), 120) == math.inf


def rig_of(n):
    return [fl.Light(f"Light {i}", dimmers=(i + 1,)) for i in range(n)]


def across(n, **kw):
    """One effect over *n* lights, a whole cycle across the line."""
    fx = [{"id": i, "dimmer": i + 1, "brightness": [], "rgb": None} for i in range(n)]
    return job((0, ("effect", effect(**{"spread": 1.0, **kw}), fx, 0)))


class TestTheRigAsAWhole:
    """Lights that each stay under 3 a second, flashing the room in turn."""

    @pytest.mark.parametrize("n", [2, 4, 8])
    def test_a_pulse_going_round(self, n):
        fast = across(n, speed={"mode": "bpm", "bpm": 174})            # 2.9 Hz a light
        assert "the lights, going in turn" in check(fast, lights=rig_of(n))
        assert check(across(n, speed={"mode": "bpm", "bpm": 174}, spread=0.0), lights=rig_of(n)) is None

    @pytest.mark.parametrize("n", [2, 3, 4, 8, 16, 40])
    def test_a_slow_pulse_or_wave_across_it_is_fine(self, n):
        assert check(across(n, beats=8), lights=rig_of(n)) is None
        assert check(across(n, type="dimmer_wave", beats=2), lights=rig_of(n)) is None

    @pytest.mark.parametrize("n", [2, 4, 8])
    @pytest.mark.parametrize("fade", [0, 200])
    def test_a_chase_from_light_to_light_is_fine(self, n, fade):
        steps = [{"pairs": [(ch + 1, 255 * (ch == lit)) for ch in range(n)], "fade_ms": fade, "hold_ms": 500}
                 for lit in range(n)]
        order = iter(list(range(n)) * 50)
        assert check(job((0, ("chase", "1", steps, order))), lights=rig_of(n)) is None

    def test_still_lights_do_not_water_it_down(self):
        assert check(across(2, speed={"mode": "bpm", "bpm": 174}), lights=rig_of(30))

    def test_one_light_among_many_is_not_the_room(self):
        assert fl.rig_turns({0: [(0, 0), (1, 255), (2, 0)], 1: [(0, 255)]}) == []

    def test_a_light_is_as_bright_as_its_brightest_colour(self):
        assert fl._light_level(PAR, {1: 255, 2: 10, 3: 200}) == 200
        assert fl._light_level(PAR, {1: 0, 2: 255}) == 0
        assert fl._light_level(fl.Light("Bar", dimmers=(1, 2)), {1: 255}) == 127.5

    def writes(self, n, gap, count=12):
        """One light up, then down, then the next: how many got through."""
        rig, lights, done = fl.RigSwings(), rig_of(n), 0
        for i in range(count):
            pairs = [(i // 2 % n + 1, 0 if i % 2 else 255)]
            if rig.check(pairs, lights, i * gap):
                break
            rig.add(pairs, i * gap)
            done += 1
        return done

    def test_written_one_after_the_other(self):
        assert self.writes(4, 0.05) == 6, "three up and down, and no fourth"
        assert self.writes(4, 0.2) == 12

    def test_setting_the_lights_one_by_one_is_fine(self):
        rig, lights = fl.RigSwings(), rig_of(12)
        for level in (255, 0):
            for ch in range(1, 13):
                assert not rig.check([(ch, level)], lights, 0)
                rig.add([(ch, level)], 0)


class TestCost:
    def test_out_of_time_is_not_fine(self):
        ticks = iter(range(10_000))
        assert check(blink(1000), clock=lambda: next(ticks)) == fl.TOO_MUCH_TO_CHECK

    def test_too_many_jobs(self):
        assert check(*[blink(1000)] * (fl.MAX_JOBS + 1)) == fl.TOO_MUCH_TO_CHECK

    def test_it_lets_go_of_the_interpreter_as_it_works(self):
        pauses = []
        fl.simulate([blink(1000)], [DIMMER], 3.0, pause=pauses.append)
        assert 50 < len(pauses) < 200 and sum(pauses) < 0.5

    def test_the_jobs_are_left_as_they_were(self):
        j = blink(1000)
        before = repr(j)
        check(j)
        assert repr(j) == before


class TestHelpers:
    def test_busiest_window(self):
        assert fl.busiest_window([0, 100, 200]) is None
        assert fl.busiest_window([0, 60_000, 60_100, 60_200, 60_300, 200_000]) == 60_000

    def test_digest_ignores_key_order(self):
        assert fl.digest({"a": 1, "b": [2]}) == fl.digest({"b": [2], "a": 1}) != fl.digest({"a": 1, "b": [3]})

    def test_rate_window(self):
        w = fl.RateWindow(60)
        for t in (0, 10, 59):
            w.add("k", t)
        assert (w.count("k", 59.5), w.count("k", 60.5), w.count("k", 200), w.count("other", 0)) == (3, 2, 0, 0)
        assert "k" not in w.times

    def test_describe(self):
        assert fl.describe("start_effect", {"effect": "Pulse", "groups": None}) == "Start effect: effect Pulse"
        assert fl.describe("blackout", {}) == "Blackout"
        long = fl.describe("generate_scene", {"description": "x" * 300})
        assert len(long) < 120 and long.endswith("…")

    def test_describe_says_what_is_in_a_batch(self):
        steps = [{"action": "strobe", "parameters": {"rate": 12}}, {"action": "blackout"}]
        assert fl.describe("batch_action", {"actions": steps}) == "Batch action: actions strobe 12; blackout"
        assert fl.describe("batch_action", {"actions": steps * 4}).endswith("; and 2 more")
        assert fl.describe("create_cue_list", {"name": "Show", "cues": [{"at": "0:00", "scene": "Red"}]}) == (
            "Create cue list: name Show, cues (1)")


class TestApprovals:
    def test_once_and_not_after_it_expires(self):
        a = fl.Approvals(ttl_s=10)
        a.add("k", {"x": 1}, 0)
        a.add("late", {"x": 2}, 0)
        assert a.take("k", 5)["x"] == 1 and a.take("k", 5) is None
        assert a.take("late", 10) is None and a.take("never", 0) is None

    def test_only_so_many_are_kept(self):
        a = fl.Approvals()
        for i in range(fl.MAX_APPROVALS + 5):
            a.add(str(i), {}, 0)
        assert len(a.entries) == fl.MAX_APPROVALS and "0" not in a.entries


class TestSteadyShutterRanges:
    def test_from_a_definition(self):
        path = Path(__file__).parent / "fixtures" / "qxf" / "American-DJ-Inno-Scan-LED.qxf"
        modes = fixture_definitions._parse_qxf(path).modes.values()
        steady = [c.steady for m in modes for c in m.channels if c.role == "strobe"]
        assert steady and all(steady) and all(0 <= lo <= hi <= 255 for ranges in steady for lo, hi in ranges)

    def test_it_is_not_in_what_the_api_says(self):
        ch = fixture_definitions.FixtureChannel(0, "Shutter", None, None, None, "strobe", ((0, 7),))
        assert "steady" not in ch.to_dict()


class TestCyclesLimit:
    """How fast an effect may run when its tempo can change under it."""

    def at(self, e, p, lights, cycles):
        """The busiest second of *e* at *cycles* a second, as a Chat request is judged."""
        e = {**e, "speed": {"mode": "bpm", "bpm": 60 * cycles * e["beats"]}}
        return fl.simulate([job((0, ("effect", e, p, 0)))], lights, 3.0)

    def test_a_pulse_is_one_flash_a_cycle(self):
        assert fl.cycles_limit(effect(), plan(DIMMER), [DIMMER], 3.0) == pytest.approx(3.0, abs=0.1)

    def test_one_that_never_flashes_has_none(self):
        assert fl.cycles_limit(effect(type="dimmer_wave", size=0.02), plan(DIMMER), [DIMMER], 3.0) == math.inf

    @pytest.mark.parametrize("kw", [
        {}, {"type": "dimmer_wave"}, {"type": "waterfall", "width": 0.3}, {"spread": 1.0}, {"spread": 0.5}])
    @pytest.mark.parametrize("n", [1, 4])
    def test_at_the_limit_is_fine(self, kw, n):
        lights = rig_of(n)
        p = [{"id": i, "dimmer": i + 1, "brightness": [], "rgb": None} for i in range(n)]
        e = effect(**kw)
        limit = fl.cycles_limit(e, p, lights, 3.0)
        assert 0 < limit <= 3.0
        assert self.at(e, p, lights, limit * 0.98) is None

    def test_a_colour_cycle_counts_its_steps(self):
        steps = [(255, 0, 0), (0, 0, 255), (255, 0, 0), (0, 0, 255)]
        p = [{**plan(PAR)[0], "cycle": steps}]
        e = effect(type="color_cycle", mode="together", hold=0.5)
        assert fl.cycles_limit(e, p, [PAR], 3.0) <= 1.5

    def test_it_lets_go_of_the_interpreter(self):
        rests = []
        fl.cycles_limit(effect(), plan(DIMMER), [DIMMER], 3.0, pause=rests.append)
        assert rests
