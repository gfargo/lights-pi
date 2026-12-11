"""Show data integrity: find what would break in the middle of a show.

Pure: app.py reads the files (raw text, never through the loaders, which
move an unreadable file aside) and the workspace facts, and this module
says what's wrong. Nothing here touches the disk, QLC+ or the lights.

A finding is {"severity", "area", "item", "message"}:
  - "fail": something a show would trip over (a cue that fires nothing, a
    file that can't be read, two fixtures on the same DMX channels);
  - "warn": something that still runs but not as intended (a group naming
    a fixture that's gone, a song that's only a waveform on the Pi);
  - "info": worth knowing, never a problem on its own (fixtures without a
    place on the Stage plan).
"""
import json

from data_paths import data_dir, display

SEVERITIES = ("fail", "warn", "info")
UNIVERSE_SIZE = 512

# The JSON stores checked, as (file name, label). Missing files are fine:
# the store just hasn't been used yet.
STORES = (
    ("cue_lists.json", "Timelines"),
    ("cue_stacks.json", "Cue stacks"),
    ("palettes.json", "Palettes"),
    ("effects.json", "Effects"),
    ("fixture_groups.json", "Groups"),
    ("stage_layout.json", "Stage plan"),
    ("midi_mappings.json", "MIDI bindings"),
    ("osc.json", "OSC settings"),
    ("audio_chases.json", "Audio chases"),
    ("chat_tools.json", "Chat tools setting"),
)
STORE_LABELS = dict(STORES)

# What the app's loaders need at the top of a store: an object, and the list
# or object kept under one key (file name: (key or None, type under it)). A
# store that isn't an object is read as empty, so the next save writes over it.
SHAPES = {
    "cue_lists.json": ("cue_lists", list),
    "cue_stacks.json": ("stacks", list),
    "palettes.json": ("palettes", list),
    "effects.json": ("effects", list),
    "fixture_groups.json": (None, dict),
    "stage_layout.json": (None, dict),
}
_TYPE_NAMES = {dict: "an object", list: "a list", str: "text", bool: "true/false",
               int: "a number", float: "a number", type(None): "null"}


def _finding(severity, area, item, message):
    return {"severity": severity, "area": area, "item": item, "message": message}


def _type_name(value) -> str:
    return _TYPE_NAMES.get(type(value), type(value).__name__)


def _list(value) -> list:
    """*value* if it's a list, else empty: a wrongly shaped part is reported
    once by whoever finds it, never iterated."""
    return value if isinstance(value, list) else []


def _misshapen(area, item, what, value, expected="a list", severity="fail") -> dict:
    return _finding(severity, area, item,
                    f"{what} should be {expected}, not {_type_name(value)}, so the app can't use "
                    "it as it is. Fix the file or restore a show snapshot.")


def check_shapes(stores: dict) -> list:
    """Stores that parse but aren't laid out as the app expects. *stores*:
    parse_stores()'s parsed JSON."""
    out = []
    for name, (key, kind) in SHAPES.items():
        if name not in stores:
            continue
        data, label = stores[name], STORE_LABELS[name]
        severity = "warn" if name == "stage_layout.json" else "fail"
        if not isinstance(data, dict):
            out.append(_finding(severity, label, name,
                                f"Holds {_type_name(data)}, not an object, so the app reads {label.lower()} "
                                "as empty and the next save writes over it. Fix the file or restore a show snapshot."))
        elif key and key in data and not isinstance(data[key], kind):
            out.append(_finding(severity, label, name,
                                f"Its {key!r} should be {_TYPE_NAMES[kind]}, not {_type_name(data[key])}, "
                                f"so the app can't use {label.lower()}. Fix the file or restore a show snapshot."))
    return out


def parse_stores(texts: dict) -> tuple[dict, list]:
    """*texts*: {file name: raw text, or None when the file doesn't exist}.
    Returns ({file name: parsed JSON}, findings for files that don't parse)."""
    parsed, findings = {}, []
    for name, label in STORES:
        text = texts.get(name)
        if text is None:
            continue
        try:
            parsed[name] = json.loads(text)
        except (ValueError, TypeError) as exc:
            findings.append(_finding(
                "fail", label, name,
                f"Can't be read ({exc}). The app will move it aside and start {label.lower()} "
                "empty the next time it loads; restore a show snapshot to get it back."))
    return parsed, findings


def check_quarantined(names: list) -> list:
    """Files an earlier load found unreadable and moved aside
    (<name>.corrupt-<stamp>, see app._quarantine_corrupt)."""
    out = []
    for name in sorted(names or []):
        base, _, stamp = name.partition(".corrupt-")
        label = STORE_LABELS.get(base, base)
        when = _stamp_text(stamp)
        out.append(_finding(
            "warn", label, name,
            f"{base} couldn't be read{when} and was moved aside, so {label.lower()} started "
            f"empty. Compare it with a snapshot, then delete it from {display(data_dir())}."))
    return out


def _stamp_text(stamp: str) -> str:
    # 20261120-193045 -> " on 2026-11-20 19:30"
    if len(stamp) >= 13 and stamp[:8].isdigit() and stamp[9:13].isdigit():
        return f" on {stamp[0:4]}-{stamp[4:6]}-{stamp[6:8]} {stamp[9:11]}:{stamp[11:13]}"
    return ""


def check_workspace(fixtures: list) -> list:
    """DMX addressing: fixtures sharing channels, or running off the end of
    their universe. *fixtures*: app.get_workspace_fixtures() (0-based address)."""
    out = []
    spans = []
    for f in fixtures:
        start = int(f.get("address", 0))
        count = max(1, int(f.get("channels", 1)))
        uni = int(f.get("universe", 0))
        name = f.get("name") or f"Fixture {f.get('id')}"
        if start + count > UNIVERSE_SIZE:
            out.append(_finding(
                "fail", "Workspace", name,
                f"Runs past channel {UNIVERSE_SIZE} of universe {uni + 1} "
                f"(starts at {start + 1}, {count} channels)."))
        spans.append((uni, start, start + count - 1, name))
    spans.sort()
    for i, (uni, lo, hi, name) in enumerate(spans):
        for uni2, lo2, hi2, name2 in spans[i + 1:]:
            if uni2 != uni or lo2 > hi:
                break
            out.append(_finding(
                "fail", "Workspace", f"{name} / {name2}",
                f"Share DMX channels {max(lo, lo2) + 1}-{min(hi, hi2) + 1} in universe {uni + 1}: "
                "one will move when the other is set. Readdress one of them."))
    return out


class _Refs:
    """Name and id lookups for everything cues can point at."""

    def __init__(self, functions, fixtures, palettes, effects, groups, timelines=None):
        self.functions = [f for f in _list(functions) if isinstance(f, dict)]
        self.timelines = [t for t in _list(timelines) if isinstance(t, dict)]
        self.fixture_ids = {int(f["id"]) for f in _list(fixtures) if isinstance(f, dict) and _is_int(f.get("id"))}
        self.palettes = [p for p in _list(palettes) if isinstance(p, dict)]
        self.effects = [e for e in _list(effects) if isinstance(e, dict)]
        self.groups = {str(k).lower() for k in (groups if isinstance(groups, dict) else {})}

    def function(self, ref, ftype):
        if ref in (None, ""):
            return False
        ref_s, low = str(ref).strip(), str(ref).strip().lower()
        for fn in self.functions:
            if fn.get("type") != ftype:
                continue
            if str(fn.get("id")) == ref_s or str(fn.get("name", "")).lower() == low:
                return True
        return False

    @staticmethod
    def _named(items, ref, *, slugs=False):
        if ref in (None, ""):
            return False
        ref_s, low = str(ref).strip(), str(ref).strip().lower()
        for it in items:
            name = str(it.get("name", ""))
            if str(it.get("id")) == ref_s or name.lower() == low:
                return True
            if slugs and _slug(name) == low:
                return True
        return False

    def palette(self, ref):
        return self._named(self.palettes, ref)

    def effect(self, ref):
        return self._named(self.effects, ref, slugs=True)

    def group(self, ref):
        return str(ref).strip().lower() in self.groups

    def timeline(self, ref):
        """The stored timeline *ref* (id or name) names, or None."""
        if ref in (None, ""):
            return None
        ref_s, low = str(ref).strip(), str(ref).strip().lower()
        for tl in self.timelines:
            if str(tl.get("id")) == ref_s or str(tl.get("name", "")).lower() == low:
                return tl
        return None


def _slug(name: str) -> str:
    out, dash = [], False
    for ch in name.lower():
        if ch.isalnum():
            out.append(ch)
            dash = False
        elif not dash:
            out.append("-")
            dash = True
    return "".join(out).strip("-")


def _is_int(v) -> bool:
    if isinstance(v, bool):
        return False
    try:
        int(v)
        return True
    except (TypeError, ValueError):
        return False


def _ref(params: dict, key: str):
    return params.get(key) or params.get("name") or params.get("id")


def check_cue_lists(store, refs: _Refs, audio_saved: dict | None = None) -> list:
    """Timelines: every cue's scene, chase, palette, effect and group must
    exist. *audio_saved*: {cue list id: bool} whether its song is on the Pi."""
    out = []
    lists = store.get("cue_lists") if isinstance(store, dict) else None
    for cl in _list(lists):
        if not isinstance(cl, dict):
            continue
        name = cl.get("name") or f"Timeline {cl.get('id')}"
        cues = cl.get("cues") or []
        if not isinstance(cues, list):
            out.append(_misshapen("Timelines", name, "Its cues", cues))
            cues = []
        for i, cue in enumerate(cues):
            if not isinstance(cue, dict):
                out.append(_finding("fail", "Timelines", name, f"Cue {i + 1} isn't a cue object."))
                continue
            where = f"Cue at {_fmt_ms(cue.get('at_ms'))}"
            action = cue.get("action")
            params = cue.get("parameters") if isinstance(cue.get("parameters"), dict) else {}
            missing = None
            if action == "activate_scene" and not refs.function(_ref(params, "scene"), "Scene"):
                missing = f"scene {_ref(params, 'scene')!r}"
            elif action in ("start_chase", "stop_chase") and not refs.function(_ref(params, "chase"), "Chaser"):
                missing = f"chase {_ref(params, 'chase')!r}"
            elif action == "apply_palette" and not refs.palette(_ref(params, "palette")):
                missing = f"palette {_ref(params, 'palette')!r}"
            elif action == "start_effect" and not refs.effect(_ref(params, "effect")):
                missing = f"effect {_ref(params, 'effect')!r}"
            elif action == "stop_effect":
                ref = _ref(params, "effect")
                if ref not in (None, "", "all") and not refs.effect(ref):
                    out.append(_finding("warn", "Timelines", name,
                                        f"{where} stops effect {ref!r}, which doesn't exist."))
            if missing:
                out.append(_finding("fail", "Timelines", name,
                                    f"{where} uses {missing}, which doesn't exist: it will fire nothing."))
            if action == "audio_react":
                out += _audio_react_findings("Timelines", name, where, params, refs)
            groups = cue.get("groups") or []
            if not isinstance(groups, list):
                out.append(_misshapen("Timelines", name, f"{where}: its groups", groups))
                groups = []
            for g in groups:
                if not refs.group(g):
                    out.append(_finding("warn", "Timelines", name,
                                        f"{where} is limited to group {g!r}, which doesn't exist."))
        if cl.get("audio_file") and audio_saved is not None and not audio_saved.get(cl.get("id"), True):
            out.append(_finding(
                "warn", "Timelines", name,
                f"The song {cl['audio_file']!r} is only a waveform on the Pi, so the virtual rig "
                "plays without it. Load it once from the virtual rig drawer (♪ Load song…)."))
    return out


def check_cue_stacks(store, refs: _Refs, patched: set | None = None) -> list:
    """Cue stacks: each cue's look (scene, palettes, recorded levels or a
    timeline) and effects must exist. *patched*: the absolute channels some
    fixture uses (recorded looks outside it do nothing)."""
    out = []
    stacks = store.get("stacks") if isinstance(store, dict) else None
    for st in _list(stacks):
        if not isinstance(st, dict):
            continue
        name = st.get("name") or f"Stack {st.get('id')}"
        numbers = []
        cues = st.get("cues") or []
        if not isinstance(cues, list):
            out.append(_misshapen("Cue stacks", name, "Its cues", cues))
            cues = []
        for i, cue in enumerate(cues):
            if not isinstance(cue, dict):
                out.append(_finding("fail", "Cue stacks", name, f"Cue {i + 1} isn't a cue object."))
                continue
            num = cue.get("number")
            numbers.append(str(num))
            where = f"Cue {num}" + (f" ({cue['label']})" if cue.get("label") else "")
            look = cue.get("look") if isinstance(cue.get("look"), dict) else {}
            if "cue_list" in look:
                tl = refs.timeline(look.get("cue_list"))
                if tl is None:
                    out.append(_finding("fail", "Cue stacks", name,
                                        f"{where}: timeline {look.get('cue_list')!r} doesn't exist, "
                                        "so GO won't change the lights."))
                elif not tl.get("cues"):
                    out.append(_finding("warn", "Cue stacks", name,
                                        f"{where}: timeline {tl.get('name')!r} has no cues, "
                                        "so GO won't change the lights."))
            elif "scene_id" in look:
                if not refs.function(look.get("scene_id"), "Scene"):
                    out.append(_finding("fail", "Cue stacks", name,
                                        f"{where}: scene {look.get('scene_id')!r} doesn't exist, "
                                        "so GO won't change the lights."))
            elif "palettes" in look:
                palettes = look.get("palettes") or []
                gone = [p for p in _list(palettes) if not refs.palette(p)]
                if not isinstance(palettes, list):
                    out.append(_misshapen("Cue stacks", name, f"{where}: its palettes", palettes))
                elif gone and len(gone) == len(palettes):
                    out.append(_finding("fail", "Cue stacks", name,
                                        f"{where}: none of its palettes exist ({_names(gone)}), "
                                        "so GO won't change the lights."))
                elif gone:
                    out.append(_finding("warn", "Cue stacks", name,
                                        f"{where}: palette {_names(gone)} doesn't exist; the rest still apply."))
            elif "values" in look:
                levels = look.get("values") or {}
                if not isinstance(levels, dict):
                    out.append(_misshapen("Cue stacks", name, f"{where}: its recorded levels", levels, "an object"))
                elif patched is not None:
                    stray = [c for c in levels if _is_int(c) and int(c) not in patched]
                    if stray:
                        out.append(_finding("warn", "Cue stacks", name,
                                            f"{where} sets {len(stray)} channel{'s' if len(stray) != 1 else ''} "
                                            "no fixture uses any more."))
            else:
                out.append(_finding("fail", "Cue stacks", name, f"{where} has no look."))
            for key, verb in (("effects_start", "starts"), ("effects_stop", "stops")):
                val = cue.get(key)
                if val in (None, "", "all"):
                    continue
                for ref in val if isinstance(val, list) else [val]:
                    if not refs.effect(ref):
                        out.append(_finding("warn", "Cue stacks", name,
                                            f"{where} {verb} effect {ref!r}, which doesn't exist."))
            if isinstance(cue.get("audio_react"), dict):
                out += _audio_react_findings("Cue stacks", name, where, cue["audio_react"], refs)
        dupes = sorted({n for n in numbers if numbers.count(n) > 1})
        if dupes:
            out.append(_finding("fail", "Cue stacks", name,
                                f"Cue number {', '.join(dupes)} is used more than once, so GO order is unclear."))
    return out


def _audio_react_findings(area, name, where, settings, refs: _Refs) -> list:
    """Groups an audio react cue aims at (its groups, and its spectrum
    bands' group names) must exist, or those fixtures sit it out."""
    named = [g for g in _list(settings.get("groups")) if isinstance(g, str)]
    bands = settings.get("bands") if isinstance(settings.get("bands"), dict) else {}
    for targets in bands.values():
        named += [g for g in _list(targets) if isinstance(g, str) and not g.strip().isdigit()]
    gone = sorted({g for g in named if not refs.group(g)})
    if not gone:
        return []
    return [_finding("warn", area, name,
                     f"{where} starts audio react on group {_names(gone)}, which doesn't exist.")]


def _scope_findings(area, name, scope, refs: _Refs):
    if not isinstance(scope, dict):
        return [_misshapen(area, name, "Its scope", scope, "an object")]
    out = []
    for key in ("groups", "fixtures"):
        if not isinstance(scope.get(key) or [], list):
            out.append(_misshapen(area, name, f"Its {key}", scope[key]))
    for g in _list(scope.get("groups")):
        if not refs.group(g):
            out.append(_finding("warn", area, name, f"Uses group {g!r}, which doesn't exist."))
    gone = [f for f in _list(scope.get("fixtures")) if _is_int(f) and int(f) not in refs.fixture_ids]
    if gone:
        out.append(_finding("warn", area, name,
                            f"Names fixture{'s' if len(gone) != 1 else ''} {', '.join(map(str, gone))}, "
                            "no longer in the workspace."))
    return out


def check_palettes(store, refs: _Refs, patched: set | None = None) -> list:
    out = []
    for p in _list(store.get("palettes") if isinstance(store, dict) else None):
        if not isinstance(p, dict):
            continue
        name = p.get("name") or f"Palette {p.get('id')}"
        out += _scope_findings("Palettes", name, p.get("scope") or {}, refs)
        values = p.get("values") or {}
        if not isinstance(values, dict):
            out.append(_misshapen("Palettes", name, "Its levels", values, "an object"))
        elif not values:
            out.append(_finding("warn", "Palettes", name, "Holds no levels, so applying it does nothing."))
        elif patched is not None:
            stray = [c for c in values if _is_int(c) and int(c) not in patched]
            if stray and len(stray) == len(values):
                out.append(_finding("fail", "Palettes", name,
                                    "None of its channels belongs to a fixture any more, so it does nothing."))
            elif stray:
                out.append(_finding("warn", "Palettes", name,
                                    f"{len(stray)} of its channels belong to no fixture any more."))
    return out


def check_effects(store, refs: _Refs) -> list:
    out = []
    for e in _list(store.get("effects") if isinstance(store, dict) else None):
        if not isinstance(e, dict):
            continue
        name = e.get("name") or f"Effect {e.get('id')}"
        out += _scope_findings("Effects", name, e, refs)
        if not isinstance(e.get("palettes") or [], list):
            out.append(_misshapen("Effects", name, "Its palettes", e["palettes"]))
        gone = [p for p in _list(e.get("palettes")) if not refs.palette(p)]
        if gone:
            out.append(_finding("warn", "Effects", name,
                                f"Cycles through palette {_names(gone)}, which doesn't exist."))
    return out


def check_groups(groups: dict, refs: _Refs) -> list:
    out = []
    for name, info in (groups if isinstance(groups, dict) else {}).items():
        members = info.get("fixtures") if isinstance(info, dict) else None
        if members is not None and not isinstance(members, list):
            out.append(_misshapen("Groups", str(name), "Its fixtures", members))
            continue
        gone = [f for f in members or [] if _is_int(f) and int(f) not in refs.fixture_ids]
        if gone:
            out.append(_finding("warn", "Groups", str(name),
                                f"Lists fixture{'s' if len(gone) != 1 else ''} {', '.join(map(str, gone))}, "
                                "no longer in the workspace."))
        elif members is not None and not members:
            out.append(_finding("info", "Groups", str(name), "Has no fixtures."))
    return out


def check_stage(layout, fixtures: list) -> list:
    positions = (layout or {}).get("positions") if isinstance(layout, dict) else None
    out = []
    if positions is not None and not isinstance(positions, dict):
        out.append(_misshapen("Stage plan", "stage_layout.json", "Its positions", positions,
                              "an object", severity="warn"))
    positions = positions if isinstance(positions, dict) else {}
    ids = {str(f["id"]) for f in fixtures or []}
    unplaced = [f.get("name") or str(f["id"]) for f in fixtures or [] if str(f["id"]) not in positions]
    if unplaced and fixtures:
        out.append(_finding("info", "Stage plan", f"{len(unplaced)} fixture{'s' if len(unplaced) != 1 else ''}",
                            f"Not placed on the Stage plan ({_names(unplaced, 6)}); the virtual rig "
                            "draws them in a row at the front."))
    stale = [k for k in positions if k not in ids]
    if stale:
        out.append(_finding("info", "Stage plan", f"{len(stale)} position{'s' if len(stale) != 1 else ''}",
                            "Kept for fixtures no longer in the workspace."))
    return out


def patched_channels(fixtures: list) -> set:
    """Absolute channels (1-based, universe * 512 + address + offset + 1)."""
    out = set()
    for f in fixtures or []:
        base = int(f.get("universe", 0)) * UNIVERSE_SIZE + int(f.get("address", 0))
        out.update(range(base + 1, base + max(1, int(f.get("channels", 1))) + 1))
    return out


def scan(texts: dict, fixtures: list, functions: list, *, quarantined=None,
         audio_saved=None, workspace_error: str | None = None) -> dict:
    """The whole scan. *texts*: raw JSON per store file (None if missing);
    *fixtures*: workspace fixtures; *functions*: [{id, name, type}] from the
    workspace's Engine; *quarantined*: names of moved-aside files;
    *audio_saved*: {cue list id: song stored on the Pi}."""
    findings = []
    if workspace_error:
        findings.append(_finding("fail", "Workspace", "workspace", workspace_error))
    stores, bad = parse_stores(texts)
    findings += bad
    findings += check_shapes(stores)
    findings += _guarded("Show data", "quarantined files", check_quarantined, quarantined or [])
    findings += _guarded("Workspace", "fixtures", check_workspace, fixtures or [])

    def get(name, key, default):
        data = stores.get(name)
        if isinstance(data, dict):
            return data.get(key, default) if key else data
        return default

    groups = get("fixture_groups.json", None, {})
    if isinstance(groups, dict) and isinstance(groups.get("groups"), dict):
        groups = groups["groups"]
    groups = groups if isinstance(groups, dict) else {}
    refs = _Refs(functions, fixtures, get("palettes.json", "palettes", []),
                 get("effects.json", "effects", []), groups,
                 get("cue_lists.json", "cue_lists", []))
    patched = patched_channels(fixtures) if fixtures else None

    findings += _guarded("Timelines", "cue_lists.json", check_cue_lists,
                         stores.get("cue_lists.json") or {}, refs, audio_saved)
    findings += _guarded("Cue stacks", "cue_stacks.json", check_cue_stacks,
                         stores.get("cue_stacks.json") or {}, refs, patched)
    findings += _guarded("Palettes", "palettes.json", check_palettes, stores.get("palettes.json") or {}, refs, patched)
    findings += _guarded("Effects", "effects.json", check_effects, stores.get("effects.json") or {}, refs)
    findings += _guarded("Groups", "fixture_groups.json", check_groups, groups, refs)
    findings += _guarded("Stage plan", "stage_layout.json", check_stage,
                         stores.get("stage_layout.json"), fixtures or [])

    counts = {
        "fixtures": len(fixtures or []),
        "scenes": sum(1 for f in refs.functions if f.get("type") == "Scene"),
        "timelines": len(refs.timelines),
        "cue_stacks": len(_list(get("cue_stacks.json", "stacks", []))),
        "palettes": len(refs.palettes),
        "effects": len(refs.effects),
        "groups": len(groups),
    }
    return {"findings": findings, "counts": counts, **summarize(findings, counts)}


def _guarded(area, item, check, *args) -> list:
    """Run one check; if the data trips it up anyway, that's a finding, not
    a crash that takes the whole report (and the pre-show check) down."""
    try:
        return check(*args)
    except Exception as exc:  # noqa: BLE001 - any surprise in the data is reported, not raised
        return [_finding("fail", area, item,
                         f"Couldn't be checked ({type(exc).__name__}: {exc}): part of it isn't shaped as the "
                         "app expects. Fix the file or restore a show snapshot.")]


def summarize(findings: list, counts: dict | None = None) -> dict:
    fails = sum(1 for f in findings if f["severity"] == "fail")
    warns = sum(1 for f in findings if f["severity"] == "warn")
    if fails:
        status = "fail"
        summary = f"{fails} problem{'s' if fails != 1 else ''}"
        if warns:
            summary += f", {warns} warning{'s' if warns != 1 else ''}"
    elif warns:
        status = "warn"
        summary = f"{warns} warning{'s' if warns != 1 else ''}"
    else:
        status = "ok"
        c = counts or {}
        summary = (f"Everything resolves: {c.get('timelines', 0)} timelines, {c.get('cue_stacks', 0)} cue stacks, "
                   f"{c.get('palettes', 0)} palettes, {c.get('effects', 0)} effects")
    return {"status": status, "summary": summary, "fails": fails, "warns": warns}


def _names(items, limit=4) -> str:
    items = [str(i) for i in items]
    shown = ", ".join(repr(i) for i in items[:limit])
    return shown + (f" and {len(items) - limit} more" if len(items) > limit else "")


def _fmt_ms(ms) -> str:
    try:
        total = int(ms) / 1000
    except (TypeError, ValueError, OverflowError):
        return "?"
    m, s = divmod(total, 60)
    return f"{int(m)}:{s:04.1f}"
