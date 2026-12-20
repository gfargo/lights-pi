"""Tests for audio_react.py (pure effect maths) and the effect wiring in app.py."""
import asyncio
import math
import types

import app
import audio_react as ar
import pytest
from audio_engine import AudioEngine

# ---------------------------------------------------------------------------
# Hit classification
# ---------------------------------------------------------------------------


def _spectrum(sr, n, peaks):
    """Magnitudes with energy only at the given frequencies (Hz -> magnitude)."""
    mags = [0.0] * (n // 2 + 1)
    for freq, mag in peaks.items():
        mags[int(round(freq * n / sr))] = mag
    return mags


class TestBands:
    def test_energy_lands_in_the_right_band(self):
        low, mid, high = ar.band_energies(_spectrum(44100, 2048, {60: 3.0, 500: 2.0, 4000: 1.0}), 44100, 2048)
        assert (low, mid, high) == pytest.approx((9.0, 4.0, 1.0))

    def test_out_of_band_ignored(self):
        assert ar.band_energies(_spectrum(44100, 2048, {10: 5.0, 12000: 5.0}), 44100, 2048) == (0, 0, 0)


class TestClassifyHit:
    @pytest.mark.parametrize("bands,kind", [
        ((9, 2, 1), "kick"),
        ((1, 4, 5), "snare"),
        ((1, 8, 1), "other"),
        ((3, 2, 5), "other"),      # bright but with real low end: not a clean snare
        ((0, 0, 0), "other"),
    ])
    def test_kinds(self, bands, kind):
        assert ar.classify_hit(*bands) == kind

    @pytest.mark.parametrize("react_to,kind,expected", [
        ("any", "other", True), ("any", "kick", True),
        ("kick", "kick", True), ("kick", "snare", False),
        ("snare", "snare", True), (None, "kick", False), ("", "kick", False),
    ])
    def test_hit_matches(self, react_to, kind, expected):
        assert ar.hit_matches(react_to, kind) is expected

    def test_classifies_a_synthetic_kick_and_snare(self):
        np = pytest.importorskip("numpy")
        sr, n = 44100, 2048
        t = np.arange(n) / sr
        win = np.hanning(n)
        kick = np.sin(2 * np.pi * 55 * t) * np.exp(-t * 30)
        rng = np.random.default_rng(1)
        hiss = rng.standard_normal(n)
        snare = np.real(np.fft.irfft(np.fft.rfft(hiss) * (np.fft.rfftfreq(n, 1 / sr) > 2500)))
        for signal, kind in ((kick, "kick"), (snare, "snare")):
            mags = np.abs(np.fft.rfft(signal * win))
            assert ar.classify_hit(*ar.band_energies(mags, sr, n)) == kind


def _reference_band_energies(magnitudes, sample_rate, fft_size):
    """The capture loop's classifier before band_energies_from_power: a
    Python loop over every rfft bin. Kept here as the reference."""
    bin_hz = sample_rate / fft_size
    low = mid = high = 0.0
    for i, m in enumerate(magnitudes):
        f = i * bin_hz
        e = float(m) * float(m)
        if ar.LOW_BAND[0] <= f < ar.LOW_BAND[1]:
            low += e
        elif ar.MID_BAND[0] <= f < ar.MID_BAND[1]:
            mid += e
        elif ar.HIGH_BAND[0] <= f < ar.HIGH_BAND[1]:
            high += e
    return low, mid, high


def _synthetic_hits(np, sr, n):
    """Named test signals: drums, tones on and either side of the band
    edges, noise, silence and random mixes."""
    t = np.arange(n) / sr
    rng = np.random.default_rng(7)
    freqs = np.fft.rfftfreq(n, 1 / sr)

    def filtered(lo, hi):
        return np.fft.irfft(np.fft.rfft(rng.standard_normal(n)) * ((freqs >= lo) & (freqs < hi)), n)

    signals = {
        "kick": np.sin(2 * np.pi * 55 * t) * np.exp(-t * 30),
        "snare": filtered(2500, sr / 2),
        "hat": filtered(6000, 12000),
        "vocal": sum(np.sin(2 * np.pi * f * t) for f in (220, 440, 660, 880)),
        "white noise": rng.standard_normal(n),
        "bass + hiss": np.sin(2 * np.pi * 80 * t) + 0.3 * filtered(3000, 8000),
        "silence": np.zeros(n),
        "dc": np.ones(n),
        "near nyquist": np.sin(2 * np.pi * (sr / 2 - 50) * t),
    }
    for edge in (*ar.LOW_BAND, *ar.MID_BAND, *ar.HIGH_BAND):
        for nudge in (-15.0, 0.0, 15.0):
            signals[f"tone {edge + nudge:g} Hz"] = np.sin(2 * np.pi * (edge + nudge) * t)
    for seed in range(40):
        r = np.random.default_rng(seed)
        mix = sum(r.uniform(0, 2) * np.sin(2 * np.pi * r.uniform(20, 9000) * t + r.uniform(0, 6))
                  for _ in range(r.integers(1, 6)))
        signals[f"mix {seed}"] = mix + r.uniform(0, 0.5) * r.standard_normal(n)
    return signals


class TestBandEnergiesFromPower:
    """The capture loop sums slices of the squared spectrum (band_bins)
    instead of looping over every bin: same energies, same kinds."""

    @pytest.mark.parametrize("sr", [44100, 48000])
    def test_matches_the_per_bin_loop(self, sr):
        np = pytest.importorskip("numpy")
        n = 2048                                      # the capture loop's fft_size
        window = np.hanning(n).astype("float32")      # as the capture loop builds it
        bins = ar.band_bins(sr, n)
        kinds = set()
        for name, signal in _synthetic_hits(np, sr, n).items():
            ring = (0.1 * signal).astype("float32")   # float32 samples, as captured
            spectrum = np.abs(np.fft.rfft(ring * window))
            old = _reference_band_energies(spectrum, sr, n)
            new = ar.band_energies_from_power(spectrum * spectrum, bins)
            assert all(isinstance(e, float) for e in new), name
            assert new == pytest.approx(old, rel=1e-9, abs=1e-12), name
            assert ar.classify_hit(*new) == ar.classify_hit(*old), name
            kinds.add(ar.classify_hit(*old))
        assert kinds == {"kick", "snare", "other"}     # the signals exercise every kind

    def test_energy_lands_in_the_right_band(self):
        np = pytest.importorskip("numpy")
        mags = np.array(_spectrum(44100, 2048, {60: 3.0, 500: 2.0, 4000: 1.0}))
        energies = ar.band_energies_from_power(mags * mags, ar.band_bins(44100, 2048))
        assert energies == pytest.approx((9.0, 4.0, 1.0))


# ---------------------------------------------------------------------------
# Loudness and curves
# ---------------------------------------------------------------------------

class TestLevelTracker:
    def test_silence_is_zero(self):
        t = ar.LevelTracker()
        for _ in range(50):
            assert t.update(0.0) == 0.0

    def test_below_gate_is_zero(self):
        t = ar.LevelTracker()
        for _ in range(50):
            level = t.update(0.01, gate=0.02)
        assert level == 0.0

    def test_steady_signal_reaches_full_then_eases_down(self):
        t = ar.LevelTracker()
        for _ in range(40):
            loud = t.update(0.2)
        assert loud == pytest.approx(1.0, abs=0.01)
        quiet = [t.update(0.05) for _ in range(5)]
        assert quiet[0] > quiet[-1] > 0          # falls gradually, not instantly

    def test_auto_gain_uses_full_range_for_quiet_rooms(self):
        t = ar.LevelTracker()
        for _ in range(40):
            level = t.update(0.015)
        assert level > 0.9

    def test_level_bounded(self):
        t = ar.LevelTracker()
        for rms in (0.5, 5.0, -1.0, 0.0):
            assert 0.0 <= t.update(rms) <= 1.0


class TestCurves:
    @pytest.mark.parametrize("elapsed,expected", [(0, 1.0), (125, 0.25), (250, 0.0), (400, 0.0), (-5, 0.0)])
    def test_flash_envelope(self, elapsed, expected):
        assert ar.flash_envelope(elapsed, 250) == pytest.approx(expected)

    def test_flash_envelope_zero_decay(self):
        assert ar.flash_envelope(0, 0) == 0.0

    def test_envelope_is_monotonic(self):
        vals = [ar.flash_envelope(ms, 300) for ms in range(0, 301, 10)]
        assert all(a >= b for a, b in zip(vals, vals[1:], strict=False))

    @pytest.mark.parametrize("base,peak,amount,out", [(40, 255, 0, 40), (40, 255, 1, 255), (0, 200, 0.5, 100), (40, 255, 2, 255)])
    def test_mix(self, base, peak, amount, out):
        assert ar.mix(base, peak, amount) == out

    def test_amplitude_colour_walks_blue_to_amber(self):
        quiet, loud = ar.amplitude_color(0.0), ar.amplitude_color(1.0)
        assert quiet[2] > quiet[0] and quiet[1] == 0         # blue
        assert loud[0] == 255 and loud[1] > loud[2]          # amber
        assert max(quiet) < max(loud)                         # louder is brighter
        assert ar.amplitude_color(5) == loud and ar.amplitude_color(-1) == quiet

    @pytest.mark.parametrize("v,out", [(0, 0), (255, 255), (1, 0), (2, 4), (130, 132), (254, 255), (300, 255)])
    def test_quantize(self, v, out):
        assert ar.quantize(v) == out


# ---------------------------------------------------------------------------
# Plans and frames
# ---------------------------------------------------------------------------

def _abs(base):
    return lambda off: base + off + 1


class TestFrames:
    RGB_PAR = {"red": 0, "green": 1, "blue": 2, "brightness": [0, 1, 2]}
    RGBA_DIM = {"dimmer": 0, "red": 1, "green": 2, "blue": 3, "amber": 4, "brightness": [0]}
    WWA = {"dimmer": 0, "warm": 1, "cool": 2, "brightness": [0]}

    def test_plan(self):
        assert ar.plan_fixture(self.RGB_PAR, _abs(7)) == {"brightness": [8, 9, 10], "dimmer": None, "rgb": (8, 9, 10), "strobe": None}
        assert ar.plan_fixture(self.WWA, _abs(0)) == {"brightness": [1], "dimmer": 1, "rgb": None, "strobe": None}

    def test_flash_frame_rises_from_base(self):
        plan = [ar.plan_fixture(self.RGBA_DIM, _abs(0))]
        assert ar.flash_frame(plan, {1: 40}, 0.0) == [(1, 40)]
        assert ar.flash_frame(plan, {1: 40}, 1.0) == [(1, 255)]
        assert ar.flash_frame(plan, {}, 0.5) == [(1, 128)]

    def test_amplitude_frame(self):
        plan = [ar.plan_fixture(self.RGBA_DIM, _abs(0)), ar.plan_fixture(self.WWA, _abs(10))]
        frame = dict(ar.amplitude_frame(plan, 1.0))
        assert frame[1] == 255                       # dimmer opened on the RGB fixture
        r, g, b = ar.amplitude_color(1.0)
        assert (frame[2], frame[3], frame[4]) == (ar.quantize(r), ar.quantize(g), ar.quantize(b))
        assert frame[11] == 255                      # WWA fixture: brightness follows level
        assert dict(ar.amplitude_frame(plan, 0.0))[11] == ar.quantize(64)

    def test_changed_values(self):
        assert ar.changed_values([(1, 5), (2, 6)], {1: 5}) == [(2, 6)]


# ---------------------------------------------------------------------------
# Engine wiring
# ---------------------------------------------------------------------------

class TestEngineWiring:
    def test_dispatch_hook_receives_every_subscriber_call(self):
        engine = AudioEngine()
        seen, delivered = [], []
        engine.set_dispatch(lambda cb, ev: delivered.append(ev) or cb(ev))
        engine.subscribe(seen.append)
        engine._notify({"type": "level", "level": 0.5})
        assert seen == delivered == [{"type": "level", "level": 0.5}]

    def test_use_threading_swaps_the_lock(self):
        engine = AudioEngine()
        fake = types.SimpleNamespace(Lock=lambda: "native-lock", Thread=None)
        engine.use_threading(fake)
        assert engine._lock == "native-lock" and engine._threading is fake

    def test_snapshots_and_state(self):
        engine = AudioEngine()
        engine._last_onset_ms, engine._last_onset_kind, engine._level = 1234, "kick", 0.4567
        assert engine.onset_snapshot() == (1234, "kick")
        assert engine.level_snapshot() == 0.4567
        state = engine.get_state()
        assert state["last_onset_kind"] == "kick" and state["level"] == 0.457

    def test_set_sensitivity(self):
        engine = AudioEngine()
        engine.set_sensitivity(0.05)
        assert engine.get_state()["sensitivity"] == 0.05


# ---------------------------------------------------------------------------
# app.py: settings, base tracking, the runner
# ---------------------------------------------------------------------------

class TestReactConfig:
    def test_defaults_and_legacy_react_to(self):
        assert app._audio_react_config({}) == (
            {"effect": None, "react_to": "any", "decay_ms": 250, "groups": None, "bands": None}, None)
        assert app._audio_react_config({"react_to": "kick"})[0]["effect"] == "flash"
        assert app._audio_react_config({"effect": "off"})[0]["effect"] is None

    def test_validation(self):
        assert app._audio_react_config({"effect": "strobe"})[1]
        assert app._audio_react_config({"effect": "flash", "react_to": "hat"})[1]
        assert app._audio_react_config({"effect": "flash", "decay_ms": "x"})[1]
        assert app._audio_react_config({"effect": "flash", "decay_ms": 99999})[0]["decay_ms"] == 2000
        assert app._audio_react_config({"effect": "amplitude", "groups": ["a", 3]})[0]["groups"] == ["a"]

    def test_timing(self):
        assert app._audio_react_config({"effect": "flash", "timing": "beat"})[0]["timing"] == "beat"
        assert "timing" not in app._audio_react_config({"effect": "flash", "timing": "hit"})[0]
        assert "timing" not in app._audio_react_config({"effect": "amplitude", "timing": "beat"})[0]
        assert app._audio_react_config({"effect": "flash", "timing": "bar"})[1]
        assert ar.describe({"effect": "flash", "timing": "beat"}) == "flash on the beat"


class TestBeatFlashStart:
    def test_crossing_is_timed_from_the_beat(self):
        # 120 BPM: a beat every 500 ms. 0.04 past the beat at 1000 ms → 20 ms ago.
        assert ar.beat_flash_start(3.98, 4.04, 0.5, 1000.0) == pytest.approx(980.0)

    @pytest.mark.parametrize("prev,pos", [(None, 4.1), (4.1, None), (4.1, 4.2), (4.9, 3.1), (3.9, 4.5)])
    def test_no_crossing_or_a_jump(self, prev, pos):
        assert ar.beat_flash_start(prev, pos, 0.5, 1000.0) is None


class TestBaseTracking:
    def test_writes_to_controlled_channels_update_base(self, monkeypatch):
        cfg = {"base": {1: 10, 2: 20}}
        monkeypatch.setattr(app, "_audio_react", cfg)
        app._note_audio_react_base([(1, 200), ("2", 300), (9, 50), ("x", 1)])
        assert cfg["base"] == {1: 200, 2: 255}

    def test_no_effect_is_a_no_op(self, monkeypatch):
        monkeypatch.setattr(app, "_audio_react", None)
        app._note_audio_react_base([(1, 200)])


class TestSteps:
    def test_parse(self):
        settings, err = ar.parse_settings({"effect": "steps"})
        assert err is None
        assert {k: settings[k] for k in ("step_on", "colors", "spread", "step_fade_ms")} == {
            "step_on": "beat", "colors": "rainbow", "spread": False, "step_fade_ms": 0}
        s2, _ = ar.parse_settings({"effect": "steps", "step_on": "bar", "colors": ["FF0000", "#00ff00"],
                                   "spread": True, "step_fade_ms": 9000})
        assert s2["colors"] == ["#ff0000", "#00ff00"] and s2["step_fade_ms"] == 2000
        assert ar.parse_settings({"effect": "steps", "colors": "Warm"})[0]["colors"] == "warm"
        for bad in ({"step_on": "drop"}, {"colors": "pastel"}, {"colors": ["#ff0000"]},
                    {"colors": ["red", "blue"]}, {"spread": "yes"}, {"step_fade_ms": "x"}):
            assert ar.parse_settings({"effect": "steps", **bad})[1]
        assert "step_on" not in ar.parse_settings({"effect": "flash", "step_on": "bar"})[0]

    def test_describe(self):
        assert ar.describe({"effect": "steps", "step_on": "bar", "colors": "club", "spread": True}) == \
            "colour steps (club) every bar, across the lights"
        assert ar.describe({"effect": "steps", "step_on": "kick", "colors": ["#ff0000", "#0000ff"]}) == \
            "colour steps on kick"

    def test_crossed(self):
        assert ar.beat_steps_crossed(0.9, 1.05)
        assert not ar.beat_steps_crossed(1.05, 1.2)
        assert not ar.beat_steps_crossed(None, 1.0)
        assert not ar.beat_steps_crossed(1.2, 1.1)            # backwards: a re-sync
        assert not ar.beat_steps_crossed(0.9, 1.6)            # half a beat at once
        assert ar.beat_steps_crossed(3.9, 4.1, every=4)
        assert not ar.beat_steps_crossed(4.9, 5.1, every=4)

    def test_frame(self):
        rgb = [ar.plan_fixture({"red": 0, "green": 1, "blue": 2, "dimmer": 3}, _abs(0)),
               ar.plan_fixture({"red": 0, "green": 1, "blue": 2}, _abs(10)),
               ar.plan_fixture({"brightness": [0]}, _abs(20))]
        cols = [(255, 0, 0), (0, 0, 255)]
        assert ar.steps_frame(rgb, cols, 0, False) == [(1, 255), (2, 0), (3, 0), (4, 255),
                                                        (11, 255), (12, 0), (13, 0)]
        spread = dict(ar.steps_frame(rgb, cols, 0, True))
        assert (spread[11], spread[13]) == (0, 255)           # the second light is one along
        half = dict(ar.steps_frame(rgb, cols, 1, False, prev_step=0, mix=0.5))
        assert (half[1], half[3]) == (128, 128)
        assert 21 not in dict(ar.steps_frame(rgb, cols, 1, False))   # no colour: left alone


class TestTone:
    def test_centroid_and_tone(self):
        assert ar.spectral_centroid([0, 0], [100, 200]) is None
        assert ar.spectral_centroid([1, 1], [100, 300]) == 200
        assert ar.tone_from_centroid(50) == 0.0
        assert ar.tone_from_centroid(10000) == 1.0
        mid = ar.TONE_LOW_HZ * (ar.TONE_HIGH_HZ / ar.TONE_LOW_HZ) ** 0.5
        assert ar.tone_from_centroid(mid) == pytest.approx(0.5)

    def test_tracker_drifts_and_holds_in_silence(self):
        t = ar.ToneTracker(hop_s=0.1, smooth_s=1.0, start=0.5)
        t.update(1.0)
        assert 0.5 < t.tone < 0.6                  # one step is a small move
        for _ in range(60):
            t.update(1.0)
        assert t.tone > 0.99
        assert t.update(None) == t.tone            # silence holds

    def test_colour(self):
        assert ar.tone_color(0.0) == (255, 0, 40)
        assert ar.tone_color(1.0) == ar.TONE_GRADIENT[-1][1]
        assert ar.tone_color(0.35) == (255, 160, 40)
        assert ar.tone_color(0.45, warmth=0.1) == (255, 160, 40)   # warmth shifts it warmer

    def test_settings_and_frame(self):
        settings, err = ar.parse_settings({"effect": "tone", "warmth": 0.9})
        assert err is None and settings["warmth"] == 0.5
        assert ar.parse_settings({"effect": "tone", "warmth": "hot"})[1]
        assert ar.describe(settings) == "colour from the sound"
        plan = [ar.plan_fixture({"red": 0, "green": 1, "blue": 2, "dimmer": 3}, _abs(0)),
                ar.plan_fixture({"brightness": [0]}, _abs(10))]
        frame = dict(ar.tone_frame(plan, 0.0))
        assert frame == {1: ar.quantize(255), 2: 0, 3: ar.quantize(40), 4: 255}


class TestQuiet:
    def test_parse(self):
        assert ar.parse_quiet(None) == (None, None)
        assert ar.parse_quiet({}) == (None, None)
        assert ar.parse_quiet({"look": "Dark"})[0] == {"look": "dark", "after_s": 4.0, "fade_ms": 1500}
        assert ar.parse_quiet({"look": "Warm wash", "after_s": 200, "fade_ms": -5})[0] == {
            "look": "Warm wash", "after_s": 60.0, "fade_ms": 0}
        assert ar.parse_quiet({"look": 7, "after_s": 0.2})[0]["after_s"] == 1.0
        for bad in ("dark", {"look": ""}, {"look": True}, {"after_s": "x"}, {"fade_ms": float("nan")}):
            assert ar.parse_quiet(bad)[1]

    def test_settings_keep_quiet_only_when_set(self):
        settings, err = ar.parse_settings({"effect": "amplitude", "quiet": {"look": "base", "after_s": 2}})
        assert err is None and settings["quiet"] == {"look": "base", "after_s": 2.0, "fade_ms": 1500}
        assert "quiet" not in ar.parse_settings({"effect": "flash"})[0]
        assert ar.parse_settings({"effect": "flash", "quiet": "dark"})[1]
        assert ar.describe(settings) == "amplitude, rests when quiet"

    def test_watch_fades_in_after_the_wait_and_out_quickly(self):
        w = ar.QuietWatch(after_s=2.0, fade_ms=1000)
        t = 0.0
        assert w.update(True, t) == 0.0
        for _ in range(20):                      # quiet from t = 0.1 to 2.0
            t += 0.1
            assert w.update(False, t) == 0.0     # not quiet long enough
        t = 2.15
        w.update(False, t)
        assert w.idle
        for _ in range(5):
            t += 0.1
            w.update(False, t)
        assert 0.6 < w.mix < 0.7                 # 0.65 s into a 1 s fade
        t += 0.1
        w.update(True, t)                        # a blip: not music yet
        assert w.idle
        for _ in range(3):
            t += 0.1
            w.update(True, t)
        assert not w.idle
        for _ in range(3):
            t += 0.1
            w.update(True, t)
        assert w.mix == 0.0                      # back within RETURN_FADE_MS

    def test_watch_without_fade_jumps(self):
        w = ar.QuietWatch(after_s=1.0, fade_ms=0)
        w.update(False, 0.0)
        assert w.update(False, 1.0) == 1.0

    def test_blend_and_values(self):
        frame = [(1, 200), (2, 100)]
        assert ar.blend_frame(frame, {1: 0}, 0.0) is frame
        assert ar.blend_frame(frame, {1: 0}, 0.5) == [(1, 100), (2, 100)]
        assert ar.blend_frame(frame, {1: 0, 2: 0}, 1.0) == [(1, 0), (2, 0)]
        base = {1: 40, 2: 50}
        assert ar.quiet_values("base", [1, 2], base) is base
        assert ar.quiet_values("dark", [1, 2], base) == {1: 0, 2: 0}
        assert ar.quiet_values("Wash", [1, 2], base, {1: 255, 9: 9}) == {1: 255, 2: 50}


class FakeEngine:
    def __init__(self):
        self.onset = (0, "")
        self.level = 0.0
        self.sound = True
        self.tone = 0.5
        self.bar = (None, None)

    def running_snapshot(self):
        return True

    def rms_snapshot(self):
        return 0.02

    def treble_hit_snapshot(self):
        return 4321

    def bands_snapshot(self):
        return {"low": 0.1, "mid": 0.2, "high": 0.3}

    def bar_snapshot(self):
        return self.bar

    def tone_snapshot(self):
        return self.tone

    def sound_snapshot(self):
        return self.sound

    def onset_snapshot(self):
        return self.onset

    beat = (None, 0.0)

    def beat_snapshot(self):
        return self.beat

    def hit_strength_snapshot(self):
        return 1.0

    def level_snapshot(self):
        return self.level


class TestRunner:
    def _run(self, monkeypatch, cfg, script, frames=12):
        """Run the effect loop for *frames* frames, calling script(i, engine) before each."""
        engine = FakeEngine()
        sent = []
        clock = {"ms": 1_000_000.0}
        monkeypatch.setattr(app, "_audio_engine", engine)
        monkeypatch.setattr(app, "_fx_clock", lambda: clock["ms"] / 1000)
        monkeypatch.setattr(app, "AUDIO_REACT_FRAME_S", 0)

        self.sent_at = []

        async def send(commands):
            sent.append(list(commands))
            self.sent_at.append((clock["ms"] / 1000, list(commands)))
        monkeypatch.setattr(app, "_qlc_send_commands", send)
        monkeypatch.setattr(app, "_audio_react", cfg)

        count = {"n": 0}
        real_sleep = asyncio.sleep

        async def sleep(_):
            count["n"] += 1
            clock["ms"] += 30
            if count["n"] >= frames:
                app._audio_react = None
            script(count["n"], engine, clock["ms"])
            await real_sleep(0)
        monkeypatch.setattr(app.asyncio, "sleep", sleep)
        asyncio.run(app._run_audio_react_async(cfg))
        return sent

    def test_flash_rises_on_a_hit_and_fades_back(self, monkeypatch):
        plan = [ar.plan_fixture({"dimmer": 0, "brightness": [0]}, _abs(0))]
        cfg = {"effect": "flash", "react_to": "any", "decay_ms": 150, "plan": plan, "base": {1: 40}}

        def script(i, engine, now):
            if i == 2:
                engine.onset = (now, "other")
        sent = self._run(monkeypatch, cfg, script)
        values = [int(c[0].split("|")[2]) for c in sent]
        assert values[0] == 40                      # first frame: the look underneath
        assert values[1] == 255                     # the hit
        assert values[-1] == 40                     # faded back
        assert values[1:] == sorted(values[1:], reverse=True)

    @pytest.mark.parametrize("gap,flashes", [(0, 9), (1000 / 3, 2)])
    def test_hits_closer_than_the_gap_are_left_out(self, monkeypatch, gap, flashes):
        plan = [ar.plan_fixture({"dimmer": 0, "brightness": [0]}, _abs(0))]
        cfg = {"effect": "flash", "react_to": "any", "decay_ms": 50, "plan": plan, "base": {1: 0}, "min_gap_ms": gap}

        def script(i, engine, now):
            if i % 2 == 1:                          # a hit every 60 ms
                engine.onset = (now, "other")
        sent = self._run(monkeypatch, cfg, script, frames=19)
        assert [c[0] for c in sent].count("CH|1|255") == flashes

    def test_on_the_beat_flashes_on_the_clock_not_on_hits(self, monkeypatch):
        plan = [ar.plan_fixture({"dimmer": 0, "brightness": [0]}, _abs(0))]
        cfg = {"effect": "flash", "react_to": "any", "timing": "beat", "decay_ms": 60, "plan": plan,
               "base": {1: 0}, "min_gap_ms": 0}
        monkeypatch.setattr(app, "FX_BEAT_LEAD_S", 0.0)
        flashes = []

        def script(i, engine, now):
            # A beat every 300 ms (10 frames), the first at t = 1000.15 s;
            # hits heard off the beat must not flash while it has the beat.
            engine.beat = ((1000.15, 0.0, 0.3, 0.0), 0.5)
            if i % 7 == 3:
                engine.onset = (now, "other")
        sent = self._run(monkeypatch, cfg, script, frames=40)
        for n, c in enumerate(sent):
            if any(x.split("|")[2] != "0" for x in c) and (n == 0 or all(
                    x.split("|")[2] == "0" for x in sent[n - 1])):
                flashes.append(n)
        assert len(flashes) == 4      # the beats at 1000.15, .45, .75, 1001.05

    def test_on_the_beat_falls_back_to_hits_without_a_beat(self, monkeypatch):
        plan = [ar.plan_fixture({"dimmer": 0, "brightness": [0]}, _abs(0))]
        cfg = {"effect": "flash", "react_to": "any", "timing": "beat", "decay_ms": 150, "plan": plan,
               "base": {1: 0}}

        def script(i, engine, now):
            engine.beat = ((1000.15, 0.0, 0.3, 0.0), 0.0)   # no confidence
            if i == 2:
                engine.onset = (now, "other")
        sent = self._run(monkeypatch, cfg, script)
        assert ["CH|1|255"] in sent

    def test_kick_only_ignores_snares(self, monkeypatch):
        plan = [ar.plan_fixture({"dimmer": 0, "brightness": [0]}, _abs(0))]
        cfg = {"effect": "flash", "react_to": "kick", "decay_ms": 150, "plan": plan, "base": {1: 0}}

        def script(i, engine, now):
            if i == 2:
                engine.onset = (now, "snare")
        sent = self._run(monkeypatch, cfg, script)
        assert sent == [["CH|1|0"]]                 # only the initial frame

    def test_amplitude_only_sends_changes(self, monkeypatch):
        plan = [ar.plan_fixture({"red": 0, "green": 1, "blue": 2, "brightness": [0, 1, 2]}, _abs(0))]
        cfg = {"effect": "amplitude", "react_to": "any", "decay_ms": 250, "plan": plan, "base": {}}

        def script(i, engine, now):
            engine.level = 1.0 if i >= 5 else 0.0
        sent = self._run(monkeypatch, cfg, script)
        assert len(sent) == 2                       # quiet frame, then the loud frame
        r, g, b = (ar.quantize(v) for v in ar.amplitude_color(1.0))
        assert sorted(sent[1]) == sorted([f"CH|1|{r}", f"CH|2|{g}", f"CH|3|{b}"])


    def _red_blue(self, cfg_extra):
        plan = [ar.plan_fixture({"red": 0, "green": 1, "blue": 2}, _abs(0))]
        return {"effect": "steps", "react_to": "any", "decay_ms": 250, "plan": plan, "base": {},
                "colors": ["#ff0000", "#0000ff"], "spread": False, "step_fade_ms": 0, "min_gap_ms": 0,
                **cfg_extra}

    @staticmethod
    def _reds(sent):
        return [int(c.split("|")[2]) for frame in sent for c in frame if c.startswith("CH|1|")]

    def test_steps_change_colour_on_the_beat(self, monkeypatch):
        cfg = self._red_blue({"step_on": "beat"})
        monkeypatch.setattr(app, "FX_BEAT_LEAD_S", 0.0)

        def script(i, engine, now):
            engine.beat = ((1000.15, 0.0, 0.3, 0.0), 0.5)    # a beat every 10 frames
        reds = self._reds(self._run(monkeypatch, cfg, script, frames=40))
        assert reds[0] == 255 and len(reds) == 5            # red, then 4 changes on 4 beats
        assert reds == [255, 0, 255, 0, 255]

    @pytest.mark.parametrize("offset,beats", [(None, [4, 8]), (2, [2, 6])])
    def test_bar_steps_land_on_the_one(self, monkeypatch, offset, beats):
        cfg = self._red_blue({"step_on": "bar"})
        monkeypatch.setattr(app, "FX_BEAT_LEAD_S", 0.0)

        def script(i, engine, now):
            engine.beat = ((1000.0, 0.0, 0.3, 0.0), 0.5)    # beat n at 1000 + 0.3 n s
            engine.bar = (offset, "marked" if offset is not None else None)
        self._run(monkeypatch, cfg, script, frames=95)
        changes = [t for t, cmds in self.sent_at[1:] if any(c.startswith("CH|1|") for c in cmds)]
        # Without an offset bars start on beats 0, 4, 8; with the one on
        # beat 2 they start on 2, 6. Each step lands within a frame of it.
        assert len(changes) == len(beats)
        for t, beat in zip(changes, beats, strict=True):
            assert 0 <= t - (1000.0 + 0.3 * beat) < 0.035

    def test_phrase_parses_and_describes(self):
        settings, err = ar.parse_settings({"effect": "steps", "step_on": "phrase"})
        assert err is None and ar.describe(settings) == "colour steps (rainbow) every phrase"
        assert ar.STEP_EVERY["phrase"] == 16

    def test_bar_steps_on_every_fourth_hit_without_a_beat(self, monkeypatch):
        cfg = self._red_blue({"step_on": "bar"})

        def script(i, engine, now):
            if i % 2 == 0:
                engine.onset = (now, "kick")                 # 10 hits in 20 frames
        reds = self._reds(self._run(monkeypatch, cfg, script, frames=21))
        assert reds == [255, 0, 255]                         # two steps: hits 4 and 8

    def test_kick_steps_ignore_snares(self, monkeypatch):
        cfg = self._red_blue({"step_on": "kick"})

        def script(i, engine, now):
            if i == 2:
                engine.onset = (now, "snare")
            if i == 5:
                engine.onset = (now, "kick")
        assert self._reds(self._run(monkeypatch, cfg, script)) == [255, 0]

    def test_tone_follows_the_engine(self, monkeypatch):
        plan = [ar.plan_fixture({"red": 0, "green": 1, "blue": 2}, _abs(0))]
        cfg = {"effect": "tone", "react_to": "any", "decay_ms": 250, "plan": plan, "base": {}, "warmth": 0.0}

        def script(i, engine, now):
            engine.tone = 0.0 if i < 5 else 1.0
        sent = self._run(monkeypatch, cfg, script)
        blues = [int(c.split("|")[2]) for f in sent for c in f if c.startswith("CH|3|")]
        assert blues[1] < 50 and blues[-1] == ar.quantize(255)      # frame 0 is the start tone

    def _ext_cfg(self, frame):
        effect = types.SimpleNamespace(id="demo.fx", label="Fx", frame=frame)
        plan = [ar.plan_fixture({"brightness": [0], "dimmer": 0}, _abs(0))]
        return {"effect": "demo.fx", "react_to": "any", "decay_ms": 250, "plan": plan, "base": {1: 10},
                "ext": (effect, {"n": 0})}

    def test_an_extension_effect_renders_only_its_own_channels(self, monkeypatch):
        readings = []

        def frame(state, audio, now_ms):
            readings.append(audio)
            return [(1, 300), (99, 255), ("1", 5)] if len(readings) > 3 else [(1, -4)]
        cfg = self._ext_cfg(frame)
        monkeypatch.setattr(app, "FX_BEAT_LEAD_S", 0.0)

        def script(i, engine, now):
            engine.beat = ((1000.0, 0.0, 0.5, 0.0), 0.7)
            engine.onset = (123, "kick")
        sent = self._run(monkeypatch, cfg, script, frames=8)
        assert sent[0] == ["CH|1|0"]                       # clamped; channel 99 isn't the effect's
        assert ["CH|1|5"] in sent                           # the last value for a channel wins
        audio = readings[-1]
        assert audio["bands"]["high"] == 0.3 and audio["onset"]["kind"] == "kick"
        assert audio["beat"]["bpm"] == 120.0 and audio["beat"]["position"] > 0
        assert audio["bar"] == {"offset": None, "source": None} and audio["on"] is True
        assert audio["rms"] == 0.02 and audio["treble_hit_ms"] == 4321

    def test_an_extension_effect_that_keeps_raising_is_stopped(self, monkeypatch):
        calls = []

        def frame(state, audio, now_ms):
            calls.append(1)
            raise RuntimeError("bug")
        cfg = self._ext_cfg(frame)
        monkeypatch.setattr(app, "AUDIO_EXT_MAX_ERRORS", 5)
        sent = self._run(monkeypatch, cfg, lambda *a: None, frames=50)
        assert len(calls) == 5 and sent == []

    def test_quiet_rests_on_the_look_and_comes_back(self, monkeypatch):
        plan = [ar.plan_fixture({"brightness": [0]}, _abs(0))]
        quiet = {"look": "dark", "after_s": 1.0, "fade_ms": 0}
        cfg = {"effect": "amplitude", "react_to": "any", "decay_ms": 250, "plan": plan, "base": {1: 40},
               "quiet": quiet, "quiet_values": {1: 0}}
        seen = []

        def script(i, engine, now):
            engine.level = 1.0
            engine.sound = not (5 <= i < 60)       # quiet from frame 5 to 59
            seen.append(cfg.get("quiet_now"))
        sent = self._run(monkeypatch, cfg, script, frames=80)
        values = [int(c[0].split("|")[2]) for c in sent]
        assert values[0] == 64 and 0 in values      # lit, then dark in the quiet
        assert values[-1] == 255                    # loud again once it came back
        assert True in seen and seen[-1] is False


class TestRoutes:
    @pytest.fixture
    def client(self, monkeypatch):
        calls = {"start": [], "stop": []}
        engine = types.SimpleNamespace(
            available=True,
            state={"available": True, "enabled": False, "bpm": 0.0, "sensitivity": 0.02},
        )
        engine.get_state = lambda: dict(engine.state)
        engine.start = lambda device=None, sensitivity=None: calls["start"].append((device, sensitivity)) or engine.state.update(enabled=True) or True
        engine.stop = lambda: engine.state.update(enabled=False)
        engine.subscribe = engine.unsubscribe = lambda cb: None
        engine.set_sensitivity = lambda v: engine.state.update(sensitivity=v)
        monkeypatch.setattr(app, "_audio_engine", engine)
        monkeypatch.setattr(app, "_start_audio_react", lambda s: calls["start"].append(("react", s["effect"])) or {})
        monkeypatch.setattr(app, "_stop_audio_react", lambda restore=True: calls["stop"].append(restore))
        self.calls = calls
        return app.app.test_client()

    def test_enable_with_effect(self, client):
        resp = client.post("/api/audio/enable", json={"effect": "amplitude"})
        assert resp.status_code == 200
        assert self.calls["start"] == [(None, None), ("react", "amplitude")]

    def test_changing_effect_does_not_restart_capture(self, client):
        client.post("/api/audio/enable", json={"effect": "flash"})
        client.post("/api/audio/enable", json={"effect": "amplitude"})
        assert [c for c in self.calls["start"] if c[0] != "react"] == [(None, None)]

    def test_enable_without_effect_stops_it(self, client):
        client.post("/api/audio/enable", json={})
        assert self.calls["stop"] == [True]

    def test_bad_effect(self, client):
        assert client.post("/api/audio/enable", json={"effect": "laser"}).status_code == 400

    def test_disable_restores(self, client):
        assert client.post("/api/audio/disable").get_json()["react"] is None
        assert self.calls["stop"] == [True]

    @pytest.mark.parametrize("body,code", [({"sensitivity": 0.05}, 200), ({"sensitivity": "x"}, 400), ({"sensitivity": 3}, 400), ({}, 400)])
    def test_sensitivity(self, client, body, code):
        assert client.post("/api/audio/sensitivity", json=body).status_code == code


def test_flash_envelope_matches_quadratic():
    assert ar.flash_envelope(50, 200) == pytest.approx(math.pow(0.75, 2))


# ---------------------------------------------------------------------------
# Settings (shared by /api/audio/enable and cues)
# ---------------------------------------------------------------------------

def test_parse_settings_defaults_and_limits():
    settings, err = ar.parse_settings({})
    assert err is None and settings["effect"] is None and settings["decay_ms"] == 250
    settings, _ = ar.parse_settings({"react_to": "kick", "decay_ms": 5, "groups": ["a", 3]})
    assert settings == {"effect": "flash", "react_to": "kick", "decay_ms": 50, "groups": ["a"], "bands": None}
    assert ar.parse_settings({}, require_effect=True)[1].startswith("effect must be one of")
    assert ar.parse_settings({"effect": "flash", "decay_ms": True})[1] == "decay_ms must be a number"
    assert "bands keys" in ar.parse_settings({"effect": "spectrum", "bands": {"sub": []}})[1]
    assert ar.parse_settings([])[0] is None


def test_describe():
    assert ar.describe({"effect": "flash", "react_to": "kick", "groups": ["Pars"]}) == "flash on kick (Pars)"
    assert ar.describe({"effect": "flash", "react_to": "any"}) == "flash on every hit"
    assert ar.describe({"effect": "spectrum"}) == "spectrum"
    assert ar.describe(None) == ""


def test_quiet_scene_that_does_not_exist_is_refused(monkeypatch):
    monkeypatch.setattr(app, "_find_scene_element", lambda ref: None)
    monkeypatch.setattr(app, "_audio_react", None)
    settings, _ = ar.parse_settings({"effect": "flash", "quiet": {"look": "Nope"}})
    with pytest.raises(app.AudioReactTargetError, match="no scene called 'Nope'"):
        app._start_audio_react(settings)
    assert app._audio_react is None


def test_extension_effect_settings_go_through_its_parse():
    effect = types.SimpleNamespace(label="Layers", parse_options=lambda o: ({"k": o.get("k", 1)}, None))
    settings, err = ar.parse_settings({"effect": "demo.layers", "options": {"k": 2}}, extra={"demo.layers": effect})
    assert err is None and settings["options"] == {"k": 2} and settings["label"] == "Layers"
    assert ar.describe(settings) == "Layers"
    assert "demo.layers" in ar.parse_settings({"effect": "nope"}, extra={"demo.layers": effect})[1]
    assert ar.parse_settings({"effect": "demo.layers"})[1]        # not installed: refused
    bad = types.SimpleNamespace(label="L", parse_options=lambda o: (None, "k is wrong"))
    assert ar.parse_settings({"effect": "demo.l", "options": {}}, extra={"demo.l": bad})[1] == "k is wrong"


def test_extension_effect_start_gets_the_rig_and_can_refuse(monkeypatch):
    fixtures = [{"id": 1, "name": "Left", "channels": 3}, {"id": 2, "name": "Right", "channels": 3}]
    monkeypatch.setattr(app, "_target_fixtures", lambda groups: fixtures)
    monkeypatch.setattr(app, "_fixture_roles", lambda f: {"red": 0, "green": 1, "blue": 2, "brightness": [0, 1, 2]})
    monkeypatch.setattr(app, "_absolute_channel", lambda f, off: (f["id"] - 1) * 3 + off + 1)
    monkeypatch.setattr(app, "_load_groups", lambda: {"left": {"fixtures": [1]}, "empty": {"fixtures": []}})
    monkeypatch.setattr(app, "get_current_channel_values", lambda: {})
    monkeypatch.setattr(app, "_qlc_submit", lambda coro: coro.close())
    monkeypatch.setattr(app, "_audio_react", None)
    seen = {}
    effect = types.SimpleNamespace(id="demo.fx", label="Fx", start=lambda o, rig: seen.update(o=o, rig=rig) or "S")
    monkeypatch.setattr(app, "_ext_audio_effects", lambda: {"demo.fx": effect})
    try:
        app._start_audio_react({"effect": "demo.fx", "groups": None, "options": {"k": 1}})
        rig = seen["rig"]
        assert seen["o"] == {"k": 1} and rig["groups"] == {"left": [1]}
        assert rig["fixtures"][0] == {"id": 1, "name": "Left", "groups": ["left"], "rgb": (1, 2, 3),
                                      "dimmer": None, "brightness": [1, 2, 3], "strobe": None}
        assert app._audio_react["ext"] == (effect, "S")
        app._stop_audio_react(restore=False)

        def boom(o, rig):
            raise ValueError("no groups")
        effect.start = boom
        with pytest.raises(app.AudioReactTargetError, match="Fx couldn't start: no groups"):
            app._start_audio_react({"effect": "demo.fx", "groups": None, "options": {}})
    finally:
        app._stop_audio_react(restore=False)
