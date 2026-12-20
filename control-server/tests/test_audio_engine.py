"""Tests for audio_engine pure helpers (no hardware required)."""
import pytest
from audio_engine import (
    CAPTURE_RATES,
    TrebleHits,
    bpm_to_interval_ms,
    clamp_bpm,
    noise_gate_passes,
    pick_samplerate,
    smooth_bpm,
)


class TestBpmToIntervalMs:
    @pytest.mark.parametrize("bpm,expected_ms", [
        (60,   1000.0),
        (120,  500.0),
        (180,  333.333),
        (240,  250.0),
        (90,   666.667),
    ])
    def test_common_bpm_values(self, bpm, expected_ms):
        result = bpm_to_interval_ms(bpm)
        assert abs(result - expected_ms) < 0.5, f"bpm={bpm}: expected ~{expected_ms}, got {result}"

    def test_zero_bpm_raises(self):
        with pytest.raises(ValueError, match="BPM must be positive"):
            bpm_to_interval_ms(0)

    def test_negative_bpm_raises(self):
        with pytest.raises(ValueError, match="BPM must be positive"):
            bpm_to_interval_ms(-10)

    def test_returns_float(self):
        assert isinstance(bpm_to_interval_ms(120), float)

    def test_roundtrip(self):
        """60000 / interval_ms should give back the original BPM."""
        for bpm in [60, 90, 120, 140, 180, 200]:
            interval = bpm_to_interval_ms(bpm)
            assert abs(60_000.0 / interval - bpm) < 0.001


class TestClampBpm:
    @pytest.mark.parametrize("bpm,lo,hi,expected", [
        (120, 60, 200, 120),    # in range
        (50,  60, 200, 60),     # below lo
        (250, 60, 200, 200),    # above hi
        (60,  60, 200, 60),     # at lo boundary
        (200, 60, 200, 200),    # at hi boundary
    ])
    def test_clamp_cases(self, bpm, lo, hi, expected):
        assert clamp_bpm(bpm, lo, hi) == expected

    def test_default_range(self):
        """Default lo=60, hi=200."""
        assert clamp_bpm(30)  == 60.0
        assert clamp_bpm(120) == 120.0
        assert clamp_bpm(240) == 200.0

    def test_float_input(self):
        assert clamp_bpm(119.7, 60, 200) == 119.7

    def test_returns_float(self):
        assert isinstance(clamp_bpm(120), float)


class TestNoiseGatePasses:
    @pytest.mark.parametrize("rms,threshold,expected", [
        (0.05, 0.02, True),   # above threshold
        (0.01, 0.02, False),  # below threshold
        (0.02, 0.02, True),   # exactly at threshold
        (0.0,  0.02, False),  # silence
        (0.5,  0.0,  True),   # zero threshold always passes
        (0.0,  0.0,  True),   # zero rms with zero threshold
    ])
    def test_gate_cases(self, rms, threshold, expected):
        assert noise_gate_passes(rms, threshold) == expected

    def test_negative_threshold_blocks(self):
        """Negative threshold should never pass (invalid config)."""
        assert not noise_gate_passes(0.5, -0.01)

    def test_returns_bool(self):
        assert isinstance(noise_gate_passes(0.1, 0.05), bool)


class TestSmoothBpm:
    def test_empty_history_returns_zero(self):
        assert smooth_bpm([]) == 0.0

    def test_single_value(self):
        assert smooth_bpm([120.0]) == 120.0

    def test_median_of_odd_count(self):
        assert smooth_bpm([100, 110, 120]) == 110.0

    def test_median_of_even_count(self):
        assert smooth_bpm([100, 110, 120, 130]) == 115.0

    def test_window_limits_history(self):
        """With window=3, only the last 3 values are considered."""
        history = [60, 60, 60, 60, 60, 120, 120, 120]  # 8 items
        result = smooth_bpm(history, window=3)
        # Last 3 items are [120, 120, 120] → median = 120
        assert result == 120.0

    def test_window_larger_than_history(self):
        """Window larger than history uses all available values."""
        history = [100, 110]
        result = smooth_bpm(history, window=10)
        assert result == 105.0

    def test_outlier_rejection(self):
        """Median resists a single outlier better than mean would."""
        history = [119, 120, 121, 122, 200]  # 200 is an outlier
        result = smooth_bpm(history, window=5)
        assert result == 121.0  # median, not mean (156.4)

    def test_returns_float(self):
        assert isinstance(smooth_bpm([120, 121, 119]), float)


class TestBeatSnapshot:
    def test_nothing_while_the_mic_is_off(self):
        from audio_engine import AudioEngine
        eng = AudioEngine()
        eng._beat = (0.0, 0.0, 0.5, 0.0)
        eng._beat_confidence = 0.4
        assert eng.beat_snapshot() == (None, 0.0)
        eng._running = True
        assert eng.beat_snapshot() == ((0.0, 0.0, 0.5, 0.0), 0.4)
        eng._running = False

    def test_state_reports_the_beat(self):
        from audio_engine import AudioEngine
        state = AudioEngine().get_state()
        assert state["beat"] == {"locked": False, "confidence": 0.0, "state": "off", "held": False,
                                 "last_resync": None}
        assert state["lock_to_track"] is False


class TestPickSamplerate:
    def test_prefers_44100(self):
        assert pick_samplerate(lambda r: True) == 44100

    def test_falls_back_to_48000_when_44100_raises(self):
        def accepts(rate):
            if rate != 48000:
                raise ValueError("Invalid sample rate")
            return True
        assert pick_samplerate(accepts) == 48000

    def test_false_counts_as_refusal(self):
        assert pick_samplerate(lambda r: r == 48000) == 48000

    def test_none_accepted(self):
        def accepts(rate):
            raise ValueError("Invalid sample rate")
        assert pick_samplerate(accepts) is None

    def test_default_rates(self):
        assert CAPTURE_RATES == (44100, 48000)


class TestTrebleHits:
    def bed(self, hits, n=20, t=0.0):
        for _ in range(n):                       # a steady treble bed with a little movement
            hits.update(0.02 + 0.005 * (int(t * 43) % 3), 0.0, t)
            t += 1 / 43
        return t

    def test_a_burst_over_the_bed_is_a_hit(self):
        hits = TrebleHits()
        t = self.bed(hits)
        assert hits.update(0.3, 0.0, t) is True

    def test_not_before_it_has_heard_enough(self):
        hits = TrebleHits()
        assert hits.update(0.5, 0.0, 0.0) is False

    def test_a_kick_rising_more_than_the_treble_is_not_a_hat(self):
        hits = TrebleHits()
        t = self.bed(hits)
        assert hits.update(0.3, 0.6, t) is False

    def test_two_hits_need_a_gap(self):
        hits = TrebleHits()
        t = self.bed(hits)
        assert hits.update(0.3, 0.0, t) is True
        assert hits.update(0.3, 0.0, t + 0.03) is False
        t = self.bed(hits, t=t + 0.05)
        assert hits.update(0.6, 0.0, t) is True

    def test_too_small_to_count(self):
        hits = TrebleHits(floor=0.05)
        t = 0.0
        for _ in range(20):
            hits.update(0.001, 0.0, t)
            t += 1 / 43
        assert hits.update(0.02, 0.0, t) is False
