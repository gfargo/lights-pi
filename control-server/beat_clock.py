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


BEATS_PER_BAR = 4
BARS_PER_PHRASE = 4


class DownbeatGuess:
    """Which beat of the bar is the one, as an offset 0–3 into the beat
    clock's count (a beat whose position minus the offset is a multiple of
    BEATS_PER_BAR starts a bar).

    Heard: kicks that land on a beat add to that beat's weight, snares (the
    backbeat, on 2 and 4) take a little away, and old hits fade. It answers
    only once one beat clearly leads; with a kick on every beat it doesn't
    guess. Marked: a person's "this is the one" wins until reset (a new song).
    Single-threaded: the capture thread feeds it.
    """

    def __init__(self, decay: float = 0.97, min_kicks: int = 8, min_share: float = 0.4):
        self.decay = decay
        self.min_kicks = min_kicks
        self.min_share = min_share
        self.reset()

    def reset(self) -> None:
        self.weights = [0.0] * BEATS_PER_BAR
        self.kicks = 0
        self.marked = None

    def add_hit(self, pos: float | None, kind: str | None, strength: float = 1.0) -> None:
        if pos is None or kind not in ("kick", "snare"):
            return
        k = round(pos)
        if abs(pos - k) > 0.2:          # between beats: says nothing about the bar
            return
        self.weights = [w * self.decay for w in self.weights]
        if kind == "kick":
            self.weights[k % BEATS_PER_BAR] += max(0.1, strength)
            self.kicks += 1
        else:
            self.weights[k % BEATS_PER_BAR] -= 0.5 * max(0.1, strength)

    def mark(self, pos: float | None) -> None:
        if pos is not None:
            self.marked = round(pos) % BEATS_PER_BAR

    def offset(self) -> tuple[int | None, str | None]:
        """(offset, "marked" | "heard"), or (None, None) without a guess."""
        if self.marked is not None:
            return self.marked, "marked"
        if self.kicks < self.min_kicks:
            return None, None
        pos = [max(0.0, w) for w in self.weights]
        total = sum(pos)
        if total <= 0:
            return None, None
        best = max(range(BEATS_PER_BAR), key=lambda i: pos[i])
        return (best, "heard") if pos[best] / total >= self.min_share else (None, None)


def bar_position(pos: float | None, offset: int | None) -> dict | None:
    """``{"beat": 1–4, "bar": 1–4}``: where *pos* falls in its bar and
    phrase, counting bars from *offset* (0 without one)."""
    if pos is None:
        return None
    n = math.floor(pos + 1e-9) - (offset or 0)
    return {"beat": n % BEATS_PER_BAR + 1, "bar": (n // BEATS_PER_BAR) % BARS_PER_PHRASE + 1}


MIN_BEAT_TAPS = 4      # taps before they set the beat


def _circular_mean(errs) -> float:
    """Mean of phase errors (beats, −0.5 to 0.5) on the circle."""
    c = sum(math.cos(2 * math.pi * e) for e in errs)
    s = sum(math.sin(2 * math.pi * e) for e in errs)
    return math.atan2(s, c) / (2 * math.pi)


def beat_from_taps(taps: list, heard_bpm: float | None = None, *, min_taps: int = MIN_BEAT_TAPS,
                   tol: float = 0.15) -> tuple[float, float] | None:
    """Where a person's taps put the beat: (time of the last beat, BPM), or
    None for too few taps or taps too uneven to trust (an interval more
    than *tol* off the median).

    The tempo is the taps' own, or *heard_bpm* (the mic's, more exact) when
    that is within *tol* of it, or of half or double it, and the beat is the
    least-squares fit of the taps to that period, so one early or late tap
    moves it only a little."""
    taps = sorted(float(t) for t in taps)
    if len(taps) < min_taps:
        return None
    gaps = [b - a for a, b in zip(taps, taps[1:], strict=False)]
    mid = sorted(gaps)[len(gaps) // 2]
    if mid <= 0 or any(abs(g - mid) > tol * mid for g in gaps):
        return None
    period = sum(gaps) / len(gaps)
    if heard_bpm:
        heard = 60.0 / heard_bpm
        for mult in (1.0, 0.5, 2.0):
            if abs(heard * mult - period) <= tol * period:
                period = heard * mult
                break
    first = sum(t - i * period for i, t in enumerate(taps)) / len(taps)
    return first + (len(taps) - 1) * period, 60.0 / period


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

    Taps (``anchor``) put the beat where a person heard it, lock to track
    or not. While the mic hears the taps' tempo, the tracker follows the
    mic, shifted by how far from its beat the taps were (half a beat, say,
    measured over the first ``offset_beats`` beats heard after them), and
    never flips back to the beat it picked itself. While it hears another tempo (it
    had the tempo wrong, or the person taps half or double), the beat stays
    on the taps and its tempo moves with the mic's at the ratio there was.
    A song change (a silence, or a tempo that is neither the taps' nor the
    one heard at them) or ``resync()`` ends the hold.

    Other threads ask for changes (``request_lock``, ``anchor``, ``resync``)
    and the capture thread makes them at its next ``feed``, so the clock is
    only ever changed by one thread.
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
        self.held = False              # the beat is where a person tapped it
        self.anchors = 0               # how many times taps set the beat
        self._tap_offset: float | None = None   # beats from the mic's beat to the taps'
        self._tap_ratio: float | None = None    # held tempo = heard tempo / this
        self._held_heard: float | None = None   # the tempo heard when the hold began
        self._offset_errs: list = []            # mic beats against the taps', to learn the offset
        self.offset_beats = 6
        # Longer than change_s: a person chose this beat, so a moment's
        # wrong tempo reading shouldn't throw it away.
        self.held_change_s = 5.0
        self._lock_wanted: bool | None = None
        self._anchor_wanted: tuple | None = None

    @property
    def locked(self) -> bool:
        """A steady beat is being heard (and the clock follows it)."""
        return self.clock.period is not None and self.confidence >= self.min_confidence

    def resync(self) -> None:
        """Re-sync the clock to the next beat heard (a person pressed
        Re-sync). Safe from another thread: it only sets a flag."""
        self._resync_asked = True

    def request_lock(self, on: bool) -> None:
        """Turn lock to track on or off at the next hop (any thread)."""
        self._lock_wanted = bool(on)

    def anchor(self, t_beat: float, bpm: float) -> None:
        """Put a beat at *t_beat* at *bpm* and hold it there, at the next hop
        (any thread). From ``beat_from_taps``."""
        self._anchor_wanted = (float(t_beat), float(bpm))

    def set_lock(self, on: bool) -> None:
        """Turn lock to track on or off. Off goes back to following; a tapped
        beat stays. Capture thread (or no capture)."""
        self.lock = bool(on)
        if not self.lock and self.state == LOCKED and not self._holding_taps():
            self.state = FOLLOWING if self.clock.period else LISTENING
        self._stable_since = self._change_since = None

    def _holding_taps(self) -> bool:
        """Held on the taps' own beat (not the mic's, shifted)."""
        return self.held and self._tap_offset is None

    def _apply_requests(self, t: float) -> None:
        if self._lock_wanted is not None:
            on, self._lock_wanted = self._lock_wanted, None
            self.set_lock(on)
        if self._anchor_wanted is not None:
            (t_tap, bpm), self._anchor_wanted = self._anchor_wanted, None
            heard = self.bpm if (self.clock.period and self.confidence >= self.min_confidence) else 0.0
            self.held, self.anchors = True, self.anchors + 1
            self._errs.clear()
            self._change_since = None
            self._resync_asked = False
            self._held_heard = heard or None
            self._offset_errs = []
            # Hold the taps' beat. If the mic hears the same tempo, update
            # learns where its beats sit against the taps (over a few beats:
            # one estimate is too rough) and follows them from there.
            self._tap_offset = None
            self._tap_ratio = heard / bpm if heard else None
            self.clock.align(t_tap, bpm, now=t)
            self.state = LOCKED

    def _start_resync(self, why: str) -> None:
        self.state = RESYNCING
        self.last_resync = why
        self.held = False
        self._tap_offset = self._tap_ratio = self._held_heard = None
        self._offset_errs = []
        if why == "gap":
            # What came before the silence is the last song: forget it, so
            # the next estimate is the new one's alone.
            self.buf.clear()
            self._count = 0
        self._stable_since = self._change_since = None
        self._errs.clear()

    def feed(self, odf: float, low: float, t: float) -> None:
        if self._lock_wanted is not None or self._anchor_wanted is not None:
            self._apply_requests(t)
        odf = max(0.0, float(odf))
        low = max(0.0, float(low))
        # Silence: the noise gate gives exact zeros. A gap this long while
        # locked (or following) means the song may have changed.
        if odf == 0.0 and low == 0.0:
            if self._quiet_since is None:
                self._quiet_since = t
            elif ((self.lock or self.held) and t - self._quiet_since >= self.gap_s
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
        if self.held and self._tap_offset is None and self._same_tempo(self.bpm, self.clock.bpm, (1.0,)):
            # The mic hears the taps' tempo now (its estimate leans to the
            # clock's): learn where its beats sit against the taps.
            self._offset_errs.append(self.clock.phase_error(t_beat))
            if len(self._offset_errs) >= self.offset_beats:
                self._tap_offset = -_circular_mean(self._offset_errs)
                self._tap_ratio = None
                self._change_since = None
        if self.held and self._tap_offset is not None:
            if not self._same_tempo(self.bpm, self.clock.bpm, (1.0,)):
                # Another tempo: hold, and see whether the song changed.
                self._tap_offset, self._offset_errs = None, []
                self._tap_ratio = self.bpm / self.clock.bpm
                self._held_heard = self.bpm
                self._hold_taps(t)
                return
            # Follow the mic's beats shifted to the taps, at the usual pace
            # (music drifts), but never flipped to the other half of the beat.
            shifted = t_beat + self._tap_offset * 60.0 / self.bpm
            self.clock.tempo_hint(self.bpm, now=t)
            self.clock.observe_beat(shifted, now=t, bpm=self.bpm, flip=False)
            return
        elif self.held:
            self._hold_taps(t)
            return
        if not self.lock and self.state != RESYNCING:
            self.clock.tempo_hint(self.bpm, now=t)
            self.clock.observe_beat(t_beat, now=t, bpm=self.bpm)
            self.state = FOLLOWING if self.clock.period else LISTENING
            return
        self._lock_step(t_beat, t)

    def _same_tempo(self, a: float, b: float, mults=(0.5, 1.0, 2.0)) -> bool:
        return bool(a and b) and any(abs(a * m - b) / b <= self.change_tol for m in mults)

    def _hold_taps(self, t: float) -> None:
        """Held on the taps' beat: the phase stays, the tempo moves with the
        mic's at the ratio there was at the taps, and the hold ends when the
        mic has heard for ``held_change_s`` a tempo that is neither the one it
        heard then nor the taps' (the song changed)."""
        heard = self.bpm
        if not self._held_heard:
            self._held_heard = heard
            if not self._tap_ratio and self.clock.bpm:
                self._tap_ratio = heard / self.clock.bpm
        if self._same_tempo(heard, self.clock.bpm):
            self._change_since = None
            return            # the taps' tempo (or half or double): hold it
        if abs(heard / self._held_heard - 1.0) > self.change_tol:
            if self._change_since is None:
                self._change_since = t
            elif t - self._change_since >= self.held_change_s:
                self._start_resync("tempo")
            return
        self._change_since = None
        if self._tap_ratio:
            want = heard / self._tap_ratio
            if abs(want - self.clock.bpm) / self.clock.bpm > 0.0005:
                self.clock.set_tempo(want, now=t)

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
            if (not self.held and len(self._errs) == self._errs.maxlen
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
