"""effects.py: validation, spread order, speed, tap tempo and frames."""
import effects as fx
import pytest


def _effect(**kw):
    e, err = fx.normalize({"name": "E", **kw})
    assert err is None, err
    return e


def test_normalize_defaults_and_errors():
    e = _effect(type="two_color", colors=["f30", "#0040FF"], speed={"mode": "tap", "bpm": 90})
    assert e["colors"] == ["#ff3300", "#0040ff"] and e["speed"] == {"mode": "tap", "bpm": 90.0}
    assert e["beats"] == 4 and e["size"] == 1.0 and e["spread"] == 1.0 and e["order"] == "stage"
    for raw, frag in [({"type": "laser"}, "type"), ({"speed": {"mode": "x"}}, "mode"),
                      ({"speed": {"bpm": 999}}, "bpm"), ({"size": 2}, "size"),
                      ({"type": "two_color", "colors": ["red"]}, "colors"), ({"order": "z"}, "order")]:
        out, err = fx.normalize({"name": "E", **raw})
        assert out is None and frag in err
    assert fx.normalize({"type": "rainbow"})[1] == "name is required"
    patched, _ = fx.normalize({"size": 0.5}, existing={**e, "id": 3})
    assert patched["id"] == 3 and patched["size"] == 0.5 and patched["type"] == "two_color"


def test_find_by_id_name_or_slug():
    es = [{"id": 1, "name": "Front Wave"}, {"id": 2, "name": "Rainbow back"}]
    assert fx.find(es, "2")["id"] == 2 and fx.find(es, "front wave")["id"] == 1
    assert fx.find(es, "rainbow-back")["id"] == 2 and fx.find(es, "nope") is None


def test_stage_order_left_to_right_then_unplaced():
    fixtures = [{"id": 1}, {"id": 2}, {"id": 3}, {"id": 4}]
    positions = {"1": {"x": 9, "y": 0}, "2": {"x": 1, "y": 0}, "3": {"x": 5, "y": 2}}
    assert [f["id"] for f in fx.order_fixtures(fixtures, positions, "stage", False)] == [2, 3, 1, 4]
    assert [f["id"] for f in fx.order_fixtures(fixtures, positions, "stage", True)] == [4, 1, 3, 2]
    assert [f["id"] for f in fx.order_fixtures(fixtures, {}, "fixtures", False)] == [1, 2, 3, 4]


def test_stage_order_keeps_unplaced_in_given_order():
    # Console: unplaced fixtures follow the placed ones in their current order.
    fixtures = [{"id": 7}, {"id": 3}, {"id": 5}, {"id": 1}]
    positions = {"5": {"x": 2, "y": 0}, "1": {"x": 0.5, "y": 1}, "9": {"x": 0, "y": 0}}
    assert [f["id"] for f in fx.order_fixtures(fixtures, positions, "stage", False)] == [1, 5, 7, 3]
    # Same x: the one further back (smaller y) first.
    tie = {"7": {"x": 1, "y": 3}, "3": {"x": 1, "y": 1}}
    assert [f["id"] for f in fx.order_fixtures(fixtures, tie, "stage", False)] == [3, 7, 5, 1]


def test_speed_and_tap_tempo():
    e = _effect(speed={"mode": "audio", "bpm": 80})
    assert fx.bpm_for(e, None, 128) == 128 and fx.bpm_for(e, None, 0) == 80
    assert fx.bpm_for(_effect(speed={"mode": "tap", "bpm": 80}), 100, None) == 100
    taps, bpm = [], None
    for t in (0.0, 0.5, 1.0, 1.5):
        taps, bpm = fx.tap_tempo(taps, t)
    assert bpm == 120.0
    taps, bpm = fx.tap_tempo(taps, 10.0)                  # a long gap starts again
    assert taps == [10.0] and bpm is None
    # 60 bpm, 4 beats a cycle: one cycle every 4 s
    assert fx.advance(0.0, 2.0, 60, 4) == pytest.approx(0.5)


DIM_PLAN = [{"dimmer": 1, "brightness": [1], "rgb": None},
            {"dimmer": 11, "brightness": [11], "rgb": None},
            {"dimmer": 21, "brightness": [21], "rgb": None},
            {"dimmer": 31, "brightness": [31], "rgb": None}]


def test_dimmer_wave_travels_along_the_line():
    e = _effect(type="dimmer_wave", size=1.0, spread=1.0)
    base = {1: 200, 11: 200, 21: 200, 31: 200}
    # The fixture whose phase is at the peak (0.5) is at the base level; the
    # peak moves to later fixtures as the cycles advance: left to right.
    peaks = []
    for cycles in (0.5, 0.75, 1.0, 1.25):
        frame = fx.frame(e, DIM_PLAN, base, cycles)
        peaks.append(max(frame, key=frame.get))
    assert peaks == [1, 11, 21, 31]
    assert fx.frame(e, DIM_PLAN, base, 0.5)[1] == 200          # never brighter than the look
    assert min(fx.frame(e, DIM_PLAN, base, 0.0).values()) == 0  # size 1: down to dark


def test_dimmer_wave_respects_size_and_a_dark_look():
    e = _effect(type="dimmer_wave", size=0.5, spread=0)
    assert fx.frame(e, DIM_PLAN[:1], {1: 200}, 0.0) == {1: 100}
    assert fx.frame(e, DIM_PLAN[:1], {1: 0}, 0.5) == {1: 255}  # dark underneath: moves from full


def test_rgb_only_fixture_keeps_its_hue():
    e = _effect(type="dimmer_wave", size=1.0, spread=0)
    plan = [{"dimmer": None, "brightness": [2, 3, 4], "rgb": (2, 3, 4)}]
    out = fx.frame(e, plan, {2: 200, 3: 100, 4: 0}, 0.25)
    assert out == {2: 100, 3: 50, 4: 0}


def test_pulse_rainbow_and_two_color():
    p = _effect(type="dimmer_pulse", size=1.0, spread=0)
    assert fx.frame(p, DIM_PLAN[:1], {1: 255}, 0.0) == {1: 255}
    assert fx.frame(p, DIM_PLAN[:1], {1: 255}, 0.5) == {1: 0}
    rgb_plan = [{"dimmer": 1, "brightness": [1], "rgb": (2, 3, 4)}]
    r = _effect(type="rainbow", spread=0)
    assert fx.frame(r, rgb_plan, {}, 0.0) == {2: 255, 3: 0, 4: 0}
    assert fx.frame(r, rgb_plan, {}, 1 / 3) == {2: 0, 3: 255, 4: 0}
    two = _effect(type="two_color", colors=["#ff0000", "#0000ff"], spread=0)
    assert fx.frame(two, rgb_plan, {}, 0.0) == {2: 255, 3: 0, 4: 0}
    assert fx.frame(two, rgb_plan, {}, 0.5) == {2: 0, 3: 0, 4: 255}
    assert fx.frame(r, DIM_PLAN[:1], {}, 0.0) == {}            # no RGB: colour effects skip it


# --- Colour cycle --------------------------------------------------------

BLUE, TEAL, GREEN = (0, 48, 255), (0, 160, 160), (0, 255, 64)
RGB_PLAN = [{"dimmer": None, "brightness": [], "rgb": (2, 3, 4)},
            {"dimmer": None, "brightness": [], "rgb": (12, 13, 14)},
            {"dimmer": None, "brightness": [], "rgb": (22, 23, 24)}]


def test_cycle_color_holds_then_crossfades_and_loops():
    cols = [BLUE, TEAL, GREEN]
    assert fx.cycle_color(cols, 0.0) == BLUE
    assert fx.cycle_color(cols, 1 / 3) == pytest.approx(TEAL)
    assert fx.cycle_color(cols, 2 / 3) == pytest.approx(GREEN)
    # Halfway through the last step it's halfway back to the first: a loop.
    assert fx.cycle_color(cols, 5 / 6) == pytest.approx(tuple((g + b) / 2 for g, b in zip(GREEN, BLUE, strict=True)))
    assert fx.cycle_color(cols, 1.0) == BLUE                     # wraps
    # Hold half of each step: still pure blue at a quarter of the step,
    # halfway to teal at three quarters (the fade takes the second half).
    assert fx.cycle_color(cols, 0.25 / 3, hold=0.5) == BLUE
    assert fx.cycle_color(cols, 0.75 / 3, hold=0.5) == pytest.approx(
        tuple((b + t) / 2 for b, t in zip(BLUE, TEAL, strict=True)))
    assert fx.cycle_color([], 0.3) is None and fx.cycle_color([BLUE], 0.7) == BLUE


def test_cycle_color_is_smooth_with_no_jumps():
    cols = [BLUE, TEAL, GREEN, (40, 0, 255)]
    prev = fx.cycle_color(cols, 0.0)
    for i in range(1, 2001):
        cur = fx.cycle_color(cols, i / 2000, hold=0.3)
        assert max(abs(a - b) for a, b in zip(cur, prev, strict=True)) < 4   # no step bigger than a few levels
        prev = cur


def test_cycle_seconds_time_and_beats():
    e = _effect(type="color_cycle", colors=["#0030ff", "#00a0a0", "#00ff40"],
                speed={"mode": "time", "seconds": 90})
    assert e["speed"]["seconds"] == 90 and e["spread"] == 0 and e["hold"] == 0
    assert fx.cycle_seconds(e, 120, 3) == 270                    # three 90 s steps; tempo doesn't matter
    # One colour step a minute: after 30 s the loop is a sixth of the way round.
    assert fx.advance_seconds(0.0, 30, fx.cycle_seconds({**e, "speed": {**e["speed"], "seconds": 60}}, 60, 3)) \
        == pytest.approx(1 / 6)
    beats = _effect(type="color_cycle", colors=["#000", "#fff", "#f00"], beats=8, speed={"bpm": 120})
    assert fx.cycle_seconds(beats, 120, 3) == 12                 # 8 beats at 120 = 4 s a step
    assert fx.cycle_seconds(_effect(beats=4), 60) == 4           # other types: beats only, as before
    assert fx.advance_seconds(0.0, 2.0, fx.cycle_seconds(_effect(beats=4), 60)) == pytest.approx(fx.advance(0.0, 2.0, 60, 4))


def test_normalize_color_cycle():
    e = _effect(type="color_cycle", colors=["00f", "#00A0A0", "#0f4"], hold=0.25,
                speed={"mode": "time", "seconds": 600}, spread=1)
    assert e["colors"] == ["#0000ff", "#00a0a0", "#00ff44"] and e["palettes"] == []
    assert e["hold"] == 0.25 and e["spread"] == 1 and e["speed"]["mode"] == "time"
    p = _effect(type="color_cycle", palettes=[3, "Teal wash", 5], colors=["#fff"])
    assert p["palettes"] == ["3", "Teal wash", "5"] and p["colors"] == []
    for raw, frag in [({"colors": ["#00f"]}, "colors"), ({"colors": ["#00f", "nope", "#0f0"]}, "colors"),
                      ({"colors": ["#00f"] * 17}, "colors"), ({"palettes": ["1"]}, "palettes"),
                      ({"palettes": "1,2"}, "palettes"),
                      ({"colors": ["#00f", "#0f0"], "hold": 1}, "hold"),
                      ({"colors": ["#00f", "#0f0"], "speed": {"mode": "time", "seconds": 0.1}}, "seconds"),
                      ({"colors": ["#00f", "#0f0"], "speed": {"mode": "time", "seconds": 7200}}, "seconds"),
                      ({"colors": ["#00f", "#0f0"], "speed": {"mode": "warp"}}, "time")]:
        out, err = fx.normalize({"name": "C", "type": "color_cycle", **raw})
        assert out is None and frag in err, (raw, err)
    # "time" is only for the colour cycle
    assert "mode" in fx.normalize({"name": "W", "speed": {"mode": "time"}})[1]
    # Other types keep their shape: no cycle fields.
    assert "hold" not in _effect(type="two_color") and "palettes" not in _effect()


def test_color_cycle_frame_unison_and_chase():
    e = _effect(type="color_cycle", colors=["#0030ff", "#00a0a0", "#00ff40"])
    out = fx.frame(e, RGB_PLAN, {}, 0.0)
    assert out == {2: 0, 3: 48, 4: 255, 12: 0, 13: 48, 14: 255, 22: 0, 23: 48, 24: 255}   # unison
    # Spread 1 over three fixtures and three colours: one colour apart, so
    # the colours chase across the rig.
    chase = {**e, "spread": 1.0, "mode": "chase"}
    out = fx.frame(chase, RGB_PLAN, {}, 0.0)
    assert (out[2], out[3], out[4]) == BLUE
    assert (out[12], out[13], out[14]) == GREEN                 # one step behind: the last colour
    assert (out[22], out[23], out[24]) == TEAL
    assert fx.frame(e, DIM_PLAN[:1], {}, 0.0) == {}             # no RGB: skipped


def test_color_cycle_from_palettes_per_fixture_and_swatch():
    # Palette "Sea" sets fixture A (2-4) teal and fixture B (12-14) green;
    # palette "Deep" only covers fixture A, so B takes its swatch (A's colour).
    sea = {"values": {"2": 0, "3": 160, "4": 160, "12": 0, "13": 255, "14": 64}}
    deep = {"values": {"2": 0, "3": 0, "4": 255, "1": 255}}
    plans = [(2, 3, 4), (12, 13, 14)]
    sea["swatch"] = fx.palette_swatch(sea["values"], plans)
    deep["swatch"] = fx.palette_swatch(deep["values"], plans)
    assert sea["swatch"] == TEAL and deep["swatch"] == (0, 0, 255)
    assert fx.palette_swatch({"1": 255}, plans) is None          # an intensity-only palette has no colour
    assert fx.cycle_colors_for((2, 3, 4), [sea, deep, GREEN]) == [TEAL, (0, 0, 255), GREEN]
    assert fx.cycle_colors_for((12, 13, 14), [sea, deep]) == [GREEN, (0, 0, 255)]
    assert fx.cycle_colors_for((12, 13, 14), [{"values": {}, "swatch": None}, BLUE]) == [BLUE]
    plan = [{**RGB_PLAN[0], "cycle": [TEAL, BLUE]}, {**RGB_PLAN[1], "cycle": [GREEN, BLUE]}]
    e = _effect(type="color_cycle", palettes=["1", "2"])
    out = fx.frame(e, plan, {}, 0.0)
    assert (out[2], out[3], out[4]) == TEAL and (out[12], out[13], out[14]) == GREEN


# --- Colour cycle: random per-fixture mode ------------------------------

SEA = [BLUE, TEAL, GREEN, (0, 128, 192), (40, 0, 255)]


def test_normalize_cycle_modes_and_seed():
    assert _effect(type="color_cycle", colors=["#00f", "#0f0"])["mode"] == "together"
    assert _effect(type="color_cycle", colors=["#00f", "#0f0"], spread=1)["mode"] == "chase"
    r = _effect(type="color_cycle", colors=["#00f", "#0f0"], mode="random", seed=1234)
    assert r["mode"] == "random" and r["seed"] == 1234
    assert _effect(type="color_cycle", colors=["#00f", "#0f0"], mode="random")["seed"] is None  # app.py draws one
    again, _ = fx.normalize({"hold": 0.2}, existing={**r, "id": 4})
    assert again["seed"] == 1234                                  # a save keeps the seed
    reshuffled, _ = fx.normalize({"reshuffle": True}, existing={**r, "id": 4})
    assert reshuffled["seed"] is None and "reshuffle" not in reshuffled
    for raw, frag in [({"mode": "wild"}, "mode"), ({"seed": 0}, "seed"), ({"seed": "x"}, "seed"),
                      ({"seed": True}, "seed"), ({"seed": 2 ** 31}, "seed")]:
        out, err = fx.normalize({"name": "C", "type": "color_cycle", "colors": ["#00f", "#0f0"], **raw})
        assert out is None and frag in err, (raw, err)


def test_random_cycle_is_deterministic_per_seed_and_fixture():
    a = fx.random_cycle(SEA, 42, 7)
    assert a == fx.random_cycle(SEA, 42, 7)                       # same seed, same fixture: same loop
    assert sorted(a["cycle"]) == sorted(SEA)                      # the same colours, reordered
    others = [fx.random_cycle(SEA, 42, k) for k in range(1, 13)]
    assert len({tuple(o["cycle"]) for o in others}) > 3           # fixtures get different orders
    assert len({round(o["pace"], 6) for o in others}) == len(others)
    assert fx.random_cycle(SEA, 43, 7) != a                       # a reshuffle changes it


def test_random_cycle_never_repeats_a_colour_back_to_back():
    dupes = [BLUE, BLUE, TEAL, GREEN, GREEN, (0, 128, 192)]       # repeats in the list itself
    for seed in range(1, 300):
        for colors in (SEA, dupes, [BLUE, TEAL]):
            seq = fx.random_cycle(colors, seed, seed % 5)["cycle"]
            assert sorted(seq) == sorted(colors)
            assert all(seq[i] != seq[(i + 1) % len(seq)] for i in range(len(seq))), (seed, seq)
    # Impossible (one colour is most of the list): still uses every colour, spread out.
    seq = fx.shuffle_colors([BLUE, BLUE, BLUE, TEAL], fx.random.Random(1))
    assert sorted(seq) == sorted([BLUE, BLUE, BLUE, TEAL])


def test_random_paces_stay_within_bounds():
    lo, hi = 1 - fx.PACE_VARIATION, 1 + fx.PACE_VARIATION
    paces = [fx.random_cycle(SEA, seed, k)["pace"] for seed in range(1, 60) for k in range(8)]
    assert all(lo <= p <= hi for p in paces)
    assert min(paces) < 0.9 and max(paces) > 1.1                  # they really do vary
    offsets = [fx.random_cycle(SEA, 9, k)["offset"] for k in range(8)]
    assert all(0 <= o < 1 for o in offsets)


def test_random_mode_frame_fixtures_drift_apart():
    e = _effect(type="color_cycle", colors=["#0030ff", "#00a0a0", "#00ff40", "#0080c0"],
                mode="random", seed=99)
    plan = [{**p, "id": k} for k, p in enumerate(RGB_PLAN)]
    first = fx.frame(e, plan, {}, 0.0)
    assert first == fx.frame(e, plan, {}, 0.0)                    # deterministic
    colours = {(first[r], first[g], first[b]) for r, g, b in (fx_["rgb"] for fx_ in plan)}
    assert len(colours) > 1                                       # not in unison
    # Precomputed (as app.py does) and computed in the frame agree.
    pre = [{**p, **fx.random_cycle([fx._hex(c) for c in e["colors"]], 99, p["id"])} for p in plan]
    for cycles in (0.0, 0.37, 2.9):
        assert fx.frame(e, pre, {}, cycles) == fx.frame(e, plan, {}, cycles)
    # Each fixture's own loop: it comes back to its start after pace cycles.
    p0 = pre[0]
    assert fx.cycle_phase(e, p0, p0["pace"] * 3, 0, 3) == pytest.approx(p0["offset"])


class TestBeatLockedCycles:
    """Effects on tap or audio speed count cycles from a beat clock."""

    def _effect(self, **kw):
        from effects import normalize
        base = {"name": "P", "type": "dimmer_pulse", "fixtures": [1], "beats": 2, "speed": {"mode": "audio", "bpm": 120}}
        base.update(kw)
        effect, err = normalize(base)
        assert err is None, err
        return effect

    def test_beats_per_cycle(self):
        import effects
        assert effects.beats_per_cycle(self._effect()) == 2
        cc = self._effect(type="color_cycle", colors=["#ff0000", "#0000ff"], beats=1)
        assert effects.beats_per_cycle(cc, steps=2) == 2

    def test_starts_on_the_beat_before(self):
        import effects
        anchor = effects.beat_anchor(10.6, 0.0, 2.0)
        assert anchor == 10
        assert effects.beat_cycles(10.6, anchor, 2.0) == pytest.approx(0.3)
        assert effects.beat_cycles(12.0, anchor, 2.0) == pytest.approx(1.0)   # a cycle starts on a beat

    def test_keeps_whole_cycles_already_run(self):
        import effects
        anchor = effects.beat_anchor(50.2, 3.7, 2.0)
        assert effects.beat_cycles(50.2, anchor, 2.0) == pytest.approx(3.1)


@pytest.mark.parametrize("raw,mult", [
    (2, 2.0), ("2", 2.0), ("2x", 2.0), ("2×", 2.0), (0.5, 0.5), ("½", 0.5), ("1/4", 0.25),
    ("4X", 4.0), (1, 1.0),
    (3, None), ("fast", None), (None, None), (True, None), (0, None), ("", None),
])
def test_speed_multiplier(raw, mult):
    assert fx.speed_multiplier(raw) == mult


@pytest.mark.parametrize("asked,limit,current,divider", [
    (2.0, 3.0, 1, 1), (3.0, 3.0, 1, 1), (3.1, 3.0, 1, 2), (6.1, 3.0, 1, 4), (2.0, 3.0, 4, 1),
    (2.95, 3.0, 2, 2), (2.8, 3.0, 2, 1),          # back up only with room to spare
])
def test_tempo_divider(asked, limit, current, divider):
    assert fx.tempo_divider(asked, limit, current) == divider


def test_limited_cycles():
    assert fx.limited_cycles(1.0, 1.05, 0.04, 3.0) == 1.05                  # within it: where the beat is
    assert fx.limited_cycles(1.0, 2.0, 0.04, 3.0) == pytest.approx(1.12)    # catching up, no faster
    assert fx.limited_cycles(1.0, 0.5, 0.04, 3.0) == 1.0                    # never back
