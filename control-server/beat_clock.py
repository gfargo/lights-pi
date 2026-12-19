"""Phase-locked beat clock for the live mic.

The audio engine used to give effects only a tempo (aubio's BPM). An effect
set to audio speed then ran its own cycle from whenever it started, so its
pulses sat wherever that start put them, and every wobble of the tempo
estimate slid them further. Replaying the Shadow World tracks through the
capture path showed pulses within a tenth of a beat of the music's beats
only 20% of the time, which is what random timing gives.

This module tracks the beat's phase as well as its period:

- ``BeatTracker`` is fed one onset-strength value per capture hop (the
  onset detector's value, onset_detect.py, plus the low band's spectral
  flux, so the kick counts
  double). Every quarter second it finds the period in the last 6 s by
  autocorrelation (leaning towards ~120 BPM, and towards the tempo it
  already has, so it doesn't flip octaves), then where the beats fall with
  a comb over the last few periods.
- ``BeatClock`` turns those estimates into a beat position that runs
  smoothly: a phase-locked loop nudges the phase and the period towards
  each estimate, spreading a phase correction over the next beat, so the
  position never jumps or runs backwards. With nothing to hear it carries
  on at the last tempo.

Readers on other threads take ``BeatClock.snapshot()`` (a tuple, replaced
whole) and compute the position with ``position_at``; nothing here takes a
lock, so it is safe on the capture thread and the QLC+ loop thread alike.

Pure: no audio, no I/O. Tests in tests/test_beat_clock.py.
"""
import math
from collections import deque

try:   # numpy makes the autocorrelation cheap on a Pi 3; plain Python works too
    import numpy as _np
except ImportError:   # pragma: no cover - numpy ships with the audio deps
    _np = None

def position_at(snapshot, t: float) -> float | None:
    """Beat position (beats, fractional) at time *t* from a clock snapshot,
    or None when the clock has no tempo yet."""
    if not snapshot:
        return None
    anchor_t, anchor_pos, period, slew = snapshot
    if not period:
        return None
    x = (t - anchor_t) / period
    return anchor_pos + x + slew * min(1.0, max(0.0, x))


def seconds_to_beat(snapshot, t: float, target: float) -> float | None:
    """Seconds from *t* until the position reaches *target* (≥ 0), or None."""
    pos = position_at(snapshot, t)
    if pos is None:
        return None
    _, _, period, slew = snapshot
    # The slew only bends the first beat after an anchor: near enough to
    # step on, and the caller looks again each step.
    rate = (1.0 + slew) if abs(slew) < 0.9 else 1.0
    return max(0.0, (target - pos) * period / max(rate, 0.1))


def last_beat_at(snapshot, t: float) -> float | None:
    """The time of the last beat at or before *t* (where the position was a
    whole number), or None when the clock has no tempo yet. The slew a
    correction leaves is ignored: it bends at most the beat after an anchor,
    so the answer is within that correction of the true beat."""
    pos = position_at(snapshot, t)
    if pos is None:
        return None
    period = snapshot[2]
    return t - (pos - math.floor(pos)) * period


def cycle_anchor(position: float, beats_per_cycle: float) -> float:
    """Where an effect's cycles count from when it starts at *position*: the
    beat at or before it, so the cycle's start lands on a beat."""
    return math.floor(position) if beats_per_cycle > 0 else position


class BeatClock:
    """A beat position that follows phase estimates without jumping.

    position(t) = anchor_pos + x + slew·min(1, x), with x the beats since the
    anchor at the current period. A phase correction goes into ``slew`` and
    is used up over the next beat (the clock runs a little fast or slow for
    one beat), so the position is continuous and, with |slew| < 1, rises.
    """

    def __init__(self, *, phase_gain: float = 0.12, period_gain: float = 0.02, window: float = 0.25,
                 max_slew: float = 0.25, hint_tol: float = 0.06, hint_hold_s: float = 3.0,
                 flip_after: int = 12, min_bpm: float = 60.0, max_bpm: float = 200.0):
        self.phase_gain, self.period_gain, self.window = phase_gain, period_gain, window
        self.max_slew, self.hint_tol, self.hint_hold_s = max_slew, hint_tol, hint_hold_s
        self.flip_after = flip_after
        self.min_period, self.max_period = 60.0 / max_bpm, 60.0 / min_bpm
        self.period: float | None = None
        self.anchor_t = 0.0
        self.anchor_pos = 0.0
        self.slew = 0.0
        self._half = 0
        self._disagree_since: float | None = None
        self._snap: tuple | None = None

    def snapshot(self) -> tuple | None:
        """(anchor_t, anchor_pos, period, slew), or None before a tempo.
        Built once per change, so a reader on another thread always gets a
        consistent set."""
        return self._snap

    def _publish(self) -> None:
        self._snap = (self.anchor_t, self.anchor_pos, self.period, self.slew) if self.period else None

    def position(self, t: float) -> float:
        if not self.period:
            return self.anchor_pos
        x = (t - self.anchor_t) / self.period
        return self.anchor_pos + x + self.slew * min(1.0, max(0.0, x))

    def _clamp(self, period: float) -> float:
        return max(self.min_period, min(self.max_period, period))

    @property
    def bpm(self) -> float:
        return 60.0 / self.period if self.period else 0.0

    def _rebase(self, now: float) -> None:
        if self.period:
            x = max(0.0, (now - self.anchor_t) / self.period)
            self.anchor_pos = self.position(now)
            self.slew -= self.slew * min(1.0, x)
        self.anchor_t = now

    def _set_period(self, period: float, now: float) -> None:
        self._rebase(now)
        self.period = self._clamp(period)
        self._publish()

    def set_tempo(self, bpm: float, now: float) -> None:
        """Change the tempo and keep the phase: the position carries on from
        where it is at *now*, at the new period. Starts the clock (a beat at
        *now*) when it has no tempo yet."""
        if not bpm or bpm <= 0:
            return
        if not self.period:
            self.anchor_t, self.anchor_pos, self.slew = now, 0.0, 0.0
        self._set_period(60.0 / bpm, now)

    def tempo_hint(self, bpm: float, now: float) -> None:
        """A tempo estimate. Starts the clock; afterwards it only re-seeds
        the period when the estimate has disagreed (beyond half, same or
        double) for ``hint_hold_s``: the music changed tempo."""
        if not bpm or bpm <= 0:
            return
        if not self.period:
            self.anchor_t = now
            self._set_period(60.0 / bpm, now)
            return
        cur = self.bpm
        if any(abs(bpm * m - cur) / cur <= self.hint_tol for m in (0.5, 1.0, 2.0)):
            self._disagree_since = None
            return
        if self._disagree_since is None:
            self._disagree_since = now
        elif now - self._disagree_since >= self.hint_hold_s:
            self._set_period(60.0 / bpm, now)
            self._disagree_since = None

    def phase_error(self, t_beat: float) -> float | None:
        """How far *t_beat* is from the clock's nearest beat, in beats
        (−0.5 to 0.5; positive: the clock is ahead), or None before a tempo."""
        if not self.period:
            return None
        p = self.position(t_beat)
        return p - round(p)

    def observe_beat(self, t_beat: float, now: float, bpm: float | None = None, *,
                     phase_gain: float | None = None, period_gain: float | None = None,
                     window: float | None = None, flip: bool = True) -> None:
        """A beat heard (or estimated) at *t_beat*. Within ``window`` of the
        clock's beat: pull the phase and the period towards it. Near the
        off-beat ``flip_after`` times running: the clock is on the off-beat,
        so move it half a beat (over the next beat). The keyword arguments
        stand in for the clock's own gains and window for this beat, and
        *flip* False never moves it half a beat (a locked tracker)."""
        phase_gain = self.phase_gain if phase_gain is None else phase_gain
        period_gain = self.period_gain if period_gain is None else period_gain
        window = self.window if window is None else window
        if not self.period:
            if bpm:
                self._set_period(60.0 / bpm, now)
                self.anchor_t, self.anchor_pos = t_beat, 0.0
                self._publish()
            return
        p = self.position(t_beat)
        err = p - round(p)
        if abs(err) <= window:
            self._half = 0
            self._rebase(now)
            self.slew = max(-self.max_slew, min(self.max_slew, self.slew - phase_gain * err))
            self.period = self._clamp(self.period * (1.0 + period_gain * err))
        elif flip and abs(err) >= 0.5 - self.window:
            self._half += 1
            if self._half >= self.flip_after:
                self._rebase(now)
                self.slew = max(-0.5, min(0.5, self.slew - err))
                self._half = 0
        self._publish()

    def align(self, t_beat: float, bpm: float, now: float) -> None:
        """Put a beat at *t_beat* at *bpm* (tap tempo: the last tap is a
        beat). The phase moves over the next beat, never jumping."""
        if not bpm or bpm <= 0:
            return
        if not self.period:
            self.period = self._clamp(60.0 / bpm)
            self.anchor_t, self.anchor_pos, self.slew = t_beat, 0.0, 0.0
            self._publish()
            return
        self._set_period(60.0 / bpm, now)
        p = self.position(t_beat) + self.slew     # where it lands once the slew left is used
        self.slew = max(-0.5, min(0.5, self.slew - (p - round(p))))
        self._publish()


# What a tracker is doing (BeatTracker.state):
LISTENING = "listening"    # no steady beat heard yet, or none for a while
FOLLOWING = "following"    # following the beat, tempo and phase both free
LOCKED = "locked"          # lock to track: the tempo is held, the phase barely moves
RESYNCING = "resyncing"    # the song changed (or Re-sync): the next beat heard resets the clock


class BeatTracker:
    """Online tempo and beat phase from an onset-strength stream.

    feed(odf, low, t) once per capture hop: *odf* is a full-band onset
    descriptor, *low* the low band's spectral flux (or 0), *t* the time the
    hop ends. Each scales itself by a slow peak follower, so the two count
    alike whatever the level. ``clock`` holds the result.

    Lock to track (*lock* True): once the tempo has held within
    ``lock_tol`` for ``lock_after_s`` and the beats land on the clock's, the
    tempo is held and the phase follows only gently (``lock_phase_gain``,
    within ``lock_window``, never moved half a beat), so a busy passage or
    a fill can't pull it about. The clock re-syncs to the next beat heard
    (``align``: moved over one beat, never a jump) when the song changes:
    after ``gap_s`` of silence, when the tempo heard has disagreed for
    ``change_s``, when the beats have sat off the clock's for the last
    ``drift_beats`` estimates, or on ``resync()``.
    """

    def __init__(self, hop_s: float, *, window_s: float = 6.0, every_s: float = 0.25,
                 min_bpm: float = 70.0, max_bpm: float = 180.0, low_weight: float = 2.0,
                 delay_s: float = 0.04, stick: float = 1.5, min_confidence: float = 0.05,
                 clock: BeatClock | None = None, lock: bool = False, lock_after_s: float = 8.0,
                 lock_tol: float = 0.015, lock_max_err: float = 0.08, lock_phase_gain: float = 0.06,
                 lock_period_gain: float = 0.01, lock_window: float = 0.15, change_s: float = 2.0,
                 change_tol: float = 0.04, gap_s: float = 2.0, drift_beats: int = 12,
                 drift_err: float = 0.25):
        self.hop_s = hop_s
        self.n = max(8, int(round(window_s / hop_s)))
        self.buf: deque = deque(maxlen=self.n)
        self.every = max(1, int(round(every_s / hop_s)))
        self.min_lag = max(2, int(math.floor(60.0 / max_bpm / hop_s)))
        self.max_lag = int(math.ceil(60.0 / min_bpm / hop_s))
        self.low_weight = low_weight
        self.delay_s = delay_s
        self.stick = stick
        self.min_confidence = min_confidence
        self.clock = clock or BeatClock()
        self.bpm = 0.0
        self.estimate = 0.0   # best tempo guess at the last update, locked or not
        self.confidence = 0.0
        self._odf_peak = 1e-9
        self._low_peak = 1e-9
        self._count = 0
        # Lock to track.
        self.lock = lock
        self.lock_after_s, self.lock_tol, self.lock_max_err = lock_after_s, lock_tol, lock_max_err
        self.lock_phase_gain, self.lock_period_gain = lock_phase_gain, lock_period_gain
        self.lock_window, self.change_s, self.change_tol = lock_window, change_s, change_tol
        self.gap_s, self.drift_err = gap_s, drift_err
        self.state = LISTENING
        self.resyncs = 0               # how many times the clock re-synced (for the UI and tests)
        self.last_resync = None        # why: "gap", "tempo", "drift" or "asked"
        self._errs: deque = deque(maxlen=max(2, drift_beats))
        self._stable_bpm: float | None = None
        self._stable_since: float | None = None
        self._change_since: float | None = None
        self._quiet_since: float | None = None
        self._resync_asked = False

    @property
    def locked(self) -> bool:
        """A steady beat is being heard (and the clock follows it)."""
        return self.clock.period is not None and self.confidence >= self.min_confidence

    def resync(self) -> None:
        """Re-sync the clock to the next beat heard (a person pressed
        Re-sync). Safe from another thread: it only sets a flag."""
        self._resync_asked = True

    def set_lock(self, on: bool) -> None:
        """Turn lock to track on or off. Off goes back to following."""
        self.lock = bool(on)
        if not self.lock and self.state in (LOCKED, RESYNCING):
            self.state = FOLLOWING if self.clock.period else LISTENING
        self._stable_since = self._change_since = None

    def _start_resync(self, why: str) -> None:
        self.state = RESYNCING
        self.last_resync = why
        if why == "gap":
            # What came before the silence is the last song: forget it, so
            # the next estimate is the new one's alone.
            self.buf.clear()
            self._count = 0
        self._stable_since = self._change_since = None
        self._errs.clear()

    def feed(self, odf: float, low: float, t: float) -> None:
        odf = max(0.0, float(odf))
        low = max(0.0, float(low))
        # Silence: the noise gate gives exact zeros. A gap this long while
        # locked (or following) means the song may have changed.
        if odf == 0.0 and low == 0.0:
            if self._quiet_since is None:
                self._quiet_since = t
            elif (self.lock and t - self._quiet_since >= self.gap_s
                  and self.state in (LOCKED, FOLLOWING)):
                self._start_resync("gap")
        else:
            self._quiet_since = None
        self._odf_peak = max(self._odf_peak * 0.9995, odf)
        self._low_peak = max(self._low_peak * 0.9995, low)
        self.buf.append(odf / self._odf_peak + self.low_weight * low / self._low_peak)
        self._count += 1
        if self._count % self.every == 0 and len(self.buf) >= self.n // 2:
            self.update(t)

    def _autocorr(self, d: list) -> dict:
        n = len(d)
        out = {}
        if _np is not None:
            a = _np.asarray(d, dtype=float)
            a0 = float(a @ a)
            if a0 <= 0:
                return out
            for lag in range(self.min_lag, min(self.max_lag, n - 1) + 1):
                out[lag] = float(a[lag:] @ a[:-lag]) / a0
            return out
        a0 = sum(v * v for v in d)
        if a0 <= 0:
            return out
        for lag in range(self.min_lag, min(self.max_lag, n - 1) + 1):
            out[lag] = sum(x * y for x, y in zip(d[lag:], d[:-lag], strict=False)) / a0
        return out

    def update(self, t: float) -> None:
        """Re-estimate tempo and phase from the buffer (feed calls this)."""
        x = list(self.buf)
        n = len(x)
        mean = sum(x) / n
        acs = self._autocorr([v - mean for v in x])
        if not acs:
            self.confidence = 0.0
            return
        cur_lag = self.clock.period / self.hop_s if self.clock.period else None
        best = best_lag = None
        for lag, ac in acs.items():
            bpm = 60.0 / (lag * self.hop_s)
            w = math.exp(-0.5 * math.log2(bpm / 120.0) ** 2)
            if cur_lag:
                w *= 1.0 + self.stick * math.exp(-0.5 * (math.log2(lag / cur_lag) / 0.04) ** 2)
            if best is None or ac * w > best:
                best, best_lag = ac * w, lag
        self.confidence = max(0.0, acs[best_lag])
        if self.confidence > 0:
            self.estimate = 60.0 / (best_lag * self.hop_s)
        if self.confidence < self.min_confidence:
            return
        lag = float(best_lag)
        if best_lag - 1 in acs and best_lag + 1 in acs:
            y0, y1, y2 = acs[best_lag - 1], acs[best_lag], acs[best_lag + 1]
            den = y0 - 2 * y1 + y2
            if den < 0:
                lag += max(-0.5, min(0.5, 0.5 * (y0 - y2) / den))
        self.bpm = 60.0 / (lag * self.hop_s)
        # Where the beats fall: a comb at that period over the last few
        # beats, newest weighted most, each tooth taking the max of ±1 hop.
        k_max = max(2, min(8, int((n - 2) / lag)))
        best_ph, best_sc = 0, None
        for ph in range(int(lag) + 1):
            sc = 0.0
            for k in range(k_max):
                i = n - 1 - ph - int(round(k * lag))
                if i < 1:
                    break
                v = max(x[i - 1], x[i], x[i + 1] if i + 1 < n else 0.0)
                sc += v * (1.0 - 0.08 * k)
            if best_sc is None or sc > best_sc:
                best_sc, best_ph = sc, ph
        t_beat = t - best_ph * self.hop_s - self.delay_s
        if self._resync_asked:
            self._resync_asked = False
            if self.clock.period:
                self._start_resync("asked")
        if not self.lock:
            self.clock.tempo_hint(self.bpm, now=t)
            self.clock.observe_beat(t_beat, now=t, bpm=self.bpm)
            self.state = FOLLOWING if self.clock.period else LISTENING
            return
        self._lock_step(t_beat, t)

    def _lock_step(self, t_beat: float, t: float) -> None:
        """One confident estimate with lock to track on."""
        clock = self.clock
        if self.state == RESYNCING or not clock.period:
            # The first beat after a change: put the clock on it, at the
            # tempo heard now. align moves the phase over the next beat.
            if clock.period:
                clock.align(t_beat, self.bpm, now=t)
                self.resyncs += 1
            else:
                clock.observe_beat(t_beat, now=t, bpm=self.bpm)
            self.state = FOLLOWING
            self._stable_bpm, self._stable_since = self.bpm, t
            self._errs.clear()
            return
        err = clock.phase_error(t_beat)
        if self.state == LOCKED:
            cur = clock.bpm
            agrees = any(abs(self.bpm * m - cur) / cur <= self.change_tol for m in (0.5, 1.0, 2.0))
            if not agrees:
                if self._change_since is None:
                    self._change_since = t
                elif t - self._change_since >= self.change_s:
                    self._start_resync("tempo")
                return            # an estimate at another tempo moves nothing while locked
            self._change_since = None
            self._errs.append(abs(err))
            if (len(self._errs) == self._errs.maxlen
                    and sorted(self._errs)[len(self._errs) // 2] > self.drift_err):
                self._start_resync("drift")
                return
            clock.observe_beat(t_beat, now=t, phase_gain=self.lock_phase_gain,
                               period_gain=self.lock_period_gain, window=self.lock_window, flip=False)
            return
        # Following: as without the lock, and lock once it has held steady.
        clock.tempo_hint(self.bpm, now=t)
        clock.observe_beat(t_beat, now=t, bpm=self.bpm)
        self._errs.append(abs(err))
        if self._stable_bpm and abs(self.bpm - self._stable_bpm) / self._stable_bpm <= self.lock_tol:
            settled = sorted(self._errs)[len(self._errs) // 2] <= self.lock_max_err
            if t - self._stable_since >= self.lock_after_s and settled and len(self._errs) >= 4:
                self.state = LOCKED
                self._errs.clear()
                self._change_since = None
        else:
            self._stable_bpm, self._stable_since = self.bpm, t
