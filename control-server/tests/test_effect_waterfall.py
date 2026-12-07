"""The waterfall effect: a band of light rolling across the fixtures in the
colours underneath, which follows the look out when it fades to dark."""
import effects as fx
import pytest

PLAN = [{"dimmer": ch, "brightness": [], "rgb": None} for ch in (1, 11, 21, 31)]
BASE = {1: 200, 11: 200, 21: 200, 31: 200}


def _effect(**kw):
    e, err = fx.normalize({"name": "Fall", "type": "waterfall", **kw})
    assert err is None, err
    return e


class TestShape:
    def test_up_fast_then_trails_off(self):
        w = 0.4
        assert fx.waterfall(0.0, w) == 0.0
        assert fx.waterfall(w * fx.WATERFALL_ATTACK, w) == pytest.approx(1.0)
        assert fx.waterfall(w, w) == 0.0 and fx.waterfall(0.9, w) == 0.0
        rise = [fx.waterfall(w * fx.WATERFALL_ATTACK * k / 10, w) for k in range(11)]
        fall = [fx.waterfall(w * (fx.WATERFALL_ATTACK + (1 - fx.WATERFALL_ATTACK) * k / 10), w) for k in range(11)]
        assert rise == sorted(rise) and fall == sorted(fall, reverse=True)

    def test_width_is_clamped(self):
        assert fx.waterfall(0.5, 5) > 0
        assert fx.waterfall(0.01, 0) > 0


class TestNormalize:
    def test_defaults(self):
        e = _effect()
        assert e["width"] == fx.DEFAULT_WIDTH and e["spread"] == 1.0 and e["type"] in fx.DIMMER_TYPES

    @pytest.mark.parametrize("width", [0, 0.01, 1.5, "wide"])
    def test_bad_width(self, width):
        _e, err = fx.normalize({"name": "Fall", "type": "waterfall", "width": width})
        assert err and "width" in err

    def test_other_types_carry_no_width(self):
        e, _ = fx.normalize({"name": "W", "type": "dimmer_wave", "width": 0.5})
        assert "width" not in e


class TestFrame:
    def _lit(self, e, cycles, base=BASE):
        out = fx.frame(e, PLAN, base, cycles)
        return max(out, key=out.get), out

    def test_rolls_left_to_right(self):
        e = _effect(size=1.0, width=0.3)
        lit = [self._lit(e, c + 0.3 * fx.WATERFALL_ATTACK)[0] for c in (0.0, 0.25, 0.5, 0.75)]
        assert lit == [1, 11, 21, 31]

    def test_reverse_rolls_right_to_left(self):
        e = _effect(size=1.0, width=0.3, reverse=True)
        plan = list(reversed(PLAN))      # app.py orders the plan; reverse flips it
        lit = []
        for c in (0.0, 0.25, 0.5, 0.75):
            out = fx.frame(e, plan, BASE, c + 0.3 * fx.WATERFALL_ATTACK)
            lit.append(max(out, key=out.get))
        assert lit == [31, 21, 11, 1]

    def test_never_brighter_than_the_look_and_size_sets_the_dip(self):
        _top, out = self._lit(_effect(size=1.0, width=0.3), 0.09)
        assert max(out.values()) == 200 and min(out.values()) == 0
        _top, out = self._lit(_effect(size=0.5, width=0.3), 0.09)
        assert min(out.values()) == 100

    def test_dark_underneath_stays_dark(self):
        # The sides have faded out under it: only the centre two roll.
        base = {1: 0, 11: 200, 21: 200, 31: 0}
        e = _effect(size=1.0, width=0.3)
        for k in range(40):
            out = fx.frame(e, PLAN, base, k / 40)
            assert out[1] == 0 and out[31] == 0
        assert max(fx.frame(e, PLAN, base, 0.25 + 0.09).values()) == 200
