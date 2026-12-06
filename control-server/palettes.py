"""Palettes (#145): named, shared presets that cues refer to.

A palette holds absolute channel levels for one aspect of a look on some
fixtures: their colour, their intensity, or everything. Cue stack cues
refer to palettes instead of copying the levels, so changing "Warm wash"
once changes every cue that uses it on its next GO.

Pure helpers: validation, which channels a kind covers, layering several
palettes, and finding the cues that use one. app.py owns storage and
capturing levels from the live output.

A palette:
    {"id": 3, "name": "Warm wash", "kind": "color",
     "scope": {"groups": ["front"], "fixtures": []},   # empty: every fixture
     "values": {"2": 255, "3": 140, "4": 40},
     "note": ""}
"""

KINDS = ("color", "intensity", "look")
KIND_LABELS = {"color": "Colour", "intensity": "Intensity", "look": "Full look"}
COLOR_ROLES = ("red", "green", "blue", "white", "warm", "cool", "amber", "uv", "lime",
               "cyan", "magenta", "yellow", "indigo")
MAX_NAME = 60
MAX_NOTE = 1000
MAX_PALETTES = 500


def offsets_for_kind(roles: dict, channel_count: int, kind: str) -> list:
    """0-based channel offsets of one fixture that a palette of *kind*
    covers. *roles* is the fixture's role map (app._fixture_roles)."""
    if kind == "look":
        return list(range(max(0, int(channel_count))))
    if kind == "color":
        return sorted({roles[r] for r in COLOR_ROLES if isinstance(roles.get(r), int)})
    if kind == "intensity":
        if isinstance(roles.get("dimmer"), int):
            return [roles["dimmer"]]
        return sorted({o for o in roles.get("brightness", []) if isinstance(o, int)})
    raise ValueError(kind)


def clean_values(values) -> tuple[dict | None, str | None]:
    """{"channel": level} with channels 1-32768 and levels clamped 0-255."""
    if not isinstance(values, dict) or not values:
        return None, "values must be a non-empty object of channel: level"
    out = {}
    for ch, val in values.items():
        if isinstance(val, bool):
            return None, f"level for channel {ch} must be a number"
        try:
            ch_i, val_i = int(ch), int(val)
        except (TypeError, ValueError):
            return None, "channels and levels must be numbers"
        if not 1 <= ch_i <= 32768:
            return None, f"channel {ch} is out of range"
        out[str(ch_i)] = max(0, min(255, val_i))
    return out, None


def clean_scope(raw) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    groups = [str(g).strip() for g in (raw.get("groups") or []) if str(g).strip()]
    fixtures = []
    for f in raw.get("fixtures") or []:
        try:
            fixtures.append(int(f))
        except (TypeError, ValueError):
            continue
    return {"groups": groups[:50], "fixtures": sorted(set(fixtures))[:500]}


# Names go into URLs (/api/palettes/<ref>); a "/" decodes back into a path
# separator before Flask routes the request, so the item would be unreachable.
NAME_SLASH_ERROR = 'name can\'t contain "/"'


def clean_name(raw) -> str:
    """Whitespace tidied. Length is checked in normalize, never cut."""
    return " ".join(str(raw or "").split())


def normalize(raw: dict, *, existing: dict | None = None) -> tuple[dict | None, str | None]:
    """Validate a palette from the API, merged over *existing* for a PATCH.
    The id is assigned by app.py. Values are required here; app.py fills
    them from the live output when a create doesn't send any."""
    if not isinstance(raw, dict):
        return None, "Body must be a JSON object"
    base = dict(existing or {})
    name = clean_name(raw["name"]) if "name" in raw else base.get("name", "")
    if not name:
        return None, "name is required"
    if "name" in raw and "/" in name:
        return None, NAME_SLASH_ERROR
    if len(name) > MAX_NAME:
        return None, f"name is longer than {MAX_NAME} characters"
    kind = raw.get("kind", base.get("kind", "look"))
    if kind not in KINDS:
        return None, "kind must be color, intensity or look"
    values = raw["values"] if "values" in raw else base.get("values")
    values, err = clean_values(values)
    if err:
        return None, err
    scope = clean_scope(raw["scope"]) if "scope" in raw else clean_scope(base.get("scope"))
    note = str(raw.get("note", base.get("note", "")) or "").strip()
    if len(note) > MAX_NOTE:
        return None, f"note is longer than {MAX_NOTE} characters"
    return {**({"id": base["id"]} if "id" in base else {}), "name": name, "kind": kind,
            "scope": scope, "values": values, "note": note}, None


def find(palettes: list, ref) -> dict | None:
    """By id, or by name ignoring case."""
    if ref is None:
        return None
    ref_s = str(ref).strip()
    for p in palettes:
        if str(p["id"]) == ref_s:
            return p
    low = ref_s.lower()
    for p in palettes:
        if p["name"].lower() == low:
            return p
    return None


def layer(palettes: list) -> dict:
    """Combine palettes in order; a later one wins on a shared channel
    ("Warm wash" then "Half front" = warm colour at half intensity)."""
    out: dict = {}
    for p in palettes:
        out.update(p.get("values") or {})
    return out


def look_refs(look) -> list:
    """The palette references in a cue's look, or [] if it doesn't use any."""
    if not isinstance(look, dict):
        return []
    refs = look.get("palettes")
    return [str(r) for r in refs] if isinstance(refs, list) else []


def used_by(palette: dict, stacks: list) -> list:
    """Cue stack cues that refer to *palette* (by id or by its name)."""
    keys = {str(palette["id"]), palette["name"].lower()}
    out = []
    for stack in stacks:
        for cue in stack.get("cues", []):
            refs = look_refs(cue.get("look"))
            if any(r == str(palette["id"]) or r.lower() in keys for r in refs):
                out.append({"stack_id": stack["id"], "stack": stack["name"],
                            "cue_id": cue["id"], "cue": cue["number"], "label": cue.get("label", "")})
    return out


def public(palette: dict, stacks: list | None = None) -> dict:
    out = {**palette, "kind_label": KIND_LABELS.get(palette.get("kind"), palette.get("kind")),
           "channel_count": len(palette.get("values") or {})}
    if stacks is not None:
        out["used_by"] = used_by(palette, stacks)
    return out
