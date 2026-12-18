#!/usr/bin/env python3
"""
QLC+ Fixture Definition Parser

Reads .qxf files from QLC+ system + user fixture directories and resolves
per-channel role metadata for any fixture/mode in the workspace.

The .qxf format provides authoritative channel info including:
- Channel name
- Preset (e.g. IntensityRed, IntensityMasterDimmer, ShutterStrobeSlowFast)
- Group (Intensity, Colour, Shutter, Pan, Tilt, Effect, Speed, Maintenance)
- Colour subtag for color channels (Red, Green, Blue, White, Amber, UV, ...)

Using these is more reliable than guessing roles from fixture name + channel
count, especially since fixtures often have multiple modes with different
channel orderings.
"""

from __future__ import annotations

import os
import sys
import threading
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from pathlib import Path

from data_paths import data_dir

QLC_NS = "http://www.qlcplus.org/FixtureDefinition"

MAC_FIXTURE_DIR = Path("/Applications/QLC+.app/Contents/Resources/Fixtures")


def user_fixture_dir(env: Mapping = os.environ, platform: str = sys.platform, home: Path | None = None) -> Path:
    """Where QLC+ looks for the user's own definitions, which differs by
    system. ``QLC_USER_FIXTURE_DIR`` overrides it."""
    if env.get("QLC_USER_FIXTURE_DIR"):
        return Path(env["QLC_USER_FIXTURE_DIR"])
    home = home or Path.home()
    if platform == "darwin":
        return home / "Library" / "Application Support" / "QLC+" / "Fixtures"
    if platform == "win32":
        return home / "QLC+" / "Fixtures"
    # QLC+ reads here whatever LIGHTS_DATA_DIR says, so this is the default folder.
    return home / data_dir({}).name / "fixtures"


def system_fixture_dir(env: Mapping = os.environ, platform: str = sys.platform) -> Path:
    """The definitions QLC+ ships. ``QLC_SYSTEM_FIXTURE_DIR`` overrides it."""
    if env.get("QLC_SYSTEM_FIXTURE_DIR"):
        return Path(env["QLC_SYSTEM_FIXTURE_DIR"])
    if platform == "darwin":
        binary = env.get("QLC_BIN") or ""
        if "/Contents/MacOS/" in binary:
            return Path(binary).parents[1] / "Resources" / "Fixtures"
        return MAC_FIXTURE_DIR
    return Path("/usr/share/qlcplus/fixtures")


# Default search paths — system install + user override
SYSTEM_FIXTURE_DIR = system_fixture_dir()
USER_FIXTURE_DIR = user_fixture_dir()


# ---------------------------------------------------------------------------
# Role inference from .qxf preset / colour / group / name
# ---------------------------------------------------------------------------

# Mapping from QLC+ preset names → semantic role used by the control server
PRESET_TO_ROLE: dict[str, str] = {
    "IntensityMasterDimmer": "dimmer",
    "IntensityDimmer": "dimmer",
    "IntensityRed": "red",
    "IntensityGreen": "green",
    "IntensityBlue": "blue",
    "IntensityWhite": "white",
    "IntensityAmber": "amber",
    "IntensityUV": "uv",
    "IntensityCyan": "cyan",
    "IntensityMagenta": "magenta",
    "IntensityYellow": "yellow",
    "IntensityIndigo": "indigo",
    "IntensityLime": "lime",
    "IntensityHue": "hue",
    "IntensitySaturation": "saturation",
    "ColourMacro": "macro",
    "ShutterStrobeSlowFast": "strobe",
    "ShutterStrobe": "strobe",
}

# Lower-cased channel names → role (fallback when no Preset attribute)
NAME_TO_ROLE: dict[str, str] = {
    "master dimmer": "dimmer",
    "dimmer": "dimmer",
    "intensity": "dimmer",
    "red": "red",
    "green": "green",
    "blue": "blue",
    "white": "white",
    "warm white": "warm",
    "warmwhite": "warm",
    "warm": "warm",
    "cool white": "cool",
    "coolwhite": "cool",
    "cool": "cool",
    "amber": "amber",
    "uv": "uv",
    "cyan": "cyan",
    "magenta": "magenta",
    "yellow": "yellow",
    "color macro": "macro",
    "color macros": "macro",
    "colour macro": "macro",
    "strobe": "strobe",
    "shutter": "strobe",
    "pan": "pan",
    "tilt": "tilt",
}

# Colour subtag values → role
COLOUR_TO_ROLE: dict[str, str] = {
    "red": "red",
    "green": "green",
    "blue": "blue",
    "white": "white",
    "warm white": "warm",
    "cool white": "cool",
    "amber": "amber",
    "uv": "uv",
    "ultraviolet": "uv",
    "cyan": "cyan",
    "magenta": "magenta",
    "yellow": "yellow",
    "indigo": "indigo",
    "lime": "lime",
}


def _classify_channel(name: str, preset: str | None, group: str | None, colour: str | None) -> str | None:
    """Determine the semantic role for a single channel.

    Order of precedence: explicit Preset → Colour subtag → exact Channel name →
    Group classification → fuzzy substring on name. Channels in non-Intensity
    groups (Speed, Maintenance, Effect, etc.) never get fuzzy-matched to color
    or dimmer roles, since their names often contain those words incidentally
    (e.g. "Dimmer Speed Mode", "Color Wheel Reset").

    Returns None when the channel doesn't map to a recognized role.
    """
    if preset and preset in PRESET_TO_ROLE:
        return PRESET_TO_ROLE[preset]

    if colour:
        key = colour.strip().lower()
        if key in COLOUR_TO_ROLE:
            # If the channel name disambiguates a generic "White" subtag into
            # warm/cool, prefer the more specific role.
            lowered_name = (name or "").strip().lower()
            if key == "white":
                if "warm" in lowered_name:
                    return "warm"
                if "cool" in lowered_name:
                    return "cool"
            return COLOUR_TO_ROLE[key]

    lowered = (name or "").strip().lower()
    if lowered in NAME_TO_ROLE:
        return NAME_TO_ROLE[lowered]

    # Group-driven classification (authoritative for non-Intensity groups)
    group_lower = (group or "").strip().lower()
    if group_lower:
        # Channels with these groups are configuration/effect controls and
        # should NOT be fuzzy-matched to color/dimmer roles.
        if group_lower in ("speed", "maintenance", "effect"):
            return None
        if group_lower == "shutter":
            return "strobe"
        if group_lower == "colour":
            return "macro"
        if group_lower == "pan":
            return "pan"
        if group_lower == "tilt":
            return "tilt"

    # Substring matches only for Intensity-group or unclassified channels —
    # safe because we've already filtered out Speed/Maintenance/Effect above.
    for key, role in NAME_TO_ROLE.items():
        if key in lowered:
            return role

    if group_lower == "intensity":
        return "dimmer"

    return None


# ---------------------------------------------------------------------------
# .qxf cache and lookup
# ---------------------------------------------------------------------------

_definition_cache: dict[str, FixtureDefinition] = {}
_system_cache: dict[str, FixtureDefinition] = {}
_qlc_cache: dict[str, FixtureDefinition] = {}
_extra_search_paths: list[Path] = []
_index_built = False
_cache_lock = threading.Lock()
# Runs the slow work below (every scan, and whatever waits for the lock a
# scan holds) as ``runner(fn, *args)``. app.py points it at the thread pool
# when the caller is the eventlet hub, so a scan of QLC+'s whole library
# never holds the hub up (#438). Unset, it runs in the caller.
_build_runner = None


def use_threading(module) -> None:
    """Take the cache lock from *module*. app.py passes eventlet's original
    threading: the scans run in the thread pool, and a green lock shared with
    a pool thread is what wedged production in Nov 2026."""
    global _cache_lock
    _cache_lock = module.Lock()


def set_build_runner(runner) -> None:
    """Run index builds and reloads through ``runner(fn, *args)``, which
    returns fn's result (see _build_runner)."""
    global _build_runner
    _build_runner = runner


def _off_caller(fn, *args):
    runner = _build_runner
    return runner(fn, *args) if runner is not None else fn(*args)


class FixtureChannel:
    """One channel from a fixture mode, resolved to a role."""

    __slots__ = ("offset", "name", "preset", "group", "colour", "role", "steady")

    def __init__(self, offset: int, name: str, preset: str | None,
                 group: str | None, colour: str | None, role: str | None, steady: tuple = ()):
        self.offset = offset
        self.name = name
        self.preset = preset
        self.group = group
        self.colour = colour
        self.role = role
        # (min, max) ranges that hold a shutter open or closed, so a level in
        # one isn't a strobe (flash_limits). Only for strobe and shutter channels.
        self.steady = steady

    def to_dict(self) -> dict:
        return {
            "offset": self.offset,
            "name": self.name,
            "preset": self.preset,
            "group": self.group,
            "colour": self.colour,
            "role": self.role,
        }


class FixtureMode:
    """One mode from a fixture definition."""

    __slots__ = ("name", "channels")

    def __init__(self, name: str, channels: list[FixtureChannel]):
        self.name = name
        self.channels = channels

    def channel_count(self) -> int:
        return len(self.channels)

    def role_offsets(self) -> dict[str, object]:
        """Return {role: offset} (or {role: [offsets]} for brightness)."""
        roles: dict[str, object] = {}
        for ch in self.channels:
            if ch.role and ch.role not in roles:
                roles[ch.role] = ch.offset
        # Brightness tracking — used by adjust_brightness / fade.
        # Prefer the dedicated dimmer; otherwise track all RGB-ish channels.
        if "dimmer" in roles:
            roles["brightness"] = [roles["dimmer"]]
        else:
            color_roles = ("red", "green", "blue", "white", "warm", "cool", "amber")
            offsets = [
                ch.offset for ch in self.channels
                if ch.role in color_roles
            ]
            if offsets:
                roles["brightness"] = offsets
            elif self.channels:
                roles["brightness"] = [self.channels[0].offset]
        return roles


class FixtureDefinition:
    """A parsed .qxf file."""

    __slots__ = ("manufacturer", "model", "type", "modes", "channel_defs", "source_path")

    def __init__(self, manufacturer: str, model: str, fixture_type: str,
                 modes: dict[str, FixtureMode],
                 channel_defs: dict[str, FixtureChannel],
                 source_path: Path):
        self.manufacturer = manufacturer
        self.model = model
        self.type = fixture_type
        self.modes = modes
        self.channel_defs = channel_defs
        self.source_path = source_path

    def get_mode(self, mode_name: str) -> FixtureMode | None:
        # Exact match first
        if mode_name in self.modes:
            return self.modes[mode_name]
        # Case/whitespace-insensitive fallback
        target = (mode_name or "").strip().lower().replace(" ", "")
        for name, mode in self.modes.items():
            if name.strip().lower().replace(" ", "") == target:
                return mode
        # Match by channel count token (e.g. "9 Channel" vs "9-Ch")
        digits = "".join(ch for ch in (mode_name or "") if ch.isdigit())
        if digits:
            for name, mode in self.modes.items():
                name_digits = "".join(ch for ch in name if ch.isdigit())
                if name_digits == digits:
                    return mode
        return None


def _local_name(tag: str) -> str:
    """Strip the {namespace} prefix from an XML tag."""
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _steady_ranges(channel, preset: str | None) -> tuple:
    """The ranges of a strobe or shutter <Channel> that don't strobe, as its
    definition marks them (QLC+'s ShutterOpen and ShutterClose presets)."""
    if preset in ("ShutterOpen", "ShutterClose"):
        return ((0, 255),)
    found = []
    for sub in channel:
        if _local_name(sub.tag) != "Capability" or sub.get("Preset") not in ("ShutterOpen", "ShutterClose"):
            continue
        try:
            found.append((int(sub.get("Min", "")), int(sub.get("Max", ""))))
        except ValueError:
            continue
    return tuple(found)


def _parse_qxf(path: Path) -> FixtureDefinition | None:
    """Parse a .qxf file. Returns None on parse error."""
    try:
        tree = ET.parse(path)
    except ET.ParseError:
        return None
    root = tree.getroot()

    def find_text(parent, tag: str, default: str = "") -> str:
        for child in parent:
            if _local_name(child.tag) == tag:
                return (child.text or default).strip()
        return default

    manufacturer = find_text(root, "Manufacturer")
    model = find_text(root, "Model")
    fixture_type = find_text(root, "Type")

    # First pass: parse channel definitions keyed by Name attribute
    channel_defs: dict[str, FixtureChannel] = {}
    for child in root:
        if _local_name(child.tag) != "Channel":
            continue
        ch_name = child.get("Name", "").strip()
        if not ch_name:
            continue
        preset = child.get("Preset")
        group_text: str | None = None
        colour_text: str | None = None
        for sub in child:
            local = _local_name(sub.tag)
            if local == "Group" and sub.text:
                group_text = sub.text.strip()
            elif local == "Colour" and sub.text:
                colour_text = sub.text.strip()
        role = _classify_channel(ch_name, preset, group_text, colour_text)
        steady = _steady_ranges(child, preset) if role == "strobe" else ()
        channel_defs[ch_name] = FixtureChannel(
            offset=-1,  # set per-mode below
            name=ch_name,
            preset=preset,
            group=group_text,
            colour=colour_text,
            role=role,
            steady=steady,
        )

    # Second pass: build modes from <Mode><Channel Number="...">name</Channel></Mode>
    modes: dict[str, FixtureMode] = {}
    for child in root:
        if _local_name(child.tag) != "Mode":
            continue
        mode_name = child.get("Name", "").strip()
        if not mode_name:
            continue
        mode_channels: list[FixtureChannel] = []
        for sub in child:
            if _local_name(sub.tag) != "Channel":
                continue
            offset_str = sub.get("Number", "").strip()
            ch_name = (sub.text or "").strip()
            if not offset_str.isdigit() or not ch_name:
                continue
            base = channel_defs.get(ch_name)
            if base is None:
                # Some fixtures reference unknown channels; create a minimal entry
                base = FixtureChannel(
                    offset=int(offset_str),
                    name=ch_name,
                    preset=None,
                    group=None,
                    colour=None,
                    role=_classify_channel(ch_name, None, None, None),
                )
            mode_channels.append(FixtureChannel(
                offset=int(offset_str),
                name=base.name,
                preset=base.preset,
                group=base.group,
                colour=base.colour,
                role=base.role,
                steady=base.steady,
            ))
        mode_channels.sort(key=lambda c: c.offset)
        modes[mode_name] = FixtureMode(name=mode_name, channels=mode_channels)

    if not manufacturer or not model:
        return None

    return FixtureDefinition(
        manufacturer=manufacturer,
        model=model,
        fixture_type=fixture_type,
        modes=modes,
        channel_defs=channel_defs,
        source_path=path,
    )


def _cache_key(manufacturer: str, model: str) -> str:
    # Exact, as QLC+ matches: "SLIMPAR 56" does not override "SlimPAR 56".
    return f"{manufacturer}|{model}"


def _scan(base: Path) -> dict[str, FixtureDefinition]:
    found: dict[str, FixtureDefinition] = {}
    if base.exists():
        for qxf_path in sorted(base.rglob("*.qxf")):
            definition = _parse_qxf(qxf_path)
            if definition is not None:
                found.setdefault(_cache_key(definition.manufacturer, definition.model), definition)
    return found


def _with_extras(definitions: dict) -> dict:
    """*definitions* with the extra folders' (``QLC_FIXTURE_DIR``) over them,
    the last folder added winning."""
    merged = dict(definitions)
    for base in reversed(_extra_search_paths):
        merged.update(_scan(base))
    return merged


def _build_index(force: bool = False) -> None:
    """Walk fixture dirs and parse every .qxf into the cache, through the
    build runner. The cache is replaced whole, so a lookup never sees it
    half built."""
    _off_caller(_build_index_now, force)


def _build_index_now(force: bool = False) -> None:
    global _index_built, _definition_cache, _system_cache, _qlc_cache
    with _cache_lock:
        if _index_built and not force:
            return
        _system_cache = _scan(SYSTEM_FIXTURE_DIR)
        # What QLC+ reads: the user's definitions override its own
        _qlc_cache = {**_system_cache, **_scan(USER_FIXTURE_DIR)}
        _definition_cache = _with_extras(_qlc_cache)
        _index_built = True


def reload_user_definitions() -> None:
    """Re-read only the user's definitions: parsing QLC+'s whole library again
    takes seconds on a Pi."""
    if not _index_built:
        # A build already under way (the startup warm-up) may have read the
        # user's folder before the change this call is for: wait for it, then
        # read the folder again all the same.
        _build_index()
    _off_caller(_reload_user_now)


def _reload_user_now() -> None:
    global _definition_cache, _qlc_cache
    with _cache_lock:
        _qlc_cache = {**_system_cache, **_scan(USER_FIXTURE_DIR)}
        _definition_cache = _with_extras(_qlc_cache)


def get_qlc_definition(manufacturer: str, model: str) -> FixtureDefinition | None:
    """The definition QLC+ itself would find: never one from QLC_FIXTURE_DIR,
    which only this server reads."""
    if not _index_built:
        _build_index()
    return _qlc_cache.get(_cache_key(manufacturer, model))


def library_definitions() -> list[FixtureDefinition]:
    """The definitions QLC+ ships, including any the user's override."""
    if not _index_built:
        _build_index()
    return list(_system_cache.values())


def library_definition(manufacturer: str, model: str) -> FixtureDefinition | None:
    if not _index_built:
        _build_index()
    return _system_cache.get(_cache_key(manufacturer, model))


def get_definition(manufacturer: str, model: str) -> FixtureDefinition | None:
    """Look up a parsed .qxf by manufacturer + model."""
    if not _index_built:
        _build_index()
    return _definition_cache.get(_cache_key(manufacturer, model))


def get_mode(manufacturer: str, model: str, mode_name: str) -> FixtureMode | None:
    """Look up a specific mode within a fixture definition."""
    definition = get_definition(manufacturer, model)
    if definition is None:
        return None
    return definition.get_mode(mode_name)


def reload_definitions() -> int:
    """Force a cache rebuild. Returns the number of fixtures indexed."""
    _build_index(force=True)
    return len(_definition_cache)


def index_size() -> int:
    if not _index_built:
        _build_index()
    return len(_definition_cache)


def add_search_path(path: Path) -> None:
    """Register a custom .qxf root; the next lookup rebuilds the index."""
    if not path.exists():
        return
    # Insert as user-priority directory, ahead of system defaults
    if path != USER_FIXTURE_DIR and path != SYSTEM_FIXTURE_DIR:
        # Through the runner: the lock may be held by a scan in progress.
        _off_caller(_add_search_path_now, path)


def _add_search_path_now(path: Path) -> None:
    global _index_built
    with _cache_lock:
        # Keep roots, not just their current contents, so reloads rescan them.
        if path not in _extra_search_paths:
            _extra_search_paths.insert(0, path)
        _index_built = False


# ---------------------------------------------------------------------------
# Workspace check: definitions QLC+ would fail to find
# ---------------------------------------------------------------------------

WORKSPACE_NS = "http://www.qlcplus.org/Workspace"
# QLC+ builds these from the workspace itself; there is no .qxf to find.
BUILT_IN_MODELS = ("Generic", "RGBPanel")


def missing_definitions(workspace: bytes, lookup=None, also_present=()) -> list[dict]:
    """The fixtures in *workspace* whose definition or mode QLC+ won't find.

    QLC+ 4.14 matches a workspace fixture by exact manufacturer and model,
    then exact mode name. A miss goes into its load error log, and headless
    QLC+ then waits on a dialog nobody can close and never opens its web
    port. Check a workspace with this before starting QLC+ on it.

    *lookup* is ``(manufacturer, model) -> FixtureDefinition | None``
    (default: what QLC+ itself reads). *also_present* holds lower-cased
    ``(manufacturer, model)`` pairs that will be installed before QLC+ starts,
    such as a snapshot's custom definitions; their modes aren't checked.

    Returns ``[{"manufacturer", "model", "mode", "problem", "fixtures"}]``,
    one entry per definition (or mode) with the fixture names that use it.
    *problem* is ``"definition"`` or ``"mode"``. Unparseable XML returns [].
    """
    lookup = lookup or get_qlc_definition
    try:
        root = ET.fromstring(workspace)
    except (ET.ParseError, ValueError, LookupError):
        return []
    present = set(also_present)
    found: dict[tuple, dict] = {}
    for fixture in root.iter(f"{{{WORKSPACE_NS}}}Fixture"):
        manufacturer = fixture.findtext(f"{{{WORKSPACE_NS}}}Manufacturer") or ""
        model = fixture.findtext(f"{{{WORKSPACE_NS}}}Model") or ""
        mode = fixture.findtext(f"{{{WORKSPACE_NS}}}Mode") or ""
        if model in BUILT_IN_MODELS:
            continue
        if (manufacturer.strip().lower(), model.strip().lower()) in present:
            continue
        definition = lookup(manufacturer, model)
        if definition is None or (definition.manufacturer, definition.model) != (manufacturer, model):
            key, problem = (manufacturer, model, ""), "definition"
        elif mode not in definition.modes:
            key, problem = (manufacturer, model, mode), "mode"
        else:
            continue
        entry = found.setdefault(key, {"manufacturer": manufacturer, "model": model,
                                       "mode": key[2], "problem": problem, "fixtures": []})
        entry["fixtures"].append(fixture.findtext(f"{{{WORKSPACE_NS}}}Name") or "")
    return list(found.values())


def describe_missing(missing: list[dict]) -> str:
    """One sentence naming what *missing_definitions* found."""
    defs = [f"{m['manufacturer']} {m['model']}".strip() for m in missing if m["problem"] == "definition"]
    modes = [f"{m['mode']} for {m['manufacturer']} {m['model']}" for m in missing if m["problem"] == "mode"]
    parts = []
    if defs:
        parts.append("no fixture definition for " + ", ".join(defs))
    if modes:
        parts.append("no mode " + ", ".join(modes))
    return "QLC+ has " + "; and ".join(parts) if parts else ""


# Allow override via env var (mostly for tests)
_env_extra = os.getenv("QLC_FIXTURE_DIR")
if _env_extra:
    add_search_path(Path(_env_extra))
