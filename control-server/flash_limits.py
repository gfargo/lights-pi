"""How fast a command may make the lights flash, by where it came from.

Pure: no Flask, no QLC+, no files, and no locks or logging, so the simulation
can run on a thread pool thread (see "The run model" in
docs/CONTROL_SERVER_ARCHITECTURE.md). flash_guard.py reads the rig and the
request for it; app.py carries the result out.

Every command has an origin:

    local   a person at the web UI, Show mode, MIDI, OSC, an MCP client, an
            extension, a cue that a running show fires. No limits here.
    ai      a tool call the Chat model made, whichever provider runs it.

A third origin only needs its own entry in LIMITS: everything below takes the
limits as an argument. An origin that isn't listed gets the strictest ones.

Why 3 a second: more than three flashes in any one second is the threshold
photosensitive epilepsy guidance uses (WCAG 2.3.1). A flash there is a pair
of opposing changes of at least 10% of full brightness, and so it is here.

Nothing here ever stops a light going down. A limit is only ever a reason
not to bring light *up* again.
"""
from __future__ import annotations

import collections
import hashlib
import itertools
import json
import math
import time
from dataclasses import dataclass

import effects
import preview_sim

LOCAL = "local"
AI = "ai"


@dataclass(frozen=True)
class Limits:
    max_hz: float = 3.0             # strobes, and flashes of any one fixture or of the rig
    master_changes: int = 4         # blackouts and grand master moves…
    master_window_s: float = 60.0   # …in this long, before light may come back up


# None: no limits from here.
LIMITS: dict[str, Limits | None] = {LOCAL: None, AI: Limits()}


def limits_for(origin: str) -> Limits | None:
    return LIMITS.get(origin, Limits())


SWING = 26                    # 10% of 255: a change smaller than this isn't a flash
WINDOW_S = 1.0
SIM_MS = 10_000               # how much of a chase, effect or timeline is played
SIM_STEP_MS = preview_sim.MIN_STEP_MS
SIM_BUDGET_S = 4.0            # on the clock, for everything one request needs checked
MAX_JOBS = 12                 # simulations one request may need
# A sampled flash can look up to a sample early, so exactly 3 Hz would count
# as faster without this. Strobe rates and effect speeds are compared exactly.
SAMPLE_SLACK_S = 2 * SIM_STEP_MS / 1000


# ---------------------------------------------------------------------------
# Strobe rates and strobe channels
# ---------------------------------------------------------------------------

STROBE_REST = 10              # app.py's strobe scale: below this is rest,
STROBE_MAX_HZ = 20.0          # 10-255 runs up to 20 Hz


def parse_rate(rate) -> float:
    """Hz in a strobe's "rate" (12, "12", "12hz", "off"); 0 when it's off or
    can't be read, as the strobe itself treats it."""
    if isinstance(rate, str):
        rate = rate.strip().lower().removesuffix("hz").strip()
    try:
        hz = float(rate)
    except (TypeError, ValueError):
        return 0.0
    return hz if hz > 0 else 0.0    # NaN isn't


def strobe_level_hz(level, steady=(), fast_first: bool = False) -> float:
    """The strobe rate a strobe or shutter channel shows at *level*. *steady*
    holds the (min, max) ranges the fixture definition says are an open or
    closed shutter. *fast_first* is for a channel that runs fast to slow."""
    level = max(0, min(255, int(level)))
    if any(lo <= level <= hi for lo, hi in steady):
        return 0.0
    if fast_first:
        return (255 - level) / 255 * STROBE_MAX_HZ
    if level < STROBE_REST:
        return 0.0
    return (level - STROBE_REST) / (255 - STROBE_REST) * STROBE_MAX_HZ


def strobe_level_cap(max_hz: float, fast_first: bool = False) -> int:
    """The level of a strobe channel at *max_hz*, rounded to the slow side."""
    share = max(0.0, min(1.0, max_hz / STROBE_MAX_HZ))
    if fast_first:
        return 255 - math.floor(share * 255)
    return math.floor(STROBE_REST + share * (255 - STROBE_REST) + 1e-9)


def clamp_strobe(level, max_hz: float, steady=(), fast_first: bool = False) -> int:
    """*level*, or the level at *max_hz* when it strobes faster than that."""
    level = max(0, min(255, int(level)))
    if strobe_level_hz(level, steady, fast_first) <= max_hz + 0.04:   # one step of 255 is 0.08 Hz
        return level
    return strobe_level_cap(max_hz, fast_first)


def hz_text(hz: float) -> str:
    return f"{hz:.1f}".removesuffix(".0") + " Hz"


# ---------------------------------------------------------------------------
# Flashes in a level over time
# ---------------------------------------------------------------------------

class FlashCounter:
    """Counts the flashes in one level as it moves.

    A change counts once it has gone SWING from the last turning point, the
    other way from the change before it. Two of those are a flash."""

    __slots__ = ("ref", "up", "turns")

    def __init__(self, level: float = 0):
        self.ref = level
        self.up: bool | None = None
        self.turns: collections.deque = collections.deque(maxlen=256)

    def would_turn_up(self, level: float) -> bool:
        return self.up is not True and level - self.ref >= SWING

    def add(self, level: float, t: float) -> bool:
        """The level at *t* (seconds). True when it's a turning point."""
        if self.up is not False and level <= self.ref - SWING:
            self.up, self.ref = False, level
        elif self.up is not True and level >= self.ref + SWING:
            self.up, self.ref = True, level
        else:
            if self.up is True:
                self.ref = max(self.ref, level)
            elif self.up is False:
                self.ref = min(self.ref, level)
            return False
        self.turns.append(t)
        return True

    def recent(self, t: float, window_s: float = WINDOW_S) -> int:
        """Turning points in the *window_s* before *t*, *t* itself included."""
        return sum(1 for at in self.turns if t - at < window_s - 1e-9)


class SwingTracker:
    """The swings one origin's own writes make, channel by channel. Writes
    from anywhere else are never counted."""

    def __init__(self, max_hz: float = 3.0):
        self.max_swings = int(max_hz)
        self.channels: dict[int, FlashCounter] = {}

    def check(self, pairs, now: float) -> int | None:
        """The channel that would go up once more than allowed, or None.
        Going down is always fine."""
        for ch, level in pairs:
            seen = self.channels.get(ch)
            if seen is None or not seen.would_turn_up(level):
                continue
            # It's down, so the last turn was a fall and every other one a rise.
            if seen.up is False and seen.recent(now) // 2 >= self.max_swings:
                return ch
        return None

    def add(self, pairs, now: float) -> None:
        for ch, level in pairs:
            self.channels.setdefault(ch, FlashCounter()).add(level, now)


class RigSwings:
    """The swings one origin's own writes make in the rig as a whole: lights
    that each stay under the limit can still flash the room in turn. Measured
    as the simulation does (rig_turns), over the last second's writes."""

    def __init__(self, max_hz: float = 3.0):
        self.allowed = 2 * int(max_hz)
        self.before: dict = {}                  # levels as they were a second ago
        self.writes: collections.deque = collections.deque()

    def _forget(self, now: float) -> None:
        while self.writes and now - self.writes[0][0] >= WINDOW_S - 1e-9:
            self.before.update(self.writes.popleft()[1])

    def check(self, pairs, lights, now: float) -> bool:
        """Whether writing *pairs* would bring the rig up once more than
        allowed. Going down is always fine."""
        self._forget(now)
        history, levels = {}, dict(self.before)
        for k, light in enumerate(lights):
            history[k] = [(0, _written_level(light, levels))]
        # Numbered, not timed: two writes can share a clock reading.
        for n, written in enumerate([*(w for _t, w in self.writes), dict(pairs)], 1):
            levels.update(written)
            for k, light in enumerate(lights):
                if not written.keys().isdisjoint((*light.dimmers, *light.colours)):
                    history[k].append((n, _written_level(light, levels)))
        last = len(self.writes) + 1
        turns = rig_turns(history, {k for k, levels in history.items() if levels[-1][0] == last})
        return len(turns) > self.allowed and turns[-1] == (last, True)

    def add(self, pairs, now: float) -> None:
        self._forget(now)
        self.writes.append((now, dict(pairs)))


class RateWindow:
    """How many times something happened lately, per key."""

    def __init__(self, window_s: float):
        self.window_s = window_s
        self.times: dict = {}

    def count(self, key, now: float) -> int:
        kept = [t for t in self.times.get(key, ()) if now - t < self.window_s]
        if kept:
            self.times[key] = kept
        else:
            self.times.pop(key, None)
        return len(kept)

    def add(self, key, now: float) -> None:
        self.count(key, now)
        self.times.setdefault(key, []).append(now)
        if len(self.times) > 500:
            for old in list(self.times):
                self.count(old, now)


# ---------------------------------------------------------------------------
# The simulation
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Light:
    """One fixture's channels that give light (absolute numbers)."""
    name: str
    dimmers: tuple = ()
    colours: tuple = ()
    strobe: int | None = None
    steady: tuple = ()
    fast_first: bool = False


def full_look(lights) -> dict:
    """Every light full on and no strobe. A check starts here, not from what
    the rig shows: a pulse over a dark look would show nothing now and flash
    as soon as someone brings the lights up."""
    look = {ch: 255 for light in lights for ch in (*light.dimmers, *light.colours)}
    look.update({light.strobe: 255 for light in lights if light.strobe is not None and light.fast_first})
    return look


def effect_hz(effect: dict, bpm: float | None, steps: int = 1) -> float:
    """Flashes a second an effect's speed makes: one a cycle, and for a
    colour cycle one for every two colours it steps to."""
    seconds = effects.cycle_seconds(effect, effects.bpm_for(effect, bpm, bpm), steps)
    if seconds <= 0:
        return math.inf
    return (steps / 2 if effect["type"] == "color_cycle" else 1) / seconds


def _effect_too_fast(effect: dict, plan: list, bpm, max_hz: float) -> str | None:
    """An effect's own speed says it before any sample does: a narrow pulse
    can fall between two samples, and a very fast one can look still."""
    steps = max((len(fx.get("cycle") or []) for fx in plan), default=1)
    hz = effect_hz(effect, bpm, steps)
    if hz <= max_hz + 1e-6 or (effect["type"] == "dimmer_wave" and effect.get("size", 1) * 255 < SWING):
        return None
    return f"{effect['name']} flashes {hz:.3g} times a second"


def _signals(light: Light, out: dict) -> list:
    """The levels a person sees of one fixture: each colour through the
    dimmer, or the dimmers alone."""
    dims = [out.get(ch, 0) for ch in light.dimmers]
    if not light.colours:
        return dims
    master = max(dims) / 255 if dims else 1.0
    levels = [out.get(ch, 0) * master for ch in light.colours]
    return levels + dims if len(dims) > 1 else levels


def _light_level(light: Light, out: dict) -> float:
    """How much light one fixture gives: its brightest colour through the
    dimmer, or the average of its dimmers."""
    dims = [out.get(ch, 0) for ch in light.dimmers]
    if not light.colours:
        return sum(dims) / len(dims) if dims else 0
    return max(out.get(ch, 0) for ch in light.colours) * (max(dims) / 255 if dims else 1.0)


def _written_level(light: Light, written: dict) -> float:
    """_light_level from the levels someone wrote alone. A light they never
    wrote counts as dark, and the half of one they left alone as full on."""
    if not any(ch in written for ch in (*light.dimmers, *light.colours)):
        return 0
    colours = any(ch in written for ch in light.colours)
    known = {ch: 255 for ch in (*light.dimmers, *(() if colours else light.colours))}
    return _light_level(light, {**known, **written})


def rig_turns(history: dict, going_up=()) -> list:
    """The turning points, as (when, up), of the rig as a whole. *history* is
    [(when, level), ...] for each light, its first level first.

    The measure is the mean level of the lights that flash: those that go up
    and down again at least once. The others are left out, since they would
    only water it down: two lights blinking in turn are as bad beside thirty
    still ones. With one such light its own count says it all. *going_up*
    names lights that count as well, being half-way through a flash."""
    flashing = []
    for k, levels in history.items():
        own = FlashCounter(levels[0][1])
        for when, level in levels[1:]:
            own.add(level, when)
        if len(own.turns) >= 2 or k in going_up:
            flashing.append(levels)
    if len(flashing) < 2:
        return []
    steps: dict = collections.defaultdict(float)
    for levels in flashing:
        for (_w, was), (when, level) in itertools.pairwise(levels):
            steps[when] += level - was
    total = sum(levels[0][1] for levels in flashing)
    rig, turns = FlashCounter(total / len(flashing)), []
    for when in sorted(steps):
        total += steps[when]
        if rig.add(total / len(flashing), when):
            turns.append((when, rig.up))
    return turns


def simulate_job(job: dict, lights, max_hz: float, deadline: float, clock=time.monotonic,
                 pause=None) -> str | None:
    """Play one job for SIM_MS. Returns why it flashes too much, or None.

    A job is {"cues": [{"at_ms", "ops"} or {"at_ms", "stack_go"}], "bpm",
    "start_ms", "stack"}: every op already resolved, so nothing here reads
    the show."""
    for cue in job["cues"]:
        for op in cue.get("ops") or ():
            if op[0] == "effect":
                why = _effect_too_fast(op[1], op[2], job.get("bpm"), max_hz)
                if why:
                    return why
            elif op[0] == "flash" and op[2] > max_hz + 0.04:
                return f"it strobes at {hz_text(op[2])}"
    start = float(job.get("start_ms") or 0)
    sim = preview_sim.Sim(lambda cue, _levels: cue.get("ops") or [], initial=full_look(lights), bpm=job.get("bpm"))
    if job.get("stack") is not None:
        sim.set_stack(job["stack"])
    counters: dict = {}
    last: dict = {}
    history: dict = {}
    allowed = 2 * max_hz
    for n, (t, out) in enumerate(sim.run(job["cues"], start_ms=start, end_ms=start + SIM_MS, step_ms=SIM_STEP_MS)):
        if n % 5 == 0:
            if pause is not None:
                pause(0.001)
            if clock() > deadline:
                raise TimeoutError
        at = t / 1000
        for k, light in enumerate(lights):
            if light.strobe is not None:
                hz = strobe_level_hz(out.get(light.strobe, 0), light.steady, light.fast_first)
                if hz > max_hz + 0.04:
                    return f"{light.name} would strobe at {hz_text(hz)}"
            levels = _signals(light, out)
            if last.get(k) == levels:
                continue
            last[k] = levels
            history.setdefault(k, []).append((at, _light_level(light, out)))
            for i, level in enumerate(levels):
                counter = counters.get((k, i))
                if counter is None:
                    counters[(k, i)] = FlashCounter(level)
                    continue
                if counter.add(level, at) and counter.recent(at, WINDOW_S - SAMPLE_SLACK_S) > allowed:
                    return f"{light.name} would flash more than {max_hz:g} times in a second"
    times: collections.deque = collections.deque()
    for at, _up in rig_turns(history):
        times.append(at)
        while at - times[0] >= WINDOW_S - SAMPLE_SLACK_S - 1e-9:
            times.popleft()
        if len(times) > allowed:
            return f"the lights, going in turn, would flash the room more than {max_hz:g} times in a second"
    return None


CYCLES_SAMPLED = 5             # long enough for 2 x 3 turning points of one flash a cycle
MAX_CYCLE_FRAMES = 400


def cycles_limit(effect: dict, plan: list, lights, max_hz: float, pause=None) -> float:
    """How many cycles a second *effect* may run without flashing more than
    *max_hz* times in any second, whatever the tempo does. Infinite for one
    that doesn't flash.

    An effect's shape is the same at any tempo, so the turning points of a
    few cycles say it all: a second may never hold more of them than it's
    allowed, of one light or of the rig as a whole."""
    steps = max((len(fx.get("cycle") or []) for fx in plan), default=1)
    is_cycle = effect["type"] == "color_cycle"
    if effect["type"] == "dimmer_wave" and effect.get("size", 1) * 255 < SWING:
        own = math.inf
    else:
        own = max_hz / (steps / 2 if is_cycle else 1)        # as _effect_too_fast counts it
    per_cycle = min(MAX_CYCLE_FRAMES, max(48, 24 * steps if is_cycle else 4 * len(plan)))
    base = full_look(lights)
    # Random colours don't repeat with the cycle, so every cycle is played.
    repeats = not (is_cycle and effect.get("mode") == "random")
    frames = []
    for n in range(per_cycle * (1 if repeats else CYCLES_SAMPLED)):
        if n % 5 == 0 and pause is not None:
            pause(0.001)
        out = {**base, **effects.frame(effect, plan, base, n / per_cycle)}
        frames.append([(_signals(light, out), _light_level(light, out)) for light in lights])
    if repeats:
        frames = frames * CYCLES_SAMPLED
    turns, history = [], {}
    for k in range(len(lights)):
        history[k] = [(n, frame[k][1]) for n, frame in enumerate(frames)]
        for i, level in enumerate(frames[0][k][0]):
            counter = FlashCounter(level)
            turns.append([n for n, frame in enumerate(frames) if counter.add(frame[k][0][i], n)])
    turns.append([n for n, _up in rig_turns(history)])
    allowed = int(2 * max_hz)
    closest = min((t[i + allowed] - t[i] for t in turns for i in range(len(t) - allowed)), default=math.inf)
    return min(own, closest / per_cycle)


TOO_MUCH_TO_CHECK = "it's too much to check in time"


def simulate(jobs: list, lights, max_hz: float, budget_s: float = SIM_BUDGET_S, clock=time.monotonic,
             pause=None) -> str | None:
    """Why any of *jobs* flashes too much, or None when they're all fine.
    Work that doesn't fit the budget wasn't checked, so it isn't fine.

    *pause* is an unpatched time.sleep: this is all Python, so without a rest
    now and then the server's own thread waits 5 ms for every turn it takes."""
    if len(jobs) > MAX_JOBS:
        return TOO_MUCH_TO_CHECK
    deadline = clock() + budget_s
    try:
        for job in jobs:
            why = simulate_job(job, lights, max_hz, deadline, clock, pause)
            if why:
                return why
    except TimeoutError:
        return TOO_MUCH_TO_CHECK
    return None


def digest(value) -> str:
    """The same text for the same content, whatever order its keys are in."""
    text = json.dumps(value, sort_keys=True, default=lambda o: type(o).__name__)
    return hashlib.sha256(text.encode()).hexdigest()


def busiest_window(times: list, span_ms: float = SIM_MS) -> float | None:
    """Where in sorted *times* the most fall within *span_ms*; None with
    fewer than four, which can't flash more than three times."""
    best, at, j = 3, None, 0
    for i, start in enumerate(times):
        j = max(j, i)
        while j < len(times) and times[j] < start + span_ms:
            j += 1
        if j - i > best:
            best, at = j - i, start
    return at


# ---------------------------------------------------------------------------
# Approvals
# ---------------------------------------------------------------------------

APPROVAL_TTL_S = 120.0
MAX_APPROVALS = 20


class Approvals:
    """Stopped actions a person may still allow. Each entry holds the exact
    request that was stopped; taking one removes it, so it runs once."""

    def __init__(self, ttl_s: float = APPROVAL_TTL_S):
        self.ttl_s = ttl_s
        self.entries: dict[str, dict] = {}

    def _drop_old(self, now: float) -> None:
        for key in [k for k, e in self.entries.items() if now >= e["expires"]]:
            del self.entries[key]

    def add(self, key: str, entry: dict, now: float) -> None:
        self._drop_old(now)
        while len(self.entries) >= MAX_APPROVALS:
            self.entries.pop(next(iter(self.entries)))
        self.entries[key] = {**entry, "expires": now + self.ttl_s}

    def take(self, key: str, now: float) -> dict | None:
        self._drop_old(now)
        return self.entries.pop(key, None)


def describe(tool: str | None, args: dict | None) -> str:
    """What the model asked for, for the person deciding: the tool's name and
    its arguments, cut short."""
    def value(v):
        if isinstance(v, list) and v and all(isinstance(x, dict) for x in v):
            return steps(v) if all("action" in x for x in v) else f"({len(v)})"
        text = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
        text = " ".join(text.split())
        return text if len(text) <= 80 else text[:79] + "…"

    def steps(v):
        said = []
        for x in v:
            params = x["parameters"] if isinstance(x.get("parameters"), dict) else {}
            said.append(" ".join([str(x["action"]).replace("_", " "), *map(value, params.values())]))
        return "; ".join(said[:6]) + (f"; and {len(said) - 6} more" if len(said) > 6 else "")

    name = " ".join(str(tool or "action").split("_"))
    parts = [f"{k.replace('_', ' ')} {value(v)}" for k, v in (args or {}).items() if v not in (None, "", [], {})]
    return f"{name[:1].upper()}{name[1:]}" + (f": {', '.join(parts)}" if parts else "")


def refusal(reason: str, limits: Limits, *, went_dark: bool = False, part_way: bool = False) -> str:
    """The stopped tool call's answer, for the model."""
    what = ("Stopped part-way" if part_way else "Not carried out") + (", except the blackout" if went_dark else "")
    return (f"{what}: {reason} Chat may make lights flash {limits.max_hz:g} times a second at most. "
            "Don't retry it or try another way round. Only a person can allow it, with the button Chat shows them.")


def approved_note(asked: list) -> str:
    """Told to the model on the next turn: what a person allowed meanwhile."""
    return ("Since your last answer a person used the Allow button, and these ran once: "
            + "; ".join(asked) + ". Don't run them again unless asked. This allows nothing else.")
