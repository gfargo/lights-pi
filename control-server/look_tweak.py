"""Ask AI to tweak the palette (or scene) a timeline cue uses: the pure half.

Where cue_edit.py changes what a cue points at, this changes the levels of
the look itself: "warmer on the sides", "pull the centre down a bit". The
model sees the look fixture by fixture, left to right on the Stage plan,
with each channel's name, role and level, and answers with one
``propose_levels`` call. Nothing is saved and nothing reaches the rig: the
browser opens the proposal in the level editor as unsaved changes, where
"Show on the rig" previews it and Save writes over the look.

No Flask, disk or rig access here.
"""
from __future__ import annotations

import json

import palettes

MAX_ROUNDS = 3
MAX_CHANGES = 512

SYSTEM_PROMPT = (
    "You adjust the levels of one lighting look (a palette or a scene) that a timeline cue "
    "uses. The context lists the rig's fixtures left to right as they hang on stage (L1 is far "
    "left), each with its channels: absolute DMX channel, name, role and current level 0-255. "
    "Fixtures marked in_look: false aren't in the look yet.\n"
    "Rules:\n"
    "- Change only what the request asks for; keep every other level as it is.\n"
    "- Colour comes from the red/green/blue (and white, amber, warm, cool, uv) channels. A "
    "fixture with a dimmer channel gets its brightness from it; one without gets it from the "
    "colour channels, so dim it by scaling those down together.\n"
    "- Groups name sets of fixtures by their stage labels; use them to find 'the centre' and "
    "so on.\n"
    "- Add a fixture that isn't in the look only when asked to.\n"
    "- Use only the channels listed.\n"
    "- Finish with exactly one propose_levels call that lists the channels you change. If it "
    "reports an error, fix it and call it again.\n"
    "Nothing you propose is saved or shown on the rig; the user previews it and decides."
)

PROPOSE_TOOL = {
    "name": "propose_levels",
    "description": (
        "Propose new levels for the look. List only the channels that change; every other "
        "channel keeps its level. The user previews the result and saves or discards it."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "changes": {
                "type": "array",
                "description": "The channels that change.",
                "items": {
                    "type": "object",
                    "properties": {
                        "ch": {"type": "integer", "description": "Absolute DMX channel from the context."},
                        "level": {"type": "integer", "minimum": 0, "maximum": 255},
                    },
                    "required": ["ch", "level"],
                },
            },
            "summary": {"type": "string", "description": "One short sentence: what changed and why."},
        },
        "required": ["changes", "summary"],
    },
}


def _abs(fixture: dict, offset: int) -> int:
    return int(fixture.get("universe") or 0) * 512 + int(fixture.get("address") or 0) + offset + 1


def _label(fixture: dict) -> str:
    return fixture.get("stage_label") or fixture.get("name") or f"Fixture {fixture.get('id')}"


def covered_channels(fixtures: list, kind: str) -> dict:
    """{fixture id: [absolute channels the look may set]} for a look of
    *kind* ("look", "color" or "intensity"; a scene is "look"). Each
    fixture carries "roles" (app._fixture_roles) and "channels" (count)."""
    out = {}
    for f in fixtures or []:
        offsets = palettes.offsets_for_kind(f.get("roles") or {}, int(f.get("channels") or 0), kind)
        if offsets:
            out[f["id"]] = [_abs(f, o) for o in offsets]
    return out


def _hex(levels: dict) -> str | None:
    if not all(r in levels for r in ("red", "green", "blue")):
        return None
    return "#" + "".join(f"{max(0, min(255, int(levels[r]))):02x}" for r in ("red", "green", "blue"))


def build_context(look: dict, values: dict, fixtures: list, kind: str, groups=None, cue=None) -> dict:
    """What the model sees. *look*: {"kind", "name", "note"?}. *values*:
    the look's {"channel": level}. *fixtures*: stage order, each with "id",
    "name", "stage_label", "universe", "address", "channels", "roles" and
    "channel_info" (app._fixture_channels_info). *groups*: [{"name",
    "fixtures": [ids]}]. *cue*: where the cue sits, from cue_edit."""
    covered = covered_channels(fixtures, kind)
    info_by_ch = {}
    rows = []
    for f in fixtures or []:
        chans = covered.get(f["id"])
        if not chans:
            continue
        names = {_abs(f, ci.get("offset", 0)): ci for ci in f.get("channel_info") or []}
        in_look = any(str(ch) in values for ch in chans)
        items, by_role = [], {}
        for ch in chans:
            ci = names.get(ch) or {}
            item = {"ch": ch, "name": ci.get("name") or f"Ch {ch}"}
            if ci.get("role"):
                item["role"] = ci["role"]
            if in_look:
                item["level"] = int(values.get(str(ch), 0))
                if ci.get("role"):
                    by_role.setdefault(ci["role"], item["level"])
            items.append(item)
            info_by_ch[ch] = f
        row = {"label": _label(f), "fixture": f.get("name") or "", "in_look": in_look, "channels": items}
        colour = _hex(by_role) if in_look else None
        if colour:
            row["color"] = colour
        if not isinstance((f.get("roles") or {}).get("dimmer"), int):
            row["no_dimmer"] = True
        rows.append(row)
    labels = {f["id"]: _label(f) for f in fixtures or []}
    grp = []
    for g in groups or []:
        if isinstance(g, dict) and g.get("name"):
            members = [labels[i] for i in g.get("fixtures") or [] if i in labels]
            if members:
                grp.append({"name": g["name"], "fixtures": members})
    ctx = {
        "look": {k: v for k, v in {
            "kind": look.get("kind"), "name": look.get("name"),
            "covers": {"look": "every channel", "color": "colour channels only",
                       "intensity": "dimmer (or brightness) only"}.get(kind, kind),
            "note": (look.get("note") or "")[:200] or None,
        }.items() if v},
        "fixtures": rows,
        "groups": grp,
    }
    if cue:
        ctx["cue"] = cue
    return ctx


def user_message(context: dict, prompt: str) -> str:
    return ("Context:\n" + json.dumps(context, separators=(",", ":")) +
            f"\n\nChange {context['look'].get('name', 'the look')}: {prompt}")


def apply_changes(values: dict, changes, covered: dict) -> tuple[dict | None, str | None]:
    """The look's levels with *changes* ([{"ch", "level"}]) merged in, or an
    error. A channel must be one *covered* lists. A fixture the look didn't
    have comes in whole: its other covered channels start at 0."""
    if not isinstance(changes, list) or not changes:
        return None, "changes must list at least one {ch, level}."
    if len(changes) > MAX_CHANGES:
        return None, f"At most {MAX_CHANGES} changes."
    owner = {ch: fid for fid, chans in covered.items() for ch in chans}
    out = dict(values)
    added = set()
    for c in changes:
        if not isinstance(c, dict):
            return None, "Each change must be {ch, level}."
        ch, level = c.get("ch"), c.get("level")
        if isinstance(ch, bool) or isinstance(level, bool):
            return None, "ch and level must be numbers."
        try:
            ch, level = int(ch), int(round(float(level)))
        except (TypeError, ValueError):
            return None, "ch and level must be numbers."
        if ch not in owner:
            return None, f"Channel {ch} isn't one this look can set. Use a ch from the context."
        if not 0 <= level <= 255:
            return None, f"Level {level} on channel {ch} is out of range: use 0-255."
        fid = owner[ch]
        if not any(str(x) in values for x in covered[fid]):
            added.add(fid)
        out[str(ch)] = level
    for fid in added:
        for ch in covered[fid]:
            out.setdefault(str(ch), 0)
    if out == values:
        return None, "Those levels are what the look already has. Change something the request asks for."
    cleaned, err = palettes.clean_values(out)
    return cleaned, err


def level_changes(before: dict, after: dict, fixtures: list) -> list[dict]:
    """What changed, fixture by fixture in stage order:
    [{"fixture_id", "fixture", "channels": [{"ch", "name", "before", "after"}]}].
    "before" is None for a channel the look didn't have."""
    out = []
    for f in fixtures or []:
        names = {_abs(f, ci.get("offset", 0)): ci.get("name") for ci in f.get("channel_info") or []}
        rows = []
        for off in range(int(f.get("channels") or 0)):
            ch = _abs(f, off)
            a, b = before.get(str(ch)), after.get(str(ch))
            if a != b:
                rows.append({"ch": ch, "name": names.get(ch) or f"Ch {off + 1}", "before": a, "after": b})
        if rows:
            out.append({"fixture_id": f["id"], "fixture": _label(f), "channels": rows})
    return out
