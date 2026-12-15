"""Cue stacks (#140): numbered cues fired by hand with GO, each with a fade.

Pure helpers only (validation, ordering, navigation, fade maths), so the
rules are unit-testable without Flask, QLC+ or a clock. app.py owns storage,
looks (scene → channel values) and the fade runner on the QLC+ loop.

A cue:
    {
      "id": "a1b2c3d4",            # stable across renumbering
      "number": 2.5,               # ordering key, > 0, unique in the stack
      "label": "Sunset wash",
      "note": "on the line 'goodnight'",
      "look": {"scene_id": "16"}   # a scene, resolved at GO time
           or {"palettes": ["3", "7"]}           # palettes (#145), layered, read at GO time
           or {"values": {"1": 255, "2": 40}}    # a recorded look (absolute channels)
           or {"cue_list": "12"},                # a whole timeline, run from the top on GO
                                                 # (its own timing, effects and song); no
                                                 # fade or delay, and follow_ms counts from
                                                 # the end of the timeline
      "fade_ms": 3000,             # channels going up (and down, unless fade_out_ms)
      "fade_out_ms": None,         # channels going down, if different
      "delay_ms": 0,               # wait after GO before the fade starts
      "follow_ms": None,           # auto-GO the next cue this long after the fade ends
      "effects_start": ["Front wave"],   # optional (#146): effects to start on GO
      "effects_stop": "all",             # optional: effects to stop on GO ("all" or names)
      "audio_react": {"effect": "flash", "react_to": "kick",   # optional: start audio-
                      "decay_ms": 150, "groups": ["Pars"]},    # reactive lighting on GO
      "audio_react_stop": True,          # optional: stop audio react on GO
      "ext": {"hello": {"name": "Sam"}},  # optional: installed extensions' own data,
                                          # keyed by extension name (parse_ext); kept
                                          # as sent and never read here
    }
"""
import json
import math
import uuid

import audio_react
from extensions import valid_name

MAX_TIME_MS = 60 * 60 * 1000       # an hour: longer is almost certainly a typo
MAX_CUES = 999
MAX_TEXT = 200                     # a cue's label and note
MAX_NAME = 80                      # a stack's name
MAX_DESCRIPTION = 1000             # a stack's description
MAX_EXT_BYTES = 4096               # a cue's whole "ext", as compact JSON
MAX_EXT_DEPTH = 6                  # objects and lists inside each other, "ext" itself included


def text_error(body: dict) -> str | None:
    """A stack's name or description that's too long, refused rather than cut."""
    if len(str(body.get("name") or "").strip()) > MAX_NAME:
        return f"name is longer than {MAX_NAME} characters"
    if len(str(body.get("description") or "").strip()) > MAX_DESCRIPTION:
        return f"description is longer than {MAX_DESCRIPTION} characters"
    return None


def new_cue_id() -> str:
    return uuid.uuid4().hex[:8]


def parse_cue_number(value) -> float | None:
    """A cue number: a positive number with at most three decimals."""
    if isinstance(value, bool):
        return None
    try:
        num = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if not (num > 0) or num != num or num > 100000:
        return None
    rounded = round(num, 3)
    return int(rounded) if rounded == int(rounded) else rounded


def format_cue_number(number) -> str:
    """2.0 → "2", 2.5 → "2.5"."""
    num = parse_cue_number(number)
    if num is None:
        return str(number)
    return str(num)


def _time_ms(value, parse_time_ms, *, allow_none=False):
    """(ms, ok). *parse_time_ms* is app._parse_time_ms (numbers are ms,
    strings like "3s" or "0:02" are parsed)."""
    if value is None or value == "":
        return (None, True) if allow_none else (0, True)
    ms = parse_time_ms(value)
    if ms is None or ms < 0 or ms > MAX_TIME_MS:
        return None, False
    return int(ms), True


def _ext_value_error(value, depth: int) -> str | None:
    """Why *value*, *depth* objects and lists down, can't be in a cue's ext.
    Stops at the depth limit, so it never recurses far."""
    if isinstance(value, float) and not math.isfinite(value):
        return "ext numbers must be finite"
    if not isinstance(value, (dict, list)):
        return None
    if depth > MAX_EXT_DEPTH:
        return f"ext is nested more than {MAX_EXT_DEPTH} deep"
    for child in (value.values() if isinstance(value, dict) else value):
        err = _ext_value_error(child, depth + 1)
        if err:
            return err
    return None


def parse_ext(value) -> tuple[dict | None, str | None]:
    """A cue's "ext": {extension name: that extension's data}. Returns (ext,
    None) with {} for none, or (None, error). The values are kept as they
    are; only their size and shape are checked."""
    if value is None:
        return {}, None
    if not isinstance(value, dict):
        return None, "ext must be an object keyed by extension name"
    for name in value:
        if not valid_name(name):
            return None, f"ext key {str(name)[:40]!r} isn't an extension name (a-z, 0-9, - and _)"
    err = _ext_value_error(value, 1)
    if err:
        return None, err
    try:
        size = len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    except (TypeError, ValueError):         # ValueError covers a lone surrogate
        return None, "ext must be plain JSON with valid text"
    if size > MAX_EXT_BYTES:
        return None, f"ext is larger than {MAX_EXT_BYTES} bytes"
    return value, None


def keep_ext(cues: list, raw_cues: list, stored: list) -> None:
    """For a save that replaces a stack's cues: a cue sent without an "ext"
    key keeps the stored one, so a client that doesn't know about extensions
    (an agent, a script) can't drop their data by leaving it out. Sending
    "ext" (even {} or null) replaces it.

    A cue is matched by id. One sent without an id it had takes the data of a
    stored cue only when number, label and look are all the same and no other
    cue in the request claims that id. *cues* are the normalized cues (changed
    in place), *raw_cues* what was sent, *stored* the cues as saved."""
    said = {parse_cue_number(r.get("number")) for r in raw_cues if isinstance(r, dict) and "ext" in r}
    claimed = {str(r.get("id") or "").strip() for r in raw_cues if isinstance(r, dict)}
    with_ext = [c for c in stored or [] if isinstance(c, dict) and c.get("ext")]
    by_id = {c.get("id"): c for c in with_ext}
    for cue in cues:
        if cue["number"] in said:
            continue
        old = by_id.get(cue["id"])
        if old is None:
            old = next((c for c in with_ext if c.get("id") not in claimed
                        and all(c.get(k) == cue[k] for k in ("number", "label", "look"))), None)
        if old is not None:
            cue["ext"] = old["ext"]


def normalize_cue(raw, parse_time_ms) -> tuple[dict | None, str | None]:
    """Validate one cue from the API. Returns (cue, None) or (None, error)."""
    if not isinstance(raw, dict):
        return None, "each cue must be an object"
    number = parse_cue_number(raw.get("number"))
    if number is None:
        return None, "number must be a positive number (1, 2, 2.5…)"

    look = raw.get("look")
    if not isinstance(look, dict):
        # Shorthand: {"scene": "Sunset"}, {"scene_id": "16"}, {"palette": "Warm wash"}
        # or {"cue_list": "SW Review 1"} (also "timeline").
        scene = raw.get("scene_id", raw.get("scene"))
        palette = raw.get("palettes", raw.get("palette"))
        timeline = raw.get("cue_list", raw.get("timeline"))
        if timeline not in (None, ""):
            look = {"cue_list": timeline}
        elif scene not in (None, ""):
            look = {"scene_id": scene}
        elif palette not in (None, "", []):
            look = {"palettes": palette if isinstance(palette, list) else [palette]}
        else:
            look = None
    if not isinstance(look, dict):
        return None, ("look is required: {\"scene_id\": …}, {\"palettes\": [names]}, "
                      "{\"values\": {channel: level}} or {\"cue_list\": timeline}")
    if "cue_list" in look or "timeline" in look:
        ref = look.get("cue_list", look.get("timeline"))
        if ref in (None, "") or isinstance(ref, (bool, dict, list)):
            return None, "look.cue_list must name a timeline"
        look = {"cue_list": str(ref).strip()[:MAX_TEXT]}
    elif "palettes" in look or "palette" in look:
        refs = look.get("palettes", look.get("palette"))
        refs = refs if isinstance(refs, list) else [refs]
        clean_refs = [str(r).strip()[:MAX_TEXT] for r in refs
                      if r not in (None, "") and not isinstance(r, (bool, dict, list))]
        if not clean_refs:
            return None, "look.palettes must name at least one palette"
        look = {"palettes": clean_refs[:8]}
    elif "values" in look:
        values = look.get("values")
        if not isinstance(values, dict) or not values:
            return None, "look.values must be a non-empty object of channel: level"
        clean = {}
        for ch, val in values.items():
            try:
                ch_i, val_i = int(ch), int(val)
            except (TypeError, ValueError):
                return None, "look.values channels and levels must be numbers"
            if not 1 <= ch_i <= 32768 or isinstance(val, bool):
                return None, f"look.values channel {ch} is out of range"
            clean[str(ch_i)] = max(0, min(255, val_i))
        look = {"values": clean}
    else:
        scene_id = look.get("scene_id", look.get("scene"))
        if scene_id in (None, "") or isinstance(scene_id, (bool, dict, list)):
            return None, "look.scene_id is required"
        look = {"scene_id": str(scene_id).strip()}

    times = {}
    for key, alias, allow_none in (
        ("fade_ms", "fade", False),
        ("fade_out_ms", "fade_out", True),
        ("delay_ms", "delay", False),
        ("follow_ms", "follow", True),
    ):
        value = raw.get(key, raw.get(alias))
        ms, ok = _time_ms(value, parse_time_ms, allow_none=allow_none)
        if not ok:
            return None, f"{key} must be a time from 0 to 1 hour (ms, or like \"3s\")"
        times[key] = ms
    if "cue_list" in look:
        # The timeline brings its own fades and timing.
        times.update(fade_ms=0, fade_out_ms=None, delay_ms=0)

    fx = {}
    for key in ("effects_start", "effects_stop"):
        val = raw.get(key)
        if val in (None, "", []):
            continue
        if key == "effects_stop" and val == "all":
            fx[key] = "all"
            continue
        refs = val if isinstance(val, list) else [val]
        refs = [str(r).strip()[:MAX_TEXT] for r in refs
                if r not in (None, "") and not isinstance(r, (bool, dict, list))]
        if refs:
            fx[key] = refs[:8]

    for key in ("label", "note"):
        if len(str(raw.get(key) or "").strip()) > MAX_TEXT:
            return None, f"{key} is longer than {MAX_TEXT} characters"
    react = raw.get("audio_react")
    if react not in (None, "", {}, False):
        settings, err = audio_react.parse_settings(react, require_effect=True)
        if err:
            return None, f"audio_react: {err}"
        fx["audio_react"] = {k: v for k, v in settings.items() if v is not None}
    if raw.get("audio_react_stop") not in (None, False, "", 0):
        if raw["audio_react_stop"] is not True:
            return None, "audio_react_stop must be true or false"
        fx["audio_react_stop"] = True
    ext, err = parse_ext(raw.get("ext"))
    if err:
        return None, err
    if ext:
        fx["ext"] = ext

    cue_id = str(raw.get("id") or "").strip()[:32] or new_cue_id()
    return {
        "id": cue_id,
        "number": number,
        "label": str(raw.get("label") or "").strip()[:MAX_TEXT],
        "note": str(raw.get("note") or "").strip()[:MAX_TEXT],
        "look": look,
        **times,
        **fx,
    }, None


def normalize_cues(raw_cues, parse_time_ms) -> tuple[list, list]:
    """Validate a whole cue array. Returns (cues sorted by number, errors);
    errors are {"index", "error"} against the input order."""
    if not isinstance(raw_cues, list):
        return [], [{"index": None, "error": "cues must be an array"}]
    if len(raw_cues) > MAX_CUES:
        return [], [{"index": None, "error": f"at most {MAX_CUES} cues"}]
    cues, errors, numbers, ids = [], [], {}, set()
    for i, raw in enumerate(raw_cues):
        cue, err = normalize_cue(raw, parse_time_ms)
        if err:
            errors.append({"index": i, "error": err})
            continue
        if cue["number"] in numbers:
            errors.append({"index": i, "error": f"cue {format_cue_number(cue['number'])} is used twice"})
            continue
        if cue["id"] in ids:
            cue["id"] = new_cue_id()
        numbers[cue["number"]] = i
        ids.add(cue["id"])
        cues.append(cue)
    cues.sort(key=lambda c: c["number"])
    return cues, errors


def next_number(cues: list) -> int | float:
    """The number for a cue added at the end: the next whole number."""
    if not cues:
        return 1
    return int(max(c["number"] for c in cues)) + 1


def find_cue_index(cues: list, ref) -> int | None:
    """Index of the cue whose id or number matches *ref*, else None."""
    if ref is None:
        return None
    ref_s = str(ref).strip()
    for i, cue in enumerate(cues):
        if cue["id"] == ref_s:
            return i
    number = parse_cue_number(ref)
    if number is not None:
        for i, cue in enumerate(cues):
            if cue["number"] == number:
                return i
    return None


def step_index(count: int, current: int | None, direction: str) -> int | None:
    """Where GO or Back lands. GO from nothing is the first cue; GO past the
    last cue and Back before the first return None (nothing to do)."""
    if count <= 0:
        return None
    if direction == "next":
        target = 0 if current is None else current + 1
    elif direction == "back":
        if current is None:
            return None
        target = current - 1
    else:
        raise ValueError(direction)
    return target if 0 <= target < count else None


# ---------------------------------------------------------------------------
# Fades
# ---------------------------------------------------------------------------

def channel_fade_ms(start: int, target: int, fade_ms: int, fade_out_ms: int | None) -> int:
    """How long one channel takes: the fade-out time when it goes down and
    one is set, else the fade time."""
    if target < start and fade_out_ms is not None:
        return fade_out_ms
    return fade_ms


def fade_length_ms(start: dict, target: dict, fade_ms: int, fade_out_ms: int | None) -> int:
    """The longest channel fade: when the whole cue is complete."""
    longest = 0
    for ch, goal in target.items():
        frm = start.get(ch, 0)
        if frm != goal:
            longest = max(longest, channel_fade_ms(frm, goal, fade_ms, fade_out_ms))
    return longest


def fade_frame(start: dict, target: dict, fade_ms: int, fade_out_ms: int | None, elapsed_ms: float) -> dict:
    """Every target channel's level *elapsed_ms* into the fade (linear)."""
    frame = {}
    for ch, goal in target.items():
        frm = start.get(ch, 0)
        length = channel_fade_ms(frm, goal, fade_ms, fade_out_ms)
        if length <= 0 or elapsed_ms >= length:
            frame[ch] = goal
        else:
            frame[ch] = int(round(frm + (goal - frm) * max(0.0, elapsed_ms) / length))
    return frame


def public_cue(cue: dict | None) -> dict | None:
    """A cue as the API shows it, with the number as display text too."""
    if cue is None:
        return None
    return {**cue, "number_text": format_cue_number(cue["number"])}


def _action_ref(params: dict, *keys):
    for key in keys:
        val = params.get(key)
        if val not in (None, "") and not isinstance(val, (bool, dict, list)):
            return str(val).strip()
    return None


def from_cue_list(cues: list, format_time, scene_fade=None) -> tuple[list, list]:
    """Turn a timed cue list's cues into cue stack cues, in time order.

    Returns (raw stack cues numbered 1, 2, 3…, notes on anything left out).
    The cues still go through normalize_cues. A scene or palette cue becomes
    a cue; its time becomes the note ("was at 0:16", after the cue's own note). Effect starts and stops
    and audio react at the same moment as a look cue ride along on that cue; anything else
    (chases, effects on their own, other actions) has no place in a stack and
    is listed in the notes. *scene_fade(ref)* gives a scene's own fade-in for
    scene cues that had no fade of their own, as a cue list would use.
    """
    out, notes = [], []
    last_at = None
    for cue in sorted(cues or [], key=lambda c: c.get("at_ms", 0)):
        at_ms = cue.get("at_ms", 0)
        when = format_time(at_ms)
        action = cue.get("action")
        params = cue.get("parameters") or {}
        fade = params.get("fade_ms")
        look = None
        if action == "activate_scene":
            ref = _action_ref(params, "scene", "name", "id")
            if ref:
                look = {"scene_id": ref}
                if fade in (None, "") and scene_fade is not None:
                    fade = scene_fade(ref)
        elif action == "apply_palette":
            ref = _action_ref(params, "palette", "name", "id")
            if ref:
                look = {"palettes": [ref]}
        if look is not None:
            if len(out) >= MAX_CUES:
                notes.append(f"{when}: left out, a stack holds at most {MAX_CUES} cues")
                continue
            if cue.get("groups"):
                notes.append(f"{when}: {ref} was limited to some groups; the cue now covers every fixture")
            out.append({
                "number": len(out) + 1,
                "label": ref[:MAX_TEXT],
                "note": (f"{cue['note']} · was at {when}" if cue.get("note") else f"was at {when}")[:MAX_TEXT],
                "look": look,
                "fade_ms": fade if isinstance(fade, int) and not isinstance(fade, bool) else 0,
            })
            last_at = at_ms
            continue
        if action in ("audio_react", "audio_react_stop") and out and last_at == at_ms:
            target = out[-1]
            if action == "audio_react_stop":
                target["audio_react_stop"] = True
                continue
            settings, err = audio_react.parse_settings(params, require_effect=True)
            if not err:
                if not settings["groups"] and cue.get("groups"):
                    settings["groups"] = [g for g in cue["groups"] if isinstance(g, str)] or None
                target["audio_react"] = {k: v for k, v in settings.items() if v is not None}
                continue
        if action in ("start_effect", "stop_effect") and out and last_at == at_ms:
            ref = _action_ref(params, "effect", "name", "id")
            target = out[-1]
            if action == "start_effect" and ref:
                target.setdefault("effects_start", []).append(ref)
                continue
            if action == "stop_effect":
                if ref in (None, "all"):
                    target["effects_stop"] = "all"
                elif target.get("effects_stop") != "all":
                    target.setdefault("effects_stop", []).append(ref)
                continue
        what = (action or "unknown").replace("_", " ")
        notes.append(f"{when}: {what} (a stack cue needs a scene or palette)")
    return out, notes


# ---------------------------------------------------------------------------
# Timeline cues: a stack cue that runs a whole timed cue list
# ---------------------------------------------------------------------------

def timeline_ref(cue: dict | None) -> str | None:
    """The timeline a cue runs (its id or name as stored), else None."""
    look = (cue or {}).get("look") or {}
    ref = look.get("cue_list") if isinstance(look, dict) else None
    return str(ref) if ref not in (None, "") else None


def timeline_length_ms(duration_ms, song_ms=None, fades_end_ms=None) -> int:
    """How long a timeline runs: to its last cue, the end of its song or the
    end of its last fade, whichever is later. The stack's follow counts from
    here, so a long fade at the end of the song plays out."""
    out = 0
    for value in (duration_ms, song_ms, fades_end_ms):
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            out = max(out, int(value))
    return out


def timeline_effects(cues: list) -> list:
    """Effect refs a timeline starts anywhere in it (lower-case, in order,
    once each): what to stop when the stack moves on from it."""
    out: list = []
    for cue in cues or []:
        if cue.get("action") != "start_effect":
            continue
        params = cue.get("parameters") or {}
        ref = _action_ref(params, "effect", "name", "id")
        if ref and ref.lower() not in out:
            out.append(ref.lower())
    return out


def timeline_uses_audio_react(cues: list) -> bool:
    """Whether a timeline starts audio-reactive lighting anywhere in it."""
    return any(c.get("action") == "audio_react" for c in cues or [])


def timeline_progress(pos_ms, length_ms: int, *, paused: bool, stopped: bool) -> dict:
    """What show mode shows of a timeline a stack cue started."""
    pos = max(0, int(pos_ms or 0))
    ended = bool(length_ms) and pos >= length_ms
    return {
        "elapsed_ms": min(pos, length_ms) if length_ms else pos,
        "duration_ms": length_ms,
        "paused": bool(paused) and not stopped and not ended,
        "ended": ended,
        "stopped": bool(stopped) and not ended,
        "running": not stopped and not ended,
    }
