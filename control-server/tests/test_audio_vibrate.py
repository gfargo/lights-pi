"""Audio react's "vibrate" decay style (#231): the pure helpers.

No microphone is involved: these check the shape of the curve, the
settings it is parsed from and the frames it renders.
"""
import math

import audio_react as ar
import pytest

FRAME_MS = 30.0  # AUDIO_REACT_FRAME_S in app.py


def _samples(decay_ms=600, strength=1.0, hz=12.0, seed=7, until=None):
    until = decay_ms if until is None else until
    return [(t, ar.vibrate_envelope(t, decay_ms, strength, hz, seed))
            for t in range(0, int(until) + 1, 5)]


class TestEnvelope:
    @pytest.mark.parametrize("strength", [0.0, 0.3, 0.7, 1.0])
    @pytest.mark.parametrize("hz", [4, 9, 15, 40])
    def test_bounded_by_the_smooth_envelope(self, strength, hz):
        for t, v in _samples(strength=strength, hz=hz):
            assert 0.0 <= v <= ar.flash_envelope(t, 600) + 1e-9, (t, v)

    def test_lands_on_full_at_the_hit(self):
        assert ar.vibrate_envelope(0, 600, 1.0) == pytest.approx(1.0)

    @pytest.mark.parametrize("strength", [0.0, 0.5, 1.0])
    def test_zero_at_and_after_decay(self, strength):
        for t in (600, 601, 900, 5000):
            assert ar.vibrate_envelope(t, 600, strength) == 0.0
        assert ar.vibrate_envelope(-1, 600, strength) == 0.0

    def test_harder_hit_vibrates_longer(self):
        def last_lit(strength):
            return max(t for t, v in _samples(strength=strength) if v > 0)
        assert last_lit(1.0) > last_lit(0.5) > last_lit(0.0)
        assert last_lit(0.0) < 0.55 * 600

    def test_harder_hit_vibrates_deeper(self):
        # The deepest dip below the envelope, as a share of it.
        def depth(strength):
            length, _ = ar.vibrate_shape(strength)
            dips = [1 - v / ar.flash_envelope(t, 600 * length)
                    for t, v in _samples(strength=strength, until=200) if t > 0]
            return max(dips)
        assert depth(1.0) > depth(0.5) > depth(0.0) > 0.15

    def test_jitter_shrinks_with_the_fade(self):
        # Absolute swing in the first and last quarter of the decay.
        vals = _samples(strength=1.0)
        early = [v for t, v in vals if t < 150]
        late = [v for t, v in vals if t > 450]
        swing = lambda xs: max(xs) - min(xs)  # noqa: E731
        assert swing(late) < 0.2 * swing(early)
        assert max(late) < 0.07  # lands on the look underneath, no step

    def test_deterministic_per_seed(self):
        assert _samples(seed=3) == _samples(seed=3)
        assert _samples(seed=3) != _samples(seed=4)

    def test_rate_is_capped(self):
        assert _samples(hz=100) == _samples(hz=ar.MAX_VIBRATE_HZ)
        assert _samples(hz=0.5) == _samples(hz=ar.MIN_VIBRATE_HZ)
        assert ar.MAX_VIBRATE_HZ < ar.RENDER_FPS / 2


def _dominant_hz(series, fps):
    n = len(series)
    mean = sum(series) / n
    best, best_hz = 0.0, 0.0
    for k in range(1, n // 2 + 1):
        re = sum((x - mean) * math.cos(2 * math.pi * k * i / n) for i, x in enumerate(series))
        im = sum((x - mean) * math.sin(2 * math.pi * k * i / n) for i, x in enumerate(series))
        power = re * re + im * im
        if power > best:
            best, best_hz = power, k * fps / n
    return best_hz


class TestNoAlias:
    """Sampled the way the runner samples it (one frame every 30 ms), the
    jitter shows at the rate asked for, never folded down to a slow wobble."""

    def _sampled_dips(self, hz):
        # A long decay so the envelope is nearly flat over the window; the
        # dips divided by it leave the jitter alone.
        decay = 20000
        out = []
        for i in range(66):  # ~2 s
            t = i * FRAME_MS
            env = ar.flash_envelope(t, decay)
            out.append(1 - ar.vibrate_envelope(t, decay, 1.0, hz, seed=1) / env)
        return out

    @pytest.mark.parametrize("hz", [6, 10, 12, 15])
    def test_shows_the_requested_rate(self, hz):
        assert _dominant_hz(self._sampled_dips(hz), 1000 / FRAME_MS) == pytest.approx(hz, abs=1.0)

    @pytest.mark.parametrize("hz", [20, 25, 30])
    def test_fast_requests_do_not_fold_down(self, hz):
        # Uncapped, 25 Hz at 33 fps would show as ~8 Hz.
        got = _dominant_hz(self._sampled_dips(hz), 1000 / FRAME_MS)
        assert got == pytest.approx(ar.MAX_VIBRATE_HZ, abs=1.0)
        assert got <= 1000 / FRAME_MS / 2


class TestStrobePhase:
    def test_first_part_of_the_decay_only(self):
        assert ar.vibrate_strobe_on(0, 600, 1.0)
        assert ar.vibrate_strobe_on(230, 600, 1.0)
        assert not ar.vibrate_strobe_on(250, 600, 1.0)
        assert not ar.vibrate_strobe_on(-5, 600, 1.0)

    def test_longer_for_a_harder_hit(self):
        assert ar.vibrate_strobe_on(150, 600, 1.0) and not ar.vibrate_strobe_on(150, 600, 0.0)


def _abs(start):
    return lambda off: start + off + 1


PRO_W = {"dimmer": 0, "warm": 1, "cool": 2, "amber": 3, "macro": 4, "strobe": 5, "brightness": [0]}
RGB = {"red": 0, "green": 1, "blue": 2, "brightness": [0, 1, 2]}


class TestFrame:
    def test_plan_carries_the_strobe_channel(self):
        assert ar.plan_fixture(PRO_W, _abs(0))["strobe"] == 6
        assert ar.plan_fixture(RGB, _abs(10))["strobe"] is None

    def test_jitters_brightness_from_the_base(self):
        plan = [ar.plan_fixture(RGB, _abs(0))]
        assert ar.vibrate_frame(plan, {1: 40, 2: 0, 3: 0}, 0.5, 0.9) == [(1, 148), (2, 128), (3, 128)]

    def test_strobe_fixture_strobes_and_holds_the_smooth_envelope(self):
        plan = [ar.plan_fixture(PRO_W, _abs(0)), ar.plan_fixture(RGB, _abs(10))]
        base = {1: 0, 6: 0, 11: 0, 12: 0, 13: 0}
        out = dict(ar.vibrate_frame(plan, base, 0.2, 1.0, strobe_value=200))
        assert out[6] == 200 and out[1] == 255       # Pro W: strobe on, dimmer on the envelope
        assert out[11] == ar.mix(0, 255, 0.2)        # RGB par jitters
        out = dict(ar.vibrate_frame(plan, base, 0.2, 1.0, strobe_value=None))
        assert out[6] == 0 and out[1] == ar.mix(0, 255, 0.2)

    def test_no_strobe_channel_when_the_plan_has_none(self):
        plan = [{**ar.plan_fixture(PRO_W, _abs(0)), "strobe": None}]
        assert ar.vibrate_frame(plan, {1: 0}, 1.0, 1.0, strobe_value=200) == [(1, 255)]

    def test_settles_on_the_base(self):
        plan = [ar.plan_fixture(PRO_W, _abs(0))]
        assert ar.vibrate_frame(plan, {1: 90, 6: 0}, 0.0, 0.0) == [(1, 90), (6, 0)]


class TestSettings:
    def test_smooth_is_the_default_and_unchanged(self):
        s, err = ar.parse_settings({"effect": "flash", "react_to": "kick", "decay_ms": 600})
        assert not err
        assert s == {"effect": "flash", "react_to": "kick", "decay_ms": 600, "groups": None, "bands": None}
        s2, _ = ar.parse_settings({"effect": "flash", "react_to": "kick", "decay_ms": 600, "decay_style": "smooth"})
        assert s2 == s

    def test_vibrate(self):
        s, err = ar.parse_settings({"effect": "flash", "react_to": "kick", "decay_ms": 600,
                                    "decay_style": "vibrate", "vibrate_hz": 9, "strobe": True})
        assert not err
        assert s["decay_style"] == "vibrate" and s["vibrate_hz"] == 9 and s["strobe"] is True

    def test_vibrate_defaults(self):
        s, _ = ar.parse_settings({"effect": "flash", "decay_style": "vibrate"})
        assert s["vibrate_hz"] == ar.DEFAULT_VIBRATE_HZ and s["strobe"] is False

    @pytest.mark.parametrize("hz,want", [(100, 15.0), ("2", 4.0), (12.5, 12.5)])
    def test_rate_clamped(self, hz, want):
        s, _ = ar.parse_settings({"effect": "flash", "decay_style": "vibrate", "vibrate_hz": hz})
        assert s["vibrate_hz"] == want

    def test_ignored_by_other_effects(self):
        s, err = ar.parse_settings({"effect": "amplitude", "decay_style": "vibrate"})
        assert not err and "decay_style" not in s

    @pytest.mark.parametrize("body,fragment", [
        ({"decay_style": "wobble"}, "decay_style must be one of"),
        ({"decay_style": "vibrate", "vibrate_hz": "fast"}, "vibrate_hz must be a number"),
        ({"decay_style": "vibrate", "vibrate_hz": True}, "vibrate_hz must be a number"),
        ({"decay_style": "vibrate", "vibrate_hz": float("nan")}, "vibrate_hz must be a number"),
        ({"decay_style": "vibrate", "strobe": "yes"}, "strobe must be true or false"),
    ])
    def test_rejections(self, body, fragment):
        _s, err = ar.parse_settings({"effect": "flash", **body})
        assert err and fragment in err

    def test_describe(self):
        s, _ = ar.parse_settings({"effect": "flash", "react_to": "kick", "decay_style": "vibrate",
                                  "groups": ["Pars"]})
        assert ar.describe(s) == "flash on kick, vibrate (Pars)"
        s, _ = ar.parse_settings({"effect": "flash", "decay_style": "vibrate", "strobe": True})
        assert ar.describe(s) == "flash on every hit, vibrate + strobe"


class TestRunner:
    """The runner in app.py renders the vibrate decay on a hit."""

    def _run(self, monkeypatch, cfg, strength, frames=30):
        import asyncio

        import app

        class Engine:
            onset = (0, "")

            def onset_snapshot(self):
                return self.onset

            def hit_strength_snapshot(self):
                return strength

        engine = Engine()
        sent = []
        clock = {"ms": 1_000_000.0}
        monkeypatch.setattr(app, "_audio_engine", engine)
        monkeypatch.setattr(app.time, "time", lambda: clock["ms"] / 1000)

        async def send(commands):
            sent.append(list(commands))
        monkeypatch.setattr(app, "_qlc_send_commands", send)
        monkeypatch.setattr(app, "_audio_react", cfg)
        count = {"n": 0}
        real_sleep = asyncio.sleep

        async def sleep(_):
            count["n"] += 1
            clock["ms"] += FRAME_MS
            if count["n"] >= frames:
                app._audio_react = None
            if count["n"] == 2:
                engine.onset = (clock["ms"], "kick")
            await real_sleep(0)
        monkeypatch.setattr(app.asyncio, "sleep", sleep)
        asyncio.run(app._run_audio_react_async(cfg))
        return sent

    def _cfg(self, **extra):
        plan = [ar.plan_fixture(PRO_W, _abs(0))]
        settings, _ = ar.parse_settings({"effect": "flash", "react_to": "kick", "decay_ms": 600,
                                         "decay_style": "vibrate", **extra})
        if not settings.get("strobe"):
            plan[0]["strobe"] = None
        return {**settings, "plan": plan, "base": {1: 40, 6: 0}}

    @staticmethod
    def _series(sent, ch):
        out = []
        for frame in sent:
            for cmd in frame:
                _, c, v = cmd.split("|")
                if int(c) == ch:
                    out.append(int(v))
        return out

    def test_jitters_down_to_the_base(self, monkeypatch):
        dimmer = self._series(self._run(monkeypatch, self._cfg(), 1.0), 1)
        assert dimmer[0] == 40 and dimmer[1] == 255 and dimmer[-1] == 40
        ups = sum(1 for a, b in zip(dimmer[1:], dimmer[2:], strict=False) if b > a)
        assert ups >= 3   # not a monotone fade: it vibrates

    def test_soft_hit_is_shorter(self, monkeypatch):
        hard = self._series(self._run(monkeypatch, self._cfg(), 1.0), 1)
        soft = self._series(self._run(monkeypatch, self._cfg(), 0.0), 1)
        assert len(soft) < len(hard)

    def test_strobe_rides_the_strobe_channel_then_rests(self, monkeypatch):
        import app
        sent = self._run(monkeypatch, self._cfg(strobe=True, vibrate_hz=12), 1.0)
        strobe = self._series(sent, 6)
        assert strobe[0] == 0 and app._strobe_dmx_value(12) in strobe and strobe[-1] == 0
