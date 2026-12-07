"""Ask AI to change one timeline cue: the pure half.

The timeline editor sends a cue, the cues around it, what the song is doing
there and a request ("colder, and hit harder on the drop"). The agent picks
or creates a scene, palette, effect or chase and answers with one call to
``propose_cue``. app.py runs the provider loop and checks the result with the
same cue validation a save uses; nothing here touches Flask, disk or the rig.

This module builds the context the model sees, defines the ``propose_cue``
tool, turns a proposal into a cue, diffs it against the current cue, and
lists what the agent created on the way.
"""
from __future__ import annotations

import json
import math
import re
import urllib.parse

# One request, a few tool rounds: look something up, make a palette, propose.
MAX_ROUNDS = 4
PROMPT_MAX_CHARS = 1000
NEIGHBOURS = 2           # cues shown on each side
MAX_NAMES = 150          # scenes/palettes/effects/chases listed in the context
MAX_MOMENTS = 12         # song moments sent by the client
MAX_FIXTURES = 60
MAX_TIME_MS = 24 * 3600 * 1000
MAX_FADE_MS = 3600 * 1000

# Catalog tools the agent may call besides propose_cue. generate_scene and
# create_effect are wrapped in app.py so they never reach the rig
# (apply=False, start=False).
CATALOG_TOOLS = ("generate_scene", "create_palettes", "create_effect", "describe_scene")
LOOKUP_TOOLS = ("describe_scene",)

# Where the change may come from, chosen in the Ask AI box:
#   existing: only scenes, palettes, effects and chases already in the library
#   new:      make a palette or effect for it, even if something close exists
#   any:      the model decides (prefers what exists)
#   tweak:    keep the cue, change the levels of the palette or scene it
#             uses (look_tweak.py; app.py branches on it)
SOURCES = ("any", "existing", "new", "tweak")
SOURCE_RULES = {
    "any": "",
    "existing": "The user wants only what already exists: pick from the scenes, palettes, "
                "effects and chases in the context. Don't make anything new.",
    "new": "The user wants something new: make a palette (generate_scene, then create_palettes) "
           "or an effect (create_effect) for this cue, even if something close exists, and "
           "propose a cue that uses it.",
}


def tools_for(source: str) -> tuple:
    """The catalog tools the agent gets for a source."""
    return LOOKUP_TOOLS if source == "existing" else CATALOG_TOOLS


def uses_created(cue: dict, created: list) -> bool:
    """Whether *cue* uses one of the palettes or effects in *created*."""
    params = cue.get("parameters") or {}
    names = {(c["kind"], c["name"].lower()) for c in created}
    return (("palette", str(params.get("palette", "")).lower()) in names
            or ("effect", str(params.get("effect", "")).lower()) in names)

# action → the parameter that names what it uses
TARGET_PARAM = {
    "activate_scene": "scene",
    "apply_palette": "palette",
    "start_chase": "chase",
    "start_effect": "effect",
    "stop_effect": "effect",
}
FADE_ACTIONS = ("activate_scene", "apply_palette")
ACTIONS = (
    "activate_scene", "apply_palette", "start_chase", "start_effect", "stop_effect",
    "audio_react", "audio_react_stop", "blackout", "strobe",
)

SYSTEM_PROMPT = (
    "You edit one cue on a lighting timeline that runs to a song. The user describes how they "
    "want the cue to change. The context gives the cue, the cues around it, what the music does "
    "there, the rig's fixtures and groups, and every scene, palette, effect and chase by name.\n"
    "Rules:\n"
    "- Prefer something that already exists when it fits the request. Use the exact name.\n"
    "- If nothing fits, make it. For a new look: generate_scene (it never reaches the rig) and "
    "then create_palettes with its values, kind \"look\"; the cue then applies that palette. "
    "For movement use create_effect. Give new things short names that say what they are.\n"
    "- Keep what the user didn't ask to change: time, fade, groups.\n"
    "- Only move the cue in time if asked; then use the song moments to land it.\n"
    "- A cue holds until the next cue: a 'drop' or 'hit' wants a short or zero fade; a slow "
    "section wants a longer one.\n"
    "- Finish with exactly one propose_cue call. If it reports an error, fix it and call it again.\n"
    "Nothing you do here plays on the rig; the user reviews the change before keeping it."
)

PROPOSE_TOOL = {
    "name": "propose_cue",
    "description": (
        "Propose the changed cue. Omit any field to keep it as it is. The user sees the change "
        "against the current cue and applies or discards it."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": list(ACTIONS),
                       "description": "What the cue does. Omit to keep the current action."},
            "scene": {"type": "string", "description": "activate_scene: the scene's exact name."},
            "palette": {"type": "string", "description": "apply_palette: the palette's exact name."},
            "chase": {"type": "string", "description": "start_chase: the chase's exact name."},
            "effect": {"type": "string",
                       "description": "start_effect / stop_effect: the effect's exact name "
                                      "(stop_effect without one stops every effect)."},
            "fade_s": {"type": ["number", "null"],
                       "description": "Fade in seconds, 0-3600, for a scene or palette. "
                                      "null goes back to the scene's own fade."},
            "at_ms": {"type": "integer", "description": "New start time in ms. Only when asked to move it."},
            "groups": {"type": "array", "items": {"type": "string"},
                       "description": "Only these groups. An empty list means every fixture."},
            "parameters": {"type": "object",
                           "description": "Other settings, e.g. audio_react {effect, react_to} "
                                          "or strobe {rate}."},
            "summary": {"type": "string", "description": "One short sentence: what changed and why."},
        },
        "required": ["summary"],
    },
}


def _num(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and math.isfinite(value):
        return value
    return None


def clean_prompt(text) -> tuple[str | None, str | None]:
    """The user's request trimmed, or an error."""
    if not isinstance(text, str) or not text.strip():
        return None, "Say what you want the cue to do."
    text = text.strip()
    if len(text) > PROMPT_MAX_CHARS:
        return None, f"Keep the request under {PROMPT_MAX_CHARS} characters."
    return text, None


def format_ms(ms) -> str:
    ms = max(0, int(ms or 0))
    m, s = divmod(ms // 1000, 60)
    return f"{m}:{s:02d}.{ms % 1000:03d}"


def describe_cue(cue: dict) -> str:
    """A cue in a few words, as the timeline labels it."""
    action = cue.get("action", "")
    params = cue.get("parameters") or {}
    key = TARGET_PARAM.get(action)
    if action == "stop_effect":
        text = "stop effect " + (params.get("effect") or "(all)")
    elif key:
        text = f"{action.split('_', 1)[1] if action != 'activate_scene' else 'scene'} {params.get(key) or '(none)'}"
    else:
        rest = " ".join(f"{k}={v}" for k, v in params.items())
        text = f"{action} {rest}".strip()
    if params.get("fade_ms") is not None and action in FADE_ACTIONS:
        text += f", fade {params['fade_ms'] / 1000:g}s"
    if cue.get("groups"):
        text += " on " + ", ".join(cue["groups"])
    return text


def clean_song(song) -> dict | None:
    """What the client says the music does around the cue (from
    static/js/audio_cues.js songContextAt), kept to known fields."""
    if not isinstance(song, dict):
        return None
    out = {}
    bpm = _num(song.get("tempo_bpm"))
    if bpm and 20 <= bpm <= 400:
        out["tempo_bpm"] = round(bpm, 1)
    for key in ("section", "loudness"):
        if isinstance(song.get(key), str) and song[key].strip():
            out[key] = song[key].strip()[:120]
    dur = _num(song.get("duration_ms"))
    if dur and dur > 0:
        out["duration_ms"] = int(dur)
    moments = []
    for m in song.get("moments") or []:
        if not isinstance(m, dict) or not isinstance(m.get("kind"), str):
            continue
        at = _num(m.get("at_ms"))
        if at is None or at < 0:
            continue
        item = {"kind": m["kind"][:20], "at": format_ms(at), "at_ms": int(at)}
        if isinstance(m.get("what"), str) and m["what"]:
            item["what"] = m["what"][:120]
        db = _num(m.get("db"))
        if db is not None:
            item["db"] = round(db, 1)
        end = _num(m.get("end_ms"))
        if end is not None and end > at:
            item["until"] = format_ms(end)
        moments.append(item)
        if len(moments) >= MAX_MOMENTS:
            break
    if moments:
        out["moments"] = moments
    return out or None


_RGB_RE = re.compile(r"rgb\((\d{1,3}),\s*(\d{1,3}),\s*(\d{1,3})\)")


def hex_color(rgb) -> str | None:
    try:
        r, g, b = (max(0, min(255, int(v))) for v in rgb)
    except (TypeError, ValueError):
        return None
    return f"#{r:02x}{g:02x}{b:02x}"


def swatch_colors(swatch, limit: int = 4) -> list:
    """The distinct colours in a scene swatch (the SVG data URI /api/scenes
    returns, one rect per fixture), most common first, as hex."""
    if not isinstance(swatch, str):
        return []
    counts: dict = {}
    for m in _RGB_RE.finditer(urllib.parse.unquote(swatch)):
        h = hex_color(m.groups())
        counts[h] = counts.get(h, 0) + 1
    return [h for h, _ in sorted(counts.items(), key=lambda kv: -kv[1])][:limit]


def _scene_item(s: dict):
    colors = swatch_colors(s.get("swatch"))
    return {"name": s["name"], "colors": colors} if colors else s["name"]


def _palette_item(p: dict):
    item = {"name": p["name"]}
    if p.get("kind"):
        item["kind"] = p["kind"]
    if p.get("color"):
        item["color"] = p["color"]
    if p.get("note"):
        item["note"] = str(p["note"])[:80]
    return item


def _effect_item(e: dict):
    item = {"name": e["name"]}
    if e.get("type"):
        item["type"] = e["type"]
    if e.get("colors"):
        item["colors"] = list(e["colors"])[:8]
    if e.get("palettes"):
        item["palettes"] = list(e["palettes"])[:8]
    speed = e.get("speed") or {}
    if speed.get("mode") == "time" and speed.get("seconds"):
        item["speed"] = f"{speed['seconds']}s per colour"
    elif speed.get("mode") in ("tap", "audio"):
        item["speed"] = f"follows {speed['mode']} tempo"
    elif speed.get("bpm"):
        item["speed"] = f"{e.get('beats', 4):g} beats at {speed['bpm']:g} BPM"
    return item


def _items(items, fn) -> list:
    out = []
    for it in items or []:
        if isinstance(it, str):
            out.append(it)
        elif isinstance(it, dict) and it.get("name"):
            out.append(fn(it))
        if len(out) >= MAX_NAMES:
            break
    return out


def _names(items, extra=None) -> list:
    out = []
    for it in items or []:
        if isinstance(it, str):
            out.append(it)
        elif isinstance(it, dict) and it.get("name"):
            if extra:
                tag = {k: it[k] for k in extra if it.get(k) not in (None, "", [])}
                out.append({"name": it["name"], **tag} if tag else it["name"])
            else:
                out.append(it["name"])
        if len(out) >= MAX_NAMES:
            break
    return out


def summarize_rig(fixtures=None, groups=None, scenes=None, palettes=None,
                  effects=None, chases=None) -> dict:
    """The rig and its library as the model needs them: fixtures, groups,
    and every scene (with its colours), palette (kind, colour, note), effect
    (type, colours, speed) and chase by name."""
    fx = []
    for f in (fixtures or [])[:MAX_FIXTURES]:
        if not isinstance(f, dict):
            continue
        item = {"id": f.get("id"), "name": f.get("name")}
        model = " ".join(x for x in (f.get("manufacturer"), f.get("model")) if x)
        if model:
            item["model"] = model
        if f.get("channels"):
            item["channels"] = f.get("channels")
        fx.append(item)
    grp = []
    for g in groups or []:
        if isinstance(g, dict) and g.get("name"):
            members = g.get("fixtures") or g.get("fixture_ids") or []
            grp.append({"name": g["name"], "fixtures": len(members) if isinstance(members, list) else members})
    return {
        "fixtures": fx,
        "groups": grp,
        "scenes": _items(scenes, _scene_item),
        "palettes": _items(palettes, _palette_item),
        "effects": _items(effects, _effect_item),
        "chases": _names(chases),
    }


def build_context(cue_list_name: str, cues: list, index: int, song=None, rig=None) -> dict:
    """Everything the model sees about one cue. *cues* are normalized and
    sorted by time; *index* is the cue being changed."""
    cue = cues[index]
    nxt = cues[index + 1] if index + 1 < len(cues) else None
    before = cues[max(0, index - NEIGHBOURS):index]
    after = cues[index + 1:index + 1 + NEIGHBOURS]
    item = lambda c: {"at": format_ms(c["at_ms"]), "at_ms": c["at_ms"], "does": describe_cue(c)}  # noqa: E731
    ctx = {
        "cue_list": cue_list_name,
        "cue": {
            "number": index + 1,
            "of": len(cues),
            "at": format_ms(cue["at_ms"]),
            "at_ms": cue["at_ms"],
            "action": cue["action"],
            "parameters": cue.get("parameters") or {},
            "groups": cue.get("groups") or None,
            "does": describe_cue(cue),
            "holds_for": format_ms(nxt["at_ms"] - cue["at_ms"]) if nxt else "until the end",
        },
        "before": [item(c) for c in before],
        "after": [item(c) for c in after],
    }
    if song:
        ctx["song"] = song
    if rig:
        ctx["rig"] = rig
    return ctx


def user_message(context: dict, prompt: str, source: str = "any") -> str:
    rule = SOURCE_RULES.get(source, "")
    return (
        "Context:\n" + json.dumps(context, separators=(",", ":")) +
        (f"\n\n{rule}" if rule else "") +
        f"\n\nChange cue {context['cue']['number']} ({context['cue']['at']}): {prompt}"
    )


def proposal_to_cue(current: dict, proposal, known_groups=None) -> tuple[dict | None, str | None]:
    """A propose_cue call → a cue in the normalized shape, starting from
    *current* and changing only what the proposal names. Returns (cue, error).
    References to scenes, palettes and so on are checked by the caller."""
    if not isinstance(proposal, dict):
        return None, "The proposal must be an object."
    action = proposal.get("action") or current["action"]
    if not isinstance(action, str) or action not in ACTIONS and action != current["action"]:
        return None, f"Unknown action {action!r}. Use one of: {', '.join(ACTIONS)}."
    params = dict(current.get("parameters") or {}) if action == current["action"] else {}

    extra = proposal.get("parameters")
    if extra is not None:
        if not isinstance(extra, dict):
            return None, "parameters must be an object."
        params = {**params, **extra} if action == current["action"] else dict(extra)

    key = TARGET_PARAM.get(action)
    for name in ("scene", "palette", "chase", "effect"):
        if name in proposal and name != key and proposal[name]:
            return None, f"{name!r} doesn't go with {action}; it uses {key!r}." if key else \
                f"{action} doesn't use a {name}."
    if key:
        if proposal.get(key):
            params[key] = str(proposal[key]).strip()
        if action != "stop_effect" and not params.get(key):
            return None, f"{action} needs a {key}."
        for k in set(TARGET_PARAM.values()) - {key}:
            params.pop(k, None)

    if action in FADE_ACTIONS:
        if "fade_s" in proposal:
            fade = proposal["fade_s"]
            if fade is None:
                params.pop("fade_ms", None)
            else:
                fade = _num(fade)
                if fade is None or fade < 0 or fade * 1000 > MAX_FADE_MS:
                    return None, "fade_s must be seconds from 0 to 3600."
                params["fade_ms"] = int(round(fade * 1000))
    else:
        params.pop("fade_ms", None)

    at_ms = current["at_ms"]
    if proposal.get("at_ms") is not None:
        at = _num(proposal["at_ms"])
        if at is None or at < 0 or at > MAX_TIME_MS:
            return None, "at_ms must be a time in ms from 0."
        at_ms = int(at)

    groups = current.get("groups") or None
    if "groups" in proposal:
        g = proposal["groups"]
        if g is not None and (not isinstance(g, list) or not all(isinstance(x, str) for x in g)):
            return None, "groups must be a list of group names."
        groups = [x.strip() for x in g if x.strip()] if g else None
        if groups and known_groups is not None:
            known = {str(n).lower() for n in known_groups}
            missing = [x for x in groups if x.lower() not in known]
            if missing:
                return None, f"Unknown group: {', '.join(missing)}."
    return {"at_ms": at_ms, "action": action, "parameters": params, "groups": groups}, None


def _target(cue: dict) -> str:
    key = TARGET_PARAM.get(cue["action"])
    return str((cue.get("parameters") or {}).get(key) or "") if key else ""


def _fade(cue: dict) -> str:
    f = (cue.get("parameters") or {}).get("fade_ms")
    return f"{f / 1000:g}s" if f is not None else ""


def _others(cue: dict) -> str:
    skip = set(TARGET_PARAM.values()) | {"fade_ms"}
    p = {k: v for k, v in (cue.get("parameters") or {}).items() if k not in skip}
    return ", ".join(f"{k}={json.dumps(v) if isinstance(v, (dict, list)) else v}" for k, v in sorted(p.items()))


def diff_cues(before: dict, after: dict) -> list[dict]:
    """Field-by-field change, in the order the inspector shows them:
    [{"field", "label", "before", "after"}] for fields that differ."""
    fields = [
        ("time", "Time", lambda c: format_ms(c["at_ms"])),
        ("action", "Type", lambda c: c["action"]),
        ("target", "Uses", _target),
        ("fade", "Fade", _fade),
        ("groups", "Groups", lambda c: ", ".join(c.get("groups") or []) or "all"),
        ("settings", "Settings", _others),
    ]
    out = []
    for field, label, get in fields:
        a, b = get(before), get(after)
        if a != b:
            out.append({"field": field, "label": label, "before": a, "after": b})
    return out


def created_items(tool_calls: list) -> list[dict]:
    """What the agent saved while answering: [{"kind", "name"}]. Scenes from
    generate_scene aren't saved, so they don't count."""
    out = []
    for call in tool_calls or []:
        name = call.get("name")
        args = call.get("input") or {}
        result = call.get("output") or {}
        if not isinstance(result, dict) or result.get("success") is False or result.get("error"):
            continue
        if name == "create_palettes":
            for p in args.get("palettes") or []:
                if isinstance(p, dict) and p.get("name"):
                    out.append({"kind": "palette", "name": p["name"]})
        elif name == "create_effect" and args.get("name"):
            out.append({"kind": "effect", "name": args["name"]})
    return out
