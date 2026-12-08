"""Live onset detection for the mic: our own replacement for aubio.

The audio engine used ``aubio.onset("complex", 1024, 512, sr)``. aubio is
GPLv3, has no wheels and needs build workarounds, so this module does the
same job in numpy: the published complex-domain method, with the settings
aubio used by default, so onsets land where they did before:

1. A 1024-sample Hann-windowed FFT, every 512-sample hop.
2. Adaptive spectral whitening: each bin is divided by a slowly decaying
   peak of itself (floor 1e-4, falling 60 dB over 250 s).
3. Log compression: ``log(1 + mag)``.
4. Complex-domain onset function (Bello & Sandler 2003, Duxbury 2003): the
   distance between each bin and the value predicted from the two frames
   before it (same magnitude, phase advancing at the same rate), summed.
5. Peak picking over the last 7 values: smooth them forwards and
   backwards, then a peak above ``median + threshold * mean`` is an onset.
6. No onset in a hop quieter than -70 dB, nor within 50 ms of the last one.

``OnsetDetector(samples)`` returns ``(is_onset, odf)``: whether this hop
ends an onset (reported a couple of hops late, as aubio does) and the onset
function's value, which ``BeatTracker`` follows for the beat.

Pure: numpy only, no audio I/O. Tests in tests/test_onset_detect.py.
"""
import math

import numpy as np

# The peak picker's smoothing filter, as b0 b1 b2 a1 a2. These are the
# coefficients aubio 0.4.9 really runs with: its source comments describe a
# 2nd-order Butterworth (a1 -0.595, a2 0.235), but a "FIXME" swaps in these.
# Matching them is what makes our onsets land where aubio's did.
_LOWPASS = (0.15998789, 0.31997577, 0.15998789, 0.23484048, 0.0)
_PRE, _POST = 1, 5            # peak-picker window: 1 newer value, 5 older ones


def _lowpass(x: list) -> list:
    """The smoothing filter over *x*, starting from rest."""
    b0, b1, b2, a1, a2 = _LOWPASS
    x1 = x2 = y1 = y2 = 0.0
    out = []
    for v in x:
        y = b0 * v + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2
        x2, x1, y2, y1 = x1, v, y1, y
        out.append(y)
    return out


def filtfilt(x: list) -> list:
    """The smoothing filter run forwards then backwards: no phase shift."""
    return _lowpass(_lowpass(x)[::-1])[::-1]


def peak_threshold(window: list, threshold: float) -> float:
    """How far the filtered window's value of interest sits above its
    adaptive threshold (median + threshold * mean). Positive = above."""
    proc = filtfilt(window)
    mean = sum(proc) / len(proc)
    median = sorted(proc)[len(proc) // 2]
    return proc[_POST] - median - mean * threshold


def level_db(samples) -> float:
    """Mean power of *samples* in dB (-inf for digital silence)."""
    power = float(np.mean(np.square(samples, dtype=np.float64)))
    return 10.0 * math.log10(power) if power > 0 else float("-inf")


class OnsetDetector:
    """Complex-domain onset detector, fed one hop of mono float samples at
    a time. Settings default to aubio's for its "complex" method."""

    def __init__(self, buf_size: int = 1024, hop_size: int = 512, samplerate: int = 44100, *,
                 threshold: float = 0.15, minioi_s: float = 0.05, silence_db: float = -70.0,
                 whitening: bool = True, relax_s: float = 250.0, floor: float = 1e-4,
                 compression: float = 1.0):
        if hop_size <= 0 or buf_size < hop_size:
            raise ValueError("need 0 < hop_size <= buf_size")
        self.buf_size = buf_size
        self.hop_size = hop_size
        self.samplerate = samplerate
        self.threshold = threshold
        self.minioi = int(round(minioi_s * samplerate))
        self.silence_db = silence_db
        self.whitening = whitening
        self.floor = floor
        self.decay = 0.001 ** ((hop_size / samplerate) / relax_s)
        self.compression = compression
        # Periodic Hann window, as aubio's "hanningz".
        n = np.arange(buf_size)
        self._window = (0.5 - 0.5 * np.cos(2.0 * np.pi * n / buf_size)).astype(np.float64)
        self._frame = np.zeros(buf_size, dtype=np.float64)
        bins = buf_size // 2 + 1
        self._peaks = np.zeros(bins)
        self._old_mag = np.zeros(bins)
        self._phase1 = np.zeros(bins)
        self._phase2 = np.zeros(bins)
        self._odfs = [0.0] * (_PRE + _POST + 1)
        self._peek = [0.0, 0.0, 0.0]
        self._frames = 0              # samples fed so far
        self._last_onset = 0          # sample position of the last onset
        self.descriptor = 0.0         # the latest onset-function value

    def onset_function(self, samples) -> float:
        """Slide in one hop and return the complex-domain onset value."""
        hop = np.asarray(samples, dtype=np.float64)
        if hop.shape != (self.hop_size,):
            raise ValueError(f"expected {self.hop_size} samples, got {hop.shape}")
        self._frame[:-self.hop_size] = self._frame[self.hop_size:]
        self._frame[-self.hop_size:] = hop
        spec = np.fft.rfft(self._frame * self._window)
        mag = np.abs(spec)
        phase = np.angle(spec)
        if self.whitening:
            self._peaks = np.maximum(mag, np.maximum(self._peaks * self.decay, self.floor))
            mag = mag / self._peaks
        if self.compression:
            mag = np.log1p(self.compression * mag)
        predicted = 2.0 * self._phase1 - self._phase2
        dist = (self._old_mag ** 2 + mag ** 2
                - 2.0 * self._old_mag * mag * np.cos(predicted - phase))
        odf = float(np.sum(np.sqrt(np.abs(dist))))
        self._phase2, self._phase1, self._old_mag = self._phase1, phase, mag
        return odf

    def __call__(self, samples) -> tuple[bool, float]:
        odf = self.onset_function(samples)
        self.descriptor = odf
        self._odfs = self._odfs[1:] + [odf]
        self._peek = self._peek[1:] + [peak_threshold(self._odfs, self.threshold)]
        a, b, c = self._peek
        onset = False
        if b > a and b > c and b > 0.0:
            # Where the peak falls between hops (quadratic fit), as aubio.
            den = a - 2.0 * b + c
            offset = 1.0 + (0.5 * (a - c) / den if den else 0.0)
            at = self._frames + int(round(offset * self.hop_size))
            if level_db(samples) >= self.silence_db and self._last_onset + self.minioi < at:
                self._last_onset = at
                onset = True
        self._frames += self.hop_size
        return onset, odf
