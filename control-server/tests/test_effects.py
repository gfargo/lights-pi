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
