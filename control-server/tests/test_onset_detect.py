"""Tests for onset_detect.py, the live mic's onset detector."""
import pytest

np = pytest.importorskip("numpy")

from onset_detect import OnsetDetector, filtfilt, level_db, peak_threshold  # noqa: E402

SR, HOP = 44100, 512
HITS = [0.3, 0.75, 1.1, 1.55, 1.62, 2.2, 2.6, 3.05, 3.5]   # seconds


def two_tones(seconds=4.0):
    t = np.arange(int(seconds * SR)) / SR
    return t, 0.05 * np.sin(2 * np.pi * 220 * t) + 0.03 * np.sin(2 * np.pi * 331 * t)


def hits_signal():
    """A steady chord with kicks (80 Hz) and hats (2 kHz) at HITS."""
    t, x = two_tones()
    for i, at in enumerate(HITS):
        f = 80.0 if i % 2 == 0 else 2000.0
        m = t >= at
        d = t[m] - at
        x[m] += 0.6 * np.exp(-d / 0.03) * np.sin(2 * np.pi * f * d)
    return x.astype(np.float32)


def run(x, det=None):
    det = det or OnsetDetector(1024, HOP, SR)
    onsets, odfs = [], []
    for i in range(len(x) // HOP):
        onset, odf = det(x[i * HOP:(i + 1) * HOP])
        odfs.append(odf)
        if onset:
            onsets.append(i)
    return onsets, odfs


class TestOnsetDetector:
    def test_matches_aubio_on_hits(self):
        # aubio 0.4.9's onset("complex", 1024, 512, 44100) on this signal
        # reported hops [0, 28, 67, 97, 136, 143, 192, 226, 265, 304]. Hop 0
        # is aubio's start-of-stream rule (any sound in the first hop counts),
        # which we leave out: it only made the lights flash when the mic
        # was switched on.
        onsets, _ = run(hits_signal())
        assert onsets == [28, 67, 97, 136, 143, 192, 226, 265, 304]

    def test_each_hit_is_reported_a_few_hops_late(self):
        onsets, _ = run(hits_signal())
        for at, hop in zip(HITS, onsets, strict=True):
            assert 0 <= hop - at * SR / HOP <= 4

    def test_onset_function_peaks_at_hits(self):
        _, odfs = run(hits_signal())
        hop = int(HITS[0] * SR / HOP)
        assert max(odfs[hop:hop + 3]) > 3 * np.median(odfs[10:])

    def test_steady_tones_give_no_onsets(self):
        _, x = two_tones()
        onsets, _ = run(x.astype(np.float32))
        assert onsets == []

    def test_silence_gives_no_onsets(self):
        onsets, odfs = run(np.zeros(SR * 2, dtype=np.float32))
        assert onsets == [] and max(odfs) == 0.0

    def test_quiet_hits_are_gated(self):
        # The same hits 80 dB down sit below the -70 dB silence gate.
        onsets, _ = run(hits_signal() * 1e-4)
        assert onsets == []

    def test_hits_closer_than_50ms_count_once(self):
        t, x = two_tones(1.0)
        for at in (0.5, 0.52):
            m = t >= at
            d = t[m] - at
            x[m] += 0.6 * np.exp(-d / 0.01) * np.sin(2 * np.pi * 2000 * d)
        onsets, _ = run(x.astype(np.float32))
        assert len(onsets) == 1

    def test_rejects_the_wrong_hop_size(self):
        with pytest.raises(ValueError):
            OnsetDetector(1024, HOP, SR)(np.zeros(256, dtype=np.float32))

    def test_rejects_a_hop_longer_than_the_frame(self):
        with pytest.raises(ValueError):
            OnsetDetector(256, 512, SR)

    def test_keeps_the_latest_value(self):
        det = OnsetDetector(1024, HOP, SR)
        x = hits_signal()
        _, odf = det(x[:HOP])
        assert det.descriptor == odf


class TestHelpers:
    def test_filtfilt_is_symmetric(self):
        # Forwards then backwards: a spike in the middle spreads evenly.
        out = filtfilt([0, 0, 0, 1, 0, 0, 0])
        assert out[2] == pytest.approx(out[4], rel=0.1)
        assert out[3] == max(out)

    def test_flat_window_is_below_threshold(self):
        assert peak_threshold([1.0] * 7, 0.15) < 0

    def test_spike_is_above_threshold(self):
        assert peak_threshold([1, 1, 1, 1, 1, 10, 1], 0.15) > 0

    def test_level_db(self):
        assert level_db(np.ones(512)) == pytest.approx(0.0)
        assert level_db(np.full(512, 0.1)) == pytest.approx(-20.0)
        assert level_db(np.zeros(512)) == float("-inf")
