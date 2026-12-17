"""Effects (#146): movement layered on top of a look.

Pure maths, no I/O: validating a saved effect, ordering fixtures for the
spread, the speed source, tap tempo, and each effect's frame at time t.
app.py runs one task on the QLC+ loop that renders every running effect
and writes only the channels that changed.

A saved effect:
    {"id": 2, "name": "Front wave", "type": "dimmer_wave",
     "groups": ["front"], "fixtures": [],      # empty: every fixture
     "speed": {"mode": "bpm", "bpm": 90},      # or "tap" / "audio" (falls back to bpm)
     "beats": 4,          # one cycle lasts this many beats
     "size": 0.8,         # how deep the movement goes, 0-1
     "spread": 1.0,       # 0: every fixture together; 1: one whole cycle across the line
     "order": "stage",    # or "fixtures": the order the spread runs in
     "reverse": False,
     "colors": ["#ff3000", "#0040ff"],        # two_color only
     "fade_in_ms": 0, "fade_out_ms": 0}       # its own fades, for starts and stops that don't give one

A colour cycle (color_cycle) crossfades through three or more colours in a
loop. Its colours come from "colors" (hex) or, when "palettes" is set, from
colour palettes (each fixture takes its own levels from the palette, or the
palette's swatch when the palette doesn't cover it). Each colour step lasts
speed.seconds (speed.mode "time") or "beats" beats; "hold" is the share of
each step spent holding the colour before fading to the next:
    {"type": "color_cycle", "colors": ["#0030ff", "#00a0a0", "#00ff40"],
     "palettes": [],                          # or palette ids, used instead of colors
     "speed": {"mode": "time", "bpm": 60, "seconds": 30},
     "hold": 0.5, "spread": 0,                # spread 0: every fixture in unison
     "mode": "together",                      # "chase" uses spread; "random": see below
     "seed": None}                            # random mode: set when saved, kept until reshuffled

In random mode every fixture runs its own loop: its own shuffled order of
the same colours, its own pace (within ±PACE_VARIATION of the time per
colour) and its own starting point, all drawn from the effect's seed and
the fixture's id, so a restart or a save doesn't change them.

A waterfall rolls a band of light across the fixtures in order (left to
right on the Stage plan; "reverse" for right to left). Each fixture fades
up quickly as the band reaches it and trails off as it passes, in the
colours of the look underneath; a fixture that's dark underneath stays
dark, so a look fading the sides out takes the waterfall with it. "width"
is the share of each cycle a fixture is lit (0.05-1); "size" how far the
others dip (1: right out):
    {"type": "waterfall", "width": 0.35, "size": 0.9, "spread": 1.0, "reverse": False}
"""
import colorsys
import math
import random

TYPES = {
    "dimmer_wave": "Dimmer wave",
    "dimmer_pulse": "Dimmer pulse",
    "rainbow": "Rainbow",
    "two_color": "Two-colour fade",
    "color_cycle": "Colour cycle",
    "waterfall": "Waterfall",
}
DIMMER_TYPES = ("dimmer_wave", "dimmer_pulse", "waterfall")
COLOR_TYPES = ("rainbow", "two_color", "color_cycle")
SPEED_MODES = ("bpm", "tap", "audio")
SPEED_MULTIPLIERS = (0.25, 0.5, 1.0, 2.0, 4.0)   # every running effect at once: ¼× to 4×
CYCLE_SPEED_MODES = SPEED_MODES + ("time",)   # a colour cycle can also run on seconds
MIN_STEP_S, MAX_STEP_S = 0.5, 3600.0          # one colour step: half a second to an hour
MAX_CYCLE_COLORS = 16
MAX_HOLD = 0.95
CYCLE_MODES = ("together", "chase", "random")
PACE_VARIATION = 0.2                          # random mode: each fixture runs 0.8x-1.2x the set pace
MAX_SEED = 2 ** 31 - 1
ORDERS = ("stage", "fixtures")
MIN_BPM, MAX_BPM = 10.0, 300.0
MAX_EFFECTS = 200
MIN_WIDTH, DEFAULT_WIDTH = 0.05, 0.35          # waterfall: share of a cycle each fixture is lit
MAX_FADE_MS = 3_600_000                         # an effect's own fade in or out: up to an hour
WATERFALL_ATTACK = 0.3                        # share of the band spent fading up; the rest trails off


def _num(value, default, lo, hi):
    if isinstance(value, bool):
        return None
    if value is None or value == "":
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num or num < lo or num > hi:
        return None
    return num


def _hex(value) -> tuple | None:
    text = str(value or "").strip().lstrip("#")
    if len(text) == 3:
        text = "".join(c * 2 for c in text)
    if len(text) != 6:
        return None
    try:
        return tuple(int(text[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return None


def normalize(raw, *, existing: dict | None = None) -> tuple[dict | None, str | None]:
    """Validate an effect from the API (merged over *existing* for a PATCH).
    The id is assigned by app.py."""
    if not isinstance(raw, dict):
        return None, "Body must be a JSON object"
    base = dict(existing or {})
    merged = {**base, **raw}
    name = " ".join(str(merged.get("name") or "").split())[:60]
    if not name:
        return None, "name is required"
    if "name" in raw and "/" in name:
        # Names go into URLs (/api/effects/<ref>), where "/" can't be routed.
        return None, 'name can\'t contain "/"'
    etype = merged.get("type", "dimmer_wave")
    if etype not in TYPES:
        return None, f"type must be one of {', '.join(TYPES)}"
    speed = merged.get("speed")
    if not isinstance(speed, dict):
        speed = {"mode": "bpm", "bpm": merged.get("bpm", 60)}
    mode = speed.get("mode", "bpm")
    if mode not in (CYCLE_SPEED_MODES if etype == "color_cycle" else SPEED_MODES):
        if etype == "color_cycle":
            return None, "speed.mode must be time, bpm, tap or audio"
        return None, "speed.mode must be bpm, tap or audio"
    bpm = _num(speed.get("bpm"), 60, MIN_BPM, MAX_BPM)
    if bpm is None:
        return None, f"speed.bpm must be {MIN_BPM:g}-{MAX_BPM:g}"
    beats = _num(merged.get("beats"), 4, 0.25, 64)
    size = _num(merged.get("size"), 1.0, 0, 1)
    spread = _num(merged.get("spread"), 0.0 if etype == "color_cycle" else 1.0, 0, 4)
    width = _num(merged.get("width"), DEFAULT_WIDTH, MIN_WIDTH, 1)
    for key, val in (("beats", beats), ("size", size), ("spread", spread), ("width", width)):
        if val is None:
            return None, f"{key} is out of range"
    fades = {}
    for key in ("fade_in_ms", "fade_out_ms"):
        val = _num(merged.get(key), 0, 0, MAX_FADE_MS)
        if val is None:
            return None, f"{key} must be 0 to {MAX_FADE_MS} ms (an hour)"
        fades[key] = int(round(val))
    order = merged.get("order", "stage")
    if order not in ORDERS:
        return None, "order must be stage or fixtures"
    colors = merged.get("colors") or ["#ff3000", "#0040ff"]
    if etype == "two_color":
        if not isinstance(colors, list) or len(colors) != 2 or not all(_hex(c) for c in colors):
            return None, "colors must be two hex colours like #ff3000"
    cycle = None
    if etype == "color_cycle":
        cycle, err = _normalize_cycle(merged, speed)
        if err:
            return None, err
    groups = [str(g).strip() for g in (merged.get("groups") or []) if str(g).strip()][:50]
    fixtures = []
    for f in merged.get("fixtures") or []:
        try:
            fixtures.append(int(f))
        except (TypeError, ValueError):
            continue
    out = {
        "name": name, "type": etype, "groups": groups, "fixtures": sorted(set(fixtures)),
        "speed": {"mode": mode, "bpm": bpm}, "beats": beats, "size": size, "spread": spread,
        "order": order, "reverse": bool(merged.get("reverse", False)),
        "colors": ["#{:02x}{:02x}{:02x}".format(*_hex(c)) for c in colors] if etype == "two_color" else [],
        **fades,
    }
    if etype == "waterfall":
        out["width"] = width
    if cycle:
        out["speed"]["seconds"] = cycle.pop("seconds")
        out.update(cycle)
    if "id" in base:
        out = {"id": base["id"], **out}
    return out, None


def _normalize_cycle(merged: dict, speed: dict) -> tuple[dict | None, str | None]:
    """The colour cycle's own fields: colours or palettes, step and hold."""
    seconds = _num(speed.get("seconds"), 10, MIN_STEP_S, MAX_STEP_S)
    if seconds is None:
        return None, f"speed.seconds must be {MIN_STEP_S:g}-{MAX_STEP_S:g}"
    hold = _num(merged.get("hold"), 0.0, 0, MAX_HOLD)
    if hold is None:
        return None, f"hold must be 0-{MAX_HOLD:g} (the share of each step that holds)"
    refs = merged.get("palettes") or []
    if not isinstance(refs, list):
        return None, "palettes must be a list of palette ids or names"
    refs = [str(r).strip() for r in refs if str(r).strip()]
    colors = merged.get("colors") or []
    if refs:
        if not 2 <= len(refs) <= MAX_CYCLE_COLORS:
            return None, f"a colour cycle needs 2-{MAX_CYCLE_COLORS} palettes"
        colors = []
    else:
        if (not isinstance(colors, list) or not 2 <= len(colors) <= MAX_CYCLE_COLORS
                or not all(_hex(c) for c in colors)):
            return None, f"colors must be 2-{MAX_CYCLE_COLORS} hex colours like #0030ff"
        colors = ["#{:02x}{:02x}{:02x}".format(*_hex(c)) for c in colors]
    mode = merged.get("mode")
    if mode in (None, ""):
        mode = "chase" if (_num(merged.get("spread"), 0.0, 0, 4) or 0) > 0 else "together"
    if mode not in CYCLE_MODES:
        return None, "mode must be together, chase or random"
    seed = merged.get("seed")
    if merged.get("reshuffle"):
        seed = None                           # app.py draws a new one
    if seed in (None, ""):
        seed = None
    else:
        if isinstance(seed, bool):
            return None, f"seed must be a whole number 1-{MAX_SEED}"
        try:
            seed = int(seed)
        except (TypeError, ValueError):
            return None, f"seed must be a whole number 1-{MAX_SEED}"
        if not 1 <= seed <= MAX_SEED:
            return None, f"seed must be a whole number 1-{MAX_SEED}"
    return {"seconds": seconds, "hold": hold, "colors": colors, "palettes": refs,
            "mode": mode, "seed": seed}, None


def find(effects: list, ref) -> dict | None:
    if ref is None:
        return None
    ref_s = str(ref).strip()
    for e in effects:
        if str(e["id"]) == ref_s:
            return e
    low = ref_s.lower()
    for e in effects:
        if e["name"].lower() == low or slug(e["name"]) == low:
            return e
    return None


def slug(name: str) -> str:
    out, dash = [], False
    for ch in name.lower():
        if ch.isalnum():
            out.append(ch)
            dash = False
        elif not dash and out:
            out.append("-")
            dash = True
    return "".join(out).strip("-")


def order_fixtures(fixtures: list, positions: dict, order: str, reverse: bool) -> list:
    """Fixtures in the order the spread runs. "stage" goes left to right on
    the Stage plan (fixtures without a position go after, in the order given;
    the workspace lists them by id). The Console uses this order too."""
    if order == "stage":
        def key(item):
            i, f = item
            pos = positions.get(str(f["id"])) or {}
            x = pos.get("x")
            return (0, float(x), float(pos.get("y", 0))) if isinstance(x, (int, float)) else (1, i, 0)
        ordered = [f for _, f in sorted(enumerate(fixtures), key=key)]
    else:
        ordered = sorted(fixtures, key=lambda f: f["id"])
    return list(reversed(ordered)) if reverse else ordered


def bpm_for(effect: dict, tap_bpm: float | None, audio_bpm: float | None) -> float:
    """The effect's speed now: tap or audio tempo when chosen and known."""
    mode = effect["speed"]["mode"]
    if mode == "tap" and tap_bpm:
        return tap_bpm
    if mode == "audio" and audio_bpm and audio_bpm > 0:
        return audio_bpm
    return effect["speed"]["bpm"]


def speed_multiplier(value) -> float | None:
    """*value* as one of SPEED_MULTIPLIERS (accepts "2", "0.5", "½", "2x"),
    or None."""
    if isinstance(value, bool):
        return None
    text = str(value).strip().lower().rstrip("x×").strip()
    text = {"½": "0.5", "¼": "0.25", "1/2": "0.5", "1/4": "0.25"}.get(text, text)
    try:
        num = float(text)
    except ValueError:
        return None
    return next((m for m in SPEED_MULTIPLIERS if abs(m - num) < 1e-9), None)


def tap_tempo(taps: list, now: float, *, reset_after: float = 2.0) -> tuple[list, float | None]:
    """Add a tap at *now*. Returns (taps to keep, bpm or None). A gap longer
    than *reset_after* seconds starts a new count; the tempo is the median
    interval of the last eight taps."""
    taps = [t for t in taps if now - t <= reset_after * 8]
    if taps and now - taps[-1] > reset_after:
        taps = []
    taps = (taps + [now])[-8:]
    if len(taps) < 2:
        return taps, None
    gaps = sorted(b - a for a, b in zip(taps, taps[1:], strict=False))
    mid = gaps[len(gaps) // 2]
    if mid <= 0:
        return taps, None
    return taps, max(MIN_BPM, min(MAX_BPM, round(60.0 / mid, 1)))


def parse_tempo(body) -> tuple[float | None, float | None, str | None]:
    """(bpm, phase, error) from a ``POST /api/effects/tempo`` body:
    ``{"bpm": 128, "phase": 0.25}``. *bpm* is MIN_BPM to MAX_BPM. *phase*,
    optional, is how far into a beat the request arrives (0 ≤ phase < 1; 0
    means "this is a beat"); None keeps the current phase."""
    if not isinstance(body, dict):
        return None, None, "send a JSON object: {\"bpm\": 120}"
    bpm = body.get("bpm")
    if isinstance(bpm, bool) or not isinstance(bpm, (int, float)) or not math.isfinite(bpm) \
            or not MIN_BPM <= bpm <= MAX_BPM:
        return None, None, f"bpm must be a number from {MIN_BPM:g} to {MAX_BPM:g}"
    phase = body.get("phase")
    if phase is not None:
        if isinstance(phase, bool) or not isinstance(phase, (int, float)) or not math.isfinite(phase) \
                or not 0 <= phase < 1:
            return None, None, "phase must be a number from 0 up to (not including) 1"
        phase = float(phase)
    return round(float(bpm), 2), phase, None


def advance(cycles: float, dt: float, bpm: float, beats: float) -> float:
    """Cycles run so far after *dt* more seconds at *bpm*. Accumulating
    (rather than t × bpm) keeps the movement smooth when the tempo changes."""
    return cycles + max(0.0, dt) * bpm / 60.0 / beats


def phase(cycles: float, spread: float, index: int, count: int) -> float:
    """Cycle position (0-1) of fixture *index* of *count*."""
    offset = spread * index / count if count > 0 else 0.0
    return (cycles - offset) % 1.0


def cycle_seconds(effect: dict, bpm: float, steps: int = 1) -> float:
    """Seconds one whole cycle lasts. A colour cycle's cycle is every colour
    step in turn; each step lasts speed.seconds (time mode) or "beats" beats."""
    beat_s = effect["beats"] * 60.0 / max(bpm, MIN_BPM)
    if effect["type"] != "color_cycle":
        return beat_s
    step = effect["speed"].get("seconds", 10.0) if effect["speed"]["mode"] == "time" else beat_s
    return max(step, 0.01) * max(1, int(steps))


def beats_per_cycle(effect: dict, steps: int = 1) -> float:
    """Beats one whole cycle spans when the speed follows a tempo (a colour
    cycle's cycle is every step, each "beats" long)."""
    return cycle_seconds(effect, 60.0, steps)


def beat_anchor(position: float, cycles_so_far: float, per_cycle: float) -> float:
    """Where cycles count from when an effect starts following a beat clock
    at beat *position*: whole beats, keeping the whole cycles it has run, so
    a cycle starts on a beat and the effect doesn't jump back."""
    return math.floor(position) - math.floor(max(0.0, cycles_so_far)) * per_cycle


def beat_cycles(position: float, anchor: float, per_cycle: float) -> float:
    """Cycles run at beat *position* when following a beat clock."""
    return max(0.0, position - anchor) / max(per_cycle, 1e-6)


def tempo_divider(cycles_per_s: float, limit: float, current: int = 1) -> int:
    """By how much to slow an effect that may run *limit* cycles a second
    when the tempo asks for *cycles_per_s*: 1, 2 (half time), 4 and so on, so
    it stays on the beat. *current* is what it's slowed by now: it speeds up
    again only with a little room to spare, not on every wobble."""
    divider = 1
    while cycles_per_s / divider > limit + 1e-6 and divider < 4096:
        divider *= 2
    while divider < current and cycles_per_s / divider > limit * 0.97:
        divider *= 2
    return divider


def limited_cycles(cycles: float, target: float, dt: float, limit: float) -> float:
    """The next cycle position on the way to *target*: never back, and never
    faster than *limit* cycles a second. While the tempo itself is within the
    limit that is *target*; a clock catching up with its source, or a change
    of divider, can't hurry the effect past it."""
    return min(max(target, cycles), cycles + max(0.0, dt) * limit)


def advance_seconds(cycles: float, dt: float, cycle_s: float) -> float:
    """Cycles run so far after *dt* more seconds, one cycle every *cycle_s*."""
    return cycles + max(0.0, dt) / max(cycle_s, 0.01)


def ease(t: float) -> float:
    """Smooth 0→1 (a half cosine): crossfades start and land gently."""
    t = max(0.0, min(1.0, t))
    return 0.5 - 0.5 * math.cos(math.pi * t)


def fade_in(frame: dict, base: dict, progress: float) -> dict:
    """*frame* part-way in from *base* (the look underneath, {channel:
    level}) at *progress* 0-1, eased: an effect that starts with a fade
    crossfades from what the lights show into itself. A channel with
    nothing underneath comes up from 0."""
    if progress >= 1:
        return frame
    k = ease(progress)
    return {ch: int(round(base.get(ch, 0) + (v - base.get(ch, 0)) * k)) for ch, v in frame.items()}


def fade_out(frame: dict, base: dict, progress: float) -> dict:
    """*frame* part-way out to *base* at *progress* 0-1, eased: an effect
    stopped with a fade crossfades from itself into the look underneath. A
    channel with nothing underneath goes down to 0."""
    return fade_in({ch: base.get(ch, 0) for ch in frame}, frame, progress)


def cycle_color(colors: list, p: float, hold: float = 0.0) -> tuple | None:
    """The colour at cycle position *p* (0-1) of a loop through *colors*
    ((r, g, b) tuples). Each colour gets an equal step: it holds for the
    first *hold* share of the step, then crossfades to the next colour, and
    the last fades back to the first."""
    n = len(colors)
    if n == 0:
        return None
    if n == 1:
        return tuple(float(v) for v in colors[0])
    x = (p % 1.0) * n
    i = min(int(x), n - 1)
    f = x - i
    hold = max(0.0, min(MAX_HOLD, hold))
    t = 0.0 if f <= hold else ease((f - hold) / (1.0 - hold))
    a, b = colors[i], colors[(i + 1) % n]
    return tuple(a[k] + (b[k] - a[k]) * t for k in range(3))


def _no_repeats(seq: list) -> bool:
    """True when no colour follows itself, the last into the first included."""
    n = len(seq)
    return n < 2 or all(seq[i] != seq[(i + 1) % n] for i in range(n))


def shuffle_colors(colors: list, rng: random.Random, tries: int = 50) -> list:
    """*colors* in a random order where no colour follows itself, around the
    loop seam too. Only impossible when one colour is more than half the
    list; then the colours are spread out as evenly as they can be."""
    seq = list(colors)
    if len(seq) < 2:
        return seq
    for _ in range(tries):
        rng.shuffle(seq)
        if _no_repeats(seq):
            return seq
    # Fallback: deal the colours, most common first, into every other slot.
    counts: dict = {}
    for c in seq:
        counts[c] = counts.get(c, 0) + 1
    ordered = [c for c, _ in sorted(counts.items(), key=lambda kv: -kv[1]) for _ in range(counts[c])]
    out: list = [None] * len(seq)
    slots = list(range(0, len(seq), 2)) + list(range(1, len(seq), 2))
    for slot, c in zip(slots, ordered, strict=True):
        out[slot] = c
    return out


def random_cycle(colors: list, seed: int | None, key) -> dict:
    """One fixture's own loop in random mode: its colour order, its pace
    (a multiplier on the time per colour, within ±PACE_VARIATION) and where
    in the loop it starts. Stable for the same seed and fixture *key*."""
    rng = random.Random(f"{seed or 0}:{key}")
    order = shuffle_colors(colors, rng)
    pace = 1.0 + rng.uniform(-PACE_VARIATION, PACE_VARIATION)
    return {"cycle": order, "pace": pace, "offset": rng.random()}


def cycle_phase(effect: dict, fx: dict, cycles: float, index: int, count: int) -> float:
    """Where fixture *index* is in a colour cycle's loop (0-1)."""
    mode = effect.get("mode", "chase")
    if mode == "random":
        return (cycles / max(fx.get("pace", 1.0), 0.01) + fx.get("offset", 0.0)) % 1.0
    return phase(cycles, effect["spread"] if mode == "chase" else 0.0, index, count)


def palette_swatch(values: dict, rgb_plans: list) -> tuple | None:
    """A colour palette's colour for a fixture it doesn't cover: the colour
    it gives the first RGB fixture it does cover (*rgb_plans* is every
    fixture's (r, g, b) channels). None when it covers no RGB fixture."""
    for rgb in rgb_plans:
        own = palette_rgb(values, rgb)
        if own is not None:
            return own
    return None


def palette_rgb(values: dict, rgb) -> tuple | None:
    """The colour a palette gives one fixture's (r, g, b) channels, or None
    when the palette doesn't set all three."""
    if not rgb:
        return None
    try:
        return tuple(int(values[str(ch)]) for ch in rgb)
    except (KeyError, TypeError, ValueError):
        return None


def cycle_colors_for(rgb, sources: list) -> list:
    """One fixture's colours for a colour cycle. *sources* are the cycle's
    colours in order, each a (r, g, b) tuple or a palette as
    {"values": {...}, "swatch": (r, g, b) | None}: the fixture takes its own
    levels from a palette that covers it, else the palette's swatch."""
    out = []
    for src in sources:
        if isinstance(src, dict):
            own = palette_rgb(src.get("values") or {}, rgb)
            colour = own if own is not None else src.get("swatch")
            if colour is not None:
                out.append(tuple(colour))
        elif src is not None:
            out.append(tuple(src))
    return out


def wave(p: float) -> float:
    """Smooth 0→1→0 over a cycle (a raised cosine)."""
    return 0.5 - 0.5 * math.cos(2 * math.pi * p)


def pulse(p: float) -> float:
    """A quick rise and a decay: full at the start of the cycle, gone by a third."""
    return max(0.0, 1.0 - p * 3.0) ** 2


def waterfall(p: float, width: float = DEFAULT_WIDTH) -> float:
    """A band passing: 0 until the cycle starts, up fast over the first
    WATERFALL_ATTACK of *width*, trailing back to 0 by *width*."""
    width = max(MIN_WIDTH, min(1.0, width))
    if p >= width:
        return 0.0
    x = p / width
    if x < WATERFALL_ATTACK:
        return ease(x / WATERFALL_ATTACK)
    return ease((1.0 - x) / (1.0 - WATERFALL_ATTACK))


def frame(effect: dict, plan: list, base: dict, cycles: float) -> dict:
    """{channel: level} for one effect after *cycles* cycles.

    *plan* is the ordered list of fixtures, each {"dimmer": ch | None,
    "brightness": [ch...], "rgb": (r, g, b) | None}. *base* is the look
    underneath ({channel: level}); dimmer effects dip from it, colour effects
    replace the colour channels."""
    out: dict = {}
    count = len(plan)
    size = effect["size"]
    for i, fx in enumerate(plan):
        p = phase(cycles, effect["spread"], i, count)
        etype = effect["type"]
        if etype in DIMMER_TYPES:
            shape = (wave(p) if etype == "dimmer_wave" else pulse(p) if etype == "dimmer_pulse"
                     else waterfall(p, effect.get("width", DEFAULT_WIDTH)))
            chans = [fx["dimmer"]] if fx.get("dimmer") else list(fx.get("brightness") or [])
            if not chans:
                continue
            # Scale every channel by the same factor so a colour mix keeps its
            # hue. A fixture that's dark underneath moves from full instead,
            # so the effect still shows; a waterfall's stays dark (it follows
            # the look, so a fade-out underneath takes it out too).
            dark = etype != "waterfall" and max(int(base.get(ch, 0)) for ch in chans) == 0
            factor = (1.0 - size) + size * shape
            for ch in chans:
                level = 255 if dark else int(base.get(ch, 0))
                out[ch] = max(0, min(255, round(level * factor)))
        elif etype in COLOR_TYPES and fx.get("rgb"):
            if etype == "rainbow":
                r, g, b = colorsys.hsv_to_rgb(p, size, 1.0)
                rgb = (r * 255, g * 255, b * 255)
            elif etype == "color_cycle":
                cols = fx.get("cycle") or [hx for c in effect["colors"] if (hx := _hex(c))]
                if effect.get("mode") == "random" and "pace" not in fx:
                    fx = {**fx, **random_cycle(cols, effect.get("seed"), fx.get("id", i))}
                    cols = fx["cycle"]
                rgb = cycle_color(cols, cycle_phase(effect, fx, cycles, i, count), effect.get("hold", 0.0))
                if rgb is None:
                    continue
            else:
                a, bb = _hex(effect["colors"][0]), _hex(effect["colors"][1])
                w = wave(p) * size
                rgb = tuple(a[k] + (bb[k] - a[k]) * w for k in range(3))
            for ch, val in zip(fx["rgb"], rgb, strict=True):
                out[ch] = max(0, min(255, round(val)))
    return out


RAINBOW_SWATCH = ["#ff0000", "#ffff00", "#00ff00", "#00ffff", "#0000ff", "#ff00ff"]


def swatch_colors(effect: dict, palette_color=None) -> list:
    """The colours an effect runs through, for the swatch pickers: a
    two-colour fade's pair, a colour cycle's colours in order (a palette
    step as *palette_color(ref)*, "#rrggbb" or None), a rainbow's hue sweep.
    Dimmer effects carry no colour: []."""
    etype = effect.get("type")
    if etype == "rainbow":
        return list(RAINBOW_SWATCH)
    if etype == "color_cycle" and effect.get("palettes"):
        return [palette_color(ref) if palette_color else None for ref in effect["palettes"]]
    if etype in ("two_color", "color_cycle"):
        return ["#{:02x}{:02x}{:02x}".format(*rgb) if (rgb := _hex(c)) else None
                for c in effect.get("colors") or []]
    return []


def public(effect: dict, running: bool = False) -> dict:
    return {**effect, "type_label": TYPES.get(effect["type"], effect["type"]), "running": running,
            "osc": f"/effect/{slug(effect['name'])}"}
