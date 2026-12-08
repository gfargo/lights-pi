"""Virtual rig preview: what a list of cues would do, without the rig.

Pure: no QLC+, no Flask, no clock, no files. app.py turns each cue into
"ops" (the channel writes the live action would make, worked out by the
same helpers the live actions use) through a *resolve* callback, and this
module plays those ops on a simulated universe over time:

    sim = Sim(resolve, bpm=124)
    for t, levels in sim.run(cues, start_ms=0, end_ms=30000, step_ms=100):
        ...                     # levels: {absolute channel: 0-255}

An op is a tuple:

    ("set", pairs)                    instant write (colour, brightness, strobe…)
    ("look", pairs, fade_ms[, fade_out_ms])
                                      crossfade from where the channels are now,
                                      like app._look_fade: a new look stops the
                                      previous look's fade where it got to.
                                      With fade_out_ms, channels going down take
                                      that long (a cue stack fade)
    ("fade", pairs, fade_ms)          brightness fade (the "fade" action), runs
                                      alongside the look
    ("blackout", pairs, full)         pairs at 0; a full blackout also stops
                                      effects and fades, as app._do_blackout does
    ("effect", effect, plan, fade_ms) start (or restart) an effect: effects.frame,
                                      crossfaded in from the look over fade_ms
    ("effect_stop", effect_id|None[, fade_ms])
                                      None stops every effect; with fade_ms it
                                      crossfades back to the look first (fade_ms
                                      None: each effect's own fade_out_ms)
    ("chase", key, steps, order)      start a chase: steps are
                                      {"pairs", "fade_ms", "hold_ms"}, order an
                                      iterator of step indexes
    ("chase_stop", key)
    ("flash", fixture_ids, hz)        a dimmer-flash strobe (fixtures with no
                                      strobe channel): takes over from the one
                                      before; ``flash`` maps id → Hz for frames
    ("flash_stop",)                   stop it
    ("note", text)                    nothing to simulate; *text* says why

Last writer wins on a channel, as on the mock bus. Running effects draw on
top of the look underneath, as the effects runner does.

Cue stacks: set_stack(cues) with cues already resolved by app.py
({"id", "pairs", "fade_ms", "fade_out_ms", "delay_ms", "follow_ms",
"fx_ops", "note"}), then cues {"at_ms", "stack_go": index} in run() GO to
that cue as app._cue_stack_go does: effects stop and start on the GO, a fade
in progress stops where it got to, the look fades in after delay_ms, and
follow_ms after the fade ends the next cue GOes by itself.
"""
import bisect
import heapq
import math

import effects
from cue_stack import fade_frame, fade_length_ms

MIN_STEP_MS = 20          # finest sample step the endpoint accepts
MIN_CHASE_STEP_MS = 20    # a chase step never lasts less (app._MOCK_CHASE_MIN_STEP_S)
MAX_CHASE_STEPS = 20000   # per chase per run: a guard against runaway zero-length steps
MAX_CUTS = 5000           # cut times kept per run (see Sim.cuts)


def _clamp(v) -> int:
    return max(0, min(255, int(round(v))))


def beats_between(tempo_map: list, t0: float, t1: float) -> float:
    """Beats from *t0* to *t1* (ms) under *tempo_map*, [(at_ms, bpm)] in
    time order: each tempo holds from its time until the next, and the first
    one also before it. 0 when the map is empty or t1 <= t0."""
    if not tempo_map or t1 <= t0:
        return 0.0
    beats = 0.0
    for k, (at, bpm) in enumerate(tempo_map):
        start = -math.inf if k == 0 else at
        end = tempo_map[k + 1][0] if k + 1 < len(tempo_map) else math.inf
        a, b = max(t0, start), min(t1, end)
        if b > a:
            beats += (b - a) / 60000.0 * bpm
    return beats


class BeatMap:
    """The song's tracked beats (ms, from the browser's audio analysis) as a
    continuous beat position, so effects can count whole beats from where
    they start and pulse on the music's beats, as they do on the live beat
    clock at the show.

    Each beat gets a number: one more than the last, or more across a gap
    with no beats (a stretch without a steady beat), counted at the tempo
    before it. Between beats the position runs evenly; before the first and
    after the last it carries on at the nearest beat's spacing.
    *downbeats* (ms, a subset) mark where bars start.
    """

    def __init__(self, beats: list, downbeats: list | None = None):
        self.ms = sorted(float(b) for b in beats)
        nums = [0.0] if self.ms else []
        for i in range(1, len(self.ms)):
            gaps = [self.ms[j] - self.ms[j - 1] for j in range(max(1, i - 4), i)]
            ref = sorted(gaps)[len(gaps) // 2] if gaps else self.ms[i] - self.ms[i - 1]
            gap = self.ms[i] - self.ms[i - 1]
            nums.append(nums[-1] + max(1, round(gap / ref)) if ref > 0 else nums[-1] + 1)
        self.nums = nums
        by_ms = dict(zip(self.ms, nums, strict=True))
        self.down = sorted(by_ms[float(d)] for d in (downbeats or []) if float(d) in by_ms)

    def __bool__(self) -> bool:
        return len(self.ms) >= 2

    def position(self, t: float) -> float:
        ms, nums = self.ms, self.nums
        i = bisect.bisect_right(ms, t) - 1
        if i < 0:
            return nums[0] - (ms[0] - t) / (ms[1] - ms[0])
        if i >= len(ms) - 1:
            return nums[-1] + (t - ms[-1]) / (ms[-1] - ms[-2])
        return nums[i] + (nums[i + 1] - nums[i]) * (t - ms[i]) / (ms[i + 1] - ms[i])

    def anchor(self, t: float, beats_per_cycle: float) -> float:
        """Where an effect starting at *t* counts its cycles from: the beat
        at or before it, or the bar's first beat when a cycle is whole bars
        and that beat is in the bar just begun."""
        pos = self.position(t)
        beat = math.floor(pos + 1e-9)
        if self.down and beats_per_cycle >= 4 and abs(beats_per_cycle / 4 - round(beats_per_cycle / 4)) < 1e-9:
            k = bisect.bisect_right(self.down, beat) - 1
            if k >= 0 and beat - self.down[k] < 4:
                return self.down[k]
        return beat


class Sim:
    def __init__(self, resolve, *, initial: dict | None = None, bpm: float | None = None,
                 tempo_map: list | None = None, beat_map: dict | None = None):
        self.resolve = resolve
        self.bpm = bpm
        # [(at_ms, bpm)]: the song's tempo section by section (from the
        # browser's audio analysis). Tap- and audio-speed effects follow it,
        # as they would follow the live tempo; it wins over ``bpm``.
        self.tempo_map = sorted((float(a), float(b)) for a, b in (tempo_map or []))
        # {"beats": [ms], "downbeats": [ms]}: the tracked beats themselves.
        # Tap- and audio-speed effects then count beats from the beat they
        # start on, as they do on the mic's beat clock; it wins over both.
        bm = BeatMap((beat_map or {}).get("beats") or [], (beat_map or {}).get("downbeats"))
        self.beat_map = bm if bm else None
        self.levels: dict = {int(k): _clamp(v) for k, v in (initial or {}).items()}
        self.look: dict | None = None         # {"start", "target", "t0", "ms"}
        self.fades: list = []                 # brightness fades, same shape
        self.effects: dict = {}               # effect id -> {"effect", "plan", "t0"}
        self.chases: dict = {}                # key -> {"steps", "order", "next_at", "count"}
        self.flash: dict = {}                 # fixture id -> Hz of a dimmer-flash strobe
        self.events: list = []                # [{"at_ms", "index", "notes": [...]}]
        self.stack: list | None = None        # resolved cue stack cues (set_stack)
        self.stack_run = 0                    # bumped by each GO: older delays/follows lapse
        self.pending: list = []               # heap of (at, seq, kind, run, index)
        self._seq = 0
        # Times something changed at once (a cue fired, a chase stepped). The
        # browser doesn't blend between two samples across one of these, so a
        # snap to a scene or a blackout shows as a cut, not a 100 ms fade.
        self.cuts: list = []

    def _cut(self, t: float) -> None:
        if len(self.cuts) < MAX_CUTS and (not self.cuts or self.cuts[-1] != t):
            self.cuts.append(t)

    # ── state ──────────────────────────────────────────────────────────
    @staticmethod
    def _fade_at(fade: dict, t: float) -> dict:
        return fade_frame(fade["start"], fade["target"], fade["ms"], fade.get("out"), t - fade["t0"])

    def base_at(self, t: float) -> dict:
        """The look under any effects at *t*: levels with fades in progress."""
        out = dict(self.levels)
        for fade in ([self.look] if self.look else []) + self.fades:
            out.update(self._fade_at(fade, t))
        return out

    def output_at(self, t: float) -> dict:
        """What the rig would output at *t*: the base plus running effects."""
        base = self.base_at(t)
        out = dict(base)
        for run in self.effects.values():
            out_p = (t - run["out"]) / run["out_ms"] if "out" in run else 0.0
            if out_p >= 1:
                continue                     # faded out: the look shows
            effect = run["effect"]
            # A colour cycle's cycle is every colour in turn, as on the rig.
            steps = max((len(fx.get("cycle") or []) for fx in run["plan"]), default=1)
            per = effects.cycle_seconds(effect, 60.0, steps)    # beats per cycle
            follows = effect["speed"]["mode"] in ("tap", "audio")
            if follows and self.beat_map:
                if "anchor" not in run:
                    run["anchor"] = self.beat_map.anchor(run["t0"], per)
                cycles = max(0.0, self.beat_map.position(t) - run["anchor"]) / max(per, 1e-6)
            elif follows and self.tempo_map:
                cycles = beats_between(self.tempo_map, run["t0"], t) / max(per, 1e-6)
            else:
                bpm = effects.bpm_for(effect, self.bpm, self.bpm)
                cycles = (t - run["t0"]) / 1000.0 / effects.cycle_seconds(effect, bpm, steps)
            frame = effects.frame(effect, run["plan"], base, cycles)
            if run.get("fade"):
                frame = effects.fade_in(frame, base, (t - run["t0"]) / run["fade"])
            if "out" in run:
                frame = effects.fade_out(frame, base, out_p)
            out.update(frame)
        return out

    def _settle(self, t: float) -> None:
        """Fold finished fades into the levels."""
        if self.look and t - self.look["t0"] >= self.look["len"]:
            self.levels.update(self.look["target"])
            self.look = None
        keep = []
        for fade in self.fades:
            if t - fade["t0"] >= fade["len"]:
                self.levels.update(fade["target"])
            else:
                keep.append(fade)
        self.fades = keep

    def _freeze(self, fade: dict, t: float, channels=None) -> None:
        """Stop *fade* on *channels* (all when None) where it got to."""
        now = self._fade_at(fade, t)
        chans = list(fade["target"]) if channels is None else [c for c in channels if c in fade["target"]]
        for ch in chans:
            self.levels[ch] = now[ch]
            fade["target"].pop(ch, None)
            fade["start"].pop(ch, None)

    def _take(self, channels, t: float) -> None:
        """A write to *channels*: fades in progress let go of them."""
        for fade in ([self.look] if self.look else []) + self.fades:
            self._freeze(fade, t, channels)

    @staticmethod
    def _pairs(pairs) -> dict:
        out = {}
        for ch, v in (pairs.items() if isinstance(pairs, dict) else pairs or []):
            try:
                out[int(ch)] = _clamp(v)
            except (TypeError, ValueError):
                continue
        return out

    def _start_fade(self, pairs: dict, ms: float, t: float, out: float | None = None) -> dict | None:
        start = self.base_at(t)
        fade = {"start": {ch: start.get(ch, 0) for ch in pairs}, "target": dict(pairs), "t0": t,
                "ms": max(0.0, ms), "out": None if out is None else max(0.0, out)}
        if fade["out"] is None:
            fade["len"] = fade["ms"]
        else:
            fade["len"] = fade_length_ms(fade["start"], fade["target"], fade["ms"], fade["out"])
        return fade if fade["len"] > 0 else None

    # ── ops ────────────────────────────────────────────────────────────
    def apply(self, op: tuple, t: float) -> str | None:
        """Play one op at *t*. Returns a note for the event log, or None."""
        kind = op[0]
        if kind == "set":
            pairs = self._pairs(op[1])
            self._take(pairs, t)
            self.levels.update(pairs)
        elif kind == "look":
            pairs = self._pairs(op[1])
            if self.look:
                self._freeze(self.look, t)
                self.look = None
            self._take(pairs, t)
            fade = self._start_fade(pairs, op[2] or 0, t, op[3] if len(op) > 3 else None)
            if fade:
                self.look = fade
            else:
                self.levels.update(pairs)
        elif kind == "fade":
            pairs = self._pairs(op[1])
            self._take(pairs, t)
            fade = self._start_fade(pairs, op[2] or 0, t)
            if fade:
                self.fades.append(fade)
            else:
                self.levels.update(pairs)
        elif kind == "blackout":
            pairs = self._pairs(op[1])
            if op[2]:
                if self.look:
                    self._freeze(self.look, t)
                self.look = None
                for fade in self.fades:
                    self._freeze(fade, t)
                self.fades = []
                self.effects = {}
                self.flash = {}
            self._take(pairs, t)
            self.levels.update(pairs)
        elif kind == "effect":
            effect = op[1]
            fade = op[3] if len(op) > 3 else 0
            was = self.effects.get(effect["id"])
            if was and not ("out" in was and t - was["out"] >= was["out_ms"]):
                fade = 0                     # a restart: the lights already show it
            self.effects[effect["id"]] = {"effect": effect, "plan": op[2], "t0": t, "fade": fade}
        elif kind == "effect_stop":
            asked = op[2] if len(op) > 2 else 0
            ids = list(self.effects) if op[1] is None else [op[1]]
            for eid in ids:
                run = self.effects.get(eid)
                if run is None:
                    continue
                fade = (run["effect"].get("fade_out_ms") or 0) if asked is None else asked
                if fade > 0:
                    if "out" not in run:     # one already fading out keeps its fade
                        self.effects[eid] = {**run, "out": t, "out_ms": fade}
                else:
                    self.effects.pop(eid)
        elif kind == "chase":
            self.chases[op[1]] = {"steps": op[2], "order": op[3], "next_at": t, "count": 0}
            self._step_chases(t)
        elif kind == "chase_stop":
            self.chases.pop(op[1], None)
        elif kind == "flash":
            self.flash = {str(i): float(op[2]) for i in op[1]} if op[2] > 0 else {}
        elif kind == "flash_stop":
            self.flash = {}
        elif kind == "note":
            return op[1]
        else:
            return f"unknown op {kind!r}"
        return None

    # ── cue stacks ─────────────────────────────────────────────────────
    def set_stack(self, cues: list) -> None:
        self.stack = list(cues)

    def _schedule(self, at: float, kind: str, index: int) -> None:
        self._seq += 1
        heapq.heappush(self.pending, (at, self._seq, kind, self.stack_run, index))

    def stack_go(self, index: int, t: float, *, via: str = "go", go: int | None = None) -> None:
        """GO to stack cue *index* at *t*, as app._cue_stack_go does."""
        cue = self.stack[index] if self.stack and 0 <= index < len(self.stack) else None
        if cue is None or not cue.get("pairs"):
            why = "no such cue" if cue is None else (cue.get("note") or "this cue has no look")
            self.events.append({"at_ms": t, "index": go, "cue": index, "via": via, "moved": False, "notes": [why]})
            return
        self.stack_run += 1
        self.pending = []                  # a delay or follow still waiting lapses
        if self.look:                      # the fade in progress stops where it got to
            self._freeze(self.look, t)
            self.look = None
        self._cut(t)
        notes = [n for n in (self.apply(op, t) for op in cue.get("fx_ops") or []) if n]
        self._schedule(t + (cue.get("delay_ms") or 0), "fade", index)
        self.events.append({"at_ms": t, "index": go, "cue": index, "via": via, "moved": True, "notes": notes})

    def _stack_fade(self, index: int, at: float) -> None:
        cue = self.stack[index]
        self._settle(at)
        self._cut(at)
        self.apply(("look", cue["pairs"], cue.get("fade_ms") or 0, cue.get("fade_out_ms")), at)
        if cue.get("follow_ms") is not None and index + 1 < len(self.stack):
            length = self.look["len"] if self.look else 0
            self._schedule(at + length + cue["follow_ms"], "follow", index + 1)

    def _step_pending(self, t: float) -> None:
        """Run every delayed fade and follow due by *t*, chases in between, in time order."""
        while self.pending and self.pending[0][0] <= t:
            at, _seq, kind, run, index = heapq.heappop(self.pending)
            if run != self.stack_run:
                continue
            self._step_chases(at)
            if kind == "fade":
                self._stack_fade(index, at)
            else:
                self.stack_go(index, at, via="follow")

    def _next_chase_at(self) -> float | None:
        times = [c["next_at"] for c in self.chases.values()]
        return min(times) if times else None

    def _step_chases(self, t: float) -> None:
        """Fire every chase step due by *t*, in time order."""
        while True:
            due = [(c["next_at"], key) for key, c in self.chases.items() if c["next_at"] <= t]
            if not due:
                return
            at, key = min(due)
            chase = self.chases[key]
            idx = next(chase["order"], None)
            chase["count"] += 1
            if idx is None or chase["count"] > MAX_CHASE_STEPS or not chase["steps"]:
                self.chases.pop(key, None)       # a single-shot chase ran out
                continue
            step = chase["steps"][idx]
            self._cut(at)
            self._settle(at)
            self.apply(("look", step["pairs"], step.get("fade_ms") or 0), at)
            length = (step.get("fade_ms") or 0) + (step.get("hold_ms") or 0)
            chase["next_at"] = at + max(MIN_CHASE_STEP_MS, length)

    def fire(self, index: int, cue: dict, t: float) -> None:
        """Fire a cue at *t*: resolve it against the levels now, play its ops."""
        self._advance(t)
        if "stack_go" in cue:
            self.stack_go(cue["stack_go"], t, go=index)
            return
        try:
            ops = self.resolve(cue, self.base_at(t)) or []
        except Exception as e:      # one bad cue must not stop the preview
            ops = [("note", f"could not simulate: {e}")]
        self._cut(t)
        notes = [n for n in (self.apply(op, t) for op in ops) if n]
        self.events.append({"at_ms": t, "index": index, "notes": notes})

    def _advance(self, t: float) -> None:
        """Bring delayed stack fades, follows, chases and fades up to *t*."""
        self._step_pending(t)
        self._step_chases(t)
        self._settle(t)

    def run(self, cues: list, *, start_ms: float, end_ms: float, step_ms: float):
        """Yield (t, output levels) every *step_ms* from *start_ms* to
        *end_ms* inclusive. Cues fire in time order (stable for equal
        times, like the cue list runner); a cue exactly on a sample time
        fires before that sample is taken."""
        ordered = sorted(enumerate(cues), key=lambda item: item[1]["at_ms"])
        i = 0
        step_ms = max(MIN_STEP_MS, float(step_ms))
        n = int((end_ms - start_ms) // step_ms) + 1
        for k in range(max(0, n)):
            t = start_ms + k * step_ms
            while i < len(ordered) and ordered[i][1]["at_ms"] <= t:
                idx, cue = ordered[i]
                self.fire(idx, cue, float(cue["at_ms"]))
                i += 1
            self._advance(t)
            yield t, self.output_at(t)


def fixture_frame(colours: list, strobe_hz: list) -> list:
    """Compact per-fixture samples: [[r, g, b, level, strobe_hz], ...].

    *colours* is app._live_fixture_colors output (rgb may be None: a fixture
    with no colour role shows its level as grey, as the Stage tab does)."""
    out = []
    for c, hz in zip(colours, strobe_hz, strict=True):
        rgb = c.get("rgb")
        level = int(c.get("level") or 0)
        if not rgb:
            rgb = [level, level, level] if level else [0, 0, 0]
        out.append([int(rgb[0]), int(rgb[1]), int(rgb[2]), level, round(hz, 1)])
    return out


def compress(frames: list) -> list:
    """Replace each frame that equals the one before with None."""
    out, prev = [], object()
    for f in frames:
        out.append(None if f == prev else f)
        prev = f
    return out
