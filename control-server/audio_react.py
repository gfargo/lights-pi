"""Audio-reactive lighting: the maths, with no hardware and no Flask.

The capture thread (audio_engine.py) measures loudness and classifies hits;
the runner in app.py turns those readings into DMX frames with the helpers
here. Everything in this module is a pure function or a small value class,
so it is tested without a microphone, numpy or QLC+.

Effects
-------
flash      On each matching hit the brightness channels jump to full and
           fade back to the look underneath over ``decay_ms``. With
           ``decay_style`` "vibrate" the fade jitters fast on the way down
           (``vibrate_envelope``), and with ``strobe`` fixtures that have a
           strobe channel strobe through the first part of it.
amplitude  Colour follows loudness: quiet is deep blue, then violet, red and
           amber as it gets louder, with brightness rising alongside.
spectrum   Bands to fixtures: each fixture follows the loudness of one
           frequency band (low, mid or high). By default the fixtures are
           split into thirds from left to right across the Stage plan, like
           a spectrum analyser. RGB fixtures take the band's colour.

Hit kinds
---------
A hit is classed by where its energy sits: mostly below ~150 Hz is a kick,
a large share above ~2 kHz with little low end is a snare (or clap/hat),
anything else is "other". ``react_to`` = "any" accepts all three.
"""
from __future__ import annotations

import colorsys
import math

EFFECTS = ("flash", "amplitude", "spectrum", "steps", "tone")
BANDS = ("low", "mid", "high")
REACT_TO = ("any", "kick", "snare")
DECAY_STYLES = ("smooth", "vibrate")
# When the flash fires: on each hit the mic hears ("hit"), or on the beat
# clock's beats ("beat"), ahead of the sound by the beat offset, falling
# back to hits while the clock has no beat.
TIMINGS = ("hit", "beat")

# Frequency bands (Hz) used to class a hit.
LOW_BAND = (30.0, 150.0)
MID_BAND = (150.0, 2000.0)
HIGH_BAND = (2000.0, 8000.0)


# ---------------------------------------------------------------------------
# Hit classification
# ---------------------------------------------------------------------------

def band_energies(magnitudes, sample_rate: float, fft_size: int):
    """Sum squared magnitudes of an rfft into (low, mid, high) energies.

    *magnitudes* is any sequence of rfft bin magnitudes (length
    fft_size // 2 + 1). Bin *i* is centred on i * sample_rate / fft_size Hz.
    """
    bin_hz = sample_rate / fft_size
    low = mid = high = 0.0
    for i, m in enumerate(magnitudes):
        f = i * bin_hz
        e = float(m) * float(m)
        if LOW_BAND[0] <= f < LOW_BAND[1]:
            low += e
        elif MID_BAND[0] <= f < MID_BAND[1]:
            mid += e
        elif HIGH_BAND[0] <= f < HIGH_BAND[1]:
            high += e
    return low, mid, high


def band_bins(sample_rate: float, fft_size: int, n_bins: int | None = None) -> dict:
    """Half-open rfft bin ranges ``{band: (start, end)}`` for LOW/MID/HIGH.

    The same edges as ``band_energies``, as index ranges so the capture loop
    can sum a numpy spectrum with slices instead of a Python loop.
    """
    bin_hz = sample_rate / fft_size
    n_bins = n_bins if n_bins is not None else fft_size // 2 + 1

    def index(freq):  # first bin whose centre is >= freq
        return max(0, min(n_bins, math.ceil(freq / bin_hz)))

    return {name: (index(lo), index(hi))
            for name, (lo, hi) in zip(BANDS, (LOW_BAND, MID_BAND, HIGH_BAND), strict=True)}


def band_energies_from_power(power, bins: dict):
    """``band_energies`` for the capture loop: (low, mid, high) sums of
    *power*, a numpy array of squared rfft magnitudes, over the ``band_bins``
    ranges *bins*.

    Three slice sums instead of a Python loop over every bin. The sums can
    differ from ``band_energies`` in the last bits (numpy adds in another
    order), which never changes the hit's kind.
    """
    return tuple(float(power[a:b].sum()) for a, b in (bins[name] for name in BANDS))


def classify_hit(low: float, mid: float, high: float) -> str:
    """Return "kick", "snare" or "other" from band energies."""
    total = low + mid + high
    if total <= 0:
        return "other"
    low_share, high_share = low / total, high / total
    if low_share >= 0.5:
        return "kick"
    if high_share >= 0.3 and low_share < 0.25:
        return "snare"
    return "other"


def hit_matches(react_to: str | None, kind: str | None) -> bool:
    """Whether a hit of *kind* should trigger an effect listening for *react_to*."""
    if not react_to:
        return False
    if react_to == "any":
        return True
    return react_to == kind


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

DEFAULT_DECAY_MS = 250

# Vibrate decay. Effects render at ~33 frames a second (AUDIO_REACT_FRAME_S in
# app.py), so a jitter faster than ~16.5 Hz would alias into a slower wobble;
# the rate is capped just under that.
RENDER_FPS = 1000.0 / 30.0
MIN_VIBRATE_HZ = 4.0
MAX_VIBRATE_HZ = 15.0
DEFAULT_VIBRATE_HZ = 12.0


def parse_settings(body: dict, require_effect: bool = False, extra: dict | None = None):
    """Validate effect settings. Returns (settings, error).

    Used by /api/audio/enable and by cues that start the effect. ``effect``
    is "flash", "amplitude", "spectrum" or null (no effect). For older
    callers, ``react_to`` alone means the flash effect. ``bands`` (spectrum
    only) maps "low" / "mid" / "high" to group names or fixture IDs; without
    it the fixtures are split automatically. With *require_effect*, a null
    effect is an error (a cue that only stops the effect says so instead).

    *extra* maps an extension's effect ids (``<extension>.<id>``) to objects
    with ``label`` and ``parse_options(options) -> (options, error)``; such
    an effect takes ``options`` and keeps ``label``.
    """
    extra = extra or {}
    if not isinstance(body, dict):
        return None, "audio react settings must be an object like {\"effect\": \"flash\", \"react_to\": \"kick\"}"
    effect = body.get("effect")
    react_to = body.get("react_to")
    if effect is None and react_to:
        effect = "flash"
    if effect in ("", "off", "none"):
        effect = None
    if effect is not None and effect not in EFFECTS and effect not in extra:
        return None, f"effect must be one of: {', '.join((*EFFECTS, *extra))}, or null"
    if effect is None and require_effect:
        return None, f"effect must be one of: {', '.join((*EFFECTS, *extra))}"
    react_to = react_to or "any"
    if react_to not in REACT_TO:
        return None, f"react_to must be one of: {', '.join(REACT_TO)}"
    decay = body.get("decay_ms", DEFAULT_DECAY_MS)
    if isinstance(decay, bool):
        return None, "decay_ms must be a number"
    try:
        decay_ms = int(decay)
    except (TypeError, ValueError):
        return None, "decay_ms must be a number"
    decay_ms = max(50, min(2000, decay_ms))
    groups = [g for g in (body.get("groups") or []) if isinstance(g, str)] or None
    bands, err = parse_bands(body.get("bands"))
    if err:
        return None, err
    settings = {"effect": effect, "react_to": react_to, "decay_ms": decay_ms,
                "groups": groups, "bands": bands}
    vibrate, err = parse_vibrate(body)
    if err:
        return None, err
    if effect == "flash" and vibrate:
        settings.update(vibrate)
    timing = body.get("timing")
    if timing in (None, ""):
        timing = "hit"
    if timing not in TIMINGS:
        return None, f"timing must be one of: {', '.join(TIMINGS)}"
    if effect == "flash" and timing == "beat":
        settings["timing"] = "beat"     # only when set, so existing cues are unchanged
    if effect in extra:
        options, err = extra[effect].parse_options(body.get("options"))
        if err:
            return None, err
        settings["options"] = options
        settings["label"] = extra[effect].label
    if effect == "tone":
        tone, err = parse_tone(body)
        if err:
            return None, err
        settings.update(tone)
    if effect == "steps":
        steps, err = parse_steps(body)
        if err:
            return None, err
        settings.update(steps)
    quiet, err = parse_quiet(body.get("quiet"))
    if err:
        return None, err
    if quiet:
        settings["quiet"] = quiet       # only when set, as with timing
    return settings, None


# ---------------------------------------------------------------------------
# Colour steps: the next colour in a set on each beat, bar or hit
# ---------------------------------------------------------------------------

STEP_ON = ("beat", "bar", "phrase", "kick", "snare", "hit")
BEATS_PER_BAR = 4
BEATS_PER_PHRASE = 16     # 4 bars
STEP_EVERY = {"bar": BEATS_PER_BAR, "phrase": BEATS_PER_PHRASE}
COLOR_SETS = {
    "rainbow": ["#ff0000", "#ff8000", "#ffff00", "#00ff00", "#00c0ff", "#4000ff", "#ff00c0"],
    "warm": ["#ff2000", "#ff6000", "#ffa020", "#ff0040"],
    "cool": ["#0040ff", "#00c0ff", "#8000ff", "#00ffa0"],
    "club": ["#ff00a0", "#00e0ff", "#4000ff", "#ff0040"],
    "fire": ["#ff0000", "#ff4000", "#ff9000", "#ffd000"],
}
DEFAULT_COLOR_SET = "rainbow"
MAX_STEP_COLORS = 16
MAX_STEP_FADE_MS = 2000


def parse_hex_color(text):
    """``"#ff8000"`` (or ``"ff8000"``) → (255, 128, 0); None if it isn't one."""
    if not isinstance(text, str):
        return None
    h = text.strip().lstrip("#")
    if len(h) != 6:
        return None
    try:
        return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return None


def parse_steps(body: dict):
    """Validate the colour steps effect's settings. Returns (settings, error).

    ``step_on``: "beat" (default), "bar" (every 4 beats), "phrase" (every 4
    bars), "kick", "snare" or
    "hit" (any hit). ``colors``: a set name (rainbow, warm, cool, club, fire)
    or a list of 2–16 "#rrggbb" colours. ``spread``: true gives each fixture
    the next colour along, so the colours move across the lights.
    ``step_fade_ms``: 0 (a cut, the default) to 2000.
    """
    step_on = body.get("step_on") or "beat"
    if step_on not in STEP_ON:
        return None, f"step_on must be one of: {', '.join(STEP_ON)}"
    raw = body.get("colors")
    if raw in (None, ""):
        raw = DEFAULT_COLOR_SET
    if isinstance(raw, str):
        name = raw.strip().lower()
        if name not in COLOR_SETS:
            return None, f"colors must be one of: {', '.join(COLOR_SETS)}, or a list of \"#rrggbb\" colours"
        colors = name
    elif isinstance(raw, list) and 2 <= len(raw) <= MAX_STEP_COLORS and all(parse_hex_color(c) for c in raw):
        colors = ["#{:02x}{:02x}{:02x}".format(*parse_hex_color(c)) for c in raw]
    else:
        return None, f"colors must be a set name or a list of 2–{MAX_STEP_COLORS} \"#rrggbb\" colours"
    spread = body.get("spread", False)
    if spread in (None, ""):
        spread = False
    if not isinstance(spread, bool):
        return None, "spread must be true or false"
    fade_raw = body.get("step_fade_ms", 0)
    if isinstance(fade_raw, bool):
        return None, "step_fade_ms must be a number"
    try:
        fade = int(fade_raw or 0)
    except (TypeError, ValueError):
        return None, "step_fade_ms must be a number"
    return {"step_on": step_on, "colors": colors, "spread": spread,
            "step_fade_ms": max(0, min(MAX_STEP_FADE_MS, fade))}, None


def step_colors(colors) -> list:
    """A parsed ``colors`` setting as a list of (r, g, b)."""
    names = COLOR_SETS[colors] if isinstance(colors, str) else colors
    return [parse_hex_color(c) for c in names]


def beat_steps_crossed(prev_pos, pos, every: int = 1) -> bool:
    """Whether the beat clock moved past a step boundary (every *every*
    beats) between two frames. Jumps of half a step or more, and moves
    backwards, are a re-sync, not a step."""
    if prev_pos is None or pos is None:
        return False
    if not 0 < pos - prev_pos < 0.5 * every:
        return False
    return math.floor(pos / every) > math.floor(prev_pos / every)


def steps_frame(plan: list, colors: list, step: int, spread: bool,
                prev_step: int | None = None, mix: float = 1.0) -> list:
    """Channel values for colour step *step*: each RGB fixture shows
    ``colors[step]`` (``colors[step + its place]`` with *spread*), faded from
    *prev_step*'s colour by *mix* (0–1). The dimmer opens fully; fixtures
    without RGB are left alone."""
    n = len(colors)
    out = {}
    i = 0
    for fx in plan:
        if not fx["rgb"]:
            continue
        offset = i if spread else 0
        i += 1
        new = colors[(step + offset) % n]
        old = colors[(prev_step + offset) % n] if prev_step is not None and mix < 1 else new
        m = max(0.0, min(1.0, mix))
        for ch, a, b in zip(fx["rgb"], old, new, strict=True):
            out[ch] = int(round(a + (b - a) * m))
        if fx["dimmer"] is not None:
            out[fx["dimmer"]] = 255
    return sorted(out.items())


# ---------------------------------------------------------------------------
# Colour from the sound: warm for bass-heavy music, cool for bright music
# ---------------------------------------------------------------------------
#
# The tone is the spectral centroid (the "centre of mass" of the spectrum)
# on a log scale from TONE_LOW_HZ (0, all bass) to TONE_HIGH_HZ (1, all
# treble), smoothed over a few seconds so the colour drifts with the song
# instead of with each drum hit.

TONE_LOW_HZ = 150.0
TONE_HIGH_HZ = 4000.0
TONE_SMOOTH_S = 3.0
TONE_GRADIENT = (            # tone → colour, warm to cool
    (0.0, (255, 0, 40)),     # Stops measured on real songs: most sit
    (0.2, (255, 70, 0)),     # between 0.1 and 0.6, around 0.3.
    (0.35, (255, 160, 40)),
    (0.5, (110, 190, 255)),
    (0.7, (40, 60, 255)),
    (1.0, (90, 0, 255)),
)


def spectral_centroid(power, freqs) -> float | None:
    """Power-weighted mean frequency of one spectrum; None when silent."""
    total = float(sum(power))
    if total <= 0:
        return None
    return float(sum(p * f for p, f in zip(power, freqs, strict=True))) / total


def tone_from_centroid(hz: float) -> float:
    """0 (bass) to 1 (treble), on a log scale between TONE_LOW_HZ and TONE_HIGH_HZ."""
    if hz <= TONE_LOW_HZ:
        return 0.0
    if hz >= TONE_HIGH_HZ:
        return 1.0
    return math.log(hz / TONE_LOW_HZ) / math.log(TONE_HIGH_HZ / TONE_LOW_HZ)


class ToneTracker:
    """Smooth the tone over about TONE_SMOOTH_S. Silence (None) holds the
    last tone, so the colour doesn't jump to bass between songs."""

    def __init__(self, hop_s: float, smooth_s: float = TONE_SMOOTH_S, start: float = 0.5):
        self.alpha = 1.0 - math.exp(-hop_s / smooth_s) if smooth_s > 0 else 1.0
        self.tone = start

    def update(self, tone: float | None) -> float:
        if tone is not None:
            self.tone += (max(0.0, min(1.0, tone)) - self.tone) * self.alpha
        return self.tone


def tone_color(tone: float, warmth: float = 0.0) -> tuple[int, int, int]:
    """The gradient's colour at *tone*, shifted by *warmth* (-0.5 cooler to
    +0.5 warmer) so a room that only ever plays bass-heavy music still uses
    the whole range."""
    t = max(0.0, min(1.0, tone - warmth))
    for (t0, c0), (t1, c1) in zip(TONE_GRADIENT, TONE_GRADIENT[1:], strict=False):
        if t <= t1:
            m = (t - t0) / (t1 - t0)
            return tuple(int(round(a + (b - a) * m)) for a, b in zip(c0, c1, strict=True))
    return TONE_GRADIENT[-1][1]


def parse_tone(body: dict):
    """``warmth``: -0.5 (cooler) to 0.5 (warmer), default 0."""
    raw = body.get("warmth", 0)
    if raw in (None, ""):
        raw = 0
    value, err = _number(raw, "warmth")
    if err:
        return None, err
    return {"warmth": round(max(-0.5, min(0.5, value)), 2)}, None


def tone_frame(plan: list, tone: float, warmth: float = 0.0, step: int = 4) -> list:
    """Channel values for colour from the sound: RGB fixtures take the
    tone's colour with the dimmer open; fixtures without RGB are left alone."""
    color = tone_color(tone, warmth)
    out = {}
    for fx in plan:
        if not fx["rgb"]:
            continue
        for ch, v in zip(fx["rgb"], color, strict=True):
            out[ch] = quantize(v, step)
        if fx["dimmer"] is not None:
            out[fx["dimmer"]] = 255
    return sorted(out.items())


# ---------------------------------------------------------------------------
# When the music stops
# ---------------------------------------------------------------------------
#
# After ``after_s`` of quiet (nothing past the noise gate) the effect's lights
# fade over ``fade_ms`` to a look: "base" (the look underneath the effect),
# "dark", or a scene by name or ID. Sound for MUSIC_BACK_S brings the effect
# back over RETURN_FADE_MS, quickly, so the first beat of the next song lands.

QUIET_LOOKS = ("base", "dark")
DEFAULT_QUIET_AFTER_S = 4.0
MIN_QUIET_AFTER_S, MAX_QUIET_AFTER_S = 1.0, 60.0
DEFAULT_QUIET_FADE_MS = 1500
MAX_QUIET_FADE_MS = 10000
MUSIC_BACK_S = 0.25
RETURN_FADE_MS = 250


def _number(raw, name: str):
    if isinstance(raw, bool):
        return None, f"{name} must be a number"
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None, f"{name} must be a number"
    if not math.isfinite(value):
        return None, f"{name} must be a number"
    return value, None


def parse_quiet(raw):
    """Validate the ``quiet`` setting. Returns (settings or None, error).

    ``{"look": "base" | "dark" | <scene name or ID>, "after_s": 4,
    "fade_ms": 1500}``; null, false or {} means none (the effect carries on
    in silence, as before). after_s is clamped to 1–60, fade_ms to 0–10000.
    """
    if raw in (None, False, {}, ""):
        return None, None
    if not isinstance(raw, dict):
        return None, 'quiet must be an object like {"look": "base", "after_s": 4}'
    look = raw.get("look", "base")
    if isinstance(look, bool) or not isinstance(look, (str, int)) or (isinstance(look, str) and not look.strip()):
        return None, 'quiet.look must be "base", "dark" or a scene name or ID'
    if isinstance(look, str):
        look = look.strip()
        if look.lower() in QUIET_LOOKS:
            look = look.lower()
    after_s, err = _number(raw.get("after_s", DEFAULT_QUIET_AFTER_S), "quiet.after_s")
    if err:
        return None, err
    fade_ms, err = _number(raw.get("fade_ms", DEFAULT_QUIET_FADE_MS), "quiet.fade_ms")
    if err:
        return None, err
    return {"look": look,
            "after_s": round(max(MIN_QUIET_AFTER_S, min(MAX_QUIET_AFTER_S, after_s)), 2),
            "fade_ms": int(max(0, min(MAX_QUIET_FADE_MS, fade_ms)))}, None


class QuietWatch:
    """How far to fade towards the quiet look, from whether there's sound.

    Pure and single-threaded: the effect loop calls update() every frame with
    the engine's gate reading and its clock. Returns 0 (the effect) to 1
    (the quiet look).
    """

    def __init__(self, after_s: float, fade_ms: int):
        self.after_s = after_s
        self.fade_s = fade_ms / 1000.0
        self.idle = False
        self.mix = 0.0
        self._quiet_since = None
        self._sound_since = None
        self._last = None

    def update(self, sound: bool, now: float) -> float:
        if sound:
            self._quiet_since = None
            if self._sound_since is None:
                self._sound_since = now
            if self.idle and now - self._sound_since >= MUSIC_BACK_S:
                self.idle = False
        else:
            self._sound_since = None
            if self._quiet_since is None:
                self._quiet_since = now
            if not self.idle and now - self._quiet_since >= self.after_s:
                self.idle = True
        dt = 0.0 if self._last is None else max(0.0, now - self._last)
        self._last = now
        target = 1.0 if self.idle else 0.0
        fade = self.fade_s if self.idle else RETURN_FADE_MS / 1000.0
        if fade <= 0:
            self.mix = target
        elif self.mix < target:
            self.mix = min(target, self.mix + dt / fade)
        elif self.mix > target:
            self.mix = max(target, self.mix - dt / fade)
        return self.mix


def blend_frame(frame: list, idle: dict, mix: float) -> list:
    """*frame* faded by *mix* (0–1) towards the *idle* values. Channels
    *idle* doesn't name keep the frame's value."""
    if mix <= 0:
        return frame
    mix = min(1.0, mix)
    return [(ch, int(round(v + (idle.get(ch, v) - v) * mix))) for ch, v in frame]


def quiet_values(look, channels, base: dict, scene_values: dict | None = None) -> dict:
    """The quiet look for *channels*: the base under the effect, all 0, or
    a scene's values (base where the scene doesn't set a channel)."""
    if look == "dark":
        return dict.fromkeys(channels, 0)
    if look == "base" or scene_values is None:
        return base
    return {ch: int(scene_values.get(ch, base.get(ch, 0))) for ch in channels}


def parse_vibrate(body: dict):
    """Validate the flash effect's decay style. Returns (extra settings, error).

    ``decay_style`` is "smooth" (the default: no extra settings, so existing
    cues are unchanged) or "vibrate", which adds ``vibrate_hz`` (clamped to
    MIN..MAX_VIBRATE_HZ) and ``strobe`` (bool).
    """
    style = body.get("decay_style")
    if style in (None, ""):
        style = "smooth"
    if style not in DECAY_STYLES:
        return None, f"decay_style must be one of: {', '.join(DECAY_STYLES)}"
    hz_raw = body.get("vibrate_hz")
    if hz_raw in (None, ""):
        hz = DEFAULT_VIBRATE_HZ
    else:
        if isinstance(hz_raw, bool):
            return None, "vibrate_hz must be a number"
        try:
            hz = float(hz_raw)
        except (TypeError, ValueError):
            return None, "vibrate_hz must be a number"
        if not math.isfinite(hz):
            return None, "vibrate_hz must be a number"
    strobe = body.get("strobe", False)
    if strobe in (None, ""):
        strobe = False
    if not isinstance(strobe, bool):
        return None, "strobe must be true or false"
    if style == "smooth":
        return {}, None
    hz = max(MIN_VIBRATE_HZ, min(MAX_VIBRATE_HZ, hz))
    return {"decay_style": "vibrate", "vibrate_hz": round(hz, 2), "strobe": strobe}, None


def parse_bands(raw):
    """Validate a spectrum ``bands`` mapping. Returns (mapping or None, error)."""
    if raw in (None, {}, ""):
        return None, None
    if not isinstance(raw, dict):
        return None, "bands must be an object like {\"low\": [\"left\"], \"high\": [3, 4]}"
    unknown = sorted(set(raw) - set(BANDS))
    if unknown:
        return None, f"bands keys must be {', '.join(BANDS)}; got {', '.join(unknown)}"
    clean = {}
    for band, targets in raw.items():
        if not isinstance(targets, list) or not all(
            isinstance(x, str) or (isinstance(x, int) and not isinstance(x, bool)) for x in targets
        ):
            return None, f"bands.{band} must be a list of group names or fixture IDs"
        if targets:
            clean[band] = list(targets)
    return (clean or None), None


def describe(settings: dict | None) -> str:
    """Short words for a cue row: "flash on kick", "spectrum", "amplitude"."""
    if not settings:
        return ""
    effect = settings.get("effect") or "flash"
    words = settings.get("label") or effect
    if effect == "flash":
        react_to = settings.get("react_to") or "any"
        if settings.get("timing") == "beat":
            words += " on the beat"
        else:
            words += " on every hit" if react_to == "any" else f" on {react_to}"
        if settings.get("decay_style") == "vibrate":
            words += ", vibrate" + (" + strobe" if settings.get("strobe") else "")
    if effect == "tone":
        words = "colour from the sound"
    if effect == "steps":
        on = settings.get("step_on") or "beat"
        colors = settings.get("colors") or DEFAULT_COLOR_SET
        words = ("colour steps" + (f" ({colors})" if isinstance(colors, str) else "")
                 + {"beat": " on the beat", "bar": " every bar", "phrase": " every phrase",
                    "hit": " on every hit"}.get(on, f" on {on}"))
        if settings.get("spread"):
            words += ", across the lights"
    if settings.get("groups"):
        words += f" ({', '.join(settings['groups'])})"
    quiet = settings.get("quiet")
    if quiet:
        look = quiet["look"]
        words += ", " + {"base": "rests when quiet", "dark": "dark when quiet"}.get(look, f"{look} when quiet")
    return words


# ---------------------------------------------------------------------------
# Loudness
# ---------------------------------------------------------------------------

class LevelTracker:
    """Turn raw RMS into a steady 0–1 loudness with automatic gain.

    The level rises quickly (``attack``) and falls slowly (``release``) so
    colour doesn't flicker on every sample. The reference peak follows the
    loudest recent signal and sinks slowly (``peak_decay`` per update), so a
    quiet room and a loud party both use the whole range. Anything under the
    noise gate reads as 0.
    """

    def __init__(self, attack=0.5, release=0.05, peak_decay=0.999, min_peak=0.01):
        self.attack = attack
        self.release = release
        self.peak_decay = peak_decay
        self.min_peak = min_peak
        self.smoothed = 0.0
        self.peak = min_peak
        self.level = 0.0

    def update(self, rms: float, gate: float = 0.0) -> float:
        rms = max(0.0, float(rms))
        signal = rms if rms >= gate else 0.0
        coeff = self.attack if signal > self.smoothed else self.release
        self.smoothed += (signal - self.smoothed) * coeff
        self.peak = max(self.min_peak, max(self.peak * self.peak_decay, self.smoothed))
        floor = max(0.0, gate)
        span = self.peak - floor
        self.level = 0.0 if span <= 0 else max(0.0, min(1.0, (self.smoothed - floor) / span))
        return self.level


# ---------------------------------------------------------------------------
# Effect curves
# ---------------------------------------------------------------------------

def beat_flash_start(prev_pos: float | None, pos: float | None, period_s: float,
                     now_ms: float) -> float | None:
    """When a flash on the beat starts, in ms on *now_ms*'s clock, or None.

    *prev_pos* and *pos* are the beat clock's position a frame ago and now.
    A flash is due when they straddle a whole beat; it is timed from that
    beat (up to a frame ago), so it lands on the beat, not on the frame. A
    jump of half a beat or more (the clock re-synced) or backwards fires
    nothing."""
    if prev_pos is None or pos is None or period_s <= 0:
        return None
    if not 0 < pos - prev_pos < 0.5:
        return None
    k = math.floor(pos)
    if k <= math.floor(prev_pos):
        return None
    return now_ms - (pos - k) * period_s * 1000.0


def flash_envelope(elapsed_ms: float, decay_ms: float) -> float:
    """Flash strength 1.0 at the hit, easing to 0.0 at *decay_ms*.

    Quadratic ease-out: it drops fast at first, so consecutive hits read as
    separate pulses, then settles gently into the look underneath.
    """
    if elapsed_ms < 0 or decay_ms <= 0 or elapsed_ms >= decay_ms:
        return 0.0
    t = elapsed_ms / decay_ms
    return (1.0 - t) ** 2


def vibrate_shape(strength: float) -> tuple[float, float]:
    """(length, depth) of a vibrate decay for a hit of *strength* (0–1).

    *length* scales ``decay_ms``: a soft hit vibrates for half of it, a full
    one for all of it. *depth* is how far a jitter dips below the envelope:
    35% for a soft hit, 85% for a full one.
    """
    s = max(0.0, min(1.0, float(strength)))
    return 0.5 + 0.5 * s, 0.35 + 0.5 * s


def _frame_noise(seed: int, frame: int) -> float:
    """Deterministic 0–1 noise for *frame* of hit *seed* (an integer hash)."""
    x = (int(seed) * 0x9E3779B1 + int(frame) * 0x85EBCA77) & 0xFFFFFFFF
    x ^= x >> 15
    x = (x * 0x2C1B3C6D) & 0xFFFFFFFF
    x ^= x >> 12
    x = (x * 0x297A2D39) & 0xFFFFFFFF
    x ^= x >> 15
    return x / 0xFFFFFFFF


def vibrate_envelope(elapsed_ms: float, decay_ms: float, strength: float = 1.0,
                     hz: float = DEFAULT_VIBRATE_HZ, seed: int = 0) -> float:
    """Flash strength (0–1) for the "vibrate" decay style.

    The smooth ``flash_envelope`` over a length that grows with *strength*
    (see ``vibrate_shape``), with a fast jitter cut into it: at *hz* (capped
    at MAX_VIBRATE_HZ, below the ~16.5 Hz the ~33 fps render can show) the
    brightness dips by up to *depth* of the envelope. Each dip's depth is
    varied per frame by noise keyed on *seed*, so it reads as a shimmer
    rather than a clean wave. The dips are a share of the envelope, so the
    jitter shrinks as it fades and lands on the look underneath without a
    step. Never above ``flash_envelope(elapsed_ms, decay_ms)``; 0 from
    ``decay_ms`` on.
    """
    length, depth = vibrate_shape(strength)
    env = flash_envelope(elapsed_ms, decay_ms * length)
    if env <= 0.0:
        return 0.0
    hz = max(MIN_VIBRATE_HZ, min(MAX_VIBRATE_HZ, float(hz)))
    # 0 at the hit (so it lands on full), 1 at the bottom of each dip.
    dip = 0.5 - 0.5 * math.cos(2.0 * math.pi * hz * elapsed_ms / 1000.0)
    frame = int(elapsed_ms * RENDER_FPS / 1000.0)
    wobble = 0.6 + 0.4 * _frame_noise(seed, frame)
    return env * (1.0 - depth * dip * wobble)


def vibrate_strobe_on(elapsed_ms: float, decay_ms: float, strength: float = 1.0) -> bool:
    """Whether a strobe-channel fixture strobes at *elapsed_ms* into a vibrate.

    It strobes through the first 40% of the decay (longer for a harder hit),
    then hands over to the dimmer jitter for the tail.
    """
    length, _ = vibrate_shape(strength)
    return 0.0 <= elapsed_ms < 0.4 * decay_ms * length


def mix(base: int, peak: int, amount: float) -> int:
    """Blend from *base* toward *peak* by *amount* (0–1)."""
    amount = max(0.0, min(1.0, amount))
    return int(round(base + (peak - base) * amount))


def amplitude_color(level: float) -> tuple[int, int, int]:
    """Colour for a loudness 0–1: deep blue, violet, red, then amber.

    Brightness rises with level too, from about a quarter to full, so a quiet
    room glows rather than going dark.
    """
    level = max(0.0, min(1.0, level))
    # Hue walks backwards round the wheel from blue (240°) through magenta
    # and red to amber (35° = 395° - 360°).
    hue = (240.0 + 155.0 * level) % 360.0
    value = 0.25 + 0.75 * level
    r, g, b = colorsys.hsv_to_rgb(hue / 360.0, 1.0, value)
    return int(round(r * 255)), int(round(g * 255)), int(round(b * 255))


def quantize(value: int, step: int = 4) -> int:
    """Round a 0–255 value to *step* so small wobbles don't flood DMX writes.

    0 and 255 are kept exact.
    """
    value = max(0, min(255, int(value)))
    if value in (0, 255) or step <= 1:
        return value
    return max(0, min(255, int(step * math.floor(value / step + 0.5))))


# ---------------------------------------------------------------------------
# Fixture plan and frames
# ---------------------------------------------------------------------------

def plan_fixture(roles: dict, absolute) -> dict:
    """Absolute DMX channels an effect writes for one fixture.

    *roles* is the fixture's role map (``_fixture_roles``); *absolute(offset)*
    turns a 0-based offset into an absolute channel. Returns
    ``{"brightness": [...], "dimmer": ch | None, "rgb": (r, g, b) | None}``.
    """
    def one(role):
        off = roles.get(role)
        return absolute(off) if isinstance(off, int) else None

    rgb = tuple(one(r) for r in ("red", "green", "blue"))
    return {
        "brightness": [absolute(o) for o in roles.get("brightness", []) if isinstance(o, int)],
        "dimmer": one("dimmer"),
        "rgb": rgb if all(c is not None for c in rgb) else None,
        "strobe": one("strobe"),
    }


def flash_frame(plan: list, base: dict, strength: float) -> list:
    """Channel values for the flash effect at *strength* (0–1).

    Each brightness channel moves from its *base* value (the look before the
    flash) toward full.
    """
    out = {}
    for fx in plan:
        for ch in fx["brightness"]:
            out[ch] = mix(int(base.get(ch, 0)), 255, strength)
    return sorted(out.items())


def vibrate_frame(plan: list, base: dict, strength: float, smooth: float,
                  strobe_value: int | None = None) -> list:
    """Channel values for the vibrate decay.

    *strength* is ``vibrate_envelope`` (the jittered level), *smooth* the
    plain envelope under it. With *strobe_value* (a strobe-channel DMX
    level, during the strobe part of the decay), fixtures that have a
    strobe channel strobe at it and hold their brightness on the smooth
    envelope, leaving the flicker to the fixture; the rest jitter. Strobe
    channels outside that part go back to their *base* value. Plans only
    carry a strobe channel when the setting asked for one.
    """
    out = {}
    for fx in plan:
        strobe_ch = fx.get("strobe")
        strobing = strobe_ch is not None and strobe_value is not None
        level = smooth if strobing else strength
        for ch in fx["brightness"]:
            out[ch] = mix(int(base.get(ch, 0)), 255, level)
        if strobe_ch is not None:
            out[strobe_ch] = strobe_value if strobing else int(base.get(strobe_ch, 0))
    return sorted(out.items())


def amplitude_frame(plan: list, level: float, step: int = 4) -> list:
    """Channel values for the amplitude effect at loudness *level*.

    RGB fixtures take the colour and open their dimmer fully; fixtures
    without RGB (warm/cool whites) take the level on their brightness
    channels.
    """
    r, g, b = amplitude_color(level)
    bright = quantize(int(round((0.25 + 0.75 * max(0.0, min(1.0, level))) * 255)), step)
    out = {}
    for fx in plan:
        if fx["rgb"]:
            for ch, v in zip(fx["rgb"], (r, g, b), strict=True):
                out[ch] = quantize(v, step)
            if fx["dimmer"] is not None:
                out[fx["dimmer"]] = 255
        else:
            for ch in fx["brightness"]:
                out[ch] = bright
    return sorted(out.items())


def changed_values(frame: list, last_sent: dict) -> list:
    """The entries of *frame* whose value differs from what was last sent."""
    return [(ch, v) for ch, v in frame if last_sent.get(ch) != v]


# ---------------------------------------------------------------------------
# Spectrum: bands to fixtures
# ---------------------------------------------------------------------------

BAND_COLOURS = {"low": (255, 24, 0), "mid": (255, 150, 0), "high": (40, 140, 255)}
SPECTRUM_FLOOR = 0.08   # a silent band glows faintly instead of going dark


def assign_bands(fixture_ids: list, positions: dict | None = None) -> dict:
    """Split fixtures into low / mid / high: ``{fixture_id: band}``.

    With a Stage position (``{"x": metres}``) for every fixture, they are
    ordered left to right, so bass sits on the left like a spectrum
    analyser; otherwise they keep the given order. Thirds, except that two
    fixtures take low and high and one takes low.
    """
    ids = list(fixture_ids)
    positions = positions or {}

    def x_of(fid):
        pos = positions.get(str(fid)) or positions.get(fid)
        return pos.get("x") if isinstance(pos, dict) else None

    if ids and all(isinstance(x_of(f), (int, float)) for f in ids):
        ids.sort(key=lambda f: (x_of(f), str(f)))
    n = len(ids)
    if n == 2:
        return {ids[0]: "low", ids[1]: "high"}
    return {fid: BANDS[min(2, i * 3 // n)] for i, fid in enumerate(ids)}


def spectrum_frame(plan: list, levels: dict, step: int = 4) -> list:
    """Channel values for the spectrum effect.

    Each plan entry carries ``band``; *levels* maps band → 0–1. RGB fixtures
    show the band's colour at that level with the dimmer open; others take
    the level on their brightness channels.
    """
    out = {}
    for fx in plan:
        band = fx.get("band")
        if band not in BAND_COLOURS:
            continue
        level = max(0.0, min(1.0, float(levels.get(band, 0.0))))
        value = SPECTRUM_FLOOR + (1.0 - SPECTRUM_FLOOR) * level
        if fx["rgb"]:
            for ch, c in zip(fx["rgb"], BAND_COLOURS[band], strict=True):
                out[ch] = quantize(int(round(c * value)), step)
            if fx["dimmer"] is not None:
                out[fx["dimmer"]] = 255
        else:
            for ch in fx["brightness"]:
                out[ch] = quantize(int(round(value * 255)), step)
    return sorted(out.items())
