"""Copy one look into another: a scene's or palette's levels into an
existing scene or palette, which keeps its name (#258).

Ask AI on a timeline cue can propose a different scene or palette. "Replace"
keeps the cue on the one it had and gives that one the proposal's levels, so
every cue that uses it changes too.

Pure helpers: which kinds can be copied, and turning absolute channel levels
({"channel": level}, as palettes hold them) into a scene's per-fixture
FixtureVal text. app.py does the reading and writing.
"""

KINDS = ("scene", "palette")


def clean_ref(raw, role: str) -> tuple[dict | None, str | None]:
    """{"kind": "scene"|"palette", "name": "..."} from a request body."""
    if not isinstance(raw, dict):
        return None, f"{role} must be an object with kind and name"
    kind = raw.get("kind")
    name = str(raw.get("name") or "").strip()
    if kind not in KINDS:
        return None, f"{role}.kind must be scene or palette"
    if not name:
        return None, f"{role}.name is required"
    return {"kind": kind, "name": name}, None


def same_look(a: dict, b: dict) -> bool:
    return a["kind"] == b["kind"] and a["name"].lower() == b["name"].lower()


def fixture_pairs(fixtures: list, values: dict) -> dict:
    """Absolute channel levels grouped by fixture: {fixture_id: [(offset, level)]}.

    *fixtures* are workspace fixtures (id, universe, address, channels).
    Channels no fixture covers are dropped. Offsets are sorted."""
    by_fixture: dict = {}
    for ch, level in (values or {}).items():
        try:
            ch_i, level_i = int(ch), int(level)
        except (TypeError, ValueError):
            continue
        for f in fixtures:
            start = int(f["universe"]) * 512 + int(f["address"]) + 1
            if start <= ch_i < start + int(f["channels"]):
                by_fixture.setdefault(str(f["id"]), []).append(
                    (ch_i - start, max(0, min(255, level_i))))
                break
    return {fid: sorted(pairs) for fid, pairs in by_fixture.items()}


def fixture_val_text(pairs: list) -> str:
    """QLC+ FixtureVal text: "offset,level,offset,level"."""
    return ",".join(f"{off},{lvl}" for off, lvl in pairs)
