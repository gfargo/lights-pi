"""MIDI clock: tempo and beat position from the timing bytes a DAW, drum
machine or DJ app sends.

The protocol: 24 clock ticks (0xF8) to a beat, sent whether or not the song
plays (some senders stop them with it); Start (0xFA), after which the next
tick is the song's first beat; Continue (0xFB), after which the next tick
carries on from the song position; Stop (0xFC); and Song Position Pointer
(0xF2, in sixteenths) which moves that position.

``MidiClock`` is fed every such message with the time it arrived and works
out:

- the tempo, as the slope of a straight line through the last two beats of
  ticks, so ticks that arrive late or in a bunch (a busy Python, a USB hub)
  hardly move it;
- when the beats fall, from the same line;
- which tick is a beat, from Start, Continue and Song Position. A clock that
  was already running when we connected has not said, so its first tick
  counts as one until it does (``placed`` is False);
- ticks that got lost, so that one dropped byte doesn't leave every later
  beat early.

Stop holds the last tempo. A clock that goes quiet without saying Stop is
gone, and ``snapshot`` answers None.

Threading: ``message`` runs on rtmidi's callback thread, the only writer.
Nothing here takes a lock or logs, so it can't touch anything eventlet has
patched; readers on other threads get a tuple that is replaced whole.

Pure: no MIDI library, no I/O. Tests in tests/test_midi_clock.py.
"""
import collections

TICKS_PER_BEAT = 24
TICKS_PER_SIXTEENTH = 6
TICK, SONG_POSITION, START, CONTINUE, STOP = 0xF8, 0xF2, 0xFA, 0xFB, 0xFC

HISTORY = 2 * TICKS_PER_BEAT + 1    # two beats of intervals
MIN_TICKS = 13                      # half a beat: the least a tempo is read from
MEASURE_EVERY = 6                   # ticks between measurements: the rest only append
SILENT_S = 0.6                      # no tick for this long: the clock has gone (10 BPM ticks every 0.25 s)
COAST_S = 8.0                       # a gap up to here keeps the beat it had
GAP = 1.6                           # times the usual interval: a tick may be missing
TEMPO_JUMP = 0.06                   # the last beat's tempo this far off the last two's: a new tempo
HELD_CONFIDENCE = 0.5


def fit_line(points: list) -> tuple[float, float]:
    """(interval, time of tick 0) of the least-squares line through
    [(tick number, time), ...]."""
    count = len(points)
    n0, t0 = points[0]                # sums from the first point keep their precision
    sn = st = snn = snt = 0.0
    for n, t in points:
        n, t = n - n0, t - t0
        sn += n
        st += t
        snn += n * n
        snt += n * t
    den = count * snn - sn * sn
    interval = (count * snt - sn * st) / den if den else 0.0
    return interval, t0 + (st - interval * sn) / count - interval * n0


class MidiClock:
    def __init__(self):
        self.reset()

    def reset(self) -> None:
        """Forget everything (the port went, or another was picked)."""
        self._ticks: collections.deque = collections.deque(maxlen=HISTORY)   # (number, time)
        self._n = 0                       # number of the last tick, lost ones counted
        self._last: float | None = None   # when it came
        self._offset = 0                  # song position of a tick = its number + this
        self._next: int | None = 0        # song position the next tick has, when a message said
        self._resume = 0                  # song position Continue carries on from
        self._gap: tuple | None = None    # (number, time) of the tick before a gap being looked into
        self._due = 0                     # ticks until the next measurement
        self._interval: float | None = None
        self.playing: bool | None = None  # None until Start, Continue or Stop
        self.placed = False               # whether the sender has said where the beat is
        # (time of a beat, seconds a tick, confidence)
        self._snap: tuple | None = None

    # ── the callback thread ────────────────────────────────────────────
    def message(self, data, t: float) -> None:
        """One System message, *t* on time.monotonic(). Others are ignored."""
        status = data[0]
        if status == TICK:
            self.tick(t)
        elif status == START:
            self._next, self.playing, self.placed = 0, True, True
        elif status == CONTINUE:
            self._next, self.playing = self._resume, True
        elif status == STOP:
            if self.playing is not False:
                self._resume = self._next if self._next is not None else self._n + self._offset + 1
            self.playing = False
        elif status == SONG_POSITION and len(data) >= 3:
            at = ((data[1] & 0x7F) | (data[2] & 0x7F) << 7) * TICKS_PER_SIXTEENTH
            self._resume, self.placed = at, True
            if self.playing:              # a jump while it plays (a loop, a click on the timeline)
                self._next = at

    def tick(self, t: float) -> None:
        last, self._last = self._last, t
        self._n += 1
        if last is not None:
            gap, interval = t - last, self._interval
            if gap > SILENT_S:
                self._after_silence(gap)
            elif interval and gap > GAP * interval and self._gap is None:
                self._gap = (self._n - 1, last)
        if self._next is not None:
            self._offset, self._next, self._due = self._next - self._n, None, 0
        self._ticks.append((self._n, t))
        self._due -= 1
        if self._due <= 0:
            self._measure(t)

    def _after_silence(self, gap: float) -> None:
        """The first tick after a silence: the old ticks say nothing about the
        tempo now, but the beat is still where it would have been."""
        self._ticks.clear()
        self._gap, self._due = None, 0
        if self._interval and gap <= COAST_S:
            self._n += max(0, round(gap / self._interval) - 1)
        elif self._next is None:
            self._next, self.placed = 0, False

    def _find_lost(self, t: float) -> bool:
        """Whether the gap being looked into is settled. A tick that was only
        late is followed by others on time or in a bunch; a lost one leaves
        every later tick a whole interval behind."""
        n0, t0 = self._gap
        since = self._n - n0
        if since < MEASURE_EVERY:
            return False
        after = [p for p in self._ticks if p[0] > n0]
        lost = round((t - t0) / self._interval) - since
        pace = (after[-1][1] - after[0][1]) / (len(after) - 1)
        if lost > 0 and abs(pace / self._interval - 1) < 0.2:      # else the tempo dropped
            self._ticks = collections.deque(
                [p if p[0] <= n0 else (p[0] + lost, p[1]) for p in self._ticks], maxlen=HISTORY)
            self._n += lost
        self._gap = None
        return True

    def _measure(self, t: float) -> None:
        if self._gap is not None and not self._find_lost(t):
            self._due = 1
            return
        self._due = MEASURE_EVERY
        points = list(self._ticks)
        if len(points) >= MIN_TICKS:
            interval, zero = fit_line(points)
            recent = points[-TICKS_PER_BEAT - 1:]
            if len(points) > len(recent) + MEASURE_EVERY:
                now_interval, now_zero = fit_line(recent)
                if abs(now_interval / interval - 1) > TEMPO_JUMP if interval > 0 else True:
                    self._ticks = collections.deque(recent, maxlen=HISTORY)
                    points, interval, zero = recent, now_interval, now_zero
            if interval <= 0:             # everything arrived at once
                return
            self._interval = interval
        elif self._interval:              # just started or back: the tempo it had, on the new beat
            interval = self._interval
            zero = sum(at - interval * n for n, at in points) / len(points)
        else:
            return
        off = sum((at - zero - interval * n) ** 2 for n, at in points) / len(points)
        steady = 1.0 - min(0.9, off ** 0.5 / interval)
        confidence = steady * min(1.0, max(0.25, len(points) / (TICKS_PER_BEAT + 1)))
        beat = self._n - (self._n + self._offset) % TICKS_PER_BEAT
        self._snap = (zero + interval * beat, interval, confidence)

    # ── any thread ─────────────────────────────────────────────────────
    def snapshot(self, now: float) -> dict | None:
        """{"bpm", "beat_at", "confidence"}: the tempo, when the last beat was
        (time.monotonic()) and how sure that is, or None without a clock."""
        snap, last = self._snap, self._last
        if snap is None or last is None:
            return None
        beat_at, interval, confidence = snap
        if now - last > SILENT_S:
            if self.playing is not False:
                return None
            confidence = min(confidence, HELD_CONFIDENCE)     # stopped: hold the tempo
        beat_s = interval * TICKS_PER_BEAT
        return {"bpm": 60.0 / beat_s, "beat_at": beat_at + (now - beat_at) // beat_s * beat_s,
                "confidence": confidence}

    def state(self, now: float) -> str:
        """waiting (nothing heard yet), running, stopped or lost."""
        if self.playing is False and self._last is not None:
            return "stopped"
        if self._last is None:
            return "waiting"
        return "lost" if now - self._last > SILENT_S else "running"
